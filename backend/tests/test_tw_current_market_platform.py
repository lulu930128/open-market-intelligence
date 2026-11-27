from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import pytest

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.db.models import (
    Base,
    RawFetchResult,
    SourceRegistry,
    TaiwanCurrentBreadthSnapshot,
    TaiwanCurrentIndexSnapshot,
)
from app.market.providers.tw_current_market import (
    CurrentBreadthAdapter,
    CurrentIndexAdapter,
    CurrentMarketProviderPayload,
)
from app.market.tw_current_market_acquisition import (
    TaiwanCurrentBreadthAcquisitionExecutor,
    TaiwanCurrentIndexAcquisitionExecutor,
)
from app.market.tw_current_market_capabilities import (
    TW_CURRENT_BREADTH_CAPABILITY_ID,
    TW_CURRENT_INDEX_CAPABILITY_ID,
    TW_CURRENT_INDEX_DATASET_ID,
    TWSE_MIS_CURRENT_BREADTH_DESCRIPTOR,
    TWSE_MIS_CURRENT_INDEX_DESCRIPTOR,
    YAHOO_CURRENT_INDEX_DESCRIPTOR,
    current_source_binding,
)
from app.market.tw_current_market_platform import (
    build_taiwan_current_requirement,
    project_taiwan_current_breadth,
    project_taiwan_current_index,
    read_taiwan_current_breadth,
    read_taiwan_current_index,
    refresh_taiwan_current_breadth,
    refresh_taiwan_current_index,
)
from app.market.tw_current_market_repository import TaiwanCurrentMarketRepository
from app.market.tw_current_market_transaction import TaiwanCurrentMarketTransaction
from app.market_data.contracts import (
    DatasetHealthStatus,
    MarketSession,
    ResolvedEvidenceStatus,
)
from app.market_data.gateway import MarketDataGateway
from app.market_data.policies import RealtimePolicy


TAIPEI = timezone(timedelta(hours=8))
NOW = datetime(2026, 8, 26, 10, 15, tzinfo=TAIPEI)


@pytest.mark.parametrize("confirmed_count,unknown,received_minute,expected_final", [
    (2, 0, 34, True), (2, 1, 34, True), (1, 0, 34, False),
    (2, 0, 31, False), (None, 0, 34, False),
])
def test_post_close_breadth_keeps_finality_separate_from_coverage(
    confirmed_count, unknown, received_minute, expected_final,
) -> None:
    event_at = NOW.replace(hour=13, minute=30)
    received_at = NOW.replace(hour=13, minute=received_minute)
    read_at = NOW.replace(hour=14, minute=0)
    adapter = CurrentBreadthAdapter(
        _binding("twse_mis", "twse_mis_live_breadth", TW_CURRENT_BREADTH_CAPABILITY_ID),
        _payload_reader({
            "snapshot_as_of": event_at.isoformat(), "trade_date": event_at.date().isoformat(),
            "universe_count": 2 + unknown, "advance_count": 1, "decline_count": 1,
            "unchanged_count": 0, "received_unclassified_count": unknown,
            "not_received_count": 0, "trade_value": 1000,
            "trade_value_is_estimate": True,
            "trade_value_semantics": "estimated_latest_price_x_cumulative_volume_lots",
            "closing_match_coverage_count": confirmed_count,
        }, [], "mis-breadth"), clock=lambda: received_at,
    )
    db, engine = _db()
    try:
        refresh_taiwan_current_breadth(
            db, venue="TWSE", requested_at=received_at,
            descriptors=(TWSE_MIS_CURRENT_BREADTH_DESCRIPTOR,),
            acquisition=TaiwanCurrentBreadthAcquisitionExecutor((adapter,)),
        )
        projected = project_taiwan_current_breadth(read_taiwan_current_breadth(db, venue="TWSE", requested_at=read_at))
        assert projected["market_session"] == "post_close"
        assert projected["trade_value_is_estimate"] is True
        assert projected["official_flag"] is False
        assert projected["lineage"]["raw_receipt_id"]
        assert projected["lineage"]["content_hash"]
        assert projected["observation_market_session"] == "closing_auction"
        assert projected["session_semantics"] == "latest_completed_session"
        assert projected["classified_count"] == 2
        assert projected["unknown_count"] == unknown
        assert projected["is_provisional"] is (not expected_final)
        assert projected["decision_usable"] is (expected_final and unknown == 0)
    finally:
        db.close()
        engine.dispose()


