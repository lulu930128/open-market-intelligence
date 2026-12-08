"""Historical calendar parser, shared bootstrap and derived invalidation."""
from copy import deepcopy
from datetime import date, datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import importlib.util
import sys

import pytest

from app.market import exchange_calendar_cache as cache, exchange_calendar_refresh as refresh
from app.market.providers import twse


FIXTURES = Path(__file__).parent / "fixtures" / "tw_calendar_history"
NOW = datetime(2026, 11, 12, tzinfo=timezone.utc)


def schedule(year=2024):
    return json.loads((FIXTURES / f"{year}.json").read_text(encoding="utf-8"))


def news(year, titles=()):
    return {"stat": "ok", "fields": ["項次", "標題", "日期", "zhId", "enId"],
        "totalCount": max(1, len(titles)), "data": [
            [index, title, f"{year - 1911}年08月08日", "a" * 32, ""]
            for index, title in enumerate(titles or ["Other official news"], 1)]}


def response(url, content):
    return SimpleNamespace(url=url, content=content, raise_for_status=lambda: None)


def year_result(year):
    return {"source_url": f"https://www.twse.com.tw/calendar?year={year}",
        "holidays": {date(year, 1, 1): "New Year"},
        "emergency_holidays": {date(year, 8, 9): "Emergency closure"},
        "receipt": {"coverage_contract": twse.CALENDAR_YEAR_CONTRACT,
            "requested_year": year, "response_year": year, "schedule_complete": True,
            "content_sha256": "a" * 64, "emergency_content_sha256": "b" * 64,
            "request_count": 2}}


@pytest.fixture(autouse=True)
def clear_cache():
    cache.invalidate_exchange_calendar_cache()
    yield
    cache.invalidate_exchange_calendar_cache()


@pytest.mark.parametrize("year,count", [(2021, 24), (2022, 17), (2023, 23), (2024, 17)])
def test_official_rwd_fixtures_have_complete_year_and_settlement_days(year, count):
    holidays = twse.parse_twse_historical_holiday_schedule(schedule(year), year=year)
    assert len(holidays) == count
    data = schedule(year)["data"]
    for text, name, description in data:
        day = date.fromisoformat(text)
        if "開始交易" in name:
            assert day not in holidays
        if "最後交易" in name and "市場無交易" not in description:
            assert day not in holidays
    if year == 2021:
        assert date(2021, 2, 5) not in holidays
        assert "結算交割" in holidays[date(2021, 2, 8)]
        assert "結算交割" in holidays[date(2021, 2, 9)]
    if year == 2022:
        assert date(2022, 1, 26) not in holidays
        assert "結算交割" in holidays[date(2022, 1, 27)]


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(queryYear=2026), lambda d: d.update(date="20260101"),
    lambda d: d.update(title="115 年市場開休市日期"), lambda d: d.update(data=[], total=0),
    lambda d: d.update(fields=["行政機關辦公日曆表"]), lambda d: d.update(total=99),
    lambda d: d["data"][0].__setitem__(0, "2023-01-01"),
    lambda d: d["data"][0].__setitem__(0, "invalid"),
    lambda d: d["data"][0].__setitem__(1, ""),
    lambda d: d["data"].__setitem__(1, d["data"][0]),
    lambda d: d["data"].__setitem__(-1, ["2024-12-01", "unknown event", ""]),
])
def test_annual_wrong_year_format_empty_and_incomplete_never_verify(mutate):
    value = schedule()
    mutate(value)
    with pytest.raises(ValueError):
        twse.parse_twse_historical_holiday_schedule(value, year=2024)


@pytest.mark.parametrize("year,settlement,trading", [
    (2019, ["01-31", "02-01"], ["01-02", "01-30", "02-11"]),
    (2020, ["01-21", "01-22"], ["01-02", "01-20", "01-30"]),
])
def test_archives_require_original_bytes_and_keep_actual_trading_dates(year, settlement, trading):
    raw = (FIXTURES / ("2019.jpg" if year == 2019 else "2020.doc")).read_bytes()
    calls = []
    def request(url, **kwargs):
        calls.append(url)
        return response(url, json.dumps(news(year)).encode() if "newsList" in url else raw)
    result = twse.fetch_twse_calendar_year(year=year, request=request)
    assert len(calls) == 2 and result["receipt"]["content_sha256"] == sha256(raw).hexdigest()
    assert all("結算交割" in result["holidays"][date.fromisoformat(f"{year}-{day}")] for day in settlement)
    assert all(date.fromisoformat(f"{year}-{day}") not in result["holidays"] for day in trading)
    with pytest.raises(ValueError, match="CONTENT_CHANGED"):
        twse.fetch_twse_calendar_year(year=year, request=lambda url, **kw: response(url, raw + b"changed"))


