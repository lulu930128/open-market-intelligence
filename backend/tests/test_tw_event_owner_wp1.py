from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from types import SimpleNamespace

import pytest

from app.config import settings
from app.market import tw_corporate_events as owner
from app.market.providers import tw_corporate_events as reports
from app.market.providers import tw_trading_status as notices
from app.market.tw_bar_service import TaiwanBarService
from app.market.tw_daily_day_state import TaiwanDailyState
from app.market_data.contracts import InstrumentKey
from test_tw_analysis_price_basis import bar, raw_template
from test_tw_daily_candidate_repository import db, _source_and_raw


CHECK = datetime(2025, 12, 1, tzinfo=timezone.utc)
KEY = "twse_instrument_history"
START, EVENT, END = date(2025, 8, 13), date(2025, 8, 25), date(2025, 8, 26)
ENGLISH = ("To exchange replacement shares due to a change of par value, YAGEO CORPORATION (code:2327). "
           "Trading of the old stocks will be suspended during the period of August 14, 2025 to August 22, 2025. "
           "The new shares will be listed and available for exchange on August 25, 2025.")


def _response(url, body):
    raw = json.dumps(body, ensure_ascii=False)
    return SimpleNamespace(url=url, text=raw, content=raw.encode(),
                           json=lambda: body, raise_for_status=lambda: None)


def _stock(symbol="3711"):
    return InstrumentKey(market="TW", venue="TWSE", symbol=symbol, instrument_type="stock")


def _save(path, batch, *, at=CHECK, key=KEY, **extra):
    return owner._write_refresh(updates={key: {**batch, **extra}}, errors={}, attempted_at=at, path=path)


def _reference(family, first, last, rows=(), *, at=CHECK):
    lo, hi = first.strftime("%Y%m%d"), last.strftime("%Y%m%d")
    url, _ = reports.PRICE_REFERENCE_REPORTS["TWSE", family]
    raw = json.dumps({"stat": "OK", "fields": ["恢復買賣日期", "股票代號", "停止買賣前收盤價格", "恢復買賣參考價"],
        "data": list(rows), "strDate": lo, "endDate": hi, "params": {"startDate": lo, "endDate": hi}}, ensure_ascii=False)
    return reports.parse_price_reference_history(venue="TWSE", family=family, date_from=first, date_to=last,
        raw=raw, url=f"{url}?startDate={lo}&endDate={hi}&response=json", fetched_at=at)


def _cash_response(first, last, rows):
    fields = ["資料日期", "股票代號", "股票名稱", "除權息前收盤價", "除權息參考價", "權值+息值", "權/息"]
    return _response(reports.TWSE_EX_DIVIDEND_HISTORY_URL,
        {"stat": "OK", "title": "除權除息計算結果表", "data": rows, "fields": fields,
         "strDate": first.strftime("%Y%m%d"), "endDate": last.strftime("%Y%m%d")})


def _cash_write(monkeypatch, path, first, last, rows):
    response = _cash_response(first, last, rows)
    monkeypatch.setattr(reports, "get", lambda *a, **k: response)
    entries = reports.fetch_twse_ex_dividend_history(date_from=first, date_to=last)
    _save(path, {"entries": entries, "raw_receipts": [entries.raw_receipt], "coverage_start": first,
                 "coverage_end": last}, at=datetime.now(timezone.utc), key="twse_ex_dividend_history",
          merge_entries=True)


TWSE_EMPTY_EX_DIVIDEND = '{"stat":"很抱歉，沒有符合條件的資料!"}'


def test_twse_stat_only_empty_annual_writer_cache_and_pit(monkeypatch, tmp_path):
    first, last = date(2024, 1, 1), date(2024, 1, 2)
    at = datetime(2024, 1, 3, 1, tzinfo=timezone.utc)
    key = "twse_ex_dividend_history"
    path = tmp_path / "events.json"
    calls = []

    class ReceiptClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz)

    def get(url, *, params, **kwargs):
        from urllib.parse import urlencode
        calls.append(params)
        return SimpleNamespace(url=f"{url}?{urlencode(params)}", text=TWSE_EMPTY_EX_DIVIDEND,
            json=lambda: json.loads(TWSE_EMPTY_EX_DIVIDEND), raise_for_status=lambda: None)

    monkeypatch.setattr(reports, "datetime", ReceiptClock)
    monkeypatch.setattr(reports, "get", get)
    args = dict(provider=key, report_window=(first.year, last), force=False, cache_path=path)
    fetched = owner.backfill_taiwan_corporate_event_history(now=at, **args)["results"][key]
    assert fetched["status"] == "success" and fetched["request_count"] == 1
    stored = owner.read_taiwan_corporate_event_cache(path=path)["providers"][key]
    raw, = stored["raw_receipts"]
    assert raw["raw_text"] == TWSE_EMPTY_EX_DIVIDEND and raw["fetched_at"] == at.isoformat()
    assert raw["content_hash"] == "2bc084ac1baf83d0dcbfd05912fa194882fa4364bf03d32dfbf56a0bcd3f9098"
    reused = owner.backfill_taiwan_corporate_event_history(now=at + timedelta(minutes=1), **args)["results"][key]
    assert reused["status"] == "skipped" and reused["request_count"] == 0 and len(calls) == 1
    assert owner.read_taiwan_corporate_event_cache(path=path)["providers"][key]["receipt_checks"] == stored["receipt_checks"]

    def coverage(cutoff):
        result = owner.taiwan_analysis_event_history(
            instrument=_stock(), start=first, anchor=last, available_at=cutoff, cache_path=path)
        assert not result["results"]
        return result["family_coverage"]["ex_dividend"]["status"]

    assert coverage(at - timedelta(microseconds=1)) == "missing"
    assert coverage(at) == "complete"
    # A historic replay must qualify the requested bound against original acquisition,
    # even when an older writer recorded this receipt as incomplete.
    raw["complete"] = False
    proof = raw.pop("scope_proof")
    payload = {"schema_version": owner.CACHE_SCHEMA_VERSION, "providers": {key: stored}}
    path.write_text(json.dumps(payload), encoding="utf-8")
    owner.invalidate_taiwan_corporate_event_cache()
    assert coverage(at) == "complete"
    assert owner.backfill_taiwan_corporate_event_history(now=at + timedelta(minutes=2), **args)["results"][key]["request_count"] == 0
    raw["complete"] = True
    raw["scope_proof"] = proof
    raw["fetched_at"] = datetime(2024, 1, 2, 8, tzinfo=timezone.utc).isoformat()
    path.write_text(json.dumps(payload), encoding="utf-8")
    owner.invalidate_taiwan_corporate_event_cache()
    assert coverage(at + timedelta(days=30)) == "missing"


@pytest.mark.parametrize("defect", ["wrong_scope", "wrong_endpoint", "before_archive", "future_at_fetch",
                                    "inverted_range", "malformed", "official_invalid_date"])
def test_twse_stat_only_empty_rejects_unverified_scope(monkeypatch, defect):
    first = last = date(2024, 1, 2)
    payload = json.loads(TWSE_EMPTY_EX_DIVIDEND)
    url = reports.TWSE_EX_DIVIDEND_HISTORY_URL
    if defect == "before_archive":
        first = last = date(2003, 5, 4)
    elif defect == "future_at_fetch":
        first = last = datetime.now(reports.ZoneInfo("Asia/Taipei")).date() + timedelta(days=1)
    elif defect == "inverted_range":
        first = last + timedelta(days=1)
    elif defect == "wrong_endpoint":
        url = url.replace("TWT49U", "TWT48U")
    elif defect == "malformed":
        payload["error"] = "provider returned a partial response"
    elif defect == "official_invalid_date":
        payload["stat"] = "查詢開始日期小於92年5月5日，請重新查詢!"
    lo, hi = first.strftime("%Y%m%d"), last.strftime("%Y%m%d")
    if defect == "wrong_scope":
        hi = "20240103"
    response = _response(f"{url}?startDate={lo}&endDate={hi}&response=json", payload)
    monkeypatch.setattr(reports, "get", lambda *args, **kwargs: response)
    with pytest.raises(ValueError, match="invalid payload|SCOPE_UNCONFIRMED"):
        reports.fetch_twse_ex_dividend_history(date_from=first, date_to=last)


def _notice(text, symbol, *, first=START, last=END, at=CHECK, numbers=None):
    subjects = text if isinstance(text, list) else [text]
    fields = ["Subject", "Reference No."] if numbers else ["Subject"]
    rows = list(zip(subjects, numbers, strict=True)) if numbers else [[s] for s in subjects]
    raw = json.dumps({"stat": "ok", "fields": fields, "data": rows, "total": len(subjects)})
    digest = sha256(raw.encode()).hexdigest()
    receipt = {"receipt_id": "tw.instrument_event:" + digest, "content_hash": digest, "raw_text": raw,
               "url": notices.TWSE_ANNOUNCEMENTS_REPORT, "fetched_at": at.isoformat()}
    return notices.parse_taiwan_instrument_event_receipt(instrument=_stock(symbol), start_date=first, end_date=last,
        receipt=receipt, request_count=1)


def _bars(template, symbol, *pairs):
    return tuple(bar(template.model_copy(update={"instrument": _stock(symbol)}), day, price) for day, price in pairs)