def test_post_confirmation_mixed_breadth_preserves_live_direction_and_pending_finality():
    at = NOW.replace(hour=13, minute=33)
    raw = {"snapshot_as_of": at.isoformat(), "trade_date": at.date().isoformat(), "market_session": "mixed",
           "universe_count": 3, "advance_count": 1, "decline_count": 1, "unchanged_count": 0,
           "received_unclassified_count": 1, "not_received_count": 0,
           "trade_value": 1000, "closing_match_coverage_count": 1}
    from app.market.providers.tw_current_market import CurrentMarketProviderPayload, parse_current_breadth_observation
    item = parse_current_breadth_observation(
        binding=_binding("twse_mis", "twse_mis_live_breadth", TW_CURRENT_BREADTH_CAPABILITY_ID), venue="TWSE",
        payload=CurrentMarketProviderPayload(payload=raw, status="partial"), fetched_at=at, content_hash="1" * 64)
    assert item.session is MarketSession.POST_CLOSE and item.provisional
    assert item.state.value == "partial" and item.classified_count == 2 and item.unknown_count == 1
    from pydantic import ValidationError
    with pytest.raises(ValidationError, match="completed-session breadth cannot be provisional"):
        type(item).model_validate({**item.model_dump(), "price_semantics": "official_session_price_change"})


def test_current_market_session_uses_authoritative_close_lifecycle() -> None:
    from app.market.tw_current_market_platform import current_taiwan_market_session

    assert current_taiwan_market_session(
        datetime(2026, 8, 26, 13, 30, tzinfo=TAIPEI)
    ) is MarketSession.CLOSING_AUCTION
    assert current_taiwan_market_session(
        datetime(2026, 8, 26, 13, 31, tzinfo=TAIPEI)
    ) is MarketSession.CLOSE_RESOLUTION
    assert current_taiwan_market_session(
        datetime(2026, 8, 26, 13, 33, tzinfo=TAIPEI)
    ) is MarketSession.POST_CLOSE


def _db() -> tuple[Session, object]:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    return Session(engine), engine


def _read_without_raw_receipt_body(engine, reader):
    statements: list[str] = []

    def capture_select(
        _connection,
        _cursor,
        statement: str,
        _parameters,
        _context,
        _executemany,
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture_select)
    try:
        result = reader()
    finally:
        event.remove(engine, "before_cursor_execute", capture_select)

    raw_receipt_selects = [
        statement
        for statement in statements
        if "raw_fetch_result" in statement.lower()
    ]
    assert raw_receipt_selects
    assert all("raw_text" not in statement.lower() for statement in raw_receipt_selects)
    return result


def _binding(provider: str, source: str, capability: str):
    binding = current_source_binding(
        provider=provider,
        source=source,
        capability_id=capability,
    )
    assert binding is not None
    return binding


def _payload_reader(payload: dict | None, calls: list[str], label: str):
    def read(scope: str, _timeout: int) -> CurrentMarketProviderPayload:
        calls.append(f"{label}:{scope}")
        if payload is None:
            return CurrentMarketProviderPayload(
                payload=None,
                status="failed",
                url=f"https://example.test/{label}",
                error=f"{label} unavailable",
            )
        return CurrentMarketProviderPayload(
            payload=payload,
            status="available",
            url=f"https://example.test/{label}",
        )

    return read


def test_current_index_shared_plan_falls_back_persists_and_rereads() -> None:
    calls: list[str] = []
    mis = CurrentIndexAdapter(
        _binding("twse_mis", "twse_mis_index_snapshot", TW_CURRENT_INDEX_CAPABILITY_ID),
        _payload_reader(None, calls, "mis"),
        clock=lambda: NOW,
    )
    yahoo = CurrentIndexAdapter(
        _binding(
            "yahoo_finance_chart",
            "yahoo_finance_chart",
            TW_CURRENT_INDEX_CAPABILITY_ID,
        ),
        _payload_reader(
            {
                "as_of": NOW.isoformat(),
                "trade_date": NOW.date().isoformat(),
                "close": 24_100.0,
                "previous_close": 24_000.0,
                "volume": 123,
            },
            calls,
            "yahoo",
        ),
        clock=lambda: NOW,
    )
    acquisition = TaiwanCurrentIndexAcquisitionExecutor((mis, yahoo))
    db, engine = _db()
    try:
        result = refresh_taiwan_current_index(
            db,
            index_id="TAIEX",
            requested_at=NOW,
            descriptors=(
                TWSE_MIS_CURRENT_INDEX_DESCRIPTOR,
                YAHOO_CURRENT_INDEX_DESCRIPTOR,
            ),
            acquisition=acquisition,
        )
        reread = _read_without_raw_receipt_body(
            engine,
            lambda: read_taiwan_current_index(
                db,
                index_id="TAIEX",
                requested_at=NOW,
            ),
        )
        projected = project_taiwan_current_index(result)

        assert calls == ["mis:TAIEX", "yahoo:TAIEX"]
        assert result.persistence.committed is True
        assert result.persistence.receipts_written == 2
        assert db.query(RawFetchResult).count() == 2
        assert db.query(TaiwanCurrentIndexSnapshot).count() == 1
        assert result.resolved.market_index is not None
        assert result.resolved.market_index.lineage.provider == "yahoo_finance_chart"
        assert result.resolved.health.status is ResolvedEvidenceStatus.PARTIAL
        assert result.resolved.health.fallback_used is True
        assert result.dataset_health is not None
        assert result.dataset_health.status is DatasetHealthStatus.HEALTHY
        assert projected["close"] == 24_100.0
        assert projected["raw_result_id"]
        assert reread.resolved.market_index is not None
    finally:
        db.close()
        engine.dispose()


