"""Historical research uses cutoff-bound inputs and leaves the published head intact."""
from datetime import date, datetime, timedelta, timezone
import json
import pytest
from types import SimpleNamespace

from app.db.models import MarketDailyPrice, StockMaster, TaiwanPriceMapSnapshot
from app.market.stock_price_map import reconstruct_tw_price_map
from app.market import next_session_plan
from app.market.price_map_snapshot_repository import read_price_map_dependency_fingerprint
from app.market.stock_price_map import _collect_levels
from app.market.technical_parameters import get_technical_analysis_parameters
from app.market.trading_calendar import TAIWAN_TZ
from app.market.tw_swing_screening import SwingReason, _structure_reasons
from test_stock_price_map import add_daily_fixture, make_session
from test_tw_swing_screening import _request, _evidence


@pytest.mark.parametrize("venue", ["twse", "tpex"])
@pytest.mark.parametrize("family", ["institutional_trade", "margin_trading"])
def test_context_report_replay_correction_and_delete_wake_only_affected_symbols(tmp_path, monkeypatch, venue, family):
    from time import perf_counter
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import Session
    from app.db.models import (Base, InstitutionalTradeDaily, MarginTradingDaily, RawFetchResult,
                               SourceRegistry, TaiwanTechnicalInputRevision)
    from app.pipelines import parse_pipeline
    from app.market.price_map_snapshot_repository import read_input_revisions

    institutional = family == "institutional_trade"
    model = InstitutionalTradeDaily if institutional else MarginTradingDaily
    field = "total_institutional_net" if institutional else "margin_today_balance"
    parser = f"parse_{venue}_{family}_raw"
    entry = getattr(parse_pipeline, parser + "_result")
    basis = date(2026, 8, 6)
    report = {str(2000 + index): index for index in range(2000)}
    def parse(raw):
        return ([dict(source_id=raw.source_id, raw_result_id=raw.id, trade_date=basis,
                      stock_id=stock, **{field: amount}) for stock, amount in report.items()], 0)
    if venue == "tpex" and institutional:
        monkeypatch.setattr(parse_pipeline, "parse_tpex_institutional_trade_report", lambda raw: (*parse(raw), None))
    else:
        monkeypatch.setattr(parse_pipeline, parser, parse)
    engine = create_engine(f"sqlite:///{tmp_path / 'reports.db'}")
    try:
        with engine.begin() as conn:
            assert conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
            Base.metadata.create_all(conn)
        with Session(engine) as db:
            source = SourceRegistry(source_name=parser, source_type="fixture", category="tw_equity")
            db.add(source)
            db.commit()
            def submit(*, caller_has_write=False):
                raw = RawFetchResult(source_id=source.id, raw_text="fixture")
                db.add(raw)
                if caller_has_write:
                    db.flush()
                else:
                    db.commit()
                return entry(db, raw.id)
            started = perf_counter()
            first = submit(caller_has_write=True)
            first_elapsed = perf_counter() - started
            assert first["input_revision_changed_count"] == first["inserted_count"] == len(report)
            original = db.query(model).filter_by(stock_id="2000").one()
            original_id = original.id
            assert original.raw_result_id == first["raw_result_id"]
            started = perf_counter()
            same = submit()
            replay_elapsed = perf_counter() - started
            assert same["unchanged_count"] == len(report) and same["input_revision_changed_count"] == 0
            assert same["inserted_count"] == same["updated_count"] == same["deleted_count"] == 0
            assert original.raw_result_id == first["raw_result_id"]

            report["2001"] += 10
            report["5000"] = report.pop("2002")
            changed = submit()
            assert (changed["inserted_count"], changed["updated_count"], changed["deleted_count"]) == (1, 1, 1)
            assert changed["input_revision_changed_count"] == 3
            revisions = read_input_revisions(db, ["2000", "2001", "2002", "5000"])
            assert revisions == {"2000": 1, "2001": 2, "2002": 2, "5000": 1}
            assert original.id == original_id and original.raw_result_id == first["raw_result_id"]
            assert db.query(model).filter_by(stock_id="2002").count() == 0
            assert all(row.raw_result_id == changed["raw_result_id"]
                       for row in db.query(model).filter(model.stock_id.in_(["2001", "5000"])))
            db.execute(text("CREATE TRIGGER fail_revision BEFORE UPDATE ON taiwan_technical_input_revision "
                            "WHEN NEW.stock_id = '2001' BEGIN SELECT RAISE(ABORT, 'fixture revision failure'); END"))
            db.commit()
            report["2001"] += 10
            del report["5000"]
            with pytest.raises(IntegrityError, match="fixture revision failure"):
                submit()
            assert db.query(model).filter_by(stock_id="5000").one().raw_result_id == changed["raw_result_id"]
            assert getattr(db.query(model).filter_by(stock_id="2001").one(), field) == report["2001"] - 10
            assert db.get(TaiwanTechnicalInputRevision, "2001").generation == 2
            print(f"{venue}/{family} 2,000 rows first={first_elapsed:.3f}s replay={replay_elapsed:.3f}s")
    finally:
        engine.dispose()