def test_news_full_list_required_and_conditional_wording_is_not_negative_coverage():
    value = news(2019, ["臺灣證券交易所集中交易市場2019年8月9日休市一天"])
    assert date(2019, 8, 9) in twse.parse_twse_calendar_emergency_closures(value, year=2019)
    for changed in [
        {**value, "totalCount": 2}, {**value, "data": [], "totalCount": 0},
        news(2019, ["臺灣證券交易所集中交易市場可能休市"]),
        news(2019, ["臺灣證券交易所集中交易市場108年8月9日休市一天（更正）"]),
        news(2019, ["臺灣證券交易所集中交易市場109年8月9日休市一天"]),
    ]:
        with pytest.raises(ValueError):
            twse.parse_twse_calendar_emergency_closures(changed, year=2019)
    wrong = deepcopy(value)
    wrong["data"][0][2] = "109年08月08日"
    with pytest.raises(ValueError, match="YEAR_OR_ROW"):
        twse.parse_twse_calendar_emergency_closures(wrong, year=2019)


def test_source_redirect_and_pre_2019_special_opens_are_not_accepted():
    request = Mock()
    with pytest.raises(ValueError, match="SPECIAL_OPEN"):
        twse.fetch_twse_calendar_year(year=2013, request=request)
    request.assert_not_called()
    with pytest.raises(ValueError, match="SOURCE_REDIRECT"):
        twse.fetch_twse_calendar_year(year=2019,
            request=lambda url, **kw: response("https://example.test/government-calendar", b""))


def test_partial_years_resume_without_reacquiring_completed_years_or_changing_old_receipts(tmp_path):
    path = tmp_path / "calendar.json"
    calls = []
    def fetch(**kw):
        calls.append(kw["year"])
        if kw["year"] == 2020:
            raise TimeoutError("official source timeout")
        return year_result(kw["year"])
    first = refresh.initialize_taiwan_calendar_history(years=[2019, 2020, 2021], now=NOW,
        cache_path=path, fetch_year=fetch)
    assert first["status"] == "partial" and calls == [2019, 2020, 2021]
    before = deepcopy(cache.read_exchange_calendar_cache(path=path))
    retry = Mock(side_effect=lambda **kw: year_result(kw["year"]))
    second = refresh.initialize_taiwan_calendar_history(years=[2019, 2020, 2021], now=NOW,
        cache_path=path, fetch_year=retry)
    assert second["status"] == "ready" and retry.call_count == 1
    assert retry.call_args.kwargs["year"] == 2020
    after = cache.read_exchange_calendar_cache(path=path)
    assert after["markets"]["tw"]["year_receipts"]["2019"] == before["markets"]["tw"]["year_receipts"]["2019"]
    original = path.read_bytes()
    retry.reset_mock()
    third = refresh.initialize_taiwan_calendar_history(years=[2019, 2020, 2021], now=NOW,
        cache_path=path, fetch_year=retry)
    assert all(r["status"] == "reused" for r in third["results"].values())
    retry.assert_not_called()
    assert path.read_bytes() == original  # Even fetched_at/mtime need not change.