def test_current_index_stale_primary_observation_continues_to_fresh_fallback() -> None:
    calls: list[str] = []
    stale_at = NOW - timedelta(minutes=5)
    mis = CurrentIndexAdapter(
        _binding("twse_mis", "twse_mis_index_snapshot", TW_CURRENT_INDEX_CAPABILITY_ID),
        _payload_reader(
            {
                "as_of": stale_at.isoformat(),
                "trade_date": NOW.date().isoformat(),
                "close": 24_050.0,
                "previous_close": 24_000.0,
                "volume": 100,
            },
            calls,
            "mis",
        ),
        clock=lambda: NOW,
    )
    yahoo = CurrentIndexAdapter(
        _binding(
            "yahoo_finance_chart",
            "yahoo_finance_chart",
            TW_CURRENT_INDEX_CAPABILITY_ID,
        ),
        _payload_reader(
            {
                "as_of": NOW.isoformat(),
                "trade_date": NOW.date().isoformat(),
                "close": 24_100.0,
                "previous_close": 24_000.0,
                "volume": 123,
            },
            calls,
            "yahoo",
        ),
        clock=lambda: NOW,
    )
    db, engine = _db()
    try:
        result = refresh_taiwan_current_index(
            db,
            index_id="TAIEX",
            requested_at=NOW,
            descriptors=(
                TWSE_MIS_CURRENT_INDEX_DESCRIPTOR,
                YAHOO_CURRENT_INDEX_DESCRIPTOR,
            ),
            acquisition=TaiwanCurrentIndexAcquisitionExecutor((mis, yahoo)),
        )

        assert calls == ["mis:TAIEX", "yahoo:TAIEX"]
        assert result.acquisition.external_calls == 2
        assert result.persistence.receipts_written == 2
        assert result.persistence.observations_written == 2
        assert db.query(TaiwanCurrentIndexSnapshot).count() == 2
        assert result.resolved.market_index is not None
        assert result.resolved.market_index.lineage.provider == "yahoo_finance_chart"
        assert result.resolved.health.status is ResolvedEvidenceStatus.PARTIAL
        assert result.resolved.health.fallback_used is True
        assert any(
            item.startswith("ROUTE_REQUIREMENT_UNSATISFIED:twse_mis:")
            for item in result.acquisition.limitations
        )
    finally:
        db.close()
        engine.dispose()


def test_current_index_usable_partial_stops_before_secondary_route() -> None:
    calls: list[str] = []
    yahoo_descriptor = YAHOO_CURRENT_INDEX_DESCRIPTOR.model_copy(
        update={"priority": 10}
    )
    mis_descriptor = TWSE_MIS_CURRENT_INDEX_DESCRIPTOR.model_copy(
        update={"priority": 20}
    )
    yahoo = CurrentIndexAdapter(
        _binding(
            "yahoo_finance_chart",
            "yahoo_finance_chart",
            TW_CURRENT_INDEX_CAPABILITY_ID,
        ),
        _payload_reader(
            {
                "as_of": NOW.isoformat(),
                "trade_date": NOW.date().isoformat(),
                "close": 24_100.0,
                "previous_close": 24_000.0,
                "volume": 123,
            },
            calls,
            "yahoo",
        ),
        clock=lambda: NOW,
    )
    mis = CurrentIndexAdapter(
        _binding("twse_mis", "twse_mis_index_snapshot", TW_CURRENT_INDEX_CAPABILITY_ID),
        _payload_reader(
            {
                "as_of": NOW.isoformat(),
                "trade_date": NOW.date().isoformat(),
                "close": 24_101.0,
                "previous_close": 24_000.0,
                "volume": 124,
            },
            calls,
            "mis",
        ),
        clock=lambda: NOW,
    )
    db, engine = _db()
    try:
        result = refresh_taiwan_current_index(
            db,
            index_id="TAIEX",
            requested_at=NOW,
            descriptors=(yahoo_descriptor, mis_descriptor),
            acquisition=TaiwanCurrentIndexAcquisitionExecutor((yahoo, mis)),
        )

        assert calls == ["yahoo:TAIEX"]
        assert result.resolved.health.status is ResolvedEvidenceStatus.PARTIAL
        assert result.resolved.health.facts_usable is True
        assert result.resolved.health.missing_fields == ()
        assert result.resolved.health.fallback_used is False
        assert result.persistence.receipts_written == 1
    finally:
        db.close()
        engine.dispose()