def test_semantic_dependency_uses_research_window_and_target_calendar(monkeypatch):
    from app.market import trading_calendar
    basis = date(2026, 8, 6)
    cutoff = datetime(2026, 8, 6, 18, tzinfo=TAIWAN_TZ)
    parameters = get_technical_analysis_parameters(persisted_settings={})
    with make_session() as db:
        add_daily_fixture(db)
        def token(at=cutoff):
            return read_price_map_dependency_fingerprint(db, stock_id="2330", timeframe="daily",
                basis_date=basis, parameters=parameters, cutoff=at)
        initial = token()
        assert initial == token(cutoff + timedelta(hours=1))
        db.query(StockMaster).filter_by(stock_id="2330").one().industry = "reclassified"
        db.query(MarketDailyPrice).filter_by(trade_date=date(2026, 8, 7)).one().trade_volume = 500
        db.commit()
        assert initial == token()
        holiday = {date(2026, 12, 1)}
        actual_open = trading_calendar.is_taiwan_trading_day
        monkeypatch.setattr(trading_calendar, "is_taiwan_trading_day", lambda day: day not in holiday and actual_open(day))
        assert initial == token()
        def plan():
            return next_session_plan.build_tw_stock_next_session_plan(db=db, stock_id="2330",
                as_of_date=basis, now=cutoff, parameters=parameters)
        assert plan()["target_trade_date"] == date(2026, 8, 7)
        holiday.add(date(2026, 8, 7))
        assert token() != initial
        assert plan()["target_trade_date"] == date(2026, 8, 10)
        holiday.clear()
        db.query(MarketDailyPrice).filter_by(trade_date=basis).one().trade_volume = 600
        db.commit()
        assert token() != initial


def test_historical_map_is_read_only_and_preserves_both_times():
    basis = date(2026, 8, 6)
    cutoff = datetime(2026, 8, 7, 16, tzinfo=TAIWAN_TZ)
    parameters = get_technical_analysis_parameters(persisted_settings={})
    with make_session() as db:
        add_daily_fixture(db)
        db.add(TaiwanPriceMapSnapshot(stock_id="2330", timeframe="daily", basis_date=cutoff.date(),
            input_revision=1, parameter_revision="test", methodology_version="test", corporate_revision="test",
            claim_token="current-claim", status="partial", claimed_at=cutoff, payload_json='{"current":true}'))
        db.commit()
        from sqlalchemy import text
        db.execute(text("PRAGMA query_only=ON"))
        rebuilt = reconstruct_tw_price_map(db, "2330", basis, cutoff, parameters)
        assert rebuilt.payload["reference"]["trade_date"] == basis.isoformat()
        assert rebuilt.payload["reference"]["price"] == 188
        assert rebuilt.knowledge_cutoff == cutoff < rebuilt.computed_at
        assert rebuilt.published_at is None
        head = db.get(TaiwanPriceMapSnapshot, ("2330", "daily"))
        assert head.basis_date == cutoff.date() and head.payload_json == '{"current":true}'


def test_reconstructed_geometry_checks_exact_knowledge_time_and_source_identity():
    request = _request()
    item = _evidence("2330")
    reconstructed = item.price_map.model_copy(update={"published_at": None, "knowledge_cutoff": request.requested_at,
        "computed_at": request.requested_at + timedelta(days=2)})
    assert not _structure_reasons(request, item.model_copy(update={"price_map": reconstructed}))
    wrong = reconstructed.model_copy(update={"knowledge_cutoff": request.requested_at + timedelta(seconds=1)})
    assert SwingReason.SOURCE_IDENTITY_MISMATCH in _structure_reasons(request, item.model_copy(update={"price_map": wrong}))
    published = item.price_map.model_copy(update={"published_at": reconstructed.computed_at})
    assert SwingReason.SOURCE_AFTER_CUTOFF in _structure_reasons(request, item.model_copy(update={"price_map": published}))