def test_semantic_revision_reuses_projection_and_invalidates_on_official_correction(monkeypatch, tmp_path):
    path = tmp_path / "events.json"
    first = _notice(ENGLISH, "2327", numbers=["1140014444"])
    _save(path, first, merge_instrument_evidence=True)
    qualified = owner._qualified_instrument_item
    calls = []

    def count(*args, **kwargs):
        calls.append(kwargs["cutoff"])
        return qualified(*args, **kwargs)

    monkeypatch.setattr(owner, "_qualified_instrument_item", count)
    initial = owner.taiwan_corporate_event_semantic_revision(cache_path=path, available_at=CHECK)
    cold_count = len(calls)
    assert cold_count > 0
    later = CHECK + timedelta(minutes=1)
    assert owner.taiwan_corporate_event_semantic_revision(cache_path=path, available_at=later) == initial
    assert len(calls) == cold_count

    corrected = _notice(ENGLISH.replace("August 22, 2025", "August 21, 2025"), "2327",
                        numbers=["1140014444"], at=later)
    _save(path, corrected, at=later, merge_instrument_evidence=True)
    revised = owner.taiwan_corporate_event_semantic_revision(cache_path=path, available_at=later)
    assert revised != initial and len(calls) > cold_count
    owner.invalidate_taiwan_corporate_event_cache()
    assert owner.taiwan_corporate_event_semantic_revision(cache_path=path, available_at=later) == revised


