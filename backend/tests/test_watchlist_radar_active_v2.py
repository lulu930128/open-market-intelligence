from __future__ import annotations

from datetime import date, datetime, timezone
import inspect
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.models import (
    Base,
    RadarFeatureSnapshot,
    RadarOutcomePath,
    RadarRuleEvaluation,
    RadarSignalEvent,
    RadarUniverseObservation,
    StockMaster,
    WatchlistGroup,
)
from app.watchlists.radar_active_v2_service import (
    build_radar_v2_active_projection,
    build_radar_v2_active_projection_from_db,
    persist_radar_v2_active,
)
from app.market.trading_calendar import next_taiwan_trading_day
from app.watchlists.radar_rule_contract import (
    RADAR_V2_ACTIVE_CONTRACT,
    RADAR_V2_ACTIVE_FEATURE_VERSION,
    RADAR_V2_ACTIVE_RULE_CONFIG_HASH,
    RADAR_V2_ACTIVE_RULE_VERSION,
)
from app.watchlists.radar_v2_service import (
    _outcome_limitation_objects,
    get_latest_radar_v2_projection,
    get_radar_v2_outcome_summary,
    get_radar_v2_validation_readiness,
    list_radar_v2_projection_history,
)
from app.watchlists.schemas import (
    WatchlistGroupRadarRead,
    WatchlistRadarV2SummaryRead,
    WatchlistRadarV2OutcomeSummaryRead,
)
from app.routers.watchlists import (
    create_watchlist_group_radar_snapshot,
    evaluate_watchlist_group_radar_outcome,
    get_watchlist_group_radar,
    router as watchlists_router,
)
from app.watchlists.radar_shadow_v2_service import (
    evaluate_pending_radar_v2_outcomes,
)
from app.watchlists import radar_automation, radar_outcome_v2_service
from test_tw_public_quote_platform import _publish_official_close


def test_snapshot_reserves_writer_and_reuses_committed_scope_after_contention(tmp_path):
    import sqlite3
    from sqlalchemy import event
    from app.db.write_coordination import run_with_sqlite_write_retry

    path = tmp_path / "scope.sqlite"
    engine = create_engine("sqlite:///" + path.as_posix(), connect_args={"timeout": 0.01})
    holder = sqlite3.connect(path)
    holder.execute("pragma journal_mode=WAL")
    Base.metadata.create_all(engine)
    codes = []
    @event.listens_for(engine, "handle_error")
    def release(ctx):
        codes.append(ctx.original_exception.sqlite_errorcode)
        assert ctx.statement == "BEGIN IMMEDIATE"
        holder.rollback()

    try:
        with Session(engine) as db:
            db.add(WatchlistGroup(id=7, group_name="scope fixture"))
            db.commit()
            item = _source_item("1100", signal_keys=[], source_rank=1)
            active = build_radar_v2_active_projection(radar=_base_radar(item), universe_items=[item])
            def persist():
                return persist_radar_v2_active(db=db, radar=active, group_id=7, mode="action")
            holder.execute("BEGIN IMMEDIATE")
            first = run_with_sqlite_write_retry(db, persist, reset_session_before_attempt=True, reserve_writer=True)
            repeated = run_with_sqlite_write_retry(db, persist, reset_session_before_attempt=True, reserve_writer=True)
            assert codes == [sqlite3.SQLITE_BUSY]
            assert first["evaluation_ids"] == repeated["evaluation_ids"]
            assert first["snapshot_run_id"] == repeated["snapshot_run_id"]
            assert first["evaluation_created_count"] == 1 and repeated["evaluation_created_count"] == 0
    finally:
        holder.close()
        engine.dispose()


def test_radar_slice_sqlite_lock_rolls_back_and_recovers(tmp_path):
    engine = create_engine("sqlite:///" + (tmp_path / "radar.sqlite").as_posix(), connect_args={"timeout": 0.02})
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            item = _source_item("1100", signal_keys=[], source_rank=1)
            active = build_radar_v2_active_projection(radar=_base_radar(item), universe_items=[item])
            db.add(WatchlistGroup(id=7, group_name="Lock fixture"))
            db.commit()
            persist_radar_v2_active(db=db, radar=active, group_id=7, mode="action")
            with engine.connect() as lock_owner:
                lock_owner.exec_driver_sql("BEGIN IMMEDIATE")
                work_slice = radar_outcome_v2_service.RadarOutcomeWorkSlice(budget_seconds=30)
                result = evaluate_pending_radar_v2_outcomes(
                    db=db, group_id=7, mode="action", rule_version=RADAR_V2_ACTIVE_RULE_VERSION,
                    work_slice=work_slice,
                )
                assert result["status"] == "error"
                assert result["error_count"] == 1
                assert result["errors"][0]["phase"] == "initialize"
                assert "database is locked" in result["errors"][0]["error_message"]
                assert db.query(RadarOutcomePath).count() == 0
                assert work_slice.phase_seconds["contract_config"] > 0
                lock_owner.rollback()
            result = evaluate_pending_radar_v2_outcomes(
                db=db, group_id=7, mode="action", rule_version=RADAR_V2_ACTIVE_RULE_VERSION,
            )
            assert result["error_count"] == 0
            assert result["initialized_path_count"] == 3
            assert db.query(RadarOutcomePath).count() == 3
    finally:
        engine.dispose()


def _add_canonical_daily_bar(
    db: Session,
    *,
    stock_id: str,
    trade_date: date,
    close_price: float = 99.0,
) -> None:
    if (
        db.query(StockMaster)
        .filter(StockMaster.stock_id == stock_id)
        .one_or_none()
        is None
    ):
        db.add(
            StockMaster(
                stock_id=stock_id,
                stock_name=stock_id,
                market="TWSE",
                instrument_type="stock",
                is_active=True,
            )
        )
        db.flush()
    at = datetime.combine(trade_date, datetime.min.time(), tzinfo=timezone.utc).replace(hour=8)
    _publish_official_close(db, stock_id, close_price, at, ohl=(100.0, 103.0, 97.0))