def test_unqualified_numeric_levels_remain_diagnostic_only():
    evidence = {"indicators": {"research_usable": True, "input_quality": {"availability": {"methods": {
        "donchian_bollinger": {"research_usable": False, "reason_codes": ["MISSING_PRICE"]},
        "support_resistance": {"research_usable": True}}}},
        "timeframes": {"daily": {"completed": {"donchian": {"lower20": 99},
            "support_resistance": {"support20": 99.2}}}}}, "volume_profile": {"poc": 100,
            "research_usable": False, "reason_codes": ["MISSING_VOLUME"]}}
    levels = _collect_levels(evidence=evidence, next_plan={}, reference=100)
    usable = [row["source_type"] for row in levels if row["research_usable"]]
    assert usable == ["support_resistance"]
    assert {reason for row in levels for reason in row["reason_codes"]} == {"MISSING_VOLUME", "MISSING_PRICE"}


def test_recovery_probe_ignores_newer_receipt_in_true_pit_and_reopens_reconstruction(monkeypatch):
    from app.jobs import tw_program_nomination as program
    from app.market import price_map_snapshot_repository as repository
    from app.research import screening_frozen_settings
    from app.db.models import SourceRegistry, RawFetchResult
    from test_tw_daily_candidate_repository import _materialized_daily_row
    from app.sources.defaults import TWSE_RWD_DAILY_TRADING_SOURCE_NAME
    from app.research.screening_contract import DIRECTION_POLICY
    basis = date(2026, 8, 6)
    cutoff = datetime(2026, 8, 6, 17, tzinfo=TAIWAN_TZ)
    actual = cutoff + timedelta(hours=2)
    monkeypatch.setattr(program, "utc_now", lambda: actual)
    monkeypatch.setattr(screening_frozen_settings, "observation_policy", lambda source: object())
    monkeypatch.setattr(repository, "read_input_revisions", lambda db, ids: {"2330": 2})
    policy = get_technical_analysis_parameters()
    observed = []
    def assess(db, **inputs):
        observed.append(inputs["cutoff"])
        assert inputs["inputs_only"] and inputs["prior_assessment"]["dependency_fingerprint"] == "original"
        return {"dependency_fingerprint": "same_family_inputs"}
    monkeypatch.setattr(program.observation_screening, "_evaluate_screening", assess)
    def source(mode):
        frozen = {"research_evaluation_context": {"mode": mode}, "input_revision": 1, "external_revision": "old",
            "technical_parameter_revision": policy.revision, "dependency_fingerprint": "original"}
        return SimpleNamespace(symbol="2330", strategy=SimpleNamespace(screening=SimpleNamespace(
            policy=DIRECTION_POLICY, plan_ready=True)), evidence=SimpleNamespace(as_of_trade_date=basis, cutoff=cutoff,
            items=[SimpleNamespace(snapshot_json=json.dumps({"observation": frozen}))]))
    with make_session() as db:
        add_daily_fixture(db)
        db.delete(db.query(MarketDailyPrice).filter_by(trade_date=basis).one())
        db.commit()
        pit, reconstruction = source("point_in_time"), source("historical_reconstruction")
        before_pit = program._recovery_readiness(db, pit)
        before_replay = program._recovery_readiness(db, reconstruction)
        registry = db.query(SourceRegistry).filter_by(source_name=TWSE_RWD_DAILY_TRADING_SOURCE_NAME).one()
        late = _materialized_daily_row(source=registry, raw=RawFetchResult(fetched_at=(cutoff + timedelta(hours=1)).astimezone(timezone.utc)),
            stock_id="2330", trade_date=basis, open_price=165, high_price=170, low_price=163,
            close_price=169, trade_volume=1_000_000)
        db.add(late)
        db.commit()
        assert program._recovery_readiness(db, pit) == before_pit
        assert program._recovery_readiness(db, reconstruction) != before_replay
        assert observed == [cutoff, actual, cutoff, actual]


