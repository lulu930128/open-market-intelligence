from datetime import date, datetime, timezone
from unittest.mock import patch

from app.ai.capability_contract import project_selected_data
from app.us_market.ownership_13f_analytics import recent_13f_reporting_window
from app.us_market.ownership_13f_manifest import parse_13f_manifest_html
from app.us_market.sec_fundamentals.derived import derive_discrete_quarters
from test_us_sec_fundamental_engine import _canonical_fact


def test_form4_limited_full_and_compact_keep_latest_canonical_ledger_and_its_filing_refs():
    cap = "ownership.insider_transactions"
    rows = [{"transaction_id": f"filing-{i}:1", "accession_number": f"filing-{i}",
             "transaction_date": "2026-11-27" if i == 0 else "2026-10-20"} for i in range(20)]
    filings = [{"accession_number": row["accession_number"], "provider": "sec_edgar"} for row in rows]
    ledger = {"transactions": rows, "status": "partial", "quality": {"limitations": ["amendment"]},
              "source_refs": filings}
    for data in ({"insider_transactions": ledger}, {"compact": {"ownership": {"insider_transactions": ledger}}}):
        projected, missing = project_selected_data(response={"result": {"data": data}},
            selection={"required": [cap], "limits": {cap: 10}})
        assert not missing
        assert projected[cap]["transactions"] == rows[:10]
        assert projected[cap]["source_refs"] == filings[:10]
        assert projected[cap]["quality"] == ledger["quality"]


def test_short_volume_latest_first_for_full_and_compact_requests():
    days = ["2026-12-01", "2026-11-30", "2026-11-27", "2026-11-25", "2026-11-24", "2026-11-23"]
    rows = [{"trade_date": day, "short_volume": "1.25", "volume_unit": "shares", "coverage": "FINRA",
             "freshness": {"trade_date": day}} for day in days]
    for data in ({"short_volume": rows}, {"compact": {"short_volume": rows}}):
        projected, missing = project_selected_data(response={"result": {"data": data}},
            selection={"required": ["market.short_volume"], "limits": {"market.short_volume": 5}})
        selected = projected["market.short_volume"]
        assert not missing and [item["trade_date"] for item in selected] == days[:5]
        assert all(item["volume_unit"] == "shares" and item["short_volume"] == "1.25" for item in selected)


def test_filing_quarters_use_issuer_source_periods_and_expose_missing_windows():
    rows = [{"report_quarter": q, "source_release_id": seq, "issuer_cik": "0000320193"}
            for seq, q in enumerate(["2025Q3","2025Q4","2026Q1","2026Q2"])]
    owner = {"quarters": rows, "quality": {"mapping_version": "v1"}, "source_refs": [
        {"dataset_release_id": seq, "source_sha256": str(seq)} for seq in range(4)]}
    with patch("app.us_market.ownership_13f_manifest.load_cached_13f_manifest",
               return_value={"entries": [{"period_key": "2026Q2"}]}):
        window = recent_13f_reporting_window(owner, quarters=4, observed_at=datetime(2026,12,2,tzinfo=timezone.utc))
    assert [item["report_quarter"] for item in window["quarters"]] == ["2025Q4","2026Q1","2026Q2"]
    assert window["coverage"]["missing_quarters"] == ["2026Q3"]
    assert window["freshness"]["status"] == "partial"
    assert window["quality"]["facts_usable"] and not window["quality"]["decision_usable"]
    assert [item["dataset_release_id"] for item in window["source_refs"]] == [1,2,3]


def test_manifest_accepts_official_new_data_directory():
    base = "https://www.sec.gov/data-research/sec-markets-data/form-13f-data-sets"
    url = "/files/datastandardsinnovation/data/form-13f-data-sets/01jun2026-31aug2026_form13f.zip"
    entries = parse_13f_manifest_html(f'<a href="{url}">2026 June July August 13F</a>', base_url=base)
    assert entries[0].period_key == "2026Q2" and entries[0].source_url == "https://www.sec.gov" + url


