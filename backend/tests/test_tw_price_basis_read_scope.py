from datetime import date, timedelta
from unittest.mock import patch

import pytest
from test_tw_daily_day_state import LINEAGE

from app.market import tw_corporate_events as events


@pytest.mark.parametrize("defect", ["none", "issue", "gap", "event", "legacy"])
def test_daily_price_basis_preserves_windows_events_and_missing_inputs(defect):
    day = date(2026, 1, 1)
    def window(first, last):
        return dict(start_date=day + timedelta(days=first), end_date=day + timedelta(days=last),
                    complete=True, event_types=["ex_dividend"])
    evidence = dict(windows=[window(0, 6), window(4, 7), window(9 if defect == "gap" else 8, 14)],
                    events=[], required_families=("ex_dividend",))
    if defect == "issue":
        evidence["scoped_issues"] = [dict(family="ex_dividend", input="event_receipt", from_date="2026-01-05",
                                          to_date="2026-01-06", reason="fixture")]
    if defect == "event":
        evidence["events"] = [dict(event_type="ex_dividend", start_date="2026-01-03", lineage=LINEAGE)]
    if defect == "legacy":
        del evidence["required_families"]
    read = events.daily_price_basis_reader(evidence)
    for i in (1, 3, 4, 6, 7, 9, 10, 12, 15, 16, 2, 1):
        end = day + timedelta(days=i)
        for offset in (1, 3, 8):
            kwargs = dict(prior_date=end-timedelta(days=offset), trade_date=end)
            assert read(**kwargs) == events.resolve_taiwan_price_basis(evidence, **kwargs)


def test_basis_reuse_scoped_to_one_evidence_snapshot():
    evidence = dict(windows=[dict(start_date=date(2026, 1, 1), end_date=date(2026, 12, 31),
                                  complete=True, event_types=["ex_dividend"])],
                    events=[], required_families=("ex_dividend",))
    with patch.object(events, "resolve_taiwan_price_basis", wraps=events.resolve_taiwan_price_basis) as resolve:
        for _ in range(2):
            read = events.daily_price_basis_reader(evidence)
            for i in range(1, 15):
                read(prior_date=date(2026, 1, i), trade_date=date(2026, 1, i+1))
        assert resolve.call_count == 2