def test_current_index_disallowed_partial_exhausts_routes_truthfully() -> None:
    calls: list[str] = []
    yahoo_descriptor = YAHOO_CURRENT_INDEX_DESCRIPTOR.model_copy(
        update={"priority": 10}
    )
    mis_descriptor = TWSE_MIS_CURRENT_INDEX_DESCRIPTOR.model_copy(
        update={"priority": 20}
    )
    yahoo = CurrentIndexAdapter(
        _binding(
            "yahoo_finance_chart",
            "yahoo_finance_chart",
            TW_CURRENT_INDEX_CAPABILITY_ID,
        ),
        _payload_reader(
            {
                "as_of": NOW.isoformat(),
                "trade_date": NOW.date().isoformat(),
                "close": 24_100.0,
                "previous_close": 24_000.0,
                "volume": 123,
            },
            calls,
            "yahoo",
        ),
        clock=lambda: NOW,
    )
    mis = CurrentIndexAdapter(
        _binding("twse_mis", "twse_mis_index_snapshot", TW_CURRENT_INDEX_CAPABILITY_ID),
        _payload_reader(
            {
                "as_of": NOW.isoformat(),
                "trade_date": NOW.date().isoformat(),
                "close": 24_101.0,
                "previous_close": 24_000.0,
                "volume": 124,
            },
            calls,
            "mis",
        ),
        clock=lambda: NOW,
    )
    requirement = build_taiwan_current_requirement(
        dataset_id=TW_CURRENT_INDEX_DATASET_ID,
        capability_id=TW_CURRENT_INDEX_CAPABILITY_ID,
        scope_key="TAIEX",
        requested_at=NOW,
        policy=RealtimePolicy.PREFER_LIVE,
        acquiring=True,
    )
    requirement = requirement.model_copy(
        update={
            "quality": requirement.quality.model_copy(
                update={"allow_partial": False}
            )
        }
    )
    db, engine = _db()
    try:
        result = MarketDataGateway().resolve_market_index(
            requirement,
            reader=TaiwanCurrentMarketRepository(db),
            descriptors=(yahoo_descriptor, mis_descriptor),
            acquisition_port=TaiwanCurrentIndexAcquisitionExecutor((yahoo, mis)),
            transaction_port=TaiwanCurrentMarketTransaction(db),
            official_first=False,
            route_resolution_gate=True,
        )

        assert calls == ["yahoo:TAIEX", "mis:TAIEX"]
        assert result.resolved.market_index is None
        assert result.resolved.health.status is ResolvedEvidenceStatus.MISSING
        assert result.resolved.health.fallback_used is False
        assert result.persistence.receipts_written == 2
        assert any(
            item.startswith("ROUTE_REQUIREMENT_UNSATISFIED:yahoo_finance_chart:")
            for item in result.acquisition.limitations
        )
        assert any(
            item.startswith("ROUTE_REQUIREMENT_UNSATISFIED:twse_mis:")
            for item in result.acquisition.limitations
        )
    finally:
        db.close()
        engine.dispose()


def test_current_index_repository_keeps_latest_candidate_from_each_provider() -> None:
    db, engine = _db()
    try:
        for offset in range(13):
            observed_at = NOW - timedelta(minutes=30 - (offset * 2))
            calls: list[str] = []
            mis = CurrentIndexAdapter(
                _binding(
                    "twse_mis",
                    "twse_mis_index_snapshot",
                    TW_CURRENT_INDEX_CAPABILITY_ID,
                ),
                _payload_reader(
                    {
                        "as_of": observed_at.isoformat(),
                        "trade_date": observed_at.date().isoformat(),
                        "close": 24_000 + offset,
                        "previous_close": 23_900,
                    },
                    calls,
                    "mis",
                ),
                clock=lambda observed_at=observed_at: observed_at,
            )
            refresh_taiwan_current_index(
                db,
                index_id="TAIEX",
                requested_at=observed_at,
                descriptors=(TWSE_MIS_CURRENT_INDEX_DESCRIPTOR,),
                acquisition=TaiwanCurrentIndexAcquisitionExecutor((mis,)),
            )
            assert calls == ["mis:TAIEX"]

        yahoo_calls: list[str] = []
        yahoo = CurrentIndexAdapter(
            _binding(
                "yahoo_finance_chart",
                "yahoo_finance_chart",
                TW_CURRENT_INDEX_CAPABILITY_ID,
            ),
            _payload_reader(
                {
                    "as_of": NOW.isoformat(),
                    "trade_date": NOW.date().isoformat(),
                    "close": 24_500,
                    "previous_close": 24_000,
                },
                yahoo_calls,
                "yahoo",
            ),
            clock=lambda: NOW,
        )
        result = refresh_taiwan_current_index(
            db,
            index_id="TAIEX",
            requested_at=NOW,
            descriptors=(YAHOO_CURRENT_INDEX_DESCRIPTOR,),
            acquisition=TaiwanCurrentIndexAcquisitionExecutor((yahoo,)),
        )

        assert yahoo_calls == ["yahoo:TAIEX"]
        assert db.query(TaiwanCurrentIndexSnapshot).count() == 14
        assert result.resolved.market_index is not None
        assert result.resolved.market_index.lineage.provider == "yahoo_finance_chart"
        assert result.resolved.market_index.close_value == 24_500
    finally:
        db.close()
        engine.dispose()