def test_weighted_per_share_values_do_not_conflict_with_reported_discrete_eps():
    observations = [(2, "ytd_6m", "4.85", date(2026,3,28)), (3, "ytd_9m", "6.88", date(2026,6,27)),
                    (3, "discrete_3m", "2.02", date(2026,6,27)), (4,"annual_12m", "8.98",date(2026,9,26))]
    facts = [_canonical_fact(metric_code="eps_diluted", fiscal_year=2026, fiscal_quarter=q,
                 scope=scope, value=value, period_end=end, fact_id=scope, unit="USD/shares")
             for q, scope, value, end in observations]
    quarters = {item.fiscal_quarter:item for item in derive_discrete_quarters(facts, metric_code="eps_diluted")}
    assert str(quarters[3].value) == "2.02" and quarters[3].input_fact_ids == ("discrete_3m",)
    assert quarters[4].value is None and "discrete_eps_not_reported" in quarters[4].issue_codes
    from app.us_market.sec_fundamentals.derived import derive_ttm
    ttm = derive_ttm(list(quarters.values()), metric_code="eps_diluted")
    assert ttm.fiscal_quarter == 4 and ttm.status == "blocked" and ttm.value is None


def test_quarterly_13f_compact_keeps_facts_and_partial_coverage():
    from app.ai.data_quality_contract import _semantic_payload_empty, _payload_semantic_quality, _canonical_coverage_status
    from app.ai.decision_envelope_v4 import _brief_capability_summary

    cap = "ownership.distribution"
    row = {"report_quarter": "2026Q1", "issuer_cik": "0000320193", "source_release_id": 2,
           "mapping_version": "openfigi.v3", "reported_long_shares": "9356512110"}
    payload = {"contract_version": "omi.sec.13f.v1", "quarters": [row], "status": "partial",
               "quality": {"facts_usable": True, "decision_usable": False},
               "coverage": {"missing_quarters": ["2026Q2", "2026Q3"]}}
    brief = _brief_capability_summary(cap, payload)
    assert brief["quarters"] == [row] and brief["coverage"] == payload["coverage"]
    assert not _semantic_payload_empty(cap, brief)
    assert _canonical_coverage_status(capability_id=cap, manifest_item={}, payload=brief,
                                     payload_included=True, continuity={}) == "partial"
    assert _payload_semantic_quality(cap, brief)["decision_usable"] is False
    assert _semantic_payload_empty(cap, {**brief, "quarters": []})
    assert _semantic_payload_empty(cap, {"distribution": []})


def test_us_gap_preflight_keeps_original_explicit_action_window():
    from app.ai.ask_execution import _check_freshness
    from app.ai.schemas import AiAskRequest

    request = AiAskRequest(question="AAPL company events", target={"type": "us_stock", "id": "AAPL", "market": "US"},
                           market_data_params={"trade_date": "2026-11-30"}, selection={
                               "include": ["corporate.actions"], "parameters": {"corporate.actions": {"years": 2}}})
    with patch("app.ai.agentic_tools.scan_us_stock_gaps", return_value={}) as scan:
        _check_freshness(None, request, "us_stock")
    assert scan.call_args.kwargs["requested_capabilities"] == ("corporate.actions",)
    assert scan.call_args.kwargs["requested_trade_date"] == "2026-11-30"
    assert scan.call_args.kwargs["corporate_action_params"]["years"] == 2


def test_quote_health_skips_intraday_bar_scans_and_preserves_quote_providers():
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import Session
    from app.db.models import Base
    from app.us_market.source_health import build_us_source_health

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    statements = []
    event.listen(engine, "before_cursor_execute", lambda _c, _s, sql, *args: statements.append(sql.lower()))
    with Session(engine) as db:
        evidence = build_us_source_health(db, symbol="AAPL", quote_prices_only=True)
    resources = {entry["resource"] for entry in evidence["entries"]}
    assert {"daily_price", "quote_snapshot"} <= resources
    assert not any("market_intraday_bar_lineage" in statement or " from us_sec_company_fact " in statement
                   for statement in statements)


def test_fact_health_uses_visible_period_and_preserves_unfiltered_count():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.db.models import Base, USSecCompanyFact
    from app.us_market.source_health import _sec_facts_entry

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    now = datetime(2026, 12, 2, tzinfo=timezone.utc)
    with Session(engine) as db:
        def add_fact(key, period_end):
            db.add(USSecCompanyFact(fact_key=key, cik="0000320193", symbol="AAPL", taxonomy="us-gaap",
                                    tag="Period", unit="USD", filed_date=date(2026, 11, 1), period_end_date=period_end))
            db.flush()
        add_fact("future", date(2199, 12, 31))
        empty = _sec_facts_entry(db, symbol=None, now=now)
        assert empty.row_count == 1 and not empty.ok and empty.latest_data_date is None
        add_fact("closed", date(2026, 9, 26))
        result = _sec_facts_entry(db, symbol=None, now=now)
        assert result.ok and result.latest_data_date == date(2026, 9, 26) and result.row_count == 2