def _source_item(
    stock_id: str,
    *,
    signal_keys: list[str],
    source_rank: int,
    urgency: str = "low",
) -> dict:
    return {
        "rank": source_rank,
        "source_rank": source_rank,
        "stock_id": stock_id,
        "stock_name": stock_id,
        "bucket": "breakout_high",
        "bucket_label": "v1 bucket",
        "direction": "bullish",
        "urgency": urgency,
        "priority_score": 99.0 - source_rank,
        "technical_evidence_score": 8.0,
        "technical_score": 50.0,
        "technical_grade": "strong",
        "technical_grade_label": "v1",
        "technical_grade_description": "v1",
        "direction_label": "v1",
        "setup_label": "v1",
        "timing_label": "v1",
        "risk_label": "v1",
        "factor_scores": {},
        "price_levels": {},
        "technical_notes": [],
        "action_label": "v1 action",
        "reason": "v1 reason",
        "trade_date": date(2026, 7, 30),
        "time": "2026-07-30",
        "close": 100.0,
        "previous_close": 101.0,
        "volume": 1_000_000,
        "change": -1.0,
        "change_pct": -0.99,
        "limit_status": None,
        "score": 5,
        "status": "bearish" if signal_keys else "neutral",
        "signal_count": len(signal_keys),
        "signal_keys": signal_keys,
        "matched_signal_keys": signal_keys,
        "matched_signal_labels": signal_keys,
        "signal_labels": signal_keys,
        "primary_signal_key": signal_keys[0] if signal_keys else None,
        "primary_signal_label": signal_keys[0] if signal_keys else None,
        "indicator_snapshot": {
            "ma": {"ma20": 105.0, "ma60": 110.0},
            "atr": {"atr14": 3.0},
            "adx": {
                "adx14": 32.0,
                "plus_di14": 10.0,
                "minus_di14": 28.0,
            },
            "donchian": {"upper20": 115.0, "lower20": 102.0},
            "bollinger": {
                "upper20": 113.0,
                "lower20": 103.0,
                "bandwidth20_pct": 10.0,
            },
            "macd": {"histogram": -2.0},
            "roc": {"roc12": -6.0},
            "rsi": {"rsi14": 34.0},
            "mfi": {"mfi14": 32.0},
            "volume_ma": {"volume_ma5": 700_000.0},
        },
        "context_snapshot": {},
        "context_signals": [],
        "context_summary": "",
        "context_score": 0.0,
        "stale": False,
        "error_message": None,
    }


def _base_radar(v1_item: dict) -> dict:
    return {
        "group_id": 7,
        "include_children": True,
        "mode": "action",
        "max_results": 1,
        "requested_stock_count": 2,
        "ranked_count": 2,
        "matched_count": 1,
        "radar_count": 1,
        "no_data_count": 0,
        "error_count": 0,
        "trade_date": date(2026, 7, 30),
        "target_trade_date": date(2026, 7, 30),
        "is_current": True,
        "current_stock_count": 2,
        "stale_stock_count": 0,
        "buckets": [],
        "results": [v1_item],
    }


def exercise_scheduled_drain(db):
    origin = WatchlistRadarActiveV2Tests()
    ids = origin._seed_slice_evaluations(db, group_id=701, with_bars=False)
    also = origin._seed_slice_evaluations(db, group_id=702, with_bars=False)
    assert set(also) == set(ids)
    cutoff = date(2026, 8, 7)
    def run():
        return radar_automation.reconcile_watchlist_radar_v2_outcomes(
            db=db, group_ids=[701, 702], as_of_trade_date=cutoff, limit=1, initialize_limit=1,
            work_slice=radar_outcome_v2_service.RadarOutcomeWorkSlice(drain_due=True, started_at=0.0))
    with patch.object(radar_outcome_v2_service, "_corporate_action_context", return_value=("partial_coverage", [], [])):
        initial = run()
        assert initial["initialized_path_count"] == 9 and not initial["yielded"]
        assert initial["attempted_path_count"] == 0 and initial["remaining_due_count"] == 9
        due = run()
        assert due["due_count_before"] == due["attempted_path_count"] == due["remaining_due_count"] == 9
        assert due["awaiting_daily_bar_count"] == 9 and due["status"] == "partial_success"
        stale = db.query(RadarOutcomePath).filter(RadarOutcomePath.evaluation_id.in_(ids)).first()
        stale.outcome_config_hash = "f" * 64
        db.commit()
        coverage = radar_automation.get_watchlist_radar_v2_outcome_due_coverage(
            db=db, group_ids=[701, 702], as_of_trade_date=cutoff)
        assert coverage["due_count"] == 8 and coverage["initialization_pending_count"] == 1
        trade_date = date(2026, 7, 30)
        for _ in range(5):
            trade_date = next_taiwan_trading_day(trade_date)
            for stock_id in ("1100", "1101", "1102"):
                _add_canonical_daily_bar(db, stock_id=stock_id, trade_date=trade_date)
        db.commit()
        finished = run()
        assert finished["status"] == "success" and finished["remaining_due_count"] == 0
        assert finished["finalized_count"] == 8 and finished["initialized_path_count"] == 1
        assert db.get(RadarOutcomePath, stale.id).status == "pending"
        assert run()["status"] == "skipped"