def test_staging_keeps_last_commit_readable_until_atomic_replace(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    path = tmp_path / "events.json"
    write = owner._write_refresh
    prior = write(updates={}, errors={}, attempted_at=CHECK, path=path)
    staged, finish = Event(), Event()
    dump = json.dump

    def pause(*args, **kwargs):
        result = dump(*args, **kwargs)
        staged.set()
        assert finish.wait(10)
        return result

    monkeypatch.setattr(owner.json, "dump", pause)
    with ThreadPoolExecutor(2) as pool:
        writer = pool.submit(write, updates={}, errors={}, attempted_at=CHECK + timedelta(minutes=1), path=path)
        try:
            assert staged.wait(5)
            reader = pool.submit(owner.read_taiwan_corporate_event_cache, path=path)
            assert reader.result(timeout=2) == prior
            assert json.loads(path.read_bytes()) == prior
            competing = owner.ProcessFileLock(path.with_suffix(".json.lock"))
            assert not competing.acquire()
        finally:
            finish.set()
        updated = writer.result()
    assert updated["updated_at"] != prior["updated_at"]
    assert owner.read_taiwan_corporate_event_cache(path=path) == updated


def test_concurrent_identical_revision_misses_share_projection(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, RLock

    path = tmp_path / "events.json"
    _save(path, _notice(ENGLISH, "2327", numbers=["1140014444"]), merge_instrument_evidence=True)
    owner.invalidate_taiwan_corporate_event_cache()
    owner.read_taiwan_corporate_event_cache(path=path)
    entered, waiting = Event(), Event()
    project = owner._project_semantic_revision
    calls = []

    class ObservedLock:
        def __init__(self):
            self.lock = RLock()

        def __enter__(self):
            if entered.is_set():
                waiting.set()
            self.lock.acquire()

        def __exit__(self, *args):
            self.lock.release()

    def measured(*args):
        calls.append(1)
        entered.set()
        assert waiting.wait(5)
        return project(*args)

    monkeypatch.setattr(owner, "RLock", ObservedLock)
    monkeypatch.setattr(owner, "_project_semantic_revision", measured)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(owner.taiwan_corporate_event_semantic_revision, cache_path=path, available_at=CHECK)
        assert entered.wait(5)
        second = pool.submit(owner.taiwan_corporate_event_semantic_revision, cache_path=path, available_at=CHECK)
        assert first.result() == second.result()
    assert len(calls) == 1 and not owner._PROJECTING


def test_semantic_revision_exact_pit_and_stale_boundaries_without_snapshot_change(monkeypatch, tmp_path):
    path = tmp_path / "events.json"
    monkeypatch.setattr(settings, "tw_corporate_event_history_refresh_days", 7)
    receipt_at = CHECK + timedelta(minutes=1)
    selected_at = CHECK + timedelta(minutes=2)
    notice = _notice(ENGLISH, "2327", at=receipt_at)
    notice["entries"][0]["selected_at"] = selected_at.isoformat()
    _save(path, notice, at=receipt_at, merge_instrument_evidence=True)
    _save(path, {"entries": [], "coverage_start": date(CHECK.year, 1, 1), "coverage_end": CHECK.date(),
                 "coverage_years": [CHECK.year]}, key="twse_ex_dividend_history")

    def revision(at, event_types=None):
        return owner.taiwan_corporate_event_semantic_revision(
            cache_path=path, available_at=at, event_types=event_types)

    last_current = CHECK + timedelta(days=14, microseconds=999_999)
    cutoffs = [CHECK - timedelta(microseconds=1), CHECK, receipt_at - timedelta(microseconds=1),
               receipt_at, selected_at - timedelta(microseconds=1), selected_at,
               last_current, last_current + timedelta(microseconds=1)]
    hashes = [revision(at) for at in cutoffs]
    assert hashes[0] != hashes[1]  # Archive receipt becomes visible.
    assert hashes[2] != hashes[3]  # Announcement Raw becomes visible.
    assert hashes[4] != hashes[5]  # Selected revision becomes visible.
    assert hashes[6] != hashes[7]  # Preserve the existing whole-second stale calculation.
    assert [revision(at) for at in reversed(cutoffs)] == hashes[::-1]
    scope = {"suspension"}
    assert revision(last_current, scope) == revision(cutoffs[-1], scope)
    assert revision(cutoffs[-1]) == hashes[-1]
    monkeypatch.setattr(settings, "tw_corporate_event_history_refresh_days", 1)
    assert revision(last_current) == hashes[7]


def test_reference_report_windows_reach_analysis_reader(monkeypatch, tmp_path):
    start = date(2025, 11, 6)
    end = date(2025, 11, 28)
    first, last = start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
    path = tmp_path / "events.json"
    for family in ("capital_reduction", "par_change"):
        url, _ = reports.PRICE_REFERENCE_REPORTS["TWSE", family]
        body = {"stat": "ok", "fields": ["恢復買賣日期", "股票代號", "停止買賣前收盤價格", "恢復買賣參考價"],
                "data": [], "strDate": first, "endDate": last,
                "params": {"startDate": first, "endDate": last}}
        monkeypatch.setattr(reports, "get", lambda *args, **kwargs: _response(url, body))
        batch = reports.fetch_price_reference_history(venue="TWSE", family=family, date_from=start,
                                                         date_to=end, timeout_seconds=8)
        owner._write_refresh(updates={"twse_instrument_history": {**batch, "merge_instrument_evidence": True}},
                             errors={}, attempted_at=datetime.now(timezone.utc), path=path)
    history = owner.taiwan_analysis_event_history(instrument=_stock(), start=start, anchor=end,
                                                   available_at=datetime.now(timezone.utc), cache_path=path)
    assert history["missing_price_basis_event_types"] == []
    assert set(history["checked_reference_report_types"]) == {"capital_reduction", "par_change"}


@pytest.mark.parametrize("label,expected", [("除息", "ready"), ("除權", "partial")])
def test_real_actual_dividend_supersedes_only_matching_forecast(
        monkeypatch, tmp_path, raw_template, label, expected):
    first, ex, last = date(2026, 7, 2), date(2026, 7, 3), date(2026, 7, 6)
    path = tmp_path / "event-replay.json"
    monkeypatch.setattr(settings, "tw_corporate_event_cache_path", path)
    _cash_write(monkeypatch, path, first, last,
        [["115年07月03日", "3711", "日月光投控", "727.00", "720.41", "6.584838", "息"]])
    for family in ("capital_reduction", "par_change"):
        _save(path, _reference(family, first, last), merge_instrument_evidence=True)
    forecast = reports.parse_twse_ex_dividends([
        {"Code": "3711", "Name": "日月光投控", "Date": "20260703", "Exdividend": label, "CashDividend": "6.584838"}])
    _save(path, {"entries": forecast}, key="twse_ex_dividend", at=datetime.now(timezone.utc))
    bars = _bars(raw_template, "3711", (first, "727"), (ex, "720"), (last, "721"))
    adjusted, basis = TaiwanBarService(None).analysis_daily_prices(bars, anchor=last, requested_at=datetime.now(timezone.utc))
    assert basis["status"] == expected
    if label == "除息":
        assert Decimal(basis["event_factors"][0]["reference_price"]) == Decimal("720.41")
        assert adjusted[0].close_price == Decimal("720.41")
    else:
        assert any(i["input"] == "event_adjustment_inputs" for i in basis["unresolved_events"])
        assert adjusted == bars


@pytest.mark.parametrize("cash,ready", [("5", True), ("--", False)])
def test_cash_terms_without_pair_use_canonical_preclose_over_forecast(
        monkeypatch, tmp_path, raw_template, cash, ready):
    first, ex, last = date(2026, 7, 2), date(2026, 7, 3), date(2026, 7, 6)
    path = tmp_path / "events.json"
    monkeypatch.setattr(settings, "tw_corporate_event_cache_path", path)
    _cash_write(monkeypatch, path, first, last, [["115年07月03日", "3711", "日月光投控", "--", "--", cash, "息"]])
    forecast = reports.parse_twse_ex_dividends(
        [{"Code": "3711", "Date": "20260703", "Exdividend": "除息", "CashDividend": "4.9"}])
    _save(path, {"entries": forecast}, key="twse_ex_dividend", at=datetime.now(timezone.utc))
    for family in ("capital_reduction", "par_change"):
        _save(path, _reference(family, first, last), merge_instrument_evidence=True)
    bars = _bars(raw_template, "3711", (first, "100"), (ex, "95"), (last, "99"))
    values, basis = TaiwanBarService(None).analysis_daily_prices(bars, anchor=last, requested_at=datetime.now(timezone.utc))
    assert (basis["status"] == "ready") is ready
    if ready:
        assert values[0].close_price == 95
        assert Decimal(basis["event_factors"][0]["factor"]) == Decimal("0.95")
    else:
        assert any(i["reason"] == "EVENT_ADJUSTMENT_INPUTS_MISSING" for i in basis["unresolved_events"])
        assert not basis["event_factors"]


def test_broken_unregistered_event_remains_scoped(monkeypatch, tmp_path, raw_template):
    path = tmp_path / "events.json"
    _cash_write(monkeypatch, path, START, END, [])
    for family in ("capital_reduction", "par_change"):
        _save(path, _reference(family, START, END), merge_instrument_evidence=True)
    batch = _notice(ENGLISH.replace("change of par value", "unit conversion"), "2327")
    _save(path, batch, merge_instrument_evidence=True)
    payload = owner.read_taiwan_corporate_event_cache(path=path)
    value = next(item for item in payload["providers"][KEY]["entries"] if item["event_type"] == "price_basis_change")
    assert value["subtype"] == "unit_conversion"
    value["lineage"]["fetched_at"] = (CHECK - timedelta(days=1)).isoformat()  # Legacy damage.
    path.write_text(json.dumps(payload), encoding="utf-8")
    owner.invalidate_taiwan_corporate_event_cache()
    def history(symbol, anchor):
        return owner.taiwan_analysis_event_history(instrument=_stock(symbol), start=START, anchor=anchor,
            available_at=datetime.now(timezone.utc), cache_path=path)
    result = history("2327", END)
    assert all(item["status"] == "complete" for item in result["family_coverage"].values())
    assert result["unresolved_events"][0]["family"] == "unit_conversion"
    assert result["unresolved_events"][0]["event_type"] == "price_basis_change"
    assert result["unresolved_events"][0]["operation"] == "instrument_event_refresh"
    series = _bars(raw_template, "2327", (START, "100"), (EVENT, "50"), (END, "49"))
    assert owner.adjust_taiwan_daily_analysis_prices(series, history=result, anchor=END)[1]["status"] == "partial"
    assert not history("3711", END)["unresolved_events"]
    assert not history("2327", EVENT - timedelta(days=1))["unresolved_events"]


def test_same_scoped_parser_limit_has_stable_fingerprint(tmp_path):
    path = tmp_path / "events.json"
    bad = ENGLISH + " Correction."
    before = _notice(bad, "2327")
    after = _notice([bad, "Different unrelated market announcement"], "2327", at=CHECK + timedelta(days=1))
    assert before["scoped_issues"][0]["observed_at"] != after["scoped_issues"][0]["observed_at"]
    _save(path, before, merge_instrument_evidence=True)
    def read(at):
        return owner.taiwan_analysis_event_history(instrument=_stock("2327"), start=START, anchor=END,
                                                    available_at=at, cache_path=path)
    original = read(CHECK)
    _save(path, after, merge_instrument_evidence=True)
    assert read(CHECK - timedelta(seconds=1))["unresolved_events"] == []
    assert original["unresolved_events"]
    assert original["dependency_fingerprint"] == read(CHECK + timedelta(days=1))["dependency_fingerprint"]
    fresh_path = tmp_path / "fresh.json"
    _save(fresh_path, after, merge_instrument_evidence=True)
    fresh = owner.taiwan_analysis_event_history(instrument=_stock("2327"), start=START, anchor=END,
        available_at=CHECK + timedelta(days=1), cache_path=fresh_path)
    assert fresh["unresolved_events"][0]["observed_at"] != original["unresolved_events"][0]["observed_at"]
    assert fresh["dependency_fingerprint"] == original["dependency_fingerprint"]


def test_successful_same_raw_recheck_resolves_limitation_at_check_time(tmp_path):
    path = tmp_path / "events.json"
    t0, t1, t2 = (CHECK + timedelta(days=offset) for offset in range(3))
    original = _notice(ENGLISH, "2327", numbers=["1140014444"], at=t0)
    correction = _notice(ENGLISH + " Correction.", "2327", numbers=["1140014444"], at=t1)
    rechecked = _notice(ENGLISH, "2327", numbers=["1140014444"], at=t2)
    for at, value in ((t0, original), (t1, correction)):
        _save(path, value, at=at, merge_instrument_evidence=True)
    cache_hit = t1 + timedelta(minutes=1)
    replay_only = _notice(ENGLISH, "2327", numbers=["1140014444"], at=t0)
    _save(path, replay_only, at=cache_hit, merge_instrument_evidence=True, acquisition_reused=True)
    _save(path, rechecked, at=t2, merge_instrument_evidence=True)
    raw = original["raw_receipts"][0]
    stored = owner.read_taiwan_corporate_event_cache(path=path)["providers"][KEY]
    assert next(item for item in stored["raw_receipts"] if item["receipt_id"] == raw["receipt_id"]) == raw
    assert stored["receipt_checks"][raw["receipt_id"]] == t2.isoformat()
    assert all(item["lineage"]["fetched_at"] == t0.isoformat() for item in stored["entries"])
    def blockers(at):
        return owner.taiwan_analysis_event_history(instrument=_stock("2327"), start=START, anchor=END,
                                                  available_at=at, cache_path=path)["unresolved_events"]
    assert not blockers(t0)
    assert blockers(t1)[0]["reason"] == "HISTORICAL_STATUS_EXPLICIT_INTERVAL_REQUIRED"
    assert blockers(cache_hit)
    assert not blockers(t2)


@pytest.mark.parametrize("revision", ["valid_pair", "unlinked_correction", "linked_correction"])
def test_separate_halt_and_resume_with_and_without_linked_correction(tmp_path, revision):
    halt = ("Trading of the listed common stocks of YAGEO CORPORATION (Code:2327) and the listed call (put) warrants "
            "using the common stocks as underlying securities will be halted with effect from August 14, 2025.")
    resume = ("Trading of the listed common stocks of YAGEO CORPORATION (Code:2327) and the listed call (put) warrants "
              "underlying the company will be resumed starting from August 25, 2025.")
    original = [halt, resume]
    paths = ["114000001", "114000004"]
    if revision != "valid_pair":
        original.append("Correction: " + halt.replace("August 14", "August 18"))
        paths.append(paths[0] if revision == "linked_correction" else "114000003")
    batch = _notice(original, "2327", numbers=paths)
    path = tmp_path / "events.json"
    # Replay after an earlier legitimate observation of the uncorrected page.
    if revision != "valid_pair":
        t0 = CHECK - timedelta(days=1)
        _save(path, _notice([halt, resume], "2327", numbers=paths[:2], at=t0), at=t0, merge_instrument_evidence=True)
    _save(path, batch, merge_instrument_evidence=True)
    if revision == "unlinked_correction":
        assert not batch["entries"]
        gap, = batch["scoped_issues"]
        assert (gap["from_date"], gap["to_date"], gap["operation"]) == (
            "2025-08-14", "2025-08-24", "instrument_event_refresh")
        instrument = _stock("2327")
        evidence = owner.read_taiwan_instrument_event_evidence(instrument=instrument, available_at=CHECK, path=path)
        assert not owner.resolve_taiwan_historical_status(evidence, instrument=instrument, trade_date=date(2025, 8, 15))
        assert not owner.taiwan_historical_status_inputs(evidence, start=START, end=START)
        blank = owner.read_taiwan_instrument_event_evidence(instrument=_stock("2832"), available_at=CHECK, path=path)
        assert not blank["scoped_issues"]
    else:
        halt_item, resume_item = batch["entries"]
        assert not batch["scoped_issues"]
        assert halt_item["start_date"] == ("2025-08-18" if revision == "linked_correction" else "2025-08-14")
        assert halt_item["end_date"] == "2025-08-24" and resume_item["start_date"] == "2025-08-25"
        assert halt_item["announcement_number"] != resume_item["announcement_number"]
        assert halt_item["transition_id"] == resume_item["transition_id"]
        if revision == "linked_correction":
            instrument = _stock("2327")
            day = date(2025, 8, 15)
            old = owner.read_taiwan_instrument_event_evidence(instrument=instrument, available_at=t0, path=path)
            new = owner.read_taiwan_instrument_event_evidence(instrument=instrument, available_at=CHECK, path=path)
            assert owner.resolve_taiwan_historical_status(old, instrument=instrument, trade_date=day)
            assert not owner.resolve_taiwan_historical_status(new, instrument=instrument, trade_date=day)


def test_shared_raw_scope_is_immutable_inside_concurrent_writer(tmp_path):
    path = tmp_path / "events.json"
    texts = [ENGLISH.replace("2327", symbol) for symbol in ("2327", "2832", "2314")]
    first = _notice(texts, "2327")
    _save(path, first, merge_instrument_evidence=True)
    initial = first["raw_receipts"][0]
    def write(symbol):
        return _save(path, _notice(texts, symbol, at=CHECK + timedelta(minutes=1)), merge_instrument_evidence=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(write, ("2832", "2314")))
    stored = owner.read_taiwan_corporate_event_cache(path=path)["providers"][KEY]
    assert stored["raw_receipts"] == [initial]
    assert stored["receipt_checks"][initial["receipt_id"]] == (CHECK + timedelta(minutes=1)).isoformat()
    for symbol in ("2327", "2832", "2314"):
        observed = owner.read_taiwan_instrument_event_evidence(instrument=_stock(symbol),
            available_at=CHECK + timedelta(minutes=2), path=path)
        assert len(observed["events"]) == 3 and not observed["scoped_issues"]
        assert all(x["lineage"].fetched_at == CHECK for x in observed["events"])


def test_damaged_halt_receipt_is_replayed_when_newer_list_has_no_match(db, monkeypatch, tmp_path):
    from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository
    from app.market_data.contracts import InstrumentTradability

    path = tmp_path / "events.json"
    monkeypatch.setattr(settings, "tw_corporate_event_cache_path", path)
    monkeypatch.setattr("socket.socket.connect", lambda *a, **k: pytest.fail("cache replay must not fetch"))
    day = date(2025, 8, 22)
    instrument = _stock("2327")
    now = datetime.now(timezone.utc)
    original_at = now - owner.INSTRUMENT_LIST_REUSE_AGE - timedelta(days=1)
    original = _notice(ENGLISH, "2327", first=day, last=day, at=original_at, numbers=["1140014444"])
    newer = _notice(ENGLISH.replace("2327", "2832"), "2832", first=day, last=day,
                    at=now, numbers=["1140018789"])
    _save(path, original, at=original_at, merge_instrument_evidence=True)
    _save(path, newer, at=now, merge_instrument_evidence=True)
    cache = owner.read_taiwan_corporate_event_cache(path=path)
    provider = cache["providers"][KEY]
    other_events = [item for item in provider["entries"] if item["stock_id"] == "2832"]
    raw_receipts, receipt_checks = provider["raw_receipts"], provider["receipt_checks"]
    # Emulate the old cache generation where the Raw timestamp got overwritten
    # while the normalized suspension retained the formerly observed timestamp.
    halt = next(item for item in provider["entries"] if item["stock_id"] == "2327" and item["event_type"] == "suspension")
    halt["lineage"]["fetched_at"] = (original_at - timedelta(hours=1)).isoformat()
    path.write_text(json.dumps(cache), encoding="utf-8")
    owner.invalidate_taiwan_corporate_event_cache()

    def state(day, cutoff):
        repo = TaiwanOfficialDailyBarRepository(db, available_at=cutoff)
        return repo.resolve_daily_days(instrument=instrument, start_date=day, end_date=day, resolved_bars=())[0]

    before = state(day, now)
    assert before.state is TaiwanDailyState.MISSING_EVIDENCE
    assert before.blockers == ("HISTORICAL_INSTRUMENT_STATUS_EVIDENCE_INVALID",)
    expected_input, = before.status_missing_inputs
    assert expected_input["receipt_id"] == original["raw_receipts"][0]["receipt_id"]
    args = dict(instrument=instrument, start_date=day, end_date=day, cache_path=path)
    repaired = owner.refresh_taiwan_instrument_event_history(**args)
    assert repaired["status"] == "success" and repaired["acquisition_reused"] and repaired["request_count"] == 0
    halted = state(day, now)
    assert halted.state is TaiwanDailyState.INSTRUMENT_SUSPENDED and not halted.status_missing_inputs
    assert not halted.expected_session
    assert state(EVENT, now).instrument_status is InstrumentTradability.TRADABLE
    assert state(day, original_at - timedelta(microseconds=1)).instrument_status is InstrumentTradability.UNKNOWN
    assert state(day, original_at).instrument_status is InstrumentTradability.SUSPENDED

    stored = owner.read_taiwan_corporate_event_cache(path=path)["providers"][KEY]
    assert stored["raw_receipts"] == raw_receipts and stored["receipt_checks"] == receipt_checks
    assert [item for item in stored["entries"] if item["stock_id"] == "2832"] == other_events
    saved, mtime = path.read_bytes(), path.stat().st_mtime_ns
    repeated = owner.refresh_taiwan_instrument_event_history(**args)
    assert repeated["acquisition_reused"] and repeated["request_count"] == 0
    assert path.read_bytes() == saved and path.stat().st_mtime_ns == mtime
    assert state(day, now).state is TaiwanDailyState.INSTRUMENT_SUSPENDED


@pytest.mark.parametrize("corruption,dated_match", [("hash", True), ("schema", True), ("hash", False)])
def test_unreplayable_halt_receipt_uses_dated_official_notice(monkeypatch, tmp_path, db, corruption, dated_match):
    from urllib.parse import urlencode
    from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository
    from app.market.providers import _http
    from app.market_data.contracts import InstrumentTradability

    path = tmp_path / "events.json"
    monkeypatch.setattr(settings, "tw_corporate_event_cache_path", path)
    day, publication = date(2025, 8, 22), date(2025, 7, 31)
    instrument = _stock("2327")
    now = datetime.now(timezone.utc)
    old_at = now - owner.INSTRUMENT_LIST_REUSE_AGE - timedelta(days=1)
    # Exercise both English Reference No. and legacy entries with no number.
    numbers = ["1140014444"] if corruption == "hash" else None
    old = _notice(ENGLISH, "2327", first=day, last=day, at=old_at, numbers=numbers)
    recent = _notice(ENGLISH.replace("2327", "2832"), "2832", first=day, last=day, at=now)
    _save(path, old, at=old_at, merge_instrument_evidence=True)
    _save(path, recent, at=now, merge_instrument_evidence=True)
    cache = owner.read_taiwan_corporate_event_cache(path=path)
    provider = cache["providers"][KEY]
    corrupt = provider["raw_receipts"][0]
    corrupt["raw_text"] = '{"stat":"broken shape"}'
    if corruption == "schema":
        corrupt["content_hash"] = sha256(corrupt["raw_text"].encode()).hexdigest()
    path.write_text(json.dumps(cache), encoding="utf-8")
    owner.invalidate_taiwan_corporate_event_cache()
    other_events = [item for item in provider["entries"] if item["stock_id"] == "2832"]
    with pytest.raises(ValueError, match="INVALID_RECEIPT|SCHEMA_UNKNOWN"):
        notices.parse_taiwan_instrument_event_receipt(instrument=instrument, start_date=day,
                                                       end_date=day, receipt=corrupt)

    subject = "國巨股份有限公司面額變更恢復買賣（股票代號：2327）"
    number, detail_id = "臺證上一字第1140014444號", "802A52346DF311F0AC832D9568472C08"
    fields = ["發文日期", "發文字號", "主旨", "id"]
    candidate = ["114年7月31日", number, subject, detail_id]
    calls = []

    def fetch(url, *, params=None, **kwargs):
        calls.append((url, params))
        if url == notices.TWSE_ANNOUNCEMENTS_REPORT:
            return _response(url, json.loads(recent["raw_receipts"][0]["raw_text"]))
        if url.endswith("_detail"):
            assert params["id"] == detail_id
            content = "停止股票市場買賣日期：自民國114年8月14日起至民國114年8月22日。新股票上市開始買賣及舊股票終止上市日期：民國114年8月25日"
            body = {"stat": "ok", "fields": [*fields, "發文機關", "公告事項"],
                    "data": [[*candidate, "臺灣證券交易所", content]]}
        else:
            assert url == notices.TWSE_DATED_ANNOUNCEMENTS and params["keyword"] == "2327"
            included = params["startDate"] <= publication.strftime("%Y%m%d") <= params["endDate"]
            data = [candidate] if dated_match and included else []
            body = {"stat": "ok", "fields": fields, "data": data, "total": len(data)}
        return _response(url + "?" + urlencode(params), body)

    monkeypatch.setattr(_http, "get", fetch)
    args = dict(instrument=instrument, start_date=day, end_date=day, cache_path=path)

    def state(value, cutoff):
        repo = TaiwanOfficialDailyBarRepository(db, available_at=cutoff)
        return repo.resolve_daily_days(instrument=instrument, start_date=value, end_date=value, resolved_bars=())[0]

    assert state(day, now).blockers == ("HISTORICAL_INSTRUMENT_STATUS_EVIDENCE_INVALID",)
    recovered = owner.refresh_taiwan_instrument_event_history(**args)
    assert calls[0][0] == notices.TWSE_DATED_ANNOUNCEMENTS
    assert recovered["request_count"] == len(calls) == 2
    stored = owner.read_taiwan_corporate_event_cache(path=path)["providers"][KEY]
    assert next(raw for raw in stored["raw_receipts"] if raw["receipt_id"] == corrupt["receipt_id"]) == corrupt
    assert stored["receipt_checks"][corrupt["receipt_id"]] == provider["receipt_checks"][corrupt["receipt_id"]]
    assert [item for item in stored["entries"] if item["stock_id"] == "2832"] == other_events
    if dated_match:
        assert recovered["status"] == "success"
        selected = next(raw for raw in stored["raw_receipts"] if raw["url"].startswith(notices.TWSE_DATED_ANNOUNCEMENTS + "_detail"))
        at = datetime.fromisoformat(selected["fetched_at"])
        assert at > now
        before = state(day, at - timedelta(microseconds=1))
        assert before.blockers == ("HISTORICAL_INSTRUMENT_STATUS_EVIDENCE_INVALID",)
        assert state(day, at).state is TaiwanDailyState.INSTRUMENT_SUSPENDED
        assert state(EVENT, at).instrument_status is InstrumentTradability.TRADABLE
        current = owner.read_taiwan_instrument_event_evidence(instrument=instrument, available_at=at, path=path)
        assert not current["scoped_issues"]
        saved, mtime = path.read_bytes(), path.stat().st_mtime_ns
        assert owner.refresh_taiwan_instrument_event_history(**args)["request_count"] == 0
        assert len(calls) == 2 and path.read_bytes() == saved and path.stat().st_mtime_ns == mtime
    else:
        assert recovered["status"] == "unresolved"
        assert recovered["reason"] == "OFFICIAL_HISTORICAL_STATUS_NOTICE_NOT_RESOLVED"
        assert state(day, datetime.now(timezone.utc)).blockers == ("HISTORICAL_INSTRUMENT_STATUS_EVIDENCE_INVALID",)
        assert not stored["evidence_windows"]


@pytest.mark.parametrize("case", ["matching", "later_session", "other_stock", "unverified_calendar"])
def test_2327_2017_dated_notice_repairs_days_before_qualified_relisting(monkeypatch, tmp_path, db, case):
    from urllib.parse import urlencode
    from app.market import exchange_calendar_cache
    from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository
    from app.market.providers import _http
    from app.market_data.contracts import InstrumentTradability

    start, end, relisting = date(2017, 8, 7), date(2017, 8, 17), date(2017, 8, 18)
    path = tmp_path / "events.json"
    calendar = tmp_path / "calendar.json"
    calendar.write_text(json.dumps({"schema_version": exchange_calendar_cache.CACHE_SCHEMA_VERSION,
        "markets": {"tw": {"verified_years": [] if case == "unverified_calendar" else [2017], "holidays": {}}}}),
        encoding="utf-8")
    monkeypatch.setattr(settings, "tw_corporate_event_cache_path", path)
    monkeypatch.setattr(settings, "market_calendar_cache_path", calendar)
    fixture = Path(__file__).parent / "fixtures/tw_market_data/twse_2327_capital_reduction_20170724.json"
    listed, detail = json.loads(fixture.read_text(encoding="utf-8"))
    for raw in (listed, detail):
        assert sha256(raw["raw_text"].encode()).hexdigest() == raw["content_hash"]
    acquired = datetime.fromisoformat(detail["fetched_at"])
    now = acquired + timedelta(seconds=1)
    requests = []

    class OwnerClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    class ProviderClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(requests[-1]["fetched_at"]).astimezone(tz)

    def fetch(url, *, params, **kwargs):
        full_url = url + "?" + urlencode(params)
        raw = {raw["url"]: raw for raw in (listed, detail)}[full_url]
        requests.append(raw)
        return SimpleNamespace(url=full_url, content=raw["raw_text"].encode(), raise_for_status=lambda: None)

    monkeypatch.setattr(owner, "datetime", OwnerClock)
    monkeypatch.setattr(notices, "datetime", ProviderClock)
    monkeypatch.setattr(_http, "get", fetch)
    event_day = "106/08/21" if case == "later_session" else "106/08/18"
    symbol = "2832" if case == "other_stock" else "2327"
    report = _reference("capital_reduction", date(2017, 1, 1), date(2017, 12, 31),
        [(event_day, symbol, "120.50", "168.13")])
    _save(path, report, merge_instrument_evidence=True)
    _save(path, _notice("Recent announcements do not include this historical exchange.", "2327", at=now),
          at=now, merge_instrument_evidence=True)
    instrument = _stock("2327")
    args = dict(instrument=instrument, start_date=start, end_date=end, cache_path=path)

    def states(cutoff, *, through=end):
        repo = TaiwanOfficialDailyBarRepository(db, available_at=cutoff)
        return repo.resolve_daily_days(instrument=instrument, start_date=start, end_date=through, resolved_bars=())

    original = owner.read_taiwan_instrument_event_evidence(instrument=instrument, available_at=now, path=path)
    assert not owner.taiwan_historical_status_inputs(original, start=start, end=end)
    assert not any(event["event_type"] == "resume" for event in original["events"])
    outcome = owner.refresh_taiwan_instrument_event_history(**args)
    if case != "matching":
        assert outcome["status"] == "unresolved" and outcome["request_count"] == 0 and not requests
        assert not any(day.state is TaiwanDailyState.INSTRUMENT_SUSPENDED for day in states(now))
        return

    assert outcome["status"] == "success" and outcome["request_count"] == 2
    assert requests == [listed, detail]
    assert not any(day.state is TaiwanDailyState.INSTRUMENT_SUSPENDED
                   for day in states(acquired - timedelta(microseconds=1)))
    days = states(acquired, through=relisting)
    suspended = [day for day in days if day.market_open and day.trade_date <= end]
    assert len(suspended) == 9 and all(day.state is TaiwanDailyState.INSTRUMENT_SUSPENDED
                                      and not day.expected_session for day in suspended)
    assert days[-1].trade_date == relisting and days[-1].instrument_status is InstrumentTradability.TRADABLE
    repo = TaiwanOfficialDailyBarRepository(db, available_at=acquired)
    assert not repo.complete_no_trade_bars(resolved_bars=(), day_states=suspended)[0]
    evidence = owner.read_taiwan_instrument_event_evidence(instrument=instrument, available_at=acquired, path=path)
    halt, = [item for item in evidence["events"] if item["event_type"] == "suspension"]
    assert (halt["start_date"], halt["end_date"], halt["announcement_number"]) == (
        start, end, "臺證上一字第1060013586號")
    assert halt["lineage"].fetched_at == acquired and halt["lineage"].content_hash == detail["content_hash"]
    reference, = owner._known_price_events(evidence, end, relisting)
    assert owner._official_pair(reference) == (Decimal("120.50"), Decimal("168.13"))
    stored = owner.read_taiwan_corporate_event_cache(path=path)["providers"][KEY]
    by_id = {raw["receipt_id"]: raw for raw in stored["raw_receipts"]}
    for raw in (listed, detail):
        assert {key: by_id[raw["receipt_id"]][key] for key in ("url", "raw_text", "fetched_at", "content_hash")} == {
            key: raw[key] for key in ("url", "raw_text", "fetched_at", "content_hash")}
    before = path.read_bytes(), path.stat().st_mtime_ns
    assert owner.refresh_taiwan_instrument_event_history(**args)["request_count"] == 0
    assert requests == [listed, detail] and (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_shareholder_register_closure_does_not_create_suspension():
    fixture = Path(__file__).parent / "fixtures/tw_market_data/twse_2327_capital_reduction_20170724.json"
    _, detail = json.loads(fixture.read_text(encoding="utf-8"))
    row, = notices._notice_fields(json.loads(detail["raw_text"]))
    lines = row["公告事項"].splitlines()
    row["公告事項"] = "\n".join(line for line in lines if "舊股票停止在市場買賣日期" not in line)
    assert notices._notice_events(row, subject=row["主旨"], reference=row["發文字號"],
        instrument=_stock("2327"), receipt=detail) == []


def test_annual_reference_repeat_correction_and_pit(tmp_path):
    path = tmp_path / "events.json"
    def store(at, value, end=END):
        return _save(path, _reference("par_change", START, end, [("114/08/25", "2327", "546", value)], at=at),
            at=at, merge_instrument_evidence=True)["providers"][KEY]
    original = store(CHECK, "136.50")
    ref = original["raw_receipts"][0]["receipt_id"]
    later = CHECK + timedelta(days=1)
    repeated = store(later, "136.50")
    assert repeated["raw_receipts"] == original["raw_receipts"]
    assert repeated["entries"] == original["entries"]
    assert repeated["receipt_checks"][ref] == later.isoformat()
    _save(path, _reference("par_change", START, END, [("114/08/25", "2327", "546", "136.50")], at=later),
          at=later + timedelta(minutes=1), merge_instrument_evidence=True, acquisition_reused=True)
    owner._write_refresh(updates={}, errors={KEY: "timeout"}, attempted_at=later + timedelta(minutes=2), path=path)
    assert owner.read_taiwan_corporate_event_cache(path=path)["providers"][KEY]["receipt_checks"][ref] == later.isoformat()
    correction = later + timedelta(days=1)
    store(correction, "136.60", end=END + timedelta(days=5))
    store(later - timedelta(seconds=1), "136.50")  # Out-of-order completion.
    def reference(cutoff):
        values = owner.read_taiwan_instrument_event_evidence(instrument=_stock("2327"), available_at=cutoff, path=path)
        return [x["adjustment_inputs"]["reference_price"] for x in values["events"]]
    assert reference(CHECK) == ["136.50"]
    assert reference(correction) == ["136.60"]


def test_annual_entry_point_rechecks_stale_current_year_and_window_extension(monkeypatch, tmp_path):
    now = datetime.now(timezone.utc)
    year = now.year
    first, end, later = date(year, 1, 1), date(year, 3, 10), date(year, 3, 13)
    path = tmp_path / "events.json"
    stale = now - timedelta(days=settings.tw_corporate_event_history_refresh_days + 1)
    _save(path, _reference("par_change", first, end, at=stale), at=stale, merge_instrument_evidence=True)
    requests = []
    def acquire(*, venue, family, date_from, date_to, timeout_seconds):
        requests.append((date_from, date_to))
        return _reference(family, date_from, date_to, at=now)
    monkeypatch.setattr(owner, "fetch_price_reference_history", acquire)
    def refresh(anchor, force=False):
        return owner.refresh_taiwan_annual_basis_report(venue="TWSE", family="par_change", end=anchor,
            timeout_seconds=8, cache_path=path, force=force)
    assert refresh(end)["request_count"] == 1
    assert refresh(end)["acquisition_reused"]
    before = owner.read_taiwan_corporate_event_cache(path=path)["providers"][KEY]
    original = before["raw_receipts"][0]
    assert original["fetched_at"] == stale.isoformat()
    assert before["receipt_checks"][original["receipt_id"]] == now.isoformat()
    assert refresh(later)["request_count"] == 1
    assert requests == [(first, end), (first, later)]
    def fail(**kwargs):
        raise TimeoutError("fixture transport failure")
    monkeypatch.setattr(owner, "fetch_price_reference_history", fail)
    after_extension = owner.read_taiwan_corporate_event_cache(path=path)["providers"][KEY]["receipt_checks"]
    assert refresh(later, force=True)["status"] == "error"
    assert owner.read_taiwan_corporate_event_cache(path=path)["providers"][KEY]["receipt_checks"] == after_extension


@pytest.mark.parametrize("family", ["ex_dividend", "par_change"])
def test_corporate_refresh_rechecks_bad_event_despite_coverage_and_retains_http_failure(
        monkeypatch, tmp_path, family):
    from app.observability.provider_http import ProviderHttpError, ProviderHttpFailure, ProviderRequestContext

    first, last = date(2025, 1, 1), date(2025, 12, 31)
    path = tmp_path / "events.json"
    ex_rows = [["114年08月25日", "2327", "國巨", "--", "--", "--", "權"]] if family == "ex_dividend" else []
    _cash_write(monkeypatch, path, first, last, ex_rows)
    _save(path, _reference("capital_reduction", first, last), merge_instrument_evidence=True)
    rows = [("114/08/25", "2327", "546", "136.50")] if family == "par_change" else []
    _save(path, _reference("par_change", first, last, rows), merge_instrument_evidence=True)
    if family == "par_change":
        persisted = owner.read_taiwan_corporate_event_cache(path=path)
        persisted["providers"][KEY]["entries"][0]["lineage"]["fetched_at"] = "2025-01-01T00:00:00+00:00"
        path.write_text(json.dumps(persisted), encoding="utf-8")
        owner.invalidate_taiwan_corporate_event_cache()
    requests = []
    failure = ProviderHttpFailure(context=ProviderRequestContext("TW", "twse", family, "2327"),
        status="rate_limited", source_url="https://www.twse.com.tw/", http_status_code=429, rate_limited=True,
        retry_after_seconds=47)
    def fetch(**kwargs):
        requests.append(kwargs)
        raise ProviderHttpError("fixture 429", failure=failure)
    monkeypatch.setattr(owner, "fetch_twse_ex_dividend_history" if family == "ex_dividend"
                        else "fetch_price_reference_history", fetch)
    outcome = owner.refresh_taiwan_price_basis_events(instrument=_stock("2327"), start_date=EVENT, end_date=EVENT,
                                                      timeout_seconds=8, cache_path=path)
    assert len(requests) == outcome["request_count"] == 1
    assert outcome["status"] == "error"
    assert outcome["provider_failure"]["http_status_code"] == 429
    assert outcome["provider_failure"]["retry_after_seconds"] == 47
    assert outcome["failure_details"][0]["rate_limited"]


def test_cold_cache_reader_serializes_with_writer_across_processes(monkeypatch, tmp_path):
    path = tmp_path / "events.json"
    seeded = owner._write_refresh(updates={}, errors={}, attempted_at=CHECK, path=path)
    next_check = CHECK + timedelta(days=1)
    child_reader = '''
from pathlib import Path
import sys
from app.market import tw_corporate_events as owner

path = Path(sys.argv[1])
read_text = Path.read_text

def pause_open_file(self, *args, **kwargs):
    if self != path:
        return read_text(self, *args, **kwargs)
    with self.open(encoding="utf-8") as handle:
        print("reading", flush=True)
        assert sys.stdin.readline() == "continue\\n"
        return handle.read()

Path.read_text = pause_open_file
print(owner.read_taiwan_corporate_event_cache(path=path)["updated_at"], flush=True)
'''
    lock_handle = owner.ProcessFileLock._lock_handle
    writer_blocked = Event()

    def observe_lock(handle):
        try:
            lock_handle(handle)
        except OSError:
            writer_blocked.set()
            raise

    replace = os.replace
    replacements = []

    def observe_replace(source, destination):
        replacements.append(destination)
        replace(source, destination)

    monkeypatch.setattr(owner.ProcessFileLock, "_lock_handle", staticmethod(observe_lock))
    monkeypatch.setattr(owner.os, "replace", observe_replace)
    with ThreadPoolExecutor(max_workers=2) as pool, subprocess.Popen(
        [sys.executable, "-B", "-X", "utf8", "-c", child_reader, str(path)],
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as child:
        try:
            assert pool.submit(child.stdout.readline).result(timeout=10).strip() == "reading"
            writer = pool.submit(owner._write_refresh, updates={}, errors={}, attempted_at=next_check, path=path)
            assert writer_blocked.wait(timeout=3), "Writer did not contend with the cold reader for the file lock"
            assert not writer.done() and replacements == []
            assert pool.submit(owner.read_taiwan_corporate_event_cache, path=path).result(timeout=2) is seeded
            output, errors = child.communicate(input="continue\n", timeout=10)
            assert child.returncode == 0, errors
            assert output.strip() == CHECK.isoformat()
            assert writer.result(timeout=5)["updated_at"] == next_check.isoformat()
        finally:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=10)

    assert replacements == [path]
    assert owner.read_taiwan_corporate_event_cache(path=path)["updated_at"] == next_check.isoformat()


@pytest.mark.skipif(os.name != "nt", reason="Requires Windows file sharing semantics")
@pytest.mark.parametrize("release_reader", [True, False], ids=["transient", "persistent"])
def test_forced_annual_writer_replacement_with_real_windows_reader(monkeypatch, tmp_path, release_reader):
    path = tmp_path / "events.json"
    first, last = date(2018, 1, 1), date(2018, 12, 31)
    day = date(2018, 7, 9)
    key = "twse_ex_dividend_history"
    _cash_write(monkeypatch, path, date(2017, 1, 1), date(2017, 12, 31),
                [["106年07月10日", "2327", "國巨", "100", "95", "5", "息"]])
    _cash_write(monkeypatch, path, first, last,
                [["107年07月09日", "2327", "國巨", "--", "--", "--", "權"]])
    _save(path, _reference("capital_reduction", first, last), merge_instrument_evidence=True)
    before = path.read_bytes()
    providers = json.loads(before)["providers"]
    old_receipt = next(raw for raw in providers[key]["raw_receipts"] if raw["date_from"] == "2017-01-01")
    requests, attempts, denied, delays = [], [], [], []

    def get(url, *, params, **kwargs):
        requests.append((url, params["startDate"], params["endDate"]))
        return _cash_response(first, last, [["107年07月09日", "2327", "國巨", "100", "90", "10", "權"]])

    replace = os.replace
    competing_lock = owner.ProcessFileLock(path.with_suffix(".json.lock"))

    def observe_replace(source, destination):
        assert destination == path
        assert not competing_lock.acquire()
        attempts.append(source)
        try:
            replace(source, destination)
        except PermissionError as error:
            denied.append(error.winerror)
            raise

    with path.open(encoding="utf-8") as reader:
        def sleep(delay):
            delays.append(delay)
            if release_reader:
                reader.close()

        monkeypatch.setattr(reports, "get", get)
        monkeypatch.setattr(owner.os, "replace", observe_replace)
        monkeypatch.setattr(owner, "sleep", sleep, raising=False)
        outcome = owner.refresh_taiwan_price_basis_events(instrument=_stock("2327"), start_date=day,
            end_date=day, timeout_seconds=8, cache_path=path)

    assert competing_lock.acquire()
    competing_lock.release()
    assert requests == [(reports.TWSE_EX_DIVIDEND_HISTORY_URL, "20180101", "20181231")]
    assert outcome["request_count"] == 1 and outcome["acquisition_reused"] is False
    assert outcome.get("provider_failure") is None
    assert len(set(attempts)) == 1 and not list(tmp_path.glob(".events.json.*.tmp"))
    if release_reader:
        assert outcome["status"] == "success"
        assert len(attempts) == 2 and denied == [5] and delays == [0.02]
        stored = owner.read_taiwan_corporate_event_cache(path=path)["providers"]
        assert stored[KEY] == providers[KEY]
        assert old_receipt in stored[key]["raw_receipts"]
        history = owner.taiwan_analysis_event_history(instrument=_stock("2327"), start=day - timedelta(days=1),
            anchor=day, available_at=datetime.now(timezone.utc), cache_path=path)
        event, = [item for item in history["results"] if item["event_type"] == "ex_dividend"]
        assert owner._official_pair(event) == (Decimal("100"), Decimal("90"))
    else:
        assert outcome["status"] == "error" and outcome["acquisition_status"] == "success"
        assert outcome["reason"] == "CORPORATE_EVENT_CACHE_PERSISTENCE_FAILED"
        assert outcome["error_type"] == "PermissionError"
        failure, = outcome["failure_details"]
        assert failure["stage"] == "cache_persistence" and failure["winerror"] == 5
        assert failure["window"] == "2018" and outcome["successful_windows"] == ["TWSE:2018"]
        assert len(attempts) == 4 and denied == [5] * 4 and delays == [0.02, 0.05, 0.1]
        assert path.read_bytes() == before


def test_factor_uses_qualified_pair_without_bar_but_preserves_a_known_conflict(monkeypatch, tmp_path, raw_template):
    path = tmp_path / "events.json"
    _cash_write(monkeypatch, path, START, END, [])
    _save(path, _reference("capital_reduction", START, END), merge_instrument_evidence=True)
    _save(path, _reference("par_change", START, END, [("114/08/25", "2327", "546", "136.50")]),
          merge_instrument_evidence=True)
    history = owner.taiwan_analysis_event_history(instrument=_stock("2327"), start=START, anchor=END,
        available_at=datetime.now(timezone.utc), cache_path=path)
    series = _bars(raw_template, "2327", (START, "546"), (EVENT, "143"), (END, "138.50"))
    _, basis = owner.adjust_taiwan_daily_analysis_prices(series, history=history, anchor=END)
    assert basis["status"] == "ready" and basis["event_factors"][0]["factor"] == "0.25"
    conflicting = _bars(raw_template, "2327", (START, "546"), (date(2025, 8, 22), "500"), (END, "138.50"))
    _, basis = owner.adjust_taiwan_daily_analysis_prices(conflicting, history=history, anchor=END)
    assert basis["status"] == "partial" and not basis["event_factors"]
    assert basis["unresolved_events"][0]["reason"] == "OFFICIAL_PRECLOSE_CONFLICT"


def test_cross_year_publication_window_uses_real_notice_parser(monkeypatch, tmp_path):
    from app.market.providers import _http

    day = date(2025, 1, 6)
    path = tmp_path / "events.json"
    _save(path, _reference("par_change", day, day, [("114/01/06", "2327", "120", "60")]),
          merge_instrument_evidence=True)
    subject = "國巨股份有限公司面額變更恢復買賣（股票代號：2327）"
    fields = ["發文日期", "發文字號", "主旨", "id"]
    candidate = ["113年12月20日", "113001", subject, "AB1234"]
    calls = []

    def fetch(url, *, params, **kwargs):
        from urllib.parse import urlencode
        calls.append((url, params))
        if url.endswith("_detail"):
            content = "停止股票市場買賣日期：自民國113年12月26日起至民國114年1月3日。新股票上市開始買賣及舊股票終止上市日期：民國114年1月6日"
            body = {"stat": "ok", "fields": [*fields, "發文機關", "公告事項"],
                    "data": [[*candidate, "臺灣證券交易所", content]]}
        else:
            data = [candidate] if params["startDate"] == "20240101" else []
            body = {"stat": "ok", "fields": fields, "data": data, "total": len(data)}
        return _response(url + "?" + urlencode(params), body)

    monkeypatch.setattr(_http, "get", fetch)
    result = owner.refresh_taiwan_instrument_event_history(instrument=_stock("2327"), start_date=day,
                                                           end_date=day, timeout_seconds=8, cache_path=path)
    assert result["status"] == "success" and result["request_count"] == 3
    assert [params["startDate"] for _, params in calls[:2]] == ["20250101", "20240101"]
    evidence = owner.read_taiwan_instrument_event_evidence(instrument=_stock("2327"),
        available_at=datetime.now(timezone.utc), path=path)
    assert owner.resolve_taiwan_historical_status(evidence, instrument=_stock("2327"),
        trade_date=date(2025, 1, 2))[0].status.value == "suspended"
    assert any(item["event_type"] == "resume" and item["start_date"] == day for item in evidence["events"])

    # Missing daily OHLC without a known next-session basis must also reach
    # the dated venue notices. Resume through the same immutable receipts.
    status_path = tmp_path / "eod.json"
    halted = date(2025, 1, 2)
    args = dict(instrument=_stock("2327"), start_date=halted, end_date=halted, timeout_seconds=8,
                unresolved_session=True, cache_path=status_path, max_external_calls=2)
    before = datetime.now(timezone.utc)
    assert owner.refresh_taiwan_instrument_event_history(**args)["status"] == "unresolved"
    assert owner.twse_unresolved_status_due(["2327"], halted, available_at=datetime.now(timezone.utc),
                                             cache_path=status_path) == ("2327",)
    assert owner.refresh_taiwan_instrument_event_history(**args)["status"] == "success"
    assert owner.refresh_taiwan_instrument_event_history(**args)["request_count"] == 0
    assert not owner.taiwan_session_suspensions({"2327": "TWSE"}, halted, available_at=before, cache_path=status_path)
    assert not owner.taiwan_session_suspensions({"2327": "TWSE"}, day,
        available_at=datetime.now(timezone.utc), cache_path=status_path)
    assert owner.taiwan_session_suspensions({"2327": "TWSE"}, halted,
        available_at=datetime.now(timezone.utc), cache_path=status_path)["2327"]["reason"] == "OFFICIAL_SUSPENSION"


def test_long_notice_is_a_fact_independent_of_request_slice(tmp_path):
    long = ENGLISH.replace("August 14, 2025", "August 14, 2023")
    symbol = _stock("2327")
    path = tmp_path / "events.json"
    _save(path, _notice(long, "2327", first=date(2025, 1, 1)), merge_instrument_evidence=True)
    evidence = owner.read_taiwan_instrument_event_evidence(instrument=symbol, available_at=CHECK, path=path)
    for day in (date(2023, 8, 15), date(2025, 8, 22)):
        assert owner.resolve_taiwan_historical_status(evidence, instrument=symbol, trade_date=day)[0].status.value == "suspended"


@pytest.mark.parametrize("case,state_expected,derived", [
    ("zero", TaiwanDailyState.VERIFIED_NO_TRADE, True),
    ("reference_only", TaiwanDailyState.VERIFIED_NO_TRADE, True),
    ("no_reference", TaiwanDailyState.VERIFIED_NO_TRADE, False),
    ("prior_conflict", TaiwanDailyState.VERIFIED_NO_TRADE, False),
    ("traded_no_price", TaiwanDailyState.TRADE_ACTIVITY_WITHOUT_PRICE, False),
    ("target_absent", TaiwanDailyState.MISSING_EVIDENCE, False),
    ("suspended", TaiwanDailyState.INSTRUMENT_SUSPENDED, False),
])
def test_tpex_event_day_uses_exact_original_activity_report(
        db, monkeypatch, tmp_path, raw_template, case, state_expected, derived):
    from sqlalchemy import text
    from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository, _daily_report_url
    from app.market.providers.tw_official_daily import (
        TPEX_DATED_DAILY_RESOURCE_ID, parser_version_for_resource,
    )
    from app.sources.defaults import TPEX_DATED_DAILY_QUOTES_SOURCE_NAME

    day = date(2026, 8, 21)
    path = tmp_path / "events.json"
    monkeypatch.setattr(settings, "tw_corporate_event_cache_path", path)
    instrument = _stock("2330").model_copy(update={"venue": "TPEX"})
    lo = day.strftime("%Y%m%d")
    pair = "36.50" if case != "no_reference" else "--"
    preclose = "--" if case == "reference_only" else "73.00"
    family_url, _ = reports.PRICE_REFERENCE_REPORTS["TPEX", "par_change"]
    reference = {"stat": "ok", "date": f"{lo}~{lo}", "tables": [{
        "fields": ["恢復買賣日期", "證券代號", "最後交易日之收盤價格", "恢復買賣開始參考價"],
        "data": [["115/08/21", "2330", preclose, pair]], "totalCount": 1}]}
    batch = reports.parse_price_reference_history(venue="TPEX", family="par_change", date_from=day, date_to=day,
        raw=json.dumps(reference, ensure_ascii=False), url=family_url, fetched_at=CHECK)
    _save(path, batch, key="tpex_instrument_history", merge_instrument_evidence=True)
    if case == "suspended":
        from app.market.providers import _http
        status_payload = {"stat": "ok", "date": lo, "tables": [{
            "title": "變更交易、分盤交易、管理股票與停止交易資訊", "fields": ["證券代號", "停止交易"],
            "data": [["2330", "Y"]], "totalCount": 1}]}
        monkeypatch.setattr(_http, "get", lambda url, **k: _response(url, status_payload))
        assert owner.refresh_tpex_daily_status(day, timeout_seconds=8, cache_path=path)["status"] == "success"
    _, raw = _source_and_raw(db, source_name=TPEX_DATED_DAILY_QUOTES_SOURCE_NAME,
                             parser_type="tpex_daily_quotes", priority=1)
    activity = [20, 500, 4] if case == "traded_no_price" else [0, 0, 0]
    symbol = "5483" if case == "target_absent" else "2330"
    raw_fields = ["代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低", "均價", "成交股數", "成交金額(元)", "成交筆數"]
    body = {"stat": "ok", "date": lo, "tables": [{"date": lo, "fields": raw_fields,
        "data": [[symbol, "Example", "--", "--", "--", "--", "--", "--", *activity]]}]}
    raw.raw_text = json.dumps(body, ensure_ascii=False)
    raw.content_hash = sha256(raw.raw_text.encode()).hexdigest()
    raw.url = _daily_report_url(TPEX_DATED_DAILY_RESOURCE_ID, day)
    raw.parser_version = parser_version_for_resource(TPEX_DATED_DAILY_RESOURCE_ID)
    raw.status_code = 200
    db.commit()
    db.execute(text("PRAGMA query_only=ON"))
    repo = TaiwanOfficialDailyBarRepository(db, available_at=max(datetime.now(timezone.utc),
                                                               datetime(2026, 8, 26, tzinfo=timezone.utc)))
    first = day - timedelta(days=1) if case == "prior_conflict" else day
    prior = (bar(raw_template.model_copy(update={"instrument": instrument}), first, "74"),) if first < day else ()
    states = repo.resolve_daily_days(instrument=instrument, start_date=first, end_date=day, resolved_bars=prior)
    assert states[-1].state is state_expected
    bars, states = repo.complete_no_trade_bars(resolved_bars=prior, day_states=states)
    assert len(bars) == len(prior) + int(derived)
    if derived:
        assert bars[0].close_price == Decimal("36.50") and bars[0].trade_count == 0
        assert bars[0].lineage.authority.value == "derived"
        assert bars[0].derivation_kind == "official_zero_trade_event_reference"
        assert "DERIVED_OFFICIAL_REFERENCE_NOT_AN_EXECUTED_PRICE" in bars[0].limitations
        assert raw.content_hash in bars[0].lineage.component_content_hashes
    elif case == "no_reference":
        assert states[0].price_basis.missing_inputs[-1]["input"] == "event_day_reference"
    elif case == "prior_conflict":
        assert "OFFICIAL_PRECLOSE_CONFLICT" in states[-1].blockers


def _final_payload():
    from test_tw_early_regular_daily import payload
    payload = payload()
    price_table = next(t for t in payload["tables"] if "證券代號" in t.get("fields", ()))
    price_table["notes"] = []  # Full-share report shape, with its own separate receipt.
    row = next(row for row in price_table["data"] if row[0] == "2330")
    for field in ("開盤價", "最高價", "最低價", "收盤價"):
        idx = price_table["fields"].index(field)
        row[idx] = str(Decimal(row[idx].replace(",", "")) + 100)
    return payload


def test_real_writer_keeps_early_revision_and_new_full_share_final(db):
    from test_tw_early_regular_daily import EARLY, FINAL, acquire, read, seed
    seed(db)
    acquire(db, now=EARLY, max_external_calls=1)
    acquire(db, now=FINAL, body=_final_payload(), max_external_calls=1)
    early = read(db, now=EARLY).bars[0]
    final = read(db, now=FINAL, research=False).bars[0]
    assert early.close_price == 2295 and "OFFICIAL_FINAL_PENDING" in early.limitations
    assert final.close_price == 2395 and not final.limitations
    assert early.lineage.raw_receipt_id != final.lineage.raw_receipt_id


@pytest.mark.parametrize("valid", [True, False])
def test_existing_v1_final_requires_real_raw_and_survives_late_early(db, valid):
    from app.db.models import MarketDailyPrice, RawFetchResult
    from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository, _daily_report_url
    from app.market.providers.tw_official_daily import TWSE_RWD_DAILY_RESOURCE_ID
    from test_tw_early_regular_daily import DAY, EARLY, FINAL, acquire, read, seed
    from test_tw_daily_candidate_repository import _query

    seed(db)
    acquire(db, now=FINAL, body=_final_payload(), max_external_calls=1)
    row = db.query(MarketDailyPrice).filter_by(stock_id="2330", trade_date=DAY).one()
    raw = db.get(RawFetchResult, row.raw_result_id)
    raw.parser_version = "twse_mi_index_allbut0999.v1"
    raw.url = _daily_report_url(TWSE_RWD_DAILY_RESOURCE_ID, DAY)
    if not valid:
        raw.raw_text, raw.content_hash, raw.url = "{}", "fake-hash", None
    db.commit()
    query = _query(start_date=DAY, end_date=DAY)
    repo = TaiwanOfficialDailyBarRepository(db)
    result = repo.load_daily_bars(query)
    assert bool(result.series) is valid
    assert repo.has_qualified_final_row(row=row, instrument=query.instrument) is valid
    assert bool(read(db, now=FINAL, research=False).bars) is valid
    acquire(db, now=EARLY, max_external_calls=1)
    db.refresh(row)
    assert (row.close_price, row.release_status) == ((2395, "released") if valid else (2295, "regular_research"))


@pytest.mark.skipif(not os.getenv("OMI_WP1_REPLAY_CACHE"), reason="explicit read-only original Raw capture")
def test_saved_official_raw_replays_into_original_owner_and_bar(monkeypatch, tmp_path, raw_template):
    cutoff = datetime(2026, 11, 29, tzinfo=timezone.utc)
    origin = json.loads(Path(os.environ["OMI_WP1_REPLAY_CACHE"]).read_text(encoding="utf-8"))["providers"]
    path = tmp_path / "official-replay.json"
    monkeypatch.setattr(settings, "tw_corporate_event_cache_path", path)
    ref_provider = origin[KEY]
    raw_by_id = {raw["receipt_id"]: raw for raw in ref_provider["raw_receipts"]}
    for window in ref_provider["evidence_windows"]:
        family, = window["event_types"]
        if family not in {"capital_reduction", "par_change"} or window["end_date"] < "2022-10-19":
            continue
        raw = raw_by_id[window["lineage"]["raw_receipt_id"]]
        assert sha256(raw["raw_text"].encode()).hexdigest() == raw["content_hash"]
        at = datetime.fromisoformat(raw["fetched_at"])
        replayed = reports.parse_price_reference_history(venue="TWSE", family=family,
            date_from=date.fromisoformat(window["start_date"]), date_to=date.fromisoformat(window["end_date"]),
            raw=raw["raw_text"], url=raw["url"], fetched_at=at)
        _save(path, replayed, at=at, merge_instrument_evidence=True)

    ex = origin["twse_ex_dividend_history"]
    symbol_days = {"2327", "3711", "2344"}
    legacy = [entry for entry in ex["entries"] if entry["stock_id"] in symbol_days and not entry.get("lineage")]
    _save(path, {**ex, "entries": legacy, "raw_receipts": []}, key="twse_ex_dividend_history",
          at=datetime.fromisoformat(ex["fetched_at"]))
    for raw in ex["raw_receipts"]:
        at = datetime.fromisoformat(raw["fetched_at"])
        assert sha256(raw["raw_text"].encode()).hexdigest() == raw["content_hash"]
        body = json.loads(raw["raw_text"])
        rows = reports.parse_twse_ex_dividend_history(body)
        entries = reports._ExDividendRows(rows, SimpleNamespace(text=raw["raw_text"], url=raw["url"], json=lambda: body),
            venue="TWSE", first=date.fromisoformat(raw["date_from"]), last=date.fromisoformat(raw["date_to"]))
        entries.raw_receipt["fetched_at"] = raw["fetched_at"]
        for row in entries:
            row["lineage"]["fetched_at"] = raw["fetched_at"]
        _save(path, {"entries": entries, "raw_receipts": [entries.raw_receipt]}, at=at,
              key="twse_ex_dividend_history", merge_entries=True)

    notice = next(raw for raw in raw_by_id.values() if raw["content_hash"] ==
                  "a331544cc59eb4f614a9ea7188de1f551043352e52454095c2d8df042b401534")
    damaged = [item for item in ref_provider["entries"] if item["stock_id"] in {"2327", "2832", "2314"}
               and item["lineage"]["raw_receipt_id"] == notice["receipt_id"]]
    preserved = owner.read_taiwan_corporate_event_cache(path=path)
    preserved["providers"][KEY]["raw_receipts"].append(notice)
    preserved["providers"][KEY]["entries"].extend(damaged)
    path.write_text(json.dumps(preserved), encoding="utf-8")
    owner.invalidate_taiwan_corporate_event_cache()
    # Compete with the genuine saved announcement using a fresh fixture page
    # that contains no matching historical notice.
    now = datetime.now(timezone.utc)
    recent_unrelated = _notice("Current announcements contain no past halt notice.", "2327", at=now)
    _save(path, recent_unrelated, at=now, merge_instrument_evidence=True)
    monkeypatch.setattr("socket.socket.connect", lambda *a, **k: pytest.fail("cache replay must not fetch"))
    # Use the actual repair entry point to reparse the old body into qualified facts.
    for symbol, day in (("2327", date(2022, 10, 28)), ("2327", date(2025, 8, 22)),
                        ("2832", date(2025, 10, 22)), ("2314", date(2025, 10, 8))):
        repaired = owner.refresh_taiwan_instrument_event_history(instrument=_stock(symbol),
            start_date=day, end_date=day, cache_path=path)
        assert repaired["status"] == "success" and repaired["acquisition_reused"]
        assert repaired["request_count"] == 0
        evidence = owner.read_taiwan_instrument_event_evidence(instrument=_stock(symbol), available_at=cutoff, path=path)
        assert owner.resolve_taiwan_historical_status(evidence, instrument=_stock(symbol), trade_date=day)

    for symbol in ("3711", "2344"):
        first, last = date(2025, 11, 6), date(2026, 11, 27)
        history = owner.taiwan_analysis_event_history(instrument=_stock(symbol), start=first, anchor=last,
            available_at=cutoff, cache_path=path)
        assert set(history["family_coverage"]) == {"capital_reduction", "par_change", "ex_dividend"}
        assert all(window["status"] == "complete" for window in history["family_coverage"].values())
        earlier = []
        from app.market.trading_calendar import previous_taiwan_trading_day
        for event in history["results"]:
            inputs = event.get("adjustment_inputs")
            if inputs:
                earlier.append((previous_taiwan_trading_day(event["start_date"], include_value=False), inputs["preclose"]))
        bars = _bars(raw_template, symbol, (first, "100"), *sorted(earlier), (last, "100"))
        _, basis = TaiwanBarService(None).analysis_daily_prices(bars, anchor=last, requested_at=cutoff)
        assert basis["status"] == "ready" and basis["event_factors"]

    instrument = _stock("2327")
    first, last = date(2022, 10, 19), date(2025, 8, 26)
    history = owner.taiwan_analysis_event_history(instrument=instrument, start=first, anchor=last,
        available_at=cutoff, cache_path=path)
    assert all(window["status"] == "complete" for window in history["family_coverage"].values())
    bars = _bars(raw_template, "2327", (first, "268"), (date(2022, 10, 31), "367"),
                 (date(2023, 7, 4), "497.5"), (date(2024, 6, 26), "763"), (date(2025, 6, 12), "487"),
                 (date(2025, 8, 13), "546"), (date(2025, 8, 25), "143"), (last, "138.5"))
    adjusted, basis = TaiwanBarService(None).analysis_daily_prices(bars, anchor=last, requested_at=cutoff)
    assert basis["status"] == "ready"
    factors = {item["effective_date"]: Decimal(item["factor"]) for item in basis["event_factors"]}
    assert factors["2022-10-31"] == Decimal("334.15") / Decimal(268)
    assert factors["2025-08-25"] == Decimal("0.25")
    assert [item.start_at for item in adjusted] == [item.start_at for item in bars]
    forbidden = {date(2022, 10, 28), date(2025, 8, 22)}
    assert forbidden.isdisjoint({item.start_at.date() for item in adjusted})
    from app.market.tw_bar_aggregation import aggregate_daily_1d
    monthly = aggregate_daily_1d(adjusted, target_interval="1mo")
    assert monthly[0].start_at.date() == first and monthly[-1].end_at.date() == last
    assert monthly[-1].close_price == Decimal("138.5")
