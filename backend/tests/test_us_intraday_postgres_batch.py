"""Exercise the real driver against a disposable local PostgreSQL fixture."""
from dataclasses import replace
from datetime import timedelta
from time import monotonic

import pytest
from sqlalchemy import event, select

from app.db.models import MarketIntradayBarLineage, USIntradayObservationState
from test_postgresql_shadow import postgres, pytestmark  # noqa: F401
from test_us_intraday_receipt_ordering import _batch, _persist


def _page(tick):
    requirement, result = _batch(tick, "100")
    bar, = result.observations
    start = bar.start_at - timedelta(minutes=388)
    request = requirement.request.model_copy(update={"start_at": start, "max_bars": 390})
    observations = []
    for i in range(390):
        stamp = start + timedelta(minutes=i)
        observations.append(bar.model_copy(update={
            "start_at": stamp, "end_at": stamp + timedelta(minutes=1),
            "lineage": bar.lineage.model_copy(update={"event_at": stamp}),
        }))
    return requirement.model_copy(update={"request": request}), replace(result, observations=tuple(observations))


def test_pg_minute_page_set_writes_and_rollback(postgres):
    statements = []

    def record(conn, cursor, sql, params, context, many):
        if sql.startswith(("INSERT INTO market_intraday", "INSERT INTO us_intraday_observation_state",
                           "UPDATE us_intraday_observation_state")):
            statements.append((sql.split()[0], len(params) if many and isinstance(params, list) else 1))

    def snapshot():
        state, lineage = USIntradayObservationState, MarketIntradayBarLineage
        with postgres.connect() as conn:
            return conn.execute(select(state.bar_id, state.observed_content_hash, state.observed_fetched_at,
                                       lineage.fetched_at).join(lineage, lineage.bar_id == state.bar_id)
                                .order_by(state.bar_id)).all()

    first, later = _page(1), _page(2)
    event.listen(postgres, "before_cursor_execute", record)
    try:
        for page, written in ((first, 390), (later, 0), (first, 0), (later, 0)):
            start = monotonic()
            assert _persist(postgres, page).observations_written == written
            print("page seconds", round(monotonic() - start, 3))
    finally:
        event.remove(postgres, "before_cursor_execute", record)
    before = snapshot()
    assert len(before) == 390
    assert all(row[1:] == (later[1].receipts[0].content_hash, later[1].receipts[0].fetched_at,
                          first[1].receipts[0].fetched_at) for row in before)

    def fail_after_update(conn, cursor, sql, params, context, many):
        if sql.startswith("UPDATE us_intraday_observation_state"):
            raise RuntimeError("rollback fixture")

    event.listen(postgres, "after_cursor_execute", fail_after_update)
    try:
        with pytest.raises(RuntimeError, match="rollback fixture"):
            _persist(postgres, _page(3))
    finally:
        event.remove(postgres, "after_cursor_execute", fail_after_update)
    assert snapshot() == before
    assert statements == [("INSERT", 1)] * 3 + [("UPDATE", 1)]