class WatchlistRadarActiveV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        Base.metadata.create_all(bind=self.engine)

    def tearDown(self) -> None:
        self.engine.dispose()

    def test_scheduled_pass_pages_all_horizons_exactly_once_across_groups(self):
        with Session(self.engine) as db:
            exercise_scheduled_drain(db)

    def _seed_slice_evaluations(self, db, *, with_bars=True, group_id=7, stock_base=1100):
        items = [_source_item(str(stock_base + i), signal_keys=[], source_rank=i + 1) for i in range(3)]
        active = build_radar_v2_active_projection(radar=_base_radar(items[0]), universe_items=items)
        db.add(WatchlistGroup(id=group_id, group_name=f"Slice fixture {group_id}"))
        db.commit()
        persisted = persist_radar_v2_active(db=db, radar=active, group_id=group_id, mode="action")
        if with_bars:
            trade_date = date(2026, 7, 30)
            for _ in range(5):
                trade_date = next_taiwan_trading_day(trade_date)
                for item in items:
                    _add_canonical_daily_bar(db, stock_id=item["stock_id"], trade_date=trade_date)
            db.commit()
        return persisted["evaluation_ids"]

    def test_scheduled_slice_resumes_initialization_without_due_paths_or_duplicates(self):
        clock = [0.0]
        original = radar_outcome_v2_service.evaluate_radar_outcome_v2

        def evaluate_one(**kwargs):
            result = original(**kwargs)
            # Deterministic time advance AFTER the actual SQLite commit.
            clock[0] += 6.0
            return result

        with Session(self.engine) as db, patch.object(
            radar_outcome_v2_service, "monotonic", side_effect=lambda: clock[0]
        ), patch.object(radar_outcome_v2_service, "evaluate_radar_outcome_v2", side_effect=evaluate_one), patch.object(
            radar_outcome_v2_service, "_corporate_action_context", return_value=("partial_coverage", [], [])
        ):
            ids = self._seed_slice_evaluations(db)
            retained = {}
            for remaining in (2, 1, 0):
                result = radar_automation.reconcile_watchlist_radar_v2_outcomes(
                    db=db, group_ids=[7], as_of_trade_date=date(2026, 8, 7),
                    work_slice=radar_outcome_v2_service.RadarOutcomeWorkSlice(budget_seconds=5.0, started_at=clock[0]),
                )
                assert result["initialization_pending_count"] == remaining
                assert result["remaining_due_count"] == 0
                assert result["initialized_evaluation_count"] == 1
                rows = db.query(RadarOutcomePath).all()
                assert len(rows) == (3 - remaining) * 3
                for row in rows:
                    identity = (row.id, row.evaluated_at)
                    if row.evaluation_id in retained:
                        assert identity in retained[row.evaluation_id]
                for eid in ids:
                    if eid not in retained and any(row.evaluation_id == eid for row in rows):
                        retained[eid] = {(row.id, row.evaluated_at) for row in rows if row.evaluation_id == eid}
                if remaining:
                    assert result["status"] == "partial_success"
                    assert result["yielded"]
                    assert result["slice"]["yield_reason"] == "TIME_BUDGET"
                    assert result["slice"]["slow_unit_count"] == 1
            assert {row.evaluation_id for row in rows} == set(ids)
            coverage = radar_automation.get_watchlist_radar_v2_outcome_due_coverage(
                db=db, group_ids=[7], as_of_trade_date=date(2026, 8, 7),
            )
            assert coverage["status"] == "complete"

    def test_slice_due_backlog_counts_only_attempted_paths_and_resumes(self):
        clock = [0.0]
        original = radar_outcome_v2_service.evaluate_radar_outcome_v2

        def evaluate_one(**kwargs):
            result = original(**kwargs)
            clock[0] += 6.0
            return result

        with Session(self.engine) as db:
            ids = self._seed_slice_evaluations(db, with_bars=False)
            evaluate_pending_radar_v2_outcomes(db=db, evaluation_ids=ids,
                                             rule_version=RADAR_V2_ACTIVE_RULE_VERSION)
            old_ids = {row.id for row in db.query(RadarOutcomePath).all()}
            trade_date = date(2026, 7, 30)
            for _ in range(5):
                trade_date = next_taiwan_trading_day(trade_date)
                for stock_id in ("1100", "1101", "1102"):
                    _add_canonical_daily_bar(db, stock_id=stock_id, trade_date=trade_date)
            db.commit()
            with patch.object(radar_outcome_v2_service, "monotonic", side_effect=lambda: clock[0]), patch.object(
                radar_outcome_v2_service, "evaluate_radar_outcome_v2", side_effect=evaluate_one
            ), patch.object(radar_outcome_v2_service, "_corporate_action_context", return_value=("partial_coverage", [], [])):
                for remaining in (6, 3, 0):
                    result = evaluate_pending_radar_v2_outcomes(
                        db=db, group_id=7, mode="action", rule_version=RADAR_V2_ACTIVE_RULE_VERSION,
                        as_of_trade_date=date(2026, 8, 7),
                        work_slice=radar_outcome_v2_service.RadarOutcomeWorkSlice(budget_seconds=5.0, started_at=clock[0]),
                    )
                    assert result["attempted_evaluation_count"] == 1
                    assert result["attempted_path_count"] == result["finalized_count"] == 3
                    assert result["remaining_due_count"] == remaining
                    assert {row.id for row in db.query(RadarOutcomePath).all()} == old_ids
                    assert result["error_count"] == 0

    def test_failed_commit_rolls_back_only_current_evaluation_and_can_resume(self):
        with Session(self.engine) as db, patch.object(
            radar_outcome_v2_service, "_corporate_action_context", return_value=("partial_coverage", [], [])
        ):
            ids = self._seed_slice_evaluations(db)
            original_commit = db.commit
            count = [0]

            def commit_or_timeout():
                count[0] += 1
                if count[0] == 2:
                    raise TimeoutError("fixture transaction timeout")
                original_commit()

            with patch.object(db, "commit", side_effect=commit_or_timeout):
                result = evaluate_pending_radar_v2_outcomes(
                    db=db, evaluation_ids=ids, rule_version=RADAR_V2_ACTIVE_RULE_VERSION,
                    work_slice=radar_outcome_v2_service.RadarOutcomeWorkSlice(budget_seconds=30),
                )
            assert result["status"] == "partial_success"
            assert result["error_count"] == 1
            assert db.query(RadarOutcomePath).count() == 6
            retained = {row.id for row in db.query(RadarOutcomePath).all()}
            resumed = evaluate_pending_radar_v2_outcomes(
                db=db, group_id=7, mode="action", rule_version=RADAR_V2_ACTIVE_RULE_VERSION,
            )
            assert resumed["initialized_evaluation_count"] == 1
            assert resumed["error_count"] == 0
            assert db.query(RadarOutcomePath).count() == 9
            assert retained <= {row.id for row in db.query(RadarOutcomePath).all()}

    def test_slice_rotates_pending_work_across_groups_without_completing_missing_bars(self):
        clock = [0.0]
        original = radar_outcome_v2_service.evaluate_radar_outcome_v2
        attempted = []

        def evaluate_one(**kwargs):
            result = original(**kwargs)
            attempted.append(kwargs["evaluation_id"])
            clock[0] += 6.0
            return result

        with Session(self.engine) as db:
            ids = self._seed_slice_evaluations(db, with_bars=False)
            ids += self._seed_slice_evaluations(db, with_bars=False, group_id=8, stock_base=2200)
            evaluate_pending_radar_v2_outcomes(
                db=db, evaluation_ids=ids, rule_version=RADAR_V2_ACTIVE_RULE_VERSION,
                as_of_trade_date=date(2026, 8, 7), now=datetime(2026, 8, 8, tzinfo=timezone.utc),
            )
            with patch.object(radar_outcome_v2_service, "monotonic", side_effect=lambda: clock[0]), patch.object(
                radar_outcome_v2_service, "evaluate_radar_outcome_v2", side_effect=evaluate_one
            ):
                for _ in ids:
                    result = radar_automation.reconcile_watchlist_radar_v2_outcomes(
                        db=db, group_ids=[7, 8], initialize_limit=0, as_of_trade_date=date(2026, 8, 7),
                        work_slice=radar_outcome_v2_service.RadarOutcomeWorkSlice(budget_seconds=5.0, started_at=clock[0]),
                    )
                    assert result["status"] == "partial_success"
                    assert result["due_count_before"] == result["remaining_due_count"] == 18
                    assert result["attempted_path_count"] == result["awaiting_daily_bar_count"] == 3
                    assert result["finalized_count"] == 0
            assert set(attempted) == set(ids) and len(attempted) == len(ids)
            assert db.query(RadarOutcomePath).count() == 18

    def test_legacy_cached_summary_fails_closed_when_cross_market_metadata_missing(
        self,
    ) -> None:
        summary = WatchlistRadarV2SummaryRead.model_validate(
            {
                "evaluated_count": 8,
                "universe_evaluated_count": 83,
                "direction_changed_count": 0,
                "bucket_changed_count": 0,
                "conflict_count": 0,
                "insufficient_count": 0,
                "market_regime": "insufficient",
                "market_regime_clarity": 0.0,
            }
        ).model_dump(mode="json")

        self.assertEqual(
            summary["cross_market_context"]["materialization_status"],
            "not_materialized",
        )
        self.assertEqual(summary["cross_market_context"]["mode"], "unavailable")
        self.assertIn(
            "cross_market_context_summary_missing_from_cached_radar_snapshot",
            summary["cross_market_context"]["limitations"],
        )

    def test_persisted_outcome_limitation_codes_normalize_for_public_schema(
        self,
    ) -> None:
        self.assertEqual(
            _outcome_limitation_objects(
                '["entry_proxy_not_execution", "daily_ohlc_path_unordered"]'
            ),
            [
                {"code": "entry_proxy_not_execution"},
                {"code": "daily_ohlc_path_unordered"},
            ],
        )

    def test_public_route_defaults_to_v2_and_keeps_v1_read_only_routes(
        self,
    ) -> None:
        version_default = inspect.signature(
            get_watchlist_group_radar
        ).parameters["version"].default
        self.assertEqual(version_default.default, "v2")
        methods_by_path = {
            getattr(route, "path", ""): getattr(route, "methods", set())
            for route in watchlists_router.routes
        }
        self.assertEqual(
            methods_by_path["/groups/{group_id}/radar/v2/evaluate"],
            {"POST"},
        )
        self.assertEqual(
            methods_by_path[
                "/groups/{group_id}/radar/v2/outcomes/reconcile"
            ],
            {"POST"},
        )
        self.assertEqual(
            methods_by_path[
                "/groups/{group_id}/radar/v2/snapshots/history"
            ],
            {"GET"},
        )

    def test_v1_projection_is_frozen_snapshot_only(self) -> None:
        frozen_snapshot = {
            **_base_radar(
                _source_item("2330", signal_keys=["donchian_breakout"], source_rank=1)
            ),
            "snapshot_id": 7,
            "snapshot_date": "2026-07-31",
        }
        with Session(self.engine) as db, patch(
            "app.routers.watchlists.radar_outcome_service.get_latest_watchlist_radar_snapshot_payload",
            return_value=frozen_snapshot,
        ), patch(
            "app.routers.watchlists.radar_service.get_watchlist_group_radar_bundle"
        ) as compute_v1:
            result = get_watchlist_group_radar(
                group_id=1,
                include_children=True,
                enabled_only=True,
                mode="action",
                max_results=30,
                ma_windows=None,
                volume_ma_windows=None,
                calculation_limit=100,
                volume_ratio_threshold=None,
                use_intraday=False,
                intraday_limit=30,
                prefer_snapshot=False,
                snapshot_only=False,
                include_shadow_v2=True,
                version="v1",
                db=db,
            )

        self.assertEqual(result["cache_status"], "frozen_v1_snapshot")
        self.assertEqual(result["radar_engine"]["mode"], "frozen")
        self.assertEqual(result["radar_engine"]["legacy_status"], "frozen")
        compute_v1.assert_not_called()

    def test_v1_write_routes_return_gone(self) -> None:
        with Session(self.engine) as db:
            for write_call in (
                lambda: create_watchlist_group_radar_snapshot(group_id=1, db=db),
                lambda: evaluate_watchlist_group_radar_outcome(group_id=1, db=db),
            ):
                with self.assertRaises(HTTPException) as raised:
                    write_call()
                self.assertEqual(raised.exception.status_code, 410)
                self.assertEqual(
                    raised.exception.detail["code"],
                    "RADAR_V1_FROZEN",
                )

    def test_active_projection_ranks_complete_universe_not_v1_top_n(self) -> None:
        v1_selected = _source_item(
            "1111",
            signal_keys=[],
            source_rank=1,
            urgency="high",
        )
        v2_candidate = _source_item(
            "2222",
            signal_keys=[
                "cross_below_ma60",
                "donchian_breakdown",
                "structure_support_break",
                "bollinger_breakdown",
                "volume_price_down",
                "adx_bear_trend",
                "macd_negative",
                "roc_negative",
            ],
            source_rank=2,
            urgency="low",
        )

        result = build_radar_v2_active_projection(
            radar=_base_radar(v1_selected),
            universe_items=[v1_selected, v2_candidate],
        )

        self.assertEqual(
            result["radar_engine"]["active_version"],
            RADAR_V2_ACTIVE_RULE_VERSION,
        )
        self.assertEqual(
            result["radar_v2_summary"]["universe_evaluated_count"],
            2,
        )
        self.assertEqual(
            [item["stock_id"] for item in result["results"]],
            ["2222"],
        )
        self.assertNotEqual(
            result["results"][0]["action_label"],
            v2_candidate["action_label"],
        )
        self.assertNotEqual(
            result["results"][0]["reason"],
            v2_candidate["reason"],
        )
        self.assertIn(
            result["results"][0]["urgency"],
            {"medium", "high"},
        )
        validated = WatchlistGroupRadarRead.model_validate(result)
        self.assertEqual(
            validated.radar_engine.active_version,
            RADAR_V2_ACTIVE_RULE_VERSION,
        )

    def test_cross_market_context_is_display_only_and_preserves_ranking(self) -> None:
        baseline_item = _source_item(
            "2330",
            signal_keys=[
                "cross_below_ma60",
                "structure_support_break",
                "volume_price_down",
                "macd_negative",
            ],
            source_rank=1,
        )
        contextual_item = {**baseline_item}
        contextual_item["context_snapshot"] = {
            "cross_market": {
                "kind": "cross_market_target_context",
                "schema_version": "cross_market.context.v1",
                "status": "ready",
                "decision_usable": True,
                "as_of": "2026-07-29",
                "decision_at": "2026-07-30T05:30:00Z",
                "methodology_version": "cross_market.direct_parity.v1",
                "relation_snapshot_version": "relation_registry:42:v1",
                "snapshot_id": "cmctx:test",
                "projection_source": "materialized_snapshot",
                "source_cutoff_at": "2026-07-30T05:30:00Z",
                "materialized_at": "2026-07-30T05:35:00Z",
                "materialized_by": "test-radar-batch",
                "payload_hash": "a" * 64,
                "summary": {
                    "stance": "supportive",
                    "score": 3.5,
                    "confidence": "high",
                    "title": "ADR 隱含價高於台股對齊基準",
                    "reason_codes": ["direct_adr_parity"],
                },
                "coverage": {
                    "configured_signal_count": 1,
                    "available_signal_count": 1,
                    "decision_usable_signal_count": 1,
                    "configured_weight": 1.0,
                    "available_weight": 1.0,
                    "decision_usable_weight": 1.0,
                    "coverage_ratio": 1.0,
                    "excluded_by_reason": {},
                },
                "limitations": ["direct_equivalent_only_phase_2"],
            }
        }

        baseline = build_radar_v2_active_projection(
            radar=_base_radar(baseline_item),
            universe_items=[baseline_item],
        )
        contextual = build_radar_v2_active_projection(
            radar=_base_radar(contextual_item),
            universe_items=[contextual_item],
        )

        baseline_result = baseline["results"][0]
        contextual_result = contextual["results"][0]
        self.assertEqual(
            contextual_result["radar_v2"]["direction_score"],
            baseline_result["radar_v2"]["direction_score"],
        )
        self.assertEqual(
            contextual_result["priority_score"],
            baseline_result["priority_score"],
        )
        self.assertEqual(contextual_result["bucket"], baseline_result["bucket"])
        self.assertEqual(contextual_result["rank"], baseline_result["rank"])
        cross_signal = next(
            signal
            for signal in contextual_result["context_signals"]
            if signal["key"] == "cross_market_context"
        )
        self.assertEqual(cross_signal["stance"], "contradict")
        self.assertEqual(cross_signal["snapshot_id"], "cmctx:test")
        self.assertEqual(cross_signal["projection_source"], "materialized_snapshot")
        self.assertEqual(cross_signal["payload_hash"], "a" * 64)
        self.assertLess(
            contextual_result["radar_v2"]["context_alignment_score"],
            0,
        )
        self.assertEqual(
            contextual["radar_v2_summary"]["cross_market_context"][
                "ranking_effect"
            ],
            "none",
        )
        self.assertEqual(
            contextual["radar_v2_summary"]["cross_market_context"][
                "materialization_status"
            ],
            "materialized_snapshot",
        )
        self.assertEqual(
            baseline["radar_v2_summary"]["cross_market_context"][
                "materialization_status"
            ],
            "not_materialized",
        )
        self.assertIn(
            "cross_market_snapshot_not_materialized_for_radar_batch",
            baseline["radar_v2_summary"]["cross_market_context"]["limitations"],
        )
        serialized_contextual = WatchlistGroupRadarRead.model_validate(
            contextual
        ).model_dump(mode="json")
        serialized_cross_market = serialized_contextual["radar_v2_summary"][
            "cross_market_context"
        ]
        self.assertEqual(
            serialized_cross_market["materialization_status"],
            "materialized_snapshot",
        )
        self.assertEqual(serialized_cross_market["snapshot_count"], 1)
        self.assertEqual(serialized_cross_market["ranking_effect"], "none")

        serialized_baseline = WatchlistGroupRadarRead.model_validate(
            baseline
        ).model_dump(mode="json")
        serialized_baseline_cross_market = serialized_baseline["radar_v2_summary"][
            "cross_market_context"
        ]
        self.assertEqual(
            serialized_baseline_cross_market["materialization_status"],
            "not_materialized",
        )
        self.assertIn(
            "cross_market_snapshot_not_materialized_for_radar_batch",
            serialized_baseline_cross_market["limitations"],
        )

    def test_cross_market_db_projection_reads_only_the_same_radar_batch(self) -> None:
        item = _source_item(
            "2330",
            signal_keys=["ma20_bullish"],
            source_rank=1,
        )
        with (
            Session(self.engine) as db,
            patch(
                "app.watchlists.radar_active_v2_service.latest_market_regime_snapshot",
                return_value=None,
            ),
            patch(
                "app.watchlists.radar_active_v2_service.radar_v2_service."
                "get_radar_v2_validation_readiness",
                return_value=None,
            ),
            patch(
                "app.watchlists.radar_active_v2_service."
                "materialize_cross_market_context_batch"
            ) as materialize,
            patch(
                "app.watchlists.radar_active_v2_service."
                "load_latest_cross_market_context_snapshots",
                return_value={},
            ) as load_snapshots,
            patch(
                "app.watchlists.radar_active_v2_service.settings."
                "cross_market_radar_display_enabled",
                True,
            ),
        ):
            result = build_radar_v2_active_projection_from_db(
                db=db,
                radar=_base_radar(item),
                universe_items=[item],
                materialize_cross_market_snapshots=False,
            )

        materialize.assert_not_called()
        load_kwargs = load_snapshots.call_args.kwargs
        self.assertEqual(
            load_kwargs["exact_decision_at"],
            load_kwargs["as_of_at"],
        )
        self.assertEqual(
            result["radar_v2_summary"]["cross_market_context"][
                "materialization_status"
            ],
            "not_materialized",
        )

    def test_active_persistence_and_read_model_do_not_require_v1_snapshot(
        self,
    ) -> None:
        quiet = _source_item("1111", signal_keys=[], source_rank=1)
        selected = _source_item(
            "2222",
            signal_keys=[
                "cross_below_ma60",
                "structure_support_break",
                "volume_price_down",
                "macd_negative",
            ],
            source_rank=2,
        )
        active = build_radar_v2_active_projection(
            radar=_base_radar(quiet),
            universe_items=[quiet, selected],
        )

        with Session(self.engine) as db:
            db.add(WatchlistGroup(id=7, group_name="Radar v2"))
            db.commit()
            persisted = persist_radar_v2_active(
                db=db,
                radar=active,
                group_id=7,
                mode="action",
            )
            latest = get_latest_radar_v2_projection(
                db=db,
                group_id=7,
                mode="action",
                max_results=10,
            )
            history = list_radar_v2_projection_history(
                db=db,
                group_id=7,
                mode="action",
            )
            outcome = get_radar_v2_outcome_summary(
                db=db,
                group_id=7,
                mode="action",
            )
            readiness = get_radar_v2_validation_readiness(
                db=db,
                group_id=7,
                mode="action",
            )

            self.assertEqual(
                persisted["rule_version"],
                RADAR_V2_ACTIVE_RULE_VERSION,
            )
            self.assertIsNotNone(latest)
            assert latest is not None
            self.assertEqual(latest["cache_status"], "v2_snapshot")
            self.assertEqual(latest["results"][0]["stock_id"], "2222")
            WatchlistGroupRadarRead.model_validate(latest)
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["selected_count"], 1)
            self.assertEqual(outcome["status"], "not_evaluated")
            self.assertEqual(outcome["total_count"], 1)
            WatchlistRadarV2OutcomeSummaryRead.model_validate(outcome)
            self.assertEqual(readiness["validation_status"], "unverified")
            self.assertEqual(
                {
                    row.stock_id
                    for row in db.query(RadarUniverseObservation)
                    .filter(RadarUniverseObservation.selected.is_(True))
                    .all()
                },
                {"2222"},
            )
            self.assertTrue(
                all(
                    row.feature_version
                    == RADAR_V2_ACTIVE_FEATURE_VERSION
                    for row in db.query(RadarFeatureSnapshot).all()
                )
            )
            self.assertTrue(
                all(
                    row.rule_version == RADAR_V2_ACTIVE_RULE_VERSION
                    for row in db.query(RadarRuleEvaluation).all()
                )
            )

    def test_same_day_exited_event_is_reused_on_idempotent_rerun(self) -> None:
        selected = _source_item(
            "2222",
            signal_keys=["cross_below_ma60"],
            source_rank=1,
        )
        active = build_radar_v2_active_projection(
            radar=_base_radar(selected),
            universe_items=[selected],
        )

        with Session(self.engine) as db:
            db.add(WatchlistGroup(id=7, group_name="Radar v2"))
            db.commit()
            first = persist_radar_v2_active(
                db=db,
                radar=active,
                group_id=7,
                mode="action",
            )
            event = db.query(RadarSignalEvent).one()
            event.status = "exited"
            event.observation_status = "observed_inactive"
            event.exit_trade_date = event.onset_trade_date
            db.commit()

            second = persist_radar_v2_active(
                db=db,
                radar=active,
                group_id=7,
                mode="action",
            )

            db.refresh(event)
            self.assertEqual(db.query(RadarSignalEvent).count(), 1)
            self.assertEqual(event.status, "active")
            self.assertIsNone(event.exit_trade_date)
            self.assertEqual(event.retrigger_count, 1)
            self.assertEqual(first["event_created_count"], 1)
            self.assertEqual(second["event_created_count"], 0)
            self.assertGreaterEqual(second["event_updated_count"], 1)

    def test_pending_active_outcomes_are_reconciled_oldest_first(self) -> None:
        quiet = _source_item("1111", signal_keys=[], source_rank=1)
        selected = _source_item(
            "2222",
            signal_keys=[
                "cross_below_ma60",
                "structure_support_break",
                "volume_price_down",
                "macd_negative",
            ],
            source_rank=2,
        )
        active = build_radar_v2_active_projection(
            radar=_base_radar(quiet),
            universe_items=[quiet, selected],
        )

        with Session(self.engine) as db:
            db.add(WatchlistGroup(id=7, group_name="Radar v2"))
            db.commit()
            persisted = persist_radar_v2_active(
                db=db,
                radar=active,
                group_id=7,
                mode="action",
            )
            first = evaluate_pending_radar_v2_outcomes(
                db=db,
                evaluation_ids=persisted["evaluation_ids"],
                group_id=7,
                mode="action",
                rule_version=RADAR_V2_ACTIVE_RULE_VERSION,
            )
            self.assertEqual(first["error_count"], 0)
            self.assertEqual(
                db.query(RadarOutcomePath)
                .filter(RadarOutcomePath.status == "pending")
                .count(),
                6,
            )

            trade_date = date(2026, 7, 30)
            for index in range(1, 6):
                trade_date = next_taiwan_trading_day(trade_date)
                for stock_id in ("1111", "2222"):
                    _add_canonical_daily_bar(
                        db,
                        stock_id=stock_id,
                        trade_date=trade_date,
                    )
            db.commit()

            second = evaluate_pending_radar_v2_outcomes(
                db=db,
                group_id=7,
                mode="action",
                rule_version=RADAR_V2_ACTIVE_RULE_VERSION,
            )

            self.assertEqual(second["error_count"], 0)
            self.assertEqual(
                db.query(RadarOutcomePath)
                .filter(RadarOutcomePath.status == "pending")
                .count(),
                0,
            )

    def test_due_reconciliation_rotates_large_backlog_after_candidate_init(
        self,
    ) -> None:
        active_contract = RADAR_V2_ACTIVE_CONTRACT
        observed_at = datetime(2026, 8, 8, tzinfo=timezone.utc)

        def add_evaluation(
            db: Session,
            *,
            stock_id: str,
            signal_trade_date: date,
            snapshot_date: date,
            source_rank: int,
        ) -> RadarRuleEvaluation:
            feature = RadarFeatureSnapshot(
                market="TW",
                stock_id=stock_id,
                stock_name=stock_id,
                signal_trade_date=signal_trade_date,
                effective_at=observed_at,
                available_at=observed_at,
                source_available_at=observed_at,
                observed_at=observed_at,
                feature_basis="daily_final",
                feature_version=RADAR_V2_ACTIVE_FEATURE_VERSION,
                feature_config_hash=str(
                    active_contract["feature_config_hash"]
                ),
                input_manifest_hash=f"manifest-{stock_id}",
                data_status="current",
                freshness_status="current",
                close_price=100.0,
                signal_atr=3.0,
            )
            db.add(feature)
            db.flush()
            evaluation = RadarRuleEvaluation(
                feature_snapshot_id=feature.id,
                rule_version=RADAR_V2_ACTIVE_RULE_VERSION,
                rule_config_hash=RADAR_V2_ACTIVE_RULE_CONFIG_HASH,
                stock_id=stock_id,
                signal_trade_date=signal_trade_date,
                direction=1,
                primary_bucket="breakout_high",
                decision_at=observed_at,
                evaluated_at=observed_at,
            )
            db.add(evaluation)
            db.flush()
            db.add(
                RadarUniverseObservation(
                    group_id=7,
                    mode="action",
                    snapshot_date=snapshot_date,
                    stock_id=stock_id,
                    stock_name=stock_id,
                    observation_status="observed_active",
                    selected=True,
                    evaluation_id=evaluation.id,
                    source_rank=source_rank,
                    universe_scope="calculation_universe",
                    rule_version=RADAR_V2_ACTIVE_RULE_VERSION,
                    rule_config_hash=RADAR_V2_ACTIVE_RULE_CONFIG_HASH,
                    observed_at=observed_at,
                )
            )
            return evaluation

        with Session(self.engine) as db:
            db.add(WatchlistGroup(id=7, group_name="Radar v2"))
            db.flush()
            old_evaluated_at = datetime(
                2026, 8, 1, tzinfo=timezone.utc
            )
            for index in range(201):
                stock_id = f"OLD{index:03d}"
                evaluation = add_evaluation(
                    db,
                    stock_id=stock_id,
                    signal_trade_date=date(2026, 7, 30),
                    snapshot_date=date(2026, 7, 30),
                    source_rank=index + 1,
                )
                db.add(
                    RadarOutcomePath(
                        evaluation_id=evaluation.id,
                        stock_id=stock_id,
                        signal_trade_date=date(2026, 7, 30),
                        horizon_trading_days=1,
                        horizon_end_trade_date=date(2026, 7, 31),
                        outcome_contract_version=str(
                            active_contract["outcome_contract_version"]
                        ),
                        outcome_config_hash=str(
                            active_contract["outcome_config_hash"]
                        ),
                        status="pending",
                        summary_state="pending",
                        direction=1,
                        reference_direction=1,
                        reference_price=100.0,
                        signal_atr=3.0,
                        evaluated_at=old_evaluated_at,
                    )
                )

            due_evaluation = add_evaluation(
                db,
                stock_id="2330",
                signal_trade_date=date(2026, 8, 6),
                snapshot_date=date(2026, 8, 6),
                source_rank=1,
            )
            db.add(
                RadarOutcomePath(
                    evaluation_id=due_evaluation.id,
                    stock_id="2330",
                    signal_trade_date=date(2026, 8, 6),
                    horizon_trading_days=1,
                    horizon_end_trade_date=date(2026, 8, 7),
                    outcome_contract_version=str(
                        active_contract["outcome_contract_version"]
                    ),
                    outcome_config_hash=str(
                        active_contract["outcome_config_hash"]
                    ),
                    status="pending",
                    summary_state="pending",
                    direction=1,
                    reference_direction=1,
                    reference_price=100.0,
                    signal_atr=3.0,
                    evaluated_at=datetime(
                        2026, 8, 5, tzinfo=timezone.utc
                    ),
                )
            )
            _add_canonical_daily_bar(
                db,
                stock_id="2330",
                trade_date=date(2026, 8, 7),
                close_price=103.0,
            )

            candidate_ids: list[int] = []
            for index in range(83):
                evaluation = add_evaluation(
                    db,
                    stock_id=f"NEW{index:03d}",
                    signal_trade_date=date(2026, 8, 7),
                    snapshot_date=date(2026, 8, 7),
                    source_rank=index + 1,
                )
                candidate_ids.append(evaluation.id)
            db.commit()

            first = evaluate_pending_radar_v2_outcomes(
                db=db,
                evaluation_ids=candidate_ids,
                group_id=7,
                mode="action",
                limit=200,
                rule_version=RADAR_V2_ACTIVE_RULE_VERSION,
                as_of_trade_date=date(2026, 8, 7),
                now=datetime(2026, 8, 8, 1, tzinfo=timezone.utc),
            )
            self.assertEqual(first["initialized_evaluation_count"], 83)
            self.assertEqual(first["attempted_path_count"], 200)
            self.assertEqual(first["awaiting_daily_bar_count"], 200)
            self.assertEqual(first["remaining_due_count"], 202)
            not_due_summary = get_radar_v2_outcome_summary(
                db=db,
                group_id=7,
                mode="action",
                snapshot_date=date(2026, 8, 7),
            )
            ready_summary = get_radar_v2_outcome_summary(
                db=db,
                group_id=7,
                mode="action",
                snapshot_date=date(2026, 8, 6),
            )
            self.assertEqual(not_due_summary["status"], "not_due")
            self.assertEqual(
                not_due_summary["pending_reason_counts"],
                {"not_due": 83},
            )
            self.assertEqual(
                not_due_summary["items"][0]["horizon_end_trade_date"],
                date(2026, 8, 10),
            )
            self.assertEqual(ready_summary["status"], "pending")
            self.assertEqual(
                ready_summary["pending_reason_counts"],
                {"ready_to_reconcile": 1},
            )

            second = evaluate_pending_radar_v2_outcomes(
                db=db,
                evaluation_ids=candidate_ids,
                group_id=7,
                mode="action",
                limit=200,
                rule_version=RADAR_V2_ACTIVE_RULE_VERSION,
                as_of_trade_date=date(2026, 8, 7),
                now=datetime(2026, 8, 8, 2, tzinfo=timezone.utc),
            )
            due_path = (
                db.query(RadarOutcomePath)
                .filter(
                    RadarOutcomePath.evaluation_id == due_evaluation.id
                )
                .filter(RadarOutcomePath.horizon_trading_days == 1)
                .one()
            )

            self.assertEqual(second["initialized_evaluation_count"], 0)
            self.assertEqual(second["attempted_path_count"], 200)
            self.assertEqual(due_path.status, "evaluated")
            self.assertEqual(due_path.horizon_end_trade_date, date(2026, 8, 7))
            self.assertEqual(second["finalized_count"], 1)
            self.assertEqual(second["remaining_due_count"], 201)

    def test_empty_active_scope_still_has_a_readable_snapshot(self) -> None:
        base = _base_radar(_source_item("1111", signal_keys=[], source_rank=1))
        base.update(
            {
                "requested_stock_count": 0,
                "ranked_count": 0,
                "matched_count": 0,
                "radar_count": 0,
                "results": [],
            }
        )
        active = build_radar_v2_active_projection(
            radar=base,
            universe_items=[],
        )
        with Session(self.engine) as db:
            db.add(WatchlistGroup(id=7, group_name="Radar v2"))
            db.commit()
            persisted = persist_radar_v2_active(
                db=db,
                radar=active,
                group_id=7,
                mode="action",
            )
            latest = get_latest_radar_v2_projection(
                db=db,
                group_id=7,
                mode="action",
            )

        self.assertIsNotNone(persisted["snapshot_run_id"])
        self.assertIsNotNone(latest)
        assert latest is not None
        self.assertEqual(latest["results"], [])
        self.assertEqual(latest["radar_count"], 0)
        WatchlistGroupRadarRead.model_validate(latest)


if __name__ == "__main__":
    unittest.main()