def test_current_refresh_preserves_other_markets_year_receipts_and_emergency_facts(tmp_path):
    path = tmp_path / "calendar.json"
    refresh.initialize_taiwan_calendar_history(years=[2019], now=NOW, cache_path=path,
        fetch_year=lambda **kw: year_result(2019))
    old = deepcopy(cache.read_exchange_calendar_cache(path=path)["markets"]["tw"]["year_receipts"]["2019"])
    for market, year in [("us", 2026), ("tw", 2026), ("tw", 2019)]:
        cache.write_exchange_calendar_refresh(updates={market: cache.CalendarCacheUpdate(
            provider="official", source="annual", source_url="https://www.twse.com.tw", fetched_at=NOW,
            holidays={date(year, 1, 1): "New Year"}, verified_years=frozenset({year}))},
            errors={}, attempted_at=NOW, path=path)
        if year == 2026:
            assert cache.read_exchange_calendar_cache(path=path)["markets"]["tw"]["year_receipts"]["2019"] == old
    assert "us" in cache.read_exchange_calendar_cache(path=path)["markets"]
    # The existing loaded schema-v1 reader only knows holidays. Initialization
    # can therefore be adopted through mtime without requiring a restart.
    assert cache.read_exchange_calendar_cache(path=path)["markets"]["tw"]["holidays"]["2019-08-09"] == "Emergency closure"
    assert cache.cached_market_holiday("tw", date(2019, 8, 9), path=path).name == "Emergency closure"
    stale = cache.market_calendar_cache_metadata("tw", year=2019,
        now=datetime(2027, 2, 1, tzinfo=timezone.utc), path=path)
    assert stale["calendar_cache_status"] == "stale"
    assert cache.cached_market_holiday("tw", date(2019, 1, 2), path=path).covered


def test_calendar_revision_invalidates_old_price_map_but_attempt_time_does_not(tmp_path, monkeypatch):
    from app.market import price_map_snapshot_repository as snapshots
    path = tmp_path / "calendar.json"
    monkeypatch.setattr(cache.settings, "market_calendar_cache_path", path)
    monkeypatch.setattr("app.market.tw_corporate_events.taiwan_corporate_event_semantic_revision", lambda **kw: "fixed")
    old_revision = snapshots.read_price_map_external_revision()
    refresh.initialize_taiwan_calendar_history(years=[2019], now=NOW, cache_path=path,
        fetch_year=lambda **kw: year_result(2019))
    new_revision = snapshots.read_price_map_external_revision()
    assert new_revision != old_revision
    row = SimpleNamespace(input_revision=1, parameter_revision="params", corporate_revision=old_revision,
        basis_date=date(2026, 11, 11), methodology_version=snapshots.METHODOLOGY_VERSION)
    assert not snapshots.snapshot_matches(row, input_revision=1, parameter_revision="params",
        corporate_revision=new_revision, basis_date=row.basis_date)
    cache.write_exchange_calendar_refresh(updates={}, errors={"tw": "timeout"}, attempted_at=NOW, path=path)
    assert snapshots.read_price_map_external_revision() == new_revision
    entry = cache.read_exchange_calendar_cache(path=path)["markets"]["tw"]
    later = datetime(2026, 11, 13, tzinfo=timezone.utc)
    cache.write_exchange_calendar_refresh(updates={"tw": cache.CalendarCacheUpdate(
        provider=entry["provider"], source=entry["source"], source_url=entry["source_url"],
        fetched_at=later, holidays={date(2019, 1, 1): "New Year"}, verified_years=frozenset({2019}))},
        errors={}, attempted_at=later, path=path)
    assert snapshots.read_price_map_external_revision() == new_revision


def test_permission_failure_stops_and_persistence_failure_is_never_reused(tmp_path, monkeypatch):
    request = Mock(side_effect=PermissionError("denied"))
    with pytest.raises(PermissionError):
        refresh.initialize_taiwan_calendar_history(years=[2019, 2020], now=NOW,
            cache_path=tmp_path / "calendar.json", fetch_year=request)
    assert request.call_count == 1
    monkeypatch.setattr(cache, "_atomic_write", Mock(side_effect=OSError("disk unavailable")))
    result = refresh.initialize_taiwan_calendar_history(years=[2019], now=NOW,
        cache_path=tmp_path / "calendar.json", fetch_year=lambda **kw: year_result(2019))
    assert result["status"] == "partial" and result["results"]["2019"]["status"] == "error"
    assert not (tmp_path / "calendar.json").exists()


def test_corrupted_year_cannot_suppress_repair_and_invalid_receipt_never_verifies(tmp_path):
    path = tmp_path / "calendar.json"
    refresh.initialize_taiwan_calendar_history(years=[2019], now=NOW, cache_path=path,
        fetch_year=lambda **kw: year_result(2019))
    value = json.loads(path.read_bytes())
    value["markets"]["tw"]["holidays"].clear()
    path.write_text(json.dumps(value), encoding="utf-8")
    cache.invalidate_exchange_calendar_cache()
    retry = Mock(side_effect=lambda **kw: year_result(kw["year"]))
    refresh.initialize_taiwan_calendar_history(years=[2019], now=NOW, cache_path=path, fetch_year=retry)
    retry.assert_called_once()
    invalid = year_result(2020)
    invalid["receipt"]["response_year"] = 2026
    result = refresh.initialize_taiwan_calendar_history(years=[2020], now=NOW, cache_path=path,
        fetch_year=lambda **kw: invalid)
    assert result["status"] == "partial"
    assert 2020 not in cache.read_exchange_calendar_cache(path=path)["markets"]["tw"]["verified_years"]


