from datetime import date, timedelta

import pytest

from app.research.swing_replay import evaluate


def test_no_same_day_entry_no_calendar_compression_no_backfill():
    dates = [date(2026, 12, 18) - timedelta(days=i) for i in range(4)]
    rows = [dict(rank=1, legacy_rank=2, symbol="A", direction="long"),
            dict(rank=2, legacy_rank=1, symbol="B", direction="short")]
    boards = [dict(basis=str(d), items=rows, quality="partial") for d in dates]
    boards[1].update(items=[], quality="unavailable")
    prices = {(s, d): (p, 100) for s in ("A", "B") for d, p in zip(dates, (110, 100, 50, 10))}
    prices["B", dates[2]] = None
    v1, v2, universe, pending, *_ = evaluate(boards, prices, top=1)
    assert v1["mean_daily_pct"] == -10 and v1["missing_entry"] == 1
    assert v2["mean_daily_pct"] == 55 and v2["pending"] == 1
    assert universe["mean_daily_pct"] == 50 and universe["measured"] == 3
    assert pending["mean_daily_pct"] is None and pending["pending"] == 3
    with pytest.raises(ValueError):
        evaluate(boards[::-1], prices)
