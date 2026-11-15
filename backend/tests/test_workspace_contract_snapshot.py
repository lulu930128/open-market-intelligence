"""Generate adapters from current schemas under the isolated validation guard."""
import importlib.util
import os
from pathlib import Path


def test_workspace_contract_generation_is_read_only_schema_projection():
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("workspace_snapshot_generator", root / "scripts/generate-tw-dashboard-mcp-contract-snapshot.py")
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    payload = generator._load_snapshot()
    chart = next(item for item in payload["workspace_tools"] if item["name"] == "omi.read_tw_stock_chart")
    definitions = chart["outputSchema"]["$defs"]
    assert "display_latest_data_date" in definitions["MarketOhlcChartRead"]["properties"]
    assert "previous_session" in definitions["TaiwanDashboardIntradayChartRead"]["properties"]
    assert "indicator_eligible" in definitions["MarketDailyChartRead"]["properties"]
    if os.environ.get("OMI_UX_GENERATE_CONTRACT") == "1":
        for path in (root / "agents/omi_mcp_server/tw_market_dashboard_contract_snapshot.json",
                     Path(r"C:\GPT_MCPtool\OMI_search\tw_market_dashboard_contract_snapshot.json")):
            generator._atomic_write(path, payload)