def test_calendar_and_true_ohlc_corporate_gaps_stay_independent():
    from app.jobs.tw_technical_input_readiness import (
        plan_taiwan_technical_evidence_requirements, plan_taiwan_technical_input_repairs)
    value = {"coverage_status": "partial", "history_coverage": {
        "calendar_unknown_day_count": 10, "calendar_unknown_years": [2024], "missing_trading_day_count": 0},
        "analysis_basis": {"status": "partial", "required_from": "2019-06-19"}}
    assert plan_taiwan_technical_input_repairs(value) == ()
    requirements = plan_taiwan_technical_evidence_requirements(value)
    assert {r["dataset"] for r in requirements} == {"exchange_calendar", "corporate_events"}
    assert all(r["automatic_execution"] is False for r in requirements)
    value["history_coverage"]["calendar_unknown_years"] = [2013, 2024]
    assert plan_taiwan_technical_evidence_requirements(value)[0]["reason"] == "HISTORICAL_CALENDAR_SPECIAL_OPEN_EVIDENCE_REQUIRED"
    value["history_coverage"]["missing_trading_day_count"] = 1
    assert plan_taiwan_technical_input_repairs(value) == ("daily_backfill",)


def test_new_bootstrap_old_scheduled_writer_old_reader_and_new_reuse(tmp_path):
    legacy_path = FIXTURES / "legacy_calendar_cache.py"
    assert sha256(legacy_path.read_bytes()).hexdigest() == "3d072d686405afa1d9797243b1a21b34a257ad12743a57097dc3afd9548143ed"
    spec = importlib.util.spec_from_file_location("legacy_calendar_cache_r1", legacy_path)
    legacy = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = legacy
    spec.loader.exec_module(legacy)
    path = tmp_path / "calendar.json"
    def acquire(**kw):
        value = year_result(kw["year"])
        if kw["year"] not in {2019, 2023, 2024}:
            value["emergency_holidays"] = {}
        return value
    refresh.initialize_taiwan_calendar_history(years=range(2019, 2025), now=NOW,
        cache_path=path, fetch_year=acquire)
    before = deepcopy(cache.read_exchange_calendar_cache(path=path)["markets"]["tw"])
    legacy.write_exchange_calendar_refresh(updates={"tw": legacy.CalendarCacheUpdate(
        provider="twse_openapi", source="current year schedule", source_url="https://www.twse.com.tw/2026",
        fetched_at=NOW, holidays={date(2026, 1, 1): "New Year"}, verified_years=frozenset({2026}))},
        errors={}, attempted_at=NOW, path=path)
    after = cache.read_exchange_calendar_cache(path=path)["markets"]["tw"]
    assert "emergency_holidays" not in after  # Exercise the real old writer.
    for year in range(2019, 2025):
        assert after["year_receipts"][str(year)] == before["year_receipts"][str(year)]
        assert cache.calendar_year_content_revision(after, year) == cache.calendar_year_content_revision(before, year)
    for year in [2019, 2023, 2024]:
        assert legacy.cached_market_holiday("tw", date(year, 8, 9), path=path).name == "Emergency closure"
        assert after["year_receipts"][str(year)]["emergency_holidays"][f"{year}-08-09"] == "Emergency closure"
    fetch = Mock(side_effect=acquire)
    value = refresh.initialize_taiwan_calendar_history(years=range(2019, 2025), now=NOW,
        cache_path=path, fetch_year=fetch)
    assert all(row["status"] == "reused" for row in value["results"].values())
    fetch.assert_not_called()
    damaged = json.loads(path.read_bytes())
    damaged["markets"]["tw"]["holidays"].pop("2019-08-09")
    path.write_text(json.dumps(damaged), encoding="utf-8")
    cache.invalidate_exchange_calendar_cache()
    refresh.initialize_taiwan_calendar_history(years=range(2019, 2025), now=NOW,
        cache_path=path, fetch_year=fetch)
    assert [call.kwargs["year"] for call in fetch.call_args_list] == [2019]
    assert cache.cached_market_holiday("tw", date(2019, 8, 9), path=path).name == "Emergency closure"


