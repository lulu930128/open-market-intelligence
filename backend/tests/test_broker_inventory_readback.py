"""Three-category payload through the existing HTTP/Native fake boundary."""
import pytest
from test_mcp_manual_desk import desk, journal_rows  # shared isolated fixture
from execution_runtime.tests.fake_sdk import Frame
from execution_runtime.tests.test_broker_inventory import row


@pytest.mark.parametrize("rows", [[row()], [row(NETQTY9=120, NETQTY3=1000, NETQTY4=2000)], []])
def test_three_category_forwarding_preserves_quality_and_journal(desk, rows):
    calls = []
    desk.sdk.Account.InventorySum = lambda mode: (calls.append(mode) or Frame(rows, set(row())))
    before = journal_rows(desk.runtime)
    result = desk.client.get("/desk/inventory").body
    assert calls == ["B"]
    assert result["contract"] == "omi.execution-desk.v1"
    for key, field in (("cash", "NETQTY0"), ("margin", "NETQTY3"), ("short_selling", "NETQTY4")):
        part = result["inventory"][key]
        assert part["quality"] == "PARTIAL"
        assert part["complete"] is False and part["empty_confirmed"] is None
        assert part["source_as_of"] is None and part["quantity_unit"] == "SHARES"
        assert len(part["items"]) == len(rows)
        if rows:
            assert part["items"][0]["reported_total_shares"] == int(rows[0][field])
    assert journal_rows(desk.runtime) == before
    assert desk.sdk.broker.attempts == [] and desk.sdk.broker.cancels == []