def test_same_basis_daily_report_ignores_context_received_after_cutoff():
    from app.db.models import InstitutionalTradeDaily, MarginTradingDaily, RawFetchResult, SourceRegistry
    from app.market.technical_report import _daily_context
    basis = date(2026, 8, 6)
    cutoff = datetime(2026, 8, 6, 17, tzinfo=TAIWAN_TZ)
    parameters = get_technical_analysis_parameters(persisted_settings={})
    with make_session() as db:
        add_daily_fixture(db)
        source = db.query(SourceRegistry).one()
        for day, received, net in [(date(2026, 8, 5), cutoff - timedelta(days=1), 2),
                                   (basis, cutoff + timedelta(hours=1), 8)]:
            raw = RawFetchResult(source_id=source.id, fetched_at=received.astimezone(timezone.utc),
                status_code=200, raw_text="{}", content_hash=str(net))
            db.add(raw)
            db.flush()
            identity = dict(stock_id="2330", source_id=source.id, raw_result_id=raw.id, trade_date=day)
            db.add(InstitutionalTradeDaily(**identity, total_institutional_net=net))
            db.add(MarginTradingDaily(**identity, margin_previous_balance=10, margin_today_balance=10+net))
        db.commit()
        for at, expected in ((cutoff, 2), (cutoff + timedelta(hours=2), 8)):
            context = _daily_context(db, "2330", parameters, to_date=basis, requested_at=at, include_indicator=False)
            assert context["institutional"].total_institutional_net == expected
            assert context["margin"].margin_today_balance == 10 + expected


def test_shared_fixed_map_and_nomination_reprobe_match_through_correction():
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from app.db.models import SourceRegistry, RawFetchResult
    from app.market.daily_price_transaction import TaiwanOfficialDailyTransaction
    from app.market.tw_swing_screening import read_tw_swing_evidence, SwingScreenRequest
    from app.research import observation_screening as screening
    from test_research_trade_journal import current_journal_schema
    from test_tw_daily_candidate_repository import _materialized_daily_row
    basis = date(2026, 8, 6)
    cutoff = datetime(2026, 8, 6, 17, tzinfo=TAIWAN_TZ)
    later = cutoff + timedelta(hours=2)
    parameters = get_technical_analysis_parameters(persisted_settings={})
    policy = screening.TaiwanObservationSettings()
    with make_session() as db:
        with db.bind.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            current_journal_schema(conn)
        add_daily_fixture(db)
        original = db.query(MarketDailyPrice).filter_by(trade_date=basis).one()
        inputs = read_tw_swing_evidence(db, request=SwingScreenRequest(stock_ids=("2330",),
            as_of_trade_date=basis, requested_at=cutoff), include_published_map=False)
        pm = reconstruct_tw_price_map(db, "2330", basis, cutoff, parameters)
        shared = tuple(item.model_copy(update={"price_map": pm}) for item in inputs)
        def probe(at, mode, prior, swing_inputs=None):
            return screening._evaluate_screening(db, stock_id="2330", basis=basis, cutoff=at,
                parameters=parameters, policy=policy, inputs_only=True, prior_assessment=prior,
                swing_inputs=swing_inputs, research_mode=mode)
        first = probe(cutoff, "historical_reconstruction", {"map_input": "required"}, shared)
        assert first["map_input"] and first["decision_usable"]
        frozen_pit = {**first, "research_evaluation_context": {"mode": "point_in_time",
                                                              "knowledge_cutoff": cutoff.isoformat()}}
        assert probe(later, "historical_reconstruction", first)["dependency_fingerprint"] == first["dependency_fingerprint"]
        TaiwanOfficialDailyTransaction(db)._retain_daily_revision(original)
        source = db.get(SourceRegistry, original.source_id)
        correction = _materialized_daily_row(source=source, raw=RawFetchResult(
            fetched_at=(later - timedelta(minutes=10)).astimezone(timezone.utc)), stock_id="2330", trade_date=basis,
            open_price=185, high_price=195, low_price=180, close_price=191, trade_volume=original.trade_volume)
        for key in ("open_price", "high_price", "low_price", "close_price", "raw_result_id"):
            setattr(original, key, getattr(correction, key))
        db.commit()
        assert probe(later, "point_in_time", frozen_pit)["dependency_fingerprint"] == first["dependency_fingerprint"]
        changed = probe(later, "historical_reconstruction", first)
        assert changed["dependency_fingerprint"] != first["dependency_fingerprint"]
        assert changed["map_input"] != first["map_input"]