@pytest.mark.parametrize("year,opens,settlement", [
    (2012, ["02-04", "03-03", "12-22"], "01-19"),
    (2015, [], "02-16"),
    (2016, ["01-30", "06-04", "09-10"], "02-04"),
    (2018, ["03-31", "12-22"], "02-13"),
])
def test_reviewed_archive_decoder_keeps_special_saturday_and_source_identity(monkeypatch, year, opens, settlement):
    # The real PDF bytes/hashes are independently replayed in the task evidence.
    # This offline fixture isolates dispatch/classification from document IO.
    raw = b"reviewed annual table fixture"
    archive = {**twse.HOLIDAY_SCHEDULE_ARCHIVES[year], "sha256": sha256(raw).hexdigest()}
    monkeypatch.setitem(twse.HOLIDAY_SCHEDULE_ARCHIVES, year, archive)
    def acquire(url, **kw):
        notices = news(year,[f"證券市場於{year-1911}年{int(day[:2])}月{int(day[3:])}日(星期六)補行交易" for day in opens])
        return response(url, json.dumps(notices).encode() if "newsList" in url else raw)
    value = twse.fetch_twse_calendar_year(year=year, request=acquire)
    assert set(value["special_opens"]) == {date.fromisoformat(f"{year}-{day}") for day in opens}
    assert "結算交割" in value["holidays"][date.fromisoformat(f"{year}-{settlement}")]
    assert value["receipt"]["special_open_complete"] is True
    if year != 2018:
        assert value["provider"]==value["receipt"]["schedule_provider"]=="twsa_publication"
        assert value["receipt"]["emergency_provider"]=="twse_rwd"
        assert "TWSA republication" in value["source"] or "TWSA 2015-12" in value["source"]
        assert "www.twsa.org.tw" in value["source_url"]
    if year==2018:
        assert date(2018,12,31) in value["holidays"]
        assert date(2018,2,12) not in value["holidays"]
    with pytest.raises(ValueError,match="CONTENT_CHANGED"):
        twse.fetch_twse_calendar_year(year=year,request=lambda url,**kw:response(url,raw+b"tampered"))


@pytest.mark.parametrize("year,title,expected", [
    (2012,"台灣證券交易所集中交易市場2012/8/2休市一天", "2012-08-02"),
    (2013,"台灣證券交易所集中交易市場102年8月21日休市一天", "2013-08-21"),
    (2015,"臺灣證券交易所集中交易市場2015/09/29休市一天", "2015-09-29"),
    (2016,"臺灣證券交易所集中交易市場 105年7月8日休市一天.", "2016-07-08"),
])
def test_old_official_full_market_emergency_wording_is_exact(year,title,expected):
    assert date.fromisoformat(expected) in twse.parse_twse_calendar_emergency_closures(news(year,[title]),year=year)
    with pytest.raises(ValueError):
        twse.parse_twse_calendar_emergency_closures(news(year,[title+"如達標準"]),year=year)


def test_special_open_survives_old_writer_and_corruption_still_reacquires(tmp_path,monkeypatch):
    from app.market import trading_calendar
    spec=importlib.util.spec_from_file_location("legacy_special_open",FIXTURES/"legacy_calendar_cache.py")
    legacy=importlib.util.module_from_spec(spec)
    sys.modules[spec.name]=legacy
    spec.loader.exec_module(legacy)
    path=tmp_path/"calendar.json"
    monkeypatch.setattr(cache.settings,"market_calendar_cache_path",path)
    def acquire(**kw):
        value=year_result(kw["year"])
        value.update(special_opens={date(2018,3,31):"Official Saturday"},emergency_holidays={})
        value["receipt"]["special_open_complete"]=True
        return value
    refresh.initialize_taiwan_calendar_history(years=[2018],now=NOW,cache_path=path,fetch_year=acquire)
    before=cache.read_exchange_calendar_cache(path=path)["markets"]["tw"]
    assert trading_calendar.is_taiwan_trading_day(date(2018,3,31))
    assert not trading_calendar.is_taiwan_trading_day(date(2018,4,7))
    legacy.write_exchange_calendar_refresh(updates={"tw":legacy.CalendarCacheUpdate(provider="old",source="old",
        source_url="https://www.twse.com.tw",fetched_at=NOW,holidays={date(2026,1,1):"New Year"},verified_years=frozenset({2026}))},
        errors={},attempted_at=NOW,path=path)
    after=cache.read_exchange_calendar_cache(path=path)["markets"]["tw"]
    assert "special_opens" not in after
    assert cache.calendar_year_content_revision(after,2018)==cache.calendar_year_content_revision(before,2018)
    assert trading_calendar.is_taiwan_trading_day(date(2018,3,31))
    request=Mock(side_effect=acquire)
    refresh.initialize_taiwan_calendar_history(years=[2018],now=NOW,cache_path=path,fetch_year=request)
    request.assert_not_called()
    payload=json.loads(path.read_bytes())
    payload["markets"]["tw"]["year_receipts"]["2018"]["special_opens"].clear()
    path.write_text(json.dumps(payload),encoding="utf-8")
    cache.invalidate_exchange_calendar_cache()
    refresh.initialize_taiwan_calendar_history(years=[2018],now=NOW,cache_path=path,fetch_year=request)
    request.assert_called_once()