def test_current_index_recent_window_falls_back_to_historical_cache() -> None:
    historical_at = NOW - timedelta(days=30)
    calls: list[str] = []
    adapter = CurrentIndexAdapter(
        _binding(
            "twse_mis",
            "twse_mis_index_snapshot",
            TW_CURRENT_INDEX_CAPABILITY_ID,
        ),
        _payload_reader(
            {
                "as_of": historical_at.isoformat(),
                "trade_date": historical_at.date().isoformat(),
                "close": 23_900.0,
                "previous_close": 23_800.0,
            },
            calls,
            "mis",
        ),
        clock=lambda: historical_at,
    )
    db, engine = _db()
    try:
        refresh_taiwan_current_index(
            db,
            index_id="TAIEX",
            requested_at=historical_at,
            descriptors=(TWSE_MIS_CURRENT_INDEX_DESCRIPTOR,),
            acquisition=TaiwanCurrentIndexAcquisitionExecutor((adapter,)),
        )
        requirement = build_taiwan_current_requirement(
            dataset_id=TW_CURRENT_INDEX_DATASET_ID,
            capability_id=TW_CURRENT_INDEX_CAPABILITY_ID,
            scope_key="TAIEX",
            requested_at=NOW,
            policy=RealtimePolicy.CACHE_ONLY,
            acquiring=False,
        )

        batch = TaiwanCurrentMarketRepository(db).read_market_index_candidates(
            requirement
        )

        assert calls == ["mis:TAIEX"]
        assert len(batch.candidates) == 1
        assert (
            batch.candidates[0].observation.lineage.event_at.date()
            == historical_at.date()
        )
    finally:
        db.close()
        engine.dispose()


def test_current_index_repository_rejects_implausible_persisted_change() -> None:
    db, engine = _db()
    try:
        binding = _binding(
            "fugle_marketdata",
            "fugle_indices_stream",
            TW_CURRENT_INDEX_CAPABILITY_ID,
        )
        source = SourceRegistry(
            source_name=binding.source,
            source_type=binding.source_type,
            category="market_data",
            enabled=True,
            priority=binding.descriptor.priority,
            parser_type=binding.parser_version,
            auth_type=binding.auth_type,
            reliability_level=binding.descriptor.authority.value,
        )
        db.add(source)
        db.flush()
        event_at = NOW - timedelta(minutes=1)
        raw = RawFetchResult(
            source_id=source.id,
            fetched_at=event_at.astimezone(timezone.utc),
            method="STREAM",
            content_hash="persisted-implausible-fugle-index",
            parser_version=binding.parser_version,
        )
        db.add(raw)
        db.flush()
        db.add(
            TaiwanCurrentIndexSnapshot(
                source_id=source.id,
                raw_result_id=raw.id,
                provider=binding.descriptor.provider_key,
                source=binding.source,
                authority=binding.descriptor.authority.value,
                raw_contract_version=binding.parser_version,
                index_id="TAIEX",
                venue="TWSE",
                trade_date=event_at.date(),
                event_at=event_at,
                received_at=event_at.astimezone(timezone.utc),
                fetched_at=event_at.astimezone(timezone.utc),
                session=MarketSession.CONTINUOUS.value,
                close_value=105_555.87,
                price_change=59_224.42,
                observation_state="available",
                value_semantics="current_index_snapshot",
                finalization="provisional",
                official=False,
                provisional=True,
            )
        )
        db.commit()

        assert db.query(TaiwanCurrentIndexSnapshot).count() == 1

        mis_calls: list[str] = []
        mis_observed_at = NOW - timedelta(minutes=45)
        mis = CurrentIndexAdapter(
            _binding(
                "twse_mis",
                "twse_mis_index_snapshot",
                TW_CURRENT_INDEX_CAPABILITY_ID,
            ),
            _payload_reader(
                {
                    "as_of": mis_observed_at.isoformat(),
                    "trade_date": mis_observed_at.date().isoformat(),
                    "close": 45_979.67,
                    "previous_close": 46_331.45,
                },
                mis_calls,
                "mis",
            ),
            clock=lambda: mis_observed_at,
        )
        result = refresh_taiwan_current_index(
            db,
            index_id="TAIEX",
            requested_at=NOW,
            descriptors=(TWSE_MIS_CURRENT_INDEX_DESCRIPTOR,),
            acquisition=TaiwanCurrentIndexAcquisitionExecutor((mis,)),
        )
        reread = read_taiwan_current_index(
            db,
            index_id="TAIEX",
            requested_at=NOW,
        )

        assert mis_calls == ["mis:TAIEX"]
        assert result.resolved.market_index is not None
        assert result.resolved.market_index.lineage.provider == "twse_mis"
        assert result.resolved.market_index.close_value == Decimal("45979.67")
        assert reread.resolved.market_index is not None
        assert reread.resolved.market_index.lineage.provider == "twse_mis"
        assert any(
            rejection.reason_code == "CURRENT_INDEX_RAW_SCOPE_IDENTITY_MISMATCH"
            and rejection.provider == "fugle_marketdata"
            for rejection in reread.candidate_rejections
        )
    finally:
        db.close()
        engine.dispose()


