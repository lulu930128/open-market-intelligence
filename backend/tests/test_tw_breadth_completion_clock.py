"""Post-acquisition visibility uses a completion clock, without changing PIT reads."""
from datetime import timedelta, timezone

import pytest

from app.market.tw_current_market_capabilities import TW_CURRENT_BREADTH_DATASET_ID
from app.db.models import TaiwanCurrentBreadthSnapshot, RawFetchResult
from app.market_data.gateway import PostAcquisitionError
from test_tw_current_market_platform import (
    NOW, _db, _binding, _payload_reader, CurrentBreadthAdapter,
    TaiwanCurrentBreadthAcquisitionExecutor, TW_CURRENT_BREADTH_CAPABILITY_ID,
    TWSE_MIS_CURRENT_BREADTH_DESCRIPTOR, build_taiwan_current_requirement,
    TaiwanCurrentMarketRepository, TaiwanCurrentMarketTransaction,
    MarketDataGateway, RealtimePolicy, read_taiwan_current_breadth,
    refresh_taiwan_current_breadth, project_taiwan_current_breadth,
)


@pytest.mark.parametrize("route_gate", [False, True])
@pytest.mark.parametrize("clock_kind", ["completed", "absent", "backward", "naive"])
def test_new_breadth_receipt_is_visible_only_at_qualified_completion(route_gate, clock_kind):
    completed = NOW + timedelta(seconds=40)
    calls = []
    adapter = CurrentBreadthAdapter(
        _binding("twse_mis", "twse_mis_live_breadth", TW_CURRENT_BREADTH_CAPABILITY_ID),
        _payload_reader({"snapshot_as_of": completed.isoformat(), "trade_date": NOW.date().isoformat(),
            "universe_count": 1000, "advance_count": 500, "decline_count": 400,
            "unchanged_count": 100, "received_unclassified_count": 0, "not_received_count": 0},
            calls, "mis-breadth"), clock=lambda: completed)
    requirement = build_taiwan_current_requirement(dataset_id=TW_CURRENT_BREADTH_DATASET_ID,
        capability_id=TW_CURRENT_BREADTH_CAPABILITY_ID, scope_key="TWSE", requested_at=NOW,
        policy=RealtimePolicy.PREFER_LIVE, acquiring=True)
    clocks = {"completed": lambda: completed, "absent": None,
              "backward": lambda: NOW - timedelta(seconds=1), "naive": lambda: completed.replace(tzinfo=None)}
    db, engine = _db()
    try:
        def acquire():
            return MarketDataGateway().resolve_market_breadth(requirement,
                reader=TaiwanCurrentMarketRepository(db), descriptors=(TWSE_MIS_CURRENT_BREADTH_DESCRIPTOR,),
                acquisition_port=TaiwanCurrentBreadthAcquisitionExecutor((adapter,)),
                transaction_port=TaiwanCurrentMarketTransaction(db), route_resolution_gate=route_gate,
                completion_clock=clocks[clock_kind])
        if clock_kind in {"backward", "naive"}:
            with pytest.raises((ValueError, PostAcquisitionError), match="clock"):
                acquire()
        else:
            result = acquire()
            assert result.requirement.requested_at == NOW
            assert (result.resolved.breadth is not None) is (clock_kind == "completed")
            if clock_kind == "completed":
                assert result.resolved.breadth.lineage.event_at == completed
                assert result.resolution_at == completed
                assert project_taiwan_current_breadth(result)["observation_received_freshness"] == "current"
        assert calls == ["mis-breadth:TWSE"]
        # A completion-aware command must not change a historical read cutoff.
        assert read_taiwan_current_breadth(db, venue="TWSE", requested_at=NOW).resolved.breadth is None
    finally:
        db.close()
        engine.dispose()


@pytest.mark.parametrize("future_clock", ["event_at", "received_at", "fetched_at", "raw_fetched_at"])
def test_future_receipts_cannot_hide_visible_breadth_before_candidate_bound(future_clock):
    visible_at = NOW - timedelta(seconds=30)
    adapter = CurrentBreadthAdapter(
        _binding("twse_mis", "twse_mis_live_breadth", TW_CURRENT_BREADTH_CAPABILITY_ID),
        _payload_reader({"snapshot_as_of": visible_at.isoformat(), "trade_date": NOW.date().isoformat(),
            "universe_count": 2, "advance_count": 1, "decline_count": 1,
            "unchanged_count": 0, "received_unclassified_count": 0, "not_received_count": 0},
            [], "mis-breadth"), clock=lambda: visible_at)
    db, engine = _db()
    try:
        refresh_taiwan_current_breadth(db, venue="TWSE", requested_at=visible_at,
            descriptors=(TWSE_MIS_CURRENT_BREADTH_DESCRIPTOR,),
            acquisition=TaiwanCurrentBreadthAcquisitionExecutor((adapter,)))
        original = db.query(TaiwanCurrentBreadthSnapshot).one()
        raw = db.get(RawFetchResult, original.raw_result_id)
        late_raw = RawFetchResult(**{column.name: getattr(raw, column.name)
            for column in raw.__table__.columns if column.name != "id"})
        late_raw.content_hash = "f" * 64
        if future_clock == "raw_fetched_at":
            late_raw.fetched_at = (NOW + timedelta(seconds=1)).astimezone(timezone.utc)
        db.add(late_raw)
        db.flush()
        # More late rows than the repository's bounded candidate page.
        for index in range(16):
            values = {column.name: getattr(original, column.name)
                for column in original.__table__.columns if column.name != "id"}
            values["raw_result_id"] = late_raw.id
            values["event_at"] = (NOW - timedelta(seconds=index)).replace(tzinfo=None)
            if future_clock == "event_at":
                values["event_at"] = (NOW + timedelta(seconds=index + 1)).replace(tzinfo=None)
            elif future_clock != "raw_fetched_at":
                values[future_clock] = (NOW + timedelta(seconds=1)).astimezone(timezone.utc)
            db.add(TaiwanCurrentBreadthSnapshot(**values))
        db.commit()
        result = read_taiwan_current_breadth(db, venue="TWSE", requested_at=NOW)
        assert result.resolved.breadth.lineage.observation_id == f"taiwan_current_breadth_snapshot:{original.id}"
        assert result.resolved.breadth.lineage.event_at == visible_at
    finally:
        db.close()
        engine.dispose()