def test_2017_fact_book_requires_both_publications_and_all_special_notices(tmp_path, monkeypatch):
    publication, counts = b"official daily table fixture", b"official monthly totals fixture"
    archive = {**twse.HOLIDAY_SCHEDULE_ARCHIVES[2017], "sha256": sha256(publication).hexdigest(),
               "trading_day_counts_sha256": sha256(counts).hexdigest()}
    monkeypatch.setitem(twse.HOLIDAY_SCHEDULE_ARCHIVES, 2017, archive)
    noticed = ["證券市場於106年2月18日(星期六)補行交易", "證券市場於106年6月3日(星期六)補行交易",
               "證券市場於106年9月30日(星期六)補行交易"]
    bodies = {archive["url"]: publication, archive["trading_day_counts_url"]: counts}
    def acquire(url, **_):
        return response(url, bodies[url] if url in bodies else json.dumps(news(2017, noticed)).encode())
    def original_owner(**kwargs):
        return twse.fetch_twse_calendar_year(**kwargs, request=acquire)
    path = tmp_path / "year.json"
    def initialize():
        return refresh.initialize_taiwan_calendar_history(years=[2017], now=NOW, fetch_year=original_owner,
                                                          cache_path=path)["results"]["2017"]

    bodies[archive["trading_day_counts_url"]] += b"changed"
    assert initialize()["error_message"] == "TWSE_CALENDAR_TRADING_DAY_COUNTS_CONTENT_CHANGED"
    assert not cache.cached_market_holiday("tw", date(2017, 1, 25), path=path).covered
    bodies[archive["trading_day_counts_url"]] = counts
    last_notice = noticed.pop()
    assert initialize()["error_message"] == "TWSE_CALENDAR_SPECIAL_OPEN_EVIDENCE_MISMATCH"
    noticed.append(last_notice)
    accepted = initialize()
    assert accepted["request_count"] == 3
    assert accepted["receipt"]["trading_day_counts_sha256"] == archive["trading_day_counts_sha256"]
    assert cache.cached_market_holiday("tw", date(2017, 1, 25), path=path).name == "市場休市"
    assert cache.cached_market_holiday("tw", date(2017, 1, 24), path=path).name is None
    assert cache.cached_market_special_open("tw", date(2017, 9, 30), path=path)
    assert initialize()["request_count"] == 0


def test_old_year_requires_explicit_complete_session_evidence(tmp_path):
    result=refresh.initialize_taiwan_calendar_history(years=[2018],now=NOW,cache_path=tmp_path/"calendar.json",
        fetch_year=lambda **kw:year_result(2018))
    assert result["status"]=="partial"
    assert not cache.cached_market_holiday("tw",date(2018,1,1),path=tmp_path/"calendar.json").covered


def test_special_open_does_not_use_workday_or_conditional_notice():
    assert twse._calendar_special_open_notices(news(2018,["政府機關3月31日補行上班"]),year=2018)=={}
    for title in ["證券市場107年3月31日(星期六)可能補行交易", "證券市場108年3月30日(星期六)補行交易",
                  "證券市場107年3月31日(星期六)補行交易（附條件）"]:
        with pytest.raises(ValueError):
            twse._calendar_special_open_notices(news(2018,[title]),year=2018)