@pytest.mark.parametrize("malformed", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
def test_auction_breadth_round_trip_keeps_actual_lane_empty_and_expires(malformed, fallback) -> None:
    preopen = datetime(2026, 9, 8, 8, 55, tzinfo=TAIPEI)
    calls: list[str] = []
    raw = {
        "snapshot_as_of": preopen.isoformat(), "trade_date": preopen.date().isoformat(),
        "universe_count": 3, "advance_count": 0, "decline_count": 0,
        "unchanged_count": 0, "received_unclassified_count": 3, "not_received_count": 0,
        "failed_batch_count": 0,
        "acquisition_fallback": fallback,
        "auction_breadth": {
            "status": "provisional", "as_of": preopen.isoformat(),
            "trade_date": preopen.date().isoformat(), "universe_count": 3,
            "advance_count": 1, "decline_count": 1, "unchanged_count": 0, "unknown_count": 1,
        },
    }
    adapter = CurrentBreadthAdapter(
        _binding("twse_mis", "twse_mis_live_breadth", TW_CURRENT_BREADTH_CAPABILITY_ID),
        _payload_reader(raw, calls, "mis"), clock=lambda: preopen,
    )
    if malformed:
        raw["auction_breadth"]["unknown_count"] = -1
    db, engine = _db()
    try:
        refresh_taiwan_current_breadth(
            db, venue="TWSE", requested_at=preopen,
            descriptors=(TWSE_MIS_CURRENT_BREADTH_DESCRIPTOR,),
            acquisition=TaiwanCurrentBreadthAcquisitionExecutor((adapter,)),
        )
        result = _read_without_raw_receipt_body(engine, lambda: read_taiwan_current_breadth(
            db, venue="TWSE", requested_at=preopen,
        ))
        projected = project_taiwan_current_breadth(result)
        if fallback:
            # No original observation has been committed in this fixture.
            # A failed attempt must not manufacture it from a cached payload.
            assert result.resolved.breadth is None
            assert db.query(TaiwanCurrentBreadthSnapshot).count() == 0
            assert db.query(RawFetchResult).one().error_message
            return
        assert projected["coverage_count"] == 0
        assert projected["price_semantics"] == "current_last_trade_vs_reference"
        auction = projected["auction_breadth"]
        if malformed:
            assert auction["status"] == "missing"
            assert projected["acquisition_diagnostics"]["auction_error_code"] == "INVALID_AUCTION_BREADTH"
            return
        assert auction["coverage_count"] == 2
        assert auction["status"] == "provisional"
        assert auction["decision_usable"] is False
        assert auction["lineage"]["raw_receipt_id"].startswith("raw_fetch_result:")
        assert projected["acquisition_diagnostics"]["failed_batch_count"] == 0
        for requested_at, status in ((preopen + timedelta(minutes=4), "stale"),
                                     (preopen.replace(hour=9, minute=1), "not_applicable")):
            expired = project_taiwan_current_breadth(read_taiwan_current_breadth(
                db, venue="TWSE", requested_at=requested_at,
            ))["auction_breadth"]
            assert expired["status"] == status
            assert expired["freshness"]["is_current"] is False
        assert calls == ["mis:TWSE"]
    finally:
        db.close()
        engine.dispose()


def test_current_breadth_preserves_unknown_and_not_received_partition() -> None:
    calls: list[str] = []
    adapter = CurrentBreadthAdapter(
        _binding(
            "twse_mis",
            "twse_mis_live_breadth",
            TW_CURRENT_BREADTH_CAPABILITY_ID,
        ),
        _payload_reader(
            {
                "snapshot_as_of": NOW.isoformat(),
                "trade_date": NOW.date().isoformat(),
                "scope": "full_market",
                "universe_source": "StockMaster active TWSE",
                "universe_count": 1000,
                "advance_count": 500,
                "decline_count": 400,
                "unchanged_count": 95,
                "received_unclassified_count": 3,
                "not_received_count": 2,
                "trade_value": 123_000_000,
                "trade_value_is_estimate": True,
                "trade_value_semantics": "estimated_latest_price_x_cumulative_volume_lots",
            },
            calls,
            "mis-breadth",
        ),
        clock=lambda: NOW,
    )
    db, engine = _db()
    try:
        result = refresh_taiwan_current_breadth(
            db,
            venue="TWSE",
            requested_at=NOW,
            descriptors=(TWSE_MIS_CURRENT_BREADTH_DESCRIPTOR,),
            acquisition=TaiwanCurrentBreadthAcquisitionExecutor((adapter,)),
        )
        reread = _read_without_raw_receipt_body(
            engine,
            lambda: read_taiwan_current_breadth(
                db,
                venue="TWSE",
                requested_at=NOW,
            ),
        )
        projected = project_taiwan_current_breadth(result)

        assert calls == ["mis-breadth:TWSE"]
        assert result.persistence.committed is True
        assert db.query(TaiwanCurrentBreadthSnapshot).count() == 1
        assert projected["classified_count"] == 995
        assert projected["received_unclassified_count"] == 3
        assert projected["not_received_count"] == 2
        assert projected["unknown_count"] == 5
        assert projected["universe_count"] == 1000
        assert projected["partition_total"] == 1000
        assert projected["reconciliation_status"] == "balanced"
        assert projected["coverage_reason_counts"] == {
            "advance": 500,
            "decline": 400,
            "unchanged": 95,
            "valid_no_trade": 0,
            "suspended_or_not_tradable": 0,
            "provider_missing": 2,
            "mapping_error": 0,
            "unknown": 3,
        }
        assert projected["decision_usable"] is False
        assert result.dataset_health is not None
        assert result.dataset_health.status is DatasetHealthStatus.PARTIAL
        assert reread.resolved.breadth is not None
        assert reread.resolved.breadth.trade_value_is_estimate is True
        assert project_taiwan_current_breadth(reread)["official_flag"] is False
        assert project_taiwan_current_breadth(reread)["trade_value_semantics"] == "estimated_latest_price_x_cumulative_volume_lots"
    finally:
        db.close()
        engine.dispose()


def test_current_breadth_normalizes_legacy_aggregate_unknown_partition() -> None:
    calls: list[str] = []
    adapter = CurrentBreadthAdapter(
        _binding(
            "twse_mis",
            "twse_mis_live_breadth",
            TW_CURRENT_BREADTH_CAPABILITY_ID,
        ),
        _payload_reader(
            {
                "snapshot_as_of": NOW.isoformat(),
                "trade_date": NOW.date().isoformat(),
                "scope": "registered_universe",
                "universe_source": "StockMaster active TWSE",
                "universe_count": 1000,
                "advance_count": 500,
                "decline_count": 300,
                "unchanged_count": 100,
                "unknown_count": 100,
                "missing_count": 50,
                "trade_value": 123_000_000,
            },
            calls,
            "mis-breadth",
        ),
        clock=lambda: NOW,
    )
    db, engine = _db()
    try:
        result = refresh_taiwan_current_breadth(
            db,
            venue="TWSE",
            requested_at=NOW,
            descriptors=(TWSE_MIS_CURRENT_BREADTH_DESCRIPTOR,),
            acquisition=TaiwanCurrentBreadthAcquisitionExecutor((adapter,)),
        )
        projected = project_taiwan_current_breadth(result)

        assert calls == ["mis-breadth:TWSE"]
        assert result.persistence.committed is True
        assert projected["classified_count"] == 900
        assert projected["received_unclassified_count"] == 50
        assert projected["not_received_count"] == 50
        assert projected["unknown_count"] == 100
        assert projected["universe_count"] == 1000
        assert (
            projected["classified_count"]
            + projected["received_unclassified_count"]
            + projected["not_received_count"]
            == projected["universe_count"]
        )
        assert projected["decision_usable"] is False
    finally:
        db.close()
        engine.dispose()


def test_current_market_gets_are_cache_only_and_never_commit(monkeypatch) -> None:
    db, engine = _db()
    try:
        def forbidden(*_args, **_kwargs):
            raise AssertionError("current-session GET attempted mutation")

        monkeypatch.setattr(db, "commit", forbidden)
        index = read_taiwan_current_index(db, index_id="TAIEX", requested_at=NOW)
        breadth = read_taiwan_current_breadth(db, venue="TWSE", requested_at=NOW)

        assert index.acquisition.attempted is False
        assert breadth.acquisition.attempted is False
        assert index.dataset_health is not None
        assert index.dataset_health.status is DatasetHealthStatus.MISSING
        assert breadth.dataset_health is not None
        assert breadth.dataset_health.status is DatasetHealthStatus.MISSING
        assert (
            index.resolved.health.status
            is ResolvedEvidenceStatus.POLICY_UNSATISFIED
        )
        assert (
            breadth.resolved.health.status
            is ResolvedEvidenceStatus.POLICY_UNSATISFIED
        )
    finally:
        db.close()
        engine.dispose()


def test_require_live_does_not_route_to_non_live_yahoo_descriptor() -> None:
    calls: list[str] = []
    yahoo = CurrentIndexAdapter(
        _binding(
            "yahoo_finance_chart",
            "yahoo_finance_chart",
            TW_CURRENT_INDEX_CAPABILITY_ID,
        ),
        _payload_reader(
            {
                "as_of": NOW.isoformat(),
                "close": 24_100,
                "previous_close": 24_000,
            },
            calls,
            "yahoo",
        ),
        clock=lambda: NOW,
    )
    db, engine = _db()
    try:
        result = refresh_taiwan_current_index(
            db,
            index_id="TAIEX",
            requested_at=NOW,
            policy=RealtimePolicy.REQUIRE_LIVE,
            descriptors=(YAHOO_CURRENT_INDEX_DESCRIPTOR,),
            acquisition=TaiwanCurrentIndexAcquisitionExecutor((yahoo,)),
        )

        assert calls == []
        assert result.acquisition.attempted is False
        assert result.resolved.health.status is ResolvedEvidenceStatus.POLICY_UNSATISFIED
    finally:
        db.close()
        engine.dispose()


def test_complete_breadth_companions_are_not_quality_warnings():
    from app.market.taiwan_market_state import persist_taiwan_market_minute_state
    from app.market.tw_current_market_platform import build_taiwan_market_minute_replay
    from app.db.models import TaiwanMarketMinuteState

    db, engine = _db()
    try:
        adapter = CurrentBreadthAdapter(
            _binding("twse_mis", "twse_mis_live_breadth", TW_CURRENT_BREADTH_CAPABILITY_ID),
            _payload_reader({"snapshot_as_of": NOW.isoformat(), "trade_date": NOW.date().isoformat(),
                "scope": "registered_universe", "universe_source": "StockMaster active TWSE",
                "universe_count": 4, "advance_count": 2, "decline_count": 1, "unchanged_count": 1,
                "received_unclassified_count": 0, "not_received_count": 0, "trade_value": 100,
                "trade_value_is_estimate": True,
                "trade_value_semantics": "estimated_latest_price_x_cumulative_volume_lots"}, [], "breadth"),
            clock=lambda: NOW)
        refresh_taiwan_current_breadth(db, venue="TWSE", requested_at=NOW,
            descriptors=(TWSE_MIS_CURRENT_BREADTH_DESCRIPTOR,),
            acquisition=TaiwanCurrentBreadthAcquisitionExecutor((adapter,)))
        seen = project_taiwan_current_breadth(read_taiwan_current_breadth(db, venue="TWSE", requested_at=NOW))
        assert seen["status"] == "available" and seen["decision_usable"]
        assert seen["warnings"] == [] and seen["coverage_reason_counts"]["advance"] == 2
        result = build_taiwan_market_minute_replay(db, trade_date=NOW.date(), as_of=NOW)
        persist_taiwan_market_minute_state(db, payload=result["payload"], now=NOW)
        row = db.query(TaiwanMarketMinuteState).one()
        assert row.breadth_status == "ready" and row.breadth_decision_usable
        assert row.quality_status == "partial" and row.trade_value_quality_status == "estimated"

        snapshot = db.query(TaiwanCurrentBreadthSnapshot).one()
        snapshot.limitations_json = '["TW_BREADTH_COVERAGE_REASONS:[]", "KNOWN_GAP"]'
        db.commit()
        seen = project_taiwan_current_breadth(read_taiwan_current_breadth(db, venue="TWSE", requested_at=NOW))
        assert "CURRENT_BREADTH_COMPANION_MALFORMED" in seen["warnings"]
        assert "KNOWN_GAP" in seen["warnings"]
    finally:
        db.close()
        engine.dispose()


@pytest.mark.parametrize("state", ["partial", "stale", "indicative"])
def test_breadth_slot_preserves_source_restriction_even_with_clear_warning_list(state):
    from app.market.indices import _with_breadth_status_contract

    item = _with_breadth_status_contract({"indices": [{"market": "TWSE", "breadth": {
        "scope": "full_market", "status": state, "decision_usable": False, "warnings": []}}]})["indices"][0]
    assert item["breadth"]["status"] == state
    assert item["breadth_status"]["status"] == "partial"
    assert item["breadth"]["decision_usable"] is False
