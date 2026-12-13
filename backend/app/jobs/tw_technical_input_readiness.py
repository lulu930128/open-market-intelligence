"""Common bounded write-side preparation for Taiwan technical inputs.

Consumers supply identities and an event-date cap. Only this job boundary plans
repairs, invokes existing write owners and verifies canonical/technical rereads.
"""
from datetime import date, datetime, time, timedelta, timezone
import logging
from time import monotonic
from typing import Literal

from app.market.backfill import _missing_price_plan, backfill_tpex_trading_stock, backfill_twse_stock_day
from app.market.service import list_stock_ohlc_chart_data
from app.market.technical_report import build_stock_technical_report
from app.market.tw_corporate_events import refresh_taiwan_instrument_event_history, refresh_taiwan_price_basis_events
from app.market.tw_instrument import resolve_taiwan_instrument
from app.market.exchange_calendar_cache import exchange_calendar_read_scope
from app.market.tw_bar_service import taiwan_bar_read_scope
from app.market.providers.tw_trading_status import instrument_event_history_supported

logger = logging.getLogger(__name__)

FIXED_MONTHLY_REPORT_SCOPE = "fixed_monthly_report"
RESEARCH_REPAIR_SCOPES = {"mid_swing", "screening_daily", "fixed_postclose", "price_map_daily", FIXED_MONTHLY_REPORT_SCOPE}


def read_taiwan_middle_gaps(db, *, stock_id, basis, cutoff):
    """Exact internal gaps from canonical day-state, never natural-day subtraction."""
    from app.market.tw_bar_service import TaiwanBarService
    from app.market.tw_daily_day_state import TaiwanDailyState
    from app.market_data.contracts import InstrumentTradability
    from app.market.trading_calendar import TAIWAN_TZ
    series = TaiwanBarService(db).read_bars(instrument_id=stock_id, interval="1d",
        to_time=datetime.combine(basis, time.max, TAIWAN_TZ), requested_at=cutoff,
        include_partial=False, limit=300)
    dates = [bar.start_at.astimezone(TAIWAN_TZ).date() for bar in series.bars]
    gaps, blocked = [], []
    if not dates:
        blocked.append({"trade_date": str(basis), "reasons": ["CANONICAL_COMPLETED_HISTORY_MISSING"]})
    if dates:
        for state in series.day_states:
            if not min(dates) < state.trade_date < min(max(dates), basis):
                continue  # No pre-listing/leading, current-day or future backfill.
            if state.state == TaiwanDailyState.MISSING_EVIDENCE:
                if (state.market_open is True and state.expected_session
                        and state.instrument_status == InstrumentTradability.TRADABLE
                        and "OFFICIAL_DAILY_EVIDENCE_REQUIRED" in state.blockers
                        and "HISTORICAL_INSTRUMENT_STATUS_UNKNOWN" not in state.blockers):
                    gaps.append(state.trade_date)
                else:
                    blocked.append({"trade_date": str(state.trade_date), "reasons": list(state.blockers)})
            elif state.blockers:
                blocked.append({"trade_date": str(state.trade_date), "reasons": list(state.blockers)})
    return {"missing_dates": [str(day) for day in gaps], "blocked": blocked}


def repair_taiwan_middle_gaps(db, *, stock_id, market, basis, cutoff, attempts, budget, persist, clock):
    """One short monthly-owner call per symbol/month/day, with canonical reread.

    The scheduler passes its existing checkpoint ledger and persists the claim
    before IO. This does not call the broader multi-month/event preparation.
    """
    before = read_taiwan_middle_gaps(db, stock_id=stock_id, basis=basis, cutoff=cutoff)
    result = {"stock_id": stock_id, "before": before, "after": before, "status": "not_attempted",
              "next_action": "REVIEW_CANONICAL_BLOCKERS"}
    if not before["missing_dates"]:
        result["status"] = "blocked" if before["blocked"] else "ready"
        return result
    start = date.fromisoformat(before["missing_dates"][0])
    key = f"{stock_id}:{start:%Y-%m}"
    if key in attempts:
        return {**result, "status": "deferred", "reason": "GAP_ALREADY_ATTEMPTED_TODAY", "next_action": "WAIT_NEXT_TRADING_DAY"}
    remaining = budget["deadline"] - monotonic()
    if budget["remaining_calls"] <= 0 or remaining <= 1:
        return {**result, "status": "deferred", "reason": "GAP_IO_OR_TIME_BUDGET", "next_action": "NEXT_BOUNDED_BATCH"}
    owner = {"TWSE": backfill_twse_stock_day, "TPEX": backfill_tpex_trading_stock}.get(market)
    if owner is None:
        return {**result, "status": "blocked", "reason": "UNSUPPORTED_OFFICIAL_HISTORY_OWNER"}
    # One month request; parse/write only this small range of known gap dates.
    days = [date.fromisoformat(value) for value in before["missing_dates"]]
    end = start
    while (end + timedelta(days=1) in days and end + timedelta(days=1) <= start + timedelta(days=6)
           and (end + timedelta(days=1)).strftime("%Y-%m") == start.strftime("%Y-%m")):
        end += timedelta(days=1)  # Never replace a known/unknown intervening day.
    attempts[key] = {"stock_id": stock_id, "start": str(start), "end": str(end),
                     "attempted_at": clock().isoformat(), "status": "attempting"}
    budget["remaining_calls"] -= 1
    persist()
    db.rollback()  # No read transaction is held across external IO.
    try:
        receipt = owner(db=db, stock_id=stock_id, start_date=start, end_date=end,
            skip_existing_months=False, sleep_seconds=0, timeout_seconds=min(8, remaining / 2))
        db.rollback()
        after = read_taiwan_middle_gaps(db, stock_id=stock_id, basis=basis, cutoff=clock())
        result.update(after=after, status="repaired" if not after["missing_dates"] else "unresolved",
                      owner_status=receipt.get("status"), owner_receipts=[
                          {key: row.get(key) for key in ("month", "status", "raw_result_id", "http_status_code", "error_message")}
                          for row in receipt.get("months", [])])
    except Exception as error:
        db.rollback()
        result.update(status="error", reason=type(error).__name__ + ":" + str(error)[:300],
                      next_action="REVIEW_PROVIDER_FAILURE_OR_NEXT_TRADING_DAY")
        logger.exception("Bounded Taiwan middle-gap repair failed symbol=%s", stock_id)
    attempts[key].update(result)
    persist()
    return result


def _quantity_repair_dates(db, stock_id, to_date, *qualities, windows=()):
    gaps = [gap for quality in qualities if quality
            if (gap := (quality.get("availability") or {}).get("daily_quantity_gap"))]
    if gaps:
        first = min(date.fromisoformat(str(gap["from_date"])) for gap in gaps)
        last = max(date.fromisoformat(str(gap["to_date"])) for gap in gaps)
        windows = (*windows, (first, last))
    dates = set()
    for first, last in sorted(windows):
        end = min(last, to_date)
        if first <= end:
            dates.update(_missing_price_plan(db, stock_id, first, end)["dates"])
    return [day.isoformat() for day in sorted(dates)]


def read_taiwan_technical_input(db, *, stock_id, to_date, bars=90, include_historical_states=False):
    chart = list_stock_ohlc_chart_data(db=db, stock_id=stock_id, timeframe="daily", bars=bars,
        ensure_history=False, include_intraday=False, to_date=to_date)
    report = build_stock_technical_report(db=db, stock_id=stock_id, timeframe="daily",
        include_intraday=False, include_volume_pace=False, to_date=to_date)
    quality = (report.get("data") or {}).get("input_quality") or {}
    value = {**{key: chart.get(key) for key in (
        "available_bar_count", "expected_minimum_bar_count", "coverage_status", "from_date", "to_date")},
        "technical_decision_usable": quality.get("decision_usable") is True
            and report.get("decision_usable") is not False
            and report.get("status") not in {"partial", "missing", "unavailable"},
        "technical_status": report.get("status") or quality.get("status"),
        "technical_reasons": quality.get("reason_codes") or report.get("missing") or [],
        "history_coverage": quality.get("history_coverage") or {},
        "analysis_basis": quality.get("analysis_basis"),
        "day_state_blockers": [item for item in quality.get("day_state_blockers", [])
                               if item["trade_date"] <= to_date.isoformat()],
        "technical_limitations": quality.get("canonical_limitations") or []}
    value["quantity_repair_dates"] = _quantity_repair_dates(db, stock_id, to_date, quality)
    if include_historical_states:
        # Only the historical planner needs the large in-memory day-state graph.
        # Existing preparation/report receipts retain their original shape.
        value.update(required_bars=quality.get("required_bars"),
            decision_window=quality.get("decision_window") or {}, day_states=quality.get("day_states") or [],
            history_coverage=quality.get("history_coverage") or {},
            earliest_available_trade_date=chart.get("earliest_available_trade_date"))
    value["evidence_requirements"] = plan_taiwan_technical_evidence_requirements(value)
    return value


def _ready(value):
    if value.get("repair_scope") == FIXED_MONTHLY_REPORT_SCOPE:
        return value.get("technical_decision_usable") is True
    return (not value.get("quantity_repair_dates") and value.get("coverage_status") == "complete" and value.get("technical_decision_usable") is True
            and (value.get("repair_scope") not in {"mid_swing", "fixed_postclose"} or value.get("weekly_decision_usable") is True)
            and (value.get("repair_scope") != "fixed_postclose" or value.get("monthly_decision_usable") is True
                 and not value.get("history_requirement", {}).get("blocked_reason")
                 and {b.get("period") for b in value.get("analysis_bases", ()) if b.get("status") == "ready"}
                     == {"daily", "weekly", "monthly"}))


@exchange_calendar_read_scope()
def mid_swing_history_requirement(to_date, *, daily_only=False, include_monthly=False, daily_sessions=None):
    """Use the method owner's daily and completed-period requirements.

    Calendar knowledge is required. No weekday fallback, listing-date inference,
    or arbitrary multi-year bootstrap is used here. Fixed research also consumes full months.
    """
    from app.market.technical_evidence import period_research_input_requirement, daily_research_seed_bars
    from app.market.technical_parameters import get_technical_analysis_parameters
    from app.market.trading_calendar import has_taiwan_calendar_year, is_taiwan_trading_day
    parameters = get_technical_analysis_parameters()
    period = period_research_input_requirement(parameters)
    weekly = period["required_bars"]
    daily = daily_sessions if daily_sessions is not None else daily_research_seed_bars(parameters)
    if daily_only:
        weekly = 0
    current_week = to_date - timedelta(days=to_date.weekday())
    sessions, weeks, months = [], set(), set()
    day = to_date
    while True:
        if not has_taiwan_calendar_year(day.year):
            return {"required_daily_bars": daily, "required_weekly_bars": weekly,
                    **({"required_monthly_bars": period["required_bars"]} if include_monthly else {}),
                    "from_date": min(sessions) if sessions else None, "to_date": to_date,
                    "unknown_calendar_year": day.year,
                    "blocked_reason": "MARKET_CALENDAR_COVERAGE_UNKNOWN"}
        if is_taiwan_trading_day(day):
            sessions.append(day)
            if day.replace(day=1) < to_date.replace(day=1):
                months.add(day.replace(day=1))
            week = day - timedelta(days=day.weekday())
            if week < current_week:
                weeks.add(week)
        if (len(sessions) >= daily and (daily_only or len(weeks) >= weekly)
                and (not include_monthly or len(months) >= period["required_bars"])):
            start = sessions[-1] if daily_only else min(sessions[-1], min(weeks))
            if include_monthly:
                start = min(start, min(months))
            return {"required_daily_bars": daily, "required_weekly_bars": weekly,
                    **({"required_monthly_bars": period["required_bars"]} if include_monthly else {}),
                    "from_date": start, "to_date": to_date}
        day -= timedelta(days=1)


def _monthly_report_quantity_repair_dates(db, *, stock_id, start, end, completed, methods):
    from app.market.trading_calendar import TAIWAN_TZ

    windows = set()
    volume_reasons = {"TW_TECHNICAL_SEED_VOLUME_MISSING", "TW_TECHNICAL_WINDOW_VOLUME_MISSING"}
    for name in ("volume_ma", "mfi"):
        method = methods[name]
        scope = method.input_scope
        if scope.from_time is None or scope.to_time is None or not volume_reasons.intersection(method.reason_codes):
            continue
        first, last = datetime.fromisoformat(scope.from_time), datetime.fromisoformat(scope.to_time)
        for bar in completed:
            if bar.volume is None and first <= bar.start_at <= last:
                month = bar.start_at.astimezone(TAIWAN_TZ).date().replace(day=1)
                windows.add((max(start, month), min(end, bar.end_at.astimezone(TAIWAN_TZ).date())))
    return _quantity_repair_dates(db, stock_id, end, windows=windows)


def _read_fixed_monthly_report_input(db, *, stock_id, basis, mode, knowledge_cutoff):
    from app.market.technical_evidence import PERIOD_REPORT_METHOD_IDS
    from app.market.technical_parameters import get_technical_analysis_parameters
    from app.market.technical_read_contract import TechnicalResearchRequirement, digest, technical_input_fingerprint
    from app.market.technical_report import AGGREGATED_REPORT_BARS
    from app.market.trading_calendar import TAIWAN_TZ
    from app.market.tw_bar_service import TaiwanBarService
    from app.market.tw_technical_service import TaiwanTechnicalService

    if mode == "point_in_time" and knowledge_cutoff is None:
        raise ValueError("POINT_IN_TIME_REQUIRES_KNOWLEDGE_CUTOFF")
    cutoff = knowledge_cutoff or datetime.now(timezone.utc)
    if isinstance(cutoff, str):
        cutoff = datetime.fromisoformat(cutoff)
    if cutoff.utcoffset() is None:
        raise ValueError("KNOWLEDGE_CUTOFF_REQUIRES_TIMEZONE")
    parameters = get_technical_analysis_parameters()
    limit = AGGREGATED_REPORT_BARS["monthly"]
    series = TaiwanBarService(db).read_bars(
        instrument_id=stock_id, interval="1mo", limit=limit, include_partial=True,
        to_time=datetime.combine(basis, time.max, TAIWAN_TZ), requested_at=cutoff,
        price_view="analysis", analysis_anchor=basis,
    )
    # Match the public report's calculation and qualify only its consumed methods.
    technical = TaiwanTechnicalService().calculate(series, parameters=parameters)
    methods = sorted(PERIOD_REPORT_METHOD_IDS | {"support_resistance"})
    selected = {name: technical.availability.methods[name] for name in methods}
    minimum = max(technical.warmup[name]["required_bars"] for name in methods)
    demand = TechnicalResearchRequirement(
        symbol=series.instrument.symbol, venue=series.instrument.venue,
        instrument_type=series.instrument.instrument_type.value, basis=basis, analysis_anchor=basis,
        consumer=FIXED_MONTHLY_REPORT_SCOPE, mode=mode,
        pit_cutoff=cutoff if mode == "point_in_time" else None, parameter_revision=parameters.revision,
        methods={"1mo": methods}, windows={"1mo": {
            "read_limit": limit, "minimum_sessions": minimum, "algorithm_version": technical.algorithm_version,
            "methods": {name: {"required_bars": technical.warmup[name]["required_bars"],
                               "required_fields": method.required_fields,
                               "seed_policy": method.seed_policy or method.dependency}
                        for name, method in selected.items()},
        }},
    )
    window = technical.input_quality.get("decision_window") or {}
    reasons = sorted({reason for method in selected.values() for reason in method.reason_codes})
    usable = (technical.decision_bar_count > 0 and window.get("eligible") is True and window.get("continuous") is True
        and all(method.numeric_status == "available" and method.research_usable
                and "OFFICIAL_FINAL_PENDING" not in method.reason_codes for method in selected.values()))
    start = series.history.requested_from.astimezone(TAIWAN_TZ).date()
    listing = _historical_listing_boundary(db, instrument=series.instrument, cutoff=cutoff)
    if listing is not None:
        start = max(start, date.fromisoformat(listing["listed_date"]))
    # A missing last session can make a historical month appear partial. Retain
    # the requested window; day_states already exclude not-yet-due daily gaps.
    seed_end = min(basis, series.history.requested_to.astimezone(TAIWAN_TZ).date())
    states = [state for state in series.day_states if start <= state.trade_date <= seed_end]
    quantity_dates = _monthly_report_quantity_repair_dates(db, stock_id=stock_id, start=start, end=seed_end,
        completed=series.bars[:technical.decision_bar_count], methods=selected)
    coverage = {**technical.input_quality.get("history_coverage", {}),
                "calendar_unknown_years": sorted({item.trade_date.year for item in states if item.market_open is None})}
    fingerprint = digest([demand.identity, technical_input_fingerprint(series, technical), str(start), listing])
    return {"requirement": demand.model_dump(mode="json"), "requirement_identity": demand.identity,
        "dependency_fingerprint": fingerprint,
        "input_receipt": {"basis": str(basis), "knowledge_cutoff": cutoff.isoformat(),
            "requirement_identity": demand.identity, "dependency_fingerprint": fingerprint,
            "intervals": {"1mo": {"seed_read_limit": limit, "from_date": str(start), "to_date": str(seed_end),
                "completed_bars": technical.decision_bar_count,
                "methods": {name: method.model_dump(mode="json") for name, method in selected.items()}}}},
        "repair_scope": FIXED_MONTHLY_REPORT_SCOPE, "venue": series.instrument.venue,
        "available_bar_count": len(series.bars), "required_bars": minimum,
        "coverage_status": "complete" if series.history.requested_coverage_satisfied else "partial",
        "technical_decision_usable": usable, "technical_reasons": reasons, "decision_window": window,
        "history_coverage": coverage, "listing_boundary": listing, "quantity_repair_dates": quantity_dates,
        "repair_from_date": start,
        "analysis_bases": [{"period": "monthly", **series.analysis_basis}] if series.analysis_basis and series.bars else [],
        "instrument_event_history_supported": instrument_event_history_supported(series.instrument.venue),
        "day_states": [item.model_dump(mode="json") for item in states]}


@exchange_calendar_read_scope()
@taiwan_bar_read_scope()
def read_taiwan_historical_repair_input(db, *, stock_id, to_date, research_mode="current_basis",
                                      knowledge_cutoff=None, frozen_policy=None, screening_history_sessions=None,
                                      repair_scope: Literal["daily", "mid_swing", "screening_daily", "fixed_postclose",
                                                            "price_map_daily", "fixed_monthly_report"] = "daily"):
    """Recover older blocker eligibility through the canonical Bar owner.

    Outward day_states may be a bounded recent projection while the blocker
    list names older dates. A blocker alone never proves calendar/tradability.
    Explicit from_time bypasses latest-candidate lookback discovery; only the
    named dates are consumed, with no provider or persistence side effects.
    """
    from app.market.tw_bar_service import TaiwanBarService
    from app.market.trading_calendar import TAIWAN_TZ
    if repair_scope == FIXED_MONTHLY_REPORT_SCOPE:
        return _read_fixed_monthly_report_input(db, stock_id=stock_id, basis=to_date, mode=research_mode,
                                               knowledge_cutoff=knowledge_cutoff)
    if repair_scope in RESEARCH_REPAIR_SCOPES:
        # Prepare the superset consumed by discovery, Price Map and its report;
        # the final research owner still evaluates its own unchanged scope.
        from app.market.tw_technical_service import TaiwanTechnicalService
        from app.market.technical_evidence import (MAP_INDICATOR_METHOD_IDS, PERIOD_SCORE_METHOD_IDS,
            daily_research_seed_bars, fixed_research_method_ids, period_research_input_requirement)
        from app.market.technical_parameters import get_technical_analysis_parameters
        from app.market.technical_read_contract import TechnicalResearchRequirement, digest, technical_input_fingerprint
        from app.research.observation_screening import minimum_screening_sessions, read_settings, screening_method_ids
        from app.research.screening_frozen_settings import parse_frozen_settings
        if research_mode == "point_in_time" and knowledge_cutoff is None:
            raise ValueError("POINT_IN_TIME_REQUIRES_KNOWLEDGE_CUTOFF")
        cutoff = knowledge_cutoff or datetime.now(timezone.utc)
        if isinstance(cutoff, str):
            cutoff = datetime.fromisoformat(cutoff)
        if cutoff.utcoffset() is None:
            raise ValueError("KNOWLEDGE_CUTOFF_REQUIRES_TIMEZONE")
        parameters = get_technical_analysis_parameters()
        screening = repair_scope == "screening_daily"
        daily_only = screening or repair_scope == "price_map_daily"
        policy = (parse_frozen_settings(frozen_policy) if frozen_policy is not None
                  else read_settings(db) if screening else None)
        daily_limit = daily_research_seed_bars(parameters)
        series = TaiwanBarService(db).read_bars(instrument_id=stock_id, interval="1d",
            to_time=datetime.combine(to_date, time.max, TAIWAN_TZ),
            requested_at=cutoff, include_partial=False,
            limit=daily_limit, price_view="analysis", analysis_anchor=to_date)
        map_methods = MAP_INDICATOR_METHOD_IDS | {"volume_ma", "pvo"}
        daily_methods = (screening_method_ids(policy.screening) if screening else
                         fixed_research_method_ids(parameters, "1d") if repair_scope == "fixed_postclose" else
                         map_methods if daily_only else map_methods | {"ma", "atr_dmi_adx"})
        technical = TaiwanTechnicalService().calculate(series, parameters=parameters, method_ids=daily_methods)
        quality = technical.input_quality
        days = [bar.start_at.astimezone(TAIWAN_TZ).date() for bar in series.bars]
        minimum_daily = max((method["required_bars"] for method in technical.warmup.values()), default=1)
        if screening:
            minimum_daily = max(minimum_daily, minimum_screening_sessions(policy.screening, parameters))
        # Pre-versioned screening jobs can owe the whole recorded Wilder
        # window. A shorter valid warmup does not discharge those dates.
        # Keep the method minimum separate for a verified shorter listing.
        if screening_history_sessions is not None and (
                not screening or type(screening_history_sessions) is not int
                or not 1 <= screening_history_sessions <= daily_limit):
            raise ValueError("SCREENING_HISTORY_WINDOW_INVALID")
        history_sessions = max(minimum_daily, screening_history_sessions or 0)
        requirement = mid_swing_history_requirement(to_date, daily_only=daily_only,
            include_monthly=repair_scope == "fixed_postclose", daily_sessions=history_sessions)
        start = requirement.get("from_date")
        # Retain every observed bar actually consumed by the Wilder seed, and
        # scan known interior gaps. A healthy short seed need not fill a read limit.
        if days:
            start = min(start, days[0]) if start is not None else days[0]
        weekly_technical = None
        if not daily_only:
            weekly = TaiwanBarService(db).read_bars(instrument_id=stock_id, interval="1w",
                to_time=datetime.combine(to_date + timedelta(days=1), time.min, TAIWAN_TZ),
                requested_at=cutoff, include_partial=False,
                limit=period_research_input_requirement(get_technical_analysis_parameters())["read_limit"],
                price_view="analysis", analysis_anchor=to_date)
            weekly_methods = (fixed_research_method_ids(parameters, "1w") if repair_scope == "fixed_postclose"
                              else PERIOD_SCORE_METHOD_IDS | MAP_INDICATOR_METHOD_IDS)
            weekly_technical = TaiwanTechnicalService().calculate(weekly, parameters=parameters, method_ids=weekly_methods)
        monthly_technical = None
        if repair_scope == "fixed_postclose":
            monthly = TaiwanBarService(db).read_bars(instrument_id=stock_id, interval="1mo",
                to_time=datetime.combine(to_date + timedelta(days=1), time.min, TAIWAN_TZ),
                requested_at=cutoff, include_partial=False,
                limit=period_research_input_requirement(get_technical_analysis_parameters())["read_limit"],
                price_view="analysis", analysis_anchor=to_date)
            monthly_technical = TaiwanTechnicalService().calculate(monthly, parameters=parameters,
                method_ids=fixed_research_method_ids(parameters, "1mo"))
        intervals = [(series, technical)]
        if weekly_technical is not None:
            intervals.append((weekly, weekly_technical))
        if monthly_technical is not None:
            intervals.append((monthly, monthly_technical))
        for period_series, _ in intervals[1:]:
            if period_series.bars:
                first = period_series.bars[0].start_at.astimezone(TAIWAN_TZ).date()
                start = min(start, first) if start is not None else first
        listing = _historical_listing_boundary(db, instrument=series.instrument, cutoff=cutoff)
        if start is not None and listing is not None:
            start = max(start, date.fromisoformat(listing["listed_date"]))
        states = series.day_states
        from app.market.trading_calendar import is_taiwan_trading_day
        observed_days = {state.trade_date for state in states}
        range_observed = start is not None and all(
            not is_taiwan_trading_day(start + timedelta(days=offset))
            or start + timedelta(days=offset) in observed_days
            for offset in range((to_date - start).days + 1))
        # Day-state coverage, not the first price row, establishes that this
        # required range has already been read by the canonical owner.
        if start is not None and not range_observed:
            page_start = start
            states = []
            while page_start <= to_date:
                # read_bars accepts at most 5000 observations per call.
                page_end = min(to_date, page_start + timedelta(days=4999))
                history = TaiwanBarService(db).read_bars(instrument_id=stock_id, interval="1d",
                    from_time=datetime.combine(page_start, time.min, TAIWAN_TZ),
                    to_time=datetime.combine(page_end, time.max, TAIWAN_TZ),
                    requested_at=cutoff, include_partial=False, limit=(page_end - page_start).days + 1)
                states.extend(history.day_states)
                page_start = page_end + timedelta(days=1)
        method_sets = {b.requested_interval: tuple(sorted(k for k, w in t.warmup.items()
                       if w["status"] != "unavailable")) for b, t in intervals}
        period_limits = period_research_input_requirement(parameters)
        windows = {b.requested_interval: {
            "read_limit": daily_limit if b.requested_interval == "1d" else period_limits["read_limit"],
            "minimum_sessions": history_sessions if b.requested_interval == "1d"
                else max(t.warmup[k]["required_bars"] for k in method_sets[b.requested_interval]),
            "algorithm_version": t.algorithm_version,
            "methods": {k: {"required_bars": t.warmup[k]["required_bars"], "required_fields": m.required_fields,
                            "seed_policy": m.seed_policy or m.dependency}
                        for k, m in t.availability.methods.items() if k in method_sets[b.requested_interval]}
        } for b, t in intervals}
        demand = TechnicalResearchRequirement(symbol=stock_id, venue=series.instrument.venue,
            instrument_type=series.instrument.instrument_type.value, basis=to_date, analysis_anchor=to_date,
            consumer=repair_scope, mode=research_mode, pit_cutoff=cutoff if research_mode == "point_in_time" else None,
            settings_revision=policy.revision if policy else None, parameter_revision=parameters.revision,
            methods=method_sets, windows=windows)
        observed = {b.requested_interval: {
            "seed_read_limit": windows[b.requested_interval]["read_limit"],
            "first_bar": b.bars[0].start_at.isoformat() if b.bars else None,
            "last_bar": b.bars[-1].start_at.isoformat() if b.bars else None,
            "methods": {k: {**m.model_dump(mode="json"), "required_bars": t.warmup[k]["required_bars"]}
                        for k, m in t.availability.methods.items() if k in demand.methods[b.requested_interval]},
            "fingerprint": technical_input_fingerprint(b, t)} for b, t in intervals}
        fingerprint = digest([demand.identity, {k: v["fingerprint"] for k, v in observed.items()}])
        quantity_dates = _quantity_repair_dates(db, stock_id, to_date, *(t.input_quality for _, t in intervals))
        reasons = list(quality.get("reason_codes", []))
        if daily_only:
            if not days or days[-1] != to_date:
                reasons.append("DAILY_BASIS_MISMATCH")
            if screening and len(days) < minimum_daily:
                reasons.append("SCREENING_WINDOW_INCOMPLETE")
            if screening and policy.screening.volume.enabled:
                volume_window = series.bars[-(policy.screening.volume.lookback + 1):]
                quantity_dates = sorted(set(quantity_dates) | {str(b.start_at.astimezone(TAIWAN_TZ).date())
                    for b in volume_window if b.volume is None})
                if len(volume_window) <= policy.screening.volume.lookback:
                    reasons.append("SCREENING_WINDOW_INCOMPLETE")
                elif any(b.volume is None for b in volume_window) or not any(b.volume.value for b in volume_window[:-1]):
                    reasons.append("VOLUME_BASELINE_UNKNOWN")
        return {"requirement": demand.model_dump(mode="json"), "requirement_identity": demand.identity,
            "dependency_fingerprint": fingerprint,
            "input_receipt": {"basis": str(to_date), "knowledge_cutoff": cutoff.isoformat(),
                              "requirement_identity": demand.identity, "dependency_fingerprint": fingerprint,
                              "intervals": observed},
            "monthly_decision_usable": monthly_technical.decision_usable if monthly_technical else None,
            "analysis_bases": [{"period": name, **(q.get("analysis_basis") or {"status": "unavailable"})}
                for name, q in (({"1d": "daily", "1w": "weekly", "1mo": "monthly"}[b.requested_interval],
                                 t.input_quality) for b, t in intervals)],
            "venue": series.instrument.venue, "repair_scope": repair_scope, "available_bar_count": len(days),
            "quantity_repair_dates": quantity_dates,
            "instrument_event_history_supported": instrument_event_history_supported(series.instrument.venue),
            "coverage_status": "complete" if series.history.requested_coverage_satisfied else "partial",
            "technical_decision_usable": technical.decision_usable and not reasons,
            "technical_reasons": list(dict.fromkeys(reasons)),
            "required_bars": quality.get("required_bars"), "decision_window": quality.get("decision_window", {}),
            "history_coverage": quality.get("history_coverage", {}),
            "earliest_available_trade_date": min(days) if days else None,
            "from_date": min(days) if days else None, "to_date": max(days) if days else None,
            "repair_from_date": start, "history_requirement": requirement, "listing_boundary": listing,
            "weekly_decision_usable": weekly_technical.decision_usable if weekly_technical else None,
            "weekly_completed_bar_count": weekly_technical.decision_bar_count if weekly_technical else None,
            "weekly_required_bars": requirement["required_weekly_bars"],
            "day_states": [item.model_dump(mode="json") for item in states],
            "day_state_blockers": quality.get("day_state_blockers", [])}
    if repair_scope != "daily":
        raise ValueError("Unsupported historical repair scope")
    value = read_taiwan_technical_input(db, stock_id=stock_id, to_date=to_date, include_historical_states=True)
    states = {item["trade_date"]: item for item in value["day_states"]}
    missing = {item["trade_date"] for item in value["day_state_blockers"]
               if item["trade_date"] not in states
               and 0 <= (to_date - date.fromisoformat(item["trade_date"])).days <= 5000}
    if missing:
        series = TaiwanBarService(db).read_bars(instrument_id=stock_id, interval="1d",
            from_time=datetime.combine(date.fromisoformat(min(missing)), time.min, TAIWAN_TZ),
            to_time=datetime.combine(date.fromisoformat(max(missing)), time.max, TAIWAN_TZ),
            requested_at=datetime.now(timezone.utc), include_partial=False, limit=5000)
        states.update({item.trade_date.isoformat(): item.model_dump(mode="json")
                       for item in series.day_states if item.trade_date.isoformat() in missing})
    venue = resolve_taiwan_instrument(db, stock_id).venue
    return {**value, "day_states": list(states.values()), "venue": venue,
            "instrument_event_history_supported": instrument_event_history_supported(venue)}


def _plan_event_inputs(inputs, dates, blocked, *, through, period, annual_requests, listed_since=None):
    """The event owner supplies the gap's effective dates and qualified operation."""
    for item in inputs:
        start = date.fromisoformat(item["from_date"])
        if listed_since is not None:
            start = max(start, listed_since)
        end = min(through, date.fromisoformat(item["to_date"]))
        if end < start:
            continue
        operation = item.get("operation")
        if not operation:
            blocked.append({"trade_date": str(end), "period": period, "event_gap": item,
                            "reasons": [item["input"]]})
        elif operation.startswith("annual_"):
            for year in range(start.year, end.year + 1):
                last = str(min(end, date(year, 12, 31)))
                first = str(max(start, date(year, 1, 1)))
                dates.setdefault(last, []).append(operation)
                options = annual_requests.setdefault(last, {}).setdefault(operation, {"date_from": first, "force": False})
                options["date_from"] = min(first, options["date_from"])
                options["force"] |= item["input"] in {"event_receipt", "unqualified_window", "event_adjustment_inputs"}
        else:
            for offset in range((end - start).days + 1):
                dates.setdefault(str(start + timedelta(days=offset)), []).append(operation)


def plan_taiwan_historical_input_repair(value, *, to_date: date):
    """Exact canonical dates only; recent decision gaps precede older history.

    Chart count shortfall is deliberately not a date source. Positive official
    traded prices may resolve historical UNKNOWN, but the job first asks the
    instrument-event owner and always lets canonical readback make that decision.
    """
    if value.get("repair_scope") == FIXED_MONTHLY_REPORT_SCOPE and _ready(value):
        return {"repair_scope": FIXED_MONTHLY_REPORT_SCOPE,
                "requirement_identity": value["requirement_identity"],
                "dependency_fingerprint": value["dependency_fingerprint"],
                "dates": {}, "blocked": [], "unsupported_operations": [], "decision_usable": True}
    reasons = set(value.get("technical_reasons") or ())
    history = (value.get("coverage_status") != "complete"
               or bool((value.get("history_coverage") or {}).get("missing_trading_day_count")))
    decision_gap = (value.get("repair_scope") in {"mid_swing", "fixed_postclose"} and not value.get("weekly_decision_usable")
                    or value.get("repair_scope") == "fixed_postclose" and not value.get("monthly_decision_usable")) or bool(reasons & {
        "TW_TECHNICAL_INSUFFICIENT_BARS", "TW_TECHNICAL_DECISION_WINDOW_GAP",
        "TW_TECHNICAL_BAR_STATE_NOT_ELIGIBLE", "TW_TECHNICAL_SEED_GAP",
    })
    dates = {day: ["daily_backfill"] for day in value.get("quantity_repair_dates", ()) if date.fromisoformat(day) <= to_date}
    blocked = []
    annual_requests = {}
    unsupported = []
    # No pre-listing/leading repair from a chart count deficit. The first known
    # canonical bar or the technical decision window bounds historical intents.
    first = value.get("repair_from_date") or value.get("earliest_available_trade_date") or (value.get("decision_window") or {}).get("from_time")
    lower = date.fromisoformat(str(first)[:10]) if first else None
    is_mid = value.get("repair_scope") in RESEARCH_REPAIR_SCOPES
    listed = (value.get("listing_boundary") or {}).get("listed_date")
    listing_floor = (date.fromisoformat(listed) if listed and value.get("repair_scope") == FIXED_MONTHLY_REPORT_SCOPE
                     else None)
    if is_mid:
        from app.market.providers.twse import twse_calendar_history_year_supported
        requirement = value.get("history_requirement") or {}
        years = set((value.get("history_coverage") or {}).get("calendar_unknown_years", ()))
        if requirement.get("unknown_calendar_year"):
            years.add(requirement["unknown_calendar_year"])
        for year in sorted(years):
            if listed and year < date.fromisoformat(listed).year:
                continue
            key = str(min(to_date, date(year, 12, 31)))
            if twse_calendar_history_year_supported(year):
                dates.setdefault(key, []).append("calendar_year")
            else:
                blocked.append({"trade_date": key, "calendar_year": year, "reasons": ["MARKET_CALENDAR_COVERAGE_UNKNOWN"]})
        if requirement.get("blocked_reason") and not years:
            blocked.append({"trade_date": str(lower or to_date), "reasons": [requirement["blocked_reason"]]})
    seed_gap = ("TW_TECHNICAL_SEED_GAP" in reasons
                or bool((value.get("history_coverage") or {}).get("missing_trading_day_count")))
    max_age = (to_date - lower).days if is_mid and lower else 5000 if seed_gap else 366
    sessions = sorted({item["trade_date"] for item in value.get("day_states", [])
                       if item.get("market_open") is True and item.get("expected_session") is True
                       and item["trade_date"] <= to_date.isoformat()})
    target = max(90, value.get("required_bars") or 60)
    if not is_mid and not seed_gap and lower is not None and len(sessions) >= target:
        lower = max(lower, date.fromisoformat(sessions[-target]))
    for state in value.get("day_states") or ():
        day = date.fromisoformat(state["trade_date"])
        if lower is None or day < lower or day > to_date or (to_date - day).days > max_age:
            continue
        blockers = set(state.get("blockers") or ())
        if not blockers:
            continue
        actions = []
        if state.get("market_open") is True and state.get("expected_session") is True:
            if ("HISTORICAL_INSTRUMENT_STATUS_EVIDENCE_INVALID" in blockers
                    and state.get("status_missing_inputs")):
                _plan_event_inputs(state["status_missing_inputs"], dates, blocked, through=day,
                                   period="daily", annual_requests=annual_requests, listed_since=listing_floor)
                continue
            if state.get("state") == "MISSING_EVIDENCE" and (is_mid or decision_gap or history):
                if "HISTORICAL_INSTRUMENT_STATUS_UNKNOWN" in blockers and value.get("instrument_event_history_supported") is not False:
                    actions.append("instrument_event_refresh")
                if "OFFICIAL_DAILY_EVIDENCE_REQUIRED" in blockers:
                    actions.append("daily_backfill")
            if state.get("state") == "TRADE_ACTIVITY_WITHOUT_PRICE":
                actions.append("daily_backfill")
            event_inputs = (state.get("price_basis") or {}).get("missing_inputs")
            if state.get("state") == "VERIFIED_NO_TRADE" and event_inputs:
                _plan_event_inputs(event_inputs, dates, blocked, through=to_date, period="daily",
                                   annual_requests=annual_requests, listed_since=listing_floor)
                continue
            if (state.get("state") == "VERIFIED_NO_TRADE"
                    and "PRICE_BASIS_EVENT_COVERAGE_REQUIRED" in blockers):
                actions.extend(("instrument_event_refresh", "corporate_event_refresh"))
            if value.get("instrument_event_history_supported") is False and (
                    "HISTORICAL_INSTRUMENT_STATUS_UNKNOWN" in blockers or "instrument_event_refresh" in actions):
                actions = [action for action in actions if action != "instrument_event_refresh"]
                unsupported.append({"trade_date": day.isoformat(), "operation": "instrument_event_refresh",
                                    "reason": "OFFICIAL_INSTRUMENT_HISTORY_ACQUISITION_UNAVAILABLE"})
        if actions:
            dates[day.isoformat()] = list(dict.fromkeys([*dates.get(day.isoformat(), []), *actions]))
        else:
            blocked.append({"trade_date": day.isoformat(), "reasons": sorted(blockers)})
    if is_mid:
        from app.market.providers.tw_corporate_events import PRICE_REFERENCE_REPORTS
        from app.market.trading_calendar import previous_taiwan_trading_day
        for basis in value.get("analysis_bases", ()):
            if "missing_inputs" in basis:
                _plan_event_inputs(basis["missing_inputs"], dates, blocked, through=to_date,
                                   period=basis.get("period"), annual_requests=annual_requests, listed_since=listing_floor)
                continue
            if basis.get("status") == "unavailable":
                blocked.append({"trade_date": str(to_date), "period": basis.get("period"),
                                "reasons": ["TW_ANALYSIS_PRICE_BASIS_UNAVAILABLE"]})
            start = max(lower or date.min, date.fromisoformat(basis.get("required_from") or str(to_date)))
            end = min(to_date, date.fromisoformat(basis.get("required_to") or str(to_date)))
            for issue in basis.get("unresolved", ()):
                reason = issue.get("reason")
                effective = issue.get("effective_date")
                if effective and reason in {"EVENT_PREVIOUS_CANONICAL_CLOSE_MISSING", "EVENT_ADJUSTMENT_INPUTS_MISSING"}:
                    day = date.fromisoformat(effective)
                    if reason == "EVENT_PREVIOUS_CANONICAL_CLOSE_MISSING":
                        day = (date.fromisoformat(issue["previous_trade_date"]) if issue.get("previous_trade_date")
                               else previous_taiwan_trading_day(day, include_value=False))
                    if day <= end:
                        op = "daily_backfill" if reason == "EVENT_PREVIOUS_CANONICAL_CLOSE_MISSING" else "corporate_event_refresh"
                        dates.setdefault(str(day), []).append(op)
                if reason not in {"CORPORATE_ACTION_COVERAGE_INCOMPLETE", "PRICE_BASIS_EVENT_COVERAGE_MISSING"}:
                    continue
                for year in range(start.year, end.year + 1):
                    through = min(end, date(year, 12, 31))
                    actions = dates.setdefault(str(through), [])
                    if reason == "CORPORATE_ACTION_COVERAGE_INCOMPLETE":
                        actions.append("annual_ex_dividend")
                    else:
                        for (venue, family), (_, earliest) in PRICE_REFERENCE_REPORTS.items():
                            if venue != value["venue"] or family.startswith("etf_") or family in issue.get("checked_reference_report_types", []):
                                continue
                            types = issue.get("event_types")
                            if types and family not in types and not (family == "par_change" and "price_basis_change" in types):
                                continue
                            if max(start, date(year, 1, 1)) < earliest:
                                blocked.append({"trade_date": str(min(through, earliest - timedelta(days=1))),
                                    "family": family, "official_from": str(earliest),
                                    "reasons": ["OFFICIAL_REFERENCE_REPORT_BEFORE_ARCHIVE_START"]})
                            if earliest <= through:
                                actions.append("annual_" + family)
        if not dates and not _ready(value):
            reasons = set(value.get("technical_reasons", ()))
            for period in ("weekly", "monthly"):
                if value.get(period + "_decision_usable") is False:
                    reasons.add(period.upper() + "_TECHNICAL_NOT_USABLE")
            blocked.append({"trade_date": str(to_date), "reasons": sorted(reasons) or ["CONSUMER_INPUT_NOT_QUALIFIED"]})
        dates = {day: list(dict.fromkeys(ops)) for day, ops in dates.items() if ops}
    return {**({"repair_scope": value["repair_scope"]} if is_mid else {}),
            **{key: value[key] for key in ("requirement_identity", "dependency_fingerprint") if key in value},
            "dates": dict(sorted(dates.items(), reverse=True)), "blocked": blocked,
            **({"annual_requests": annual_requests} if annual_requests else {}),
            "unsupported_operations": unsupported,
            "decision_usable": _ready(value) and not dates and not blocked}


def _historical_listing_boundary(db, *, instrument, cutoff):
    from app.market.backfill import _historical_listing_boundary as read_boundary
    return read_boundary(db, instrument=instrument, cutoff=cutoff)


def _within_research_window(days, *, basis, lower, operation, planned_dates):
    # An official event can require its reference close before the first seed bar.
    # Only the exact operation/date from this obligation's canonical plan extends its window.
    return bool(days) and all(day <= basis and (lower is not None and day >= lower
        or operation in (planned_dates or {}).get(day.isoformat(), ())) for day in days)


def _repair_execution_lower_bound(basis, repair_scope):
    if repair_scope == FIXED_MONTHLY_REPORT_SCOPE:
        return None  # Exact operations from the freshly read report plan.
    if repair_scope == "daily":
        return basis - timedelta(days=5000)
    return mid_swing_history_requirement(basis, daily_only=repair_scope in {"screening_daily", "price_map_daily"},
        include_monthly=repair_scope == "fixed_postclose").get("from_date")


def execute_taiwan_historical_price_range(db, *, stock_id, basis, days, max_fetch_months,
                                        before_month, after_month, checkpoint, timeout_seconds=8, repair_scope="mid_swing",
                                        planned_dates=None):
    """One bounded historical intent through the existing range writer and cursor."""
    if repair_scope != "daily" and repair_scope not in RESEARCH_REPAIR_SCOPES:
        raise ValueError("Unsupported historical range repair scope")
    parsed = tuple(dict.fromkeys(date.fromisoformat(day) for day in days))
    lower = _repair_execution_lower_bound(basis, repair_scope)
    if (not _within_research_window(parsed, basis=basis, lower=lower, operation="daily_backfill", planned_dates=planned_dates)
            or not 0 < timeout_seconds <= 8):
        raise ValueError("historical price range exceeds its repair scope")
    instrument = resolve_taiwan_instrument(db, stock_id)
    db.rollback()
    if repair_scope == "daily" and instrument.venue != "TPEX":
        raise ValueError("legacy daily range requires the TPEx dated owner")
    owner = {"TWSE": backfill_twse_stock_day, "TPEX": backfill_tpex_trading_stock}.get(instrument.venue)
    if owner is None:
        return {"status": "unresolved", "reason": "UNSUPPORTED_OFFICIAL_HISTORY_OWNER"}
    return owner(db=db, stock_id=stock_id, start_date=min(parsed), end_date=max(parsed),
        repair_dates=parsed, missing_only=True, sleep_seconds=0, timeout_seconds=timeout_seconds,
        max_fetch_months=max_fetch_months, before_month=before_month, after_month=after_month,
        checkpoint=checkpoint)


def execute_taiwan_historical_input_step(db, *, stock_id, basis, operation, days,
                                       timeout_seconds=8, repair_scope="daily", planned_dates=None, annual_requests=None):
    """One stock, one month, one official call. Backfill owns Raw/Canonical commit."""
    parsed = sorted({date.fromisoformat(day) for day in days})
    if repair_scope != "daily" and repair_scope not in RESEARCH_REPAIR_SCOPES:
        raise ValueError("Unsupported historical repair scope")
    if operation == "calendar_year" and repair_scope in RESEARCH_REPAIR_SCOPES:
        from app.market.exchange_calendar_refresh import initialize_taiwan_calendar_history, refresh_exchange_calendars
        from app.market.trading_calendar import TAIWAN_TZ, has_taiwan_calendar_year
        from app.market.providers.twse import twse_calendar_history_year_supported
        year = parsed[0].year if parsed else None
        if not year or not twse_calendar_history_year_supported(year) or has_taiwan_calendar_year(year):
            return {"status": "superseded", "request_count": 0, "acquisition_reused": True}
        if not planned_dates and repair_scope != FIXED_MONTHLY_REPORT_SCOPE:
            expected = mid_swing_history_requirement(basis, daily_only=repair_scope in {"screening_daily", "price_map_daily"},
                include_monthly=repair_scope == "fixed_postclose").get("unknown_calendar_year")
        else:
            expected = year if operation in (planned_dates or {}).get(parsed[0].isoformat(), ()) else None
        if expected != year or parsed != [min(basis, date(year, 12, 31))]:
            return {"status": "superseded", "request_count": 0, "acquisition_reused": True}
        db.rollback()
        now = datetime.now(TAIWAN_TZ)
        if year >= now.year:
            item = refresh_exchange_calendars(markets=("tw",), db=db, now=now,
                timeout_seconds=timeout_seconds)["results"]["tw"]
            if item["status"] == "success" and year not in item["verified_years"]:
                return {**item, "status": "unresolved", "reason": "REQUESTED_YEAR_NOT_IN_OFFICIAL_CALENDAR",
                        "requested_year": year, "request_count": 1}
            return {**item, "requested_year": year, "request_count": 1}
        item = initialize_taiwan_calendar_history(years=[year], now=now, timeout_seconds=timeout_seconds)["results"][str(year)]
        return {**item, "acquisition_reused": item["status"] == "reused"}
    lower = _repair_execution_lower_bound(basis, repair_scope)
    if (not parsed or len({(day.year, day.month) for day in parsed}) != 1
            or not _within_research_window(parsed, basis=basis, lower=lower, operation=operation, planned_dates=planned_dates)
            or not 0 < timeout_seconds <= 8):
        raise ValueError("historical input step exceeds single-month bounds")
    instrument = resolve_taiwan_instrument(db, stock_id)
    listing = _historical_listing_boundary(db, instrument=instrument, cutoff=datetime.now(timezone.utc))
    db.rollback()  # End identity/read transaction before any external IO.
    if listing is not None and parsed[0] < date.fromisoformat(listing["listed_date"]):
        return {"status": "unresolved", "reason": "REPAIR_BEFORE_VERIFIED_LISTING",
                "listing_boundary": listing}
    if repair_scope in RESEARCH_REPAIR_SCOPES and operation.startswith("annual_"):
        from app.market.tw_corporate_events import refresh_taiwan_annual_basis_report
        requests = [annual_requests[str(day)][operation] for day in parsed
                    if operation in (annual_requests or {}).get(str(day), {})]
        options = ({"date_from": min(date.fromisoformat(r["date_from"]) for r in requests),
                    "force": any(r["force"] for r in requests)} if requests else {})
        return refresh_taiwan_annual_basis_report(venue=instrument.venue, family=operation.removeprefix("annual_"),
            end=parsed[-1] if requests else min(basis, date(parsed[-1].year, 12, 31)),
            timeout_seconds=timeout_seconds, **options)
    if operation == "daily_backfill":
        owner = {"TWSE": backfill_twse_stock_day, "TPEX": backfill_tpex_trading_stock}.get(instrument.venue)
        if owner is None:
            return {"status": "unresolved", "reason": "UNSUPPORTED_OFFICIAL_HISTORY_OWNER"}
        return owner(db=db, stock_id=stock_id, start_date=parsed[0], end_date=parsed[-1],
                     skip_existing_months=False, sleep_seconds=0, timeout_seconds=timeout_seconds,
                     repair_dates=tuple(parsed))
    if operation == "instrument_event_refresh":
        return refresh_taiwan_instrument_event_history(instrument=instrument,
            start_date=parsed[0], end_date=parsed[-1], timeout_seconds=timeout_seconds)
    if operation == "corporate_event_refresh":
        return refresh_taiwan_price_basis_events(instrument=instrument,
            start_date=parsed[0], end_date=parsed[-1], timeout_seconds=timeout_seconds)
    raise ValueError("unsupported historical input operation")


def plan_taiwan_technical_evidence_requirements(value):
    """Describe missing evidence without enqueueing or expanding a repair job.

    Historical calendar acquisition is an explicit shared bootstrap, separate
    from per-stock OHLC/event operations and their one-month call budgets.
    Corporate events use the existing one-year, one-source owner only after an
    explicit acquisition request. These requirements are not executable intents.
    """
    requirements = []
    history = value.get("history_coverage") or {}
    years = history.get("calendar_unknown_years") or []
    if years:
        from app.market.providers.twse import twse_calendar_history_year_supported
        acquirable = [year for year in years if twse_calendar_history_year_supported(year) and year < date.today().year]
        unsupported = [year for year in years if year not in acquirable]
        requirements.append({"dataset": "exchange_calendar", "required_years": years,
            "acquirable_years": acquirable, "unsupported_years": unsupported,
            "status": "requires_review" if not unsupported else "partial" if acquirable else "unavailable",
            "reason": "HISTORICAL_CALENDAR_INITIALIZATION_REQUIRED" if not unsupported
                else "HISTORICAL_CALENDAR_SPECIAL_OPEN_EVIDENCE_REQUIRED",
            "operation": "initialize_taiwan_calendar_history",
            "from_date": history.get("calendar_unknown_from"), "to_date": history.get("calendar_unknown_to"),
            "automatic_execution": False})
    basis = value.get("analysis_basis") or {}
    if basis and basis.get("status") != "ready":
        requirements.append({"dataset": "corporate_events", "status": "requires_review",
            "from_date": basis.get("required_from"), "to_date": basis.get("required_to"),
            "coverage_from": basis.get("coverage_start"), "coverage_to": basis.get("coverage_end"),
            "coverage_gaps": basis.get("coverage_gaps") or [],
            "reasons": [item.get("reason") for item in basis.get("unresolved", [])],
            "operation": "corporate_event_refresh", "max_window_days": 366,
            "max_provider_calls_per_step": 1, "automatic_execution": False,
            "limitation": "EX_DIVIDEND_HISTORY_DOES_NOT_PROVE_OTHER_EVENT_FAMILIES"})
    return requirements


def plan_taiwan_technical_input_repairs(value):
    """Classify explicit canonical blockers; never infer market semantics."""
    blockers = {reason for item in value.get("day_state_blockers", []) for reason in item["reasons"]}
    actions = []
    history = value.get("history_coverage") or {}
    unknown_calendar = bool(history.get("calendar_unknown_day_count")) or "MARKET_CALENDAR_COVERAGE_UNKNOWN" in blockers
    confirmed_gap = bool(history.get("missing_trading_day_count"))
    legacy_shortfall = value.get("coverage_status") != "complete" and not history and not unknown_calendar
    if value.get("quantity_repair_dates") or confirmed_gap or legacy_shortfall or blockers & {"OFFICIAL_DAILY_EVIDENCE_REQUIRED", "PRIOR_CANONICAL_CLOSE_MISSING"}:
        actions.append("daily_backfill")
    if "HISTORICAL_INSTRUMENT_STATUS_UNKNOWN" in blockers:
        actions.append("instrument_event_refresh")
    if "PRICE_BASIS_EVENT_COVERAGE_REQUIRED" in blockers:
        actions.append("corporate_event_refresh")
    if "ALTERNATE_OFFICIAL_PRICE_REQUIRED" in blockers:
        actions.append("alternate_official_price")
    return tuple(actions)


def resolve_alternate_taiwan_official_price(db, *, instrument, start_date, end_date):
    """Fail-closed acquisition seam until an alternate official price is qualified.

    Re-fetching the same null-price monthly row is not alternate price evidence.
    No price is synthesized and no parallel price store is introduced.
    """
    return {"status": "unresolved", "reason": "ALTERNATE_OFFICIAL_PRICE_ACQUISITION_UNAVAILABLE"}


def prepare_taiwan_technical_inputs(db, *, stock_ids, to_date: date, bars=90):
    selected = list(dict.fromkeys(stock_ids))
    if not 1 <= len(selected) <= 20 or not 1 <= bars <= 250:
        raise ValueError("technical readiness requires 1..20 instruments and 1..250 bars")
    results, attempted, repaired, unresolved = [], [], [], []
    for symbol in selected:
        item = {"stock_id": symbol, "status": "unresolved", "actions": []}
        results.append(item)
        try:
            before = read_taiwan_technical_input(db, stock_id=symbol, to_date=to_date, bars=bars)
            item["before"] = before
            if _ready(before):
                item.update(status="ready", after=before)
                continue
            start, end = before.get("from_date"), before.get("to_date")
            if not isinstance(start, date) or not isinstance(end, date) or not 0 <= (end - start).days <= 366 or end > to_date:
                raise ValueError("canonical readiness window exceeds bounds")
            instrument = resolve_taiwan_instrument(db, symbol)
            owner = {"TWSE": backfill_twse_stock_day, "TPEX": backfill_tpex_trading_stock}.get(instrument.venue)
            if owner is None:
                item["reason"] = "unsupported_or_missing_stock_market"
            else:
                actions = plan_taiwan_technical_input_repairs(before)
                if actions:
                    attempted.append(symbol)
                for action in actions:
                    db.rollback()  # Release read transaction before bounded external IO.
                    try:
                        if action == "daily_backfill":
                            volume_days = [date.fromisoformat(day) for day in before.get("quantity_repair_dates", ())]
                            # Weekly/monthly methods can require earlier volume than
                            # the displayed chart. Use the same missing-only owner
                            # with exact native monthly inputs for those components.
                            earlier_months = {}
                            for day in sorted(set(volume_days)):
                                if day < start:
                                    earlier_months.setdefault(day.replace(day=1), []).append(day)
                            for days in earlier_months.values():
                                history = owner(db=db, stock_id=symbol, start_date=days[0], end_date=days[-1],
                                                repair_dates=tuple(days), missing_only=True, skip_existing_months=False)
                                item["actions"].append({"operation": action, **history})
                            result = owner(db=db, stock_id=symbol, start_date=start, end_date=end,
                                skip_existing_months=False, **({"missing_only": True} if volume_days else {}))
                        elif action == "instrument_event_refresh":
                            result = refresh_taiwan_instrument_event_history(instrument=instrument, start_date=start, end_date=end)
                        elif action == "corporate_event_refresh":
                            result = refresh_taiwan_price_basis_events(instrument=instrument, start_date=start, end_date=end)
                        else:
                            result = resolve_alternate_taiwan_official_price(db, instrument=instrument, start_date=start, end_date=end)
                        item["actions"].append({"operation": action, **result})
                    except Exception as error:
                        db.rollback()
                        item["actions"].append({"operation": action, "status": "error", "error_type": type(error).__name__})
                        logger.exception("Technical readiness operation failed symbol=%s operation=%s", symbol, action)
                db.rollback()
                after = read_taiwan_technical_input(db, stock_id=symbol, to_date=to_date, bars=bars)
                item["after"] = after
                if _ready(after):
                    item["status"] = "repaired"
                    repaired.append(symbol)
                else:
                    item["reason"] = "technical_input_blockers_remaining"
        except Exception as error:
            db.rollback()
            item.update(reason="technical_readiness_exception", error_type=type(error).__name__)
            logger.exception("Technical readiness failed symbol=%s", symbol)
        if item["status"] == "unresolved":
            unresolved.append(symbol)
    return {"status": "partial" if unresolved else "ready", "selected": selected,
        "attempted": attempted, "repaired": repaired, "unresolved": unresolved, "results": results}


def repair_analysis_basis_window(*, instrument, family, start, end, requested_at):
    """Repair one venue/family interval using the same archive or current-day receipt owner."""
    from app.market.trading_calendar import latest_completed_taiwan_session_date
    from app.market.tw_corporate_events import refresh_taiwan_annual_basis_report
    from app.market_data.contracts import InstrumentKey

    key = InstrumentKey.model_validate(instrument)
    if family == "ex_dividend" and end > latest_completed_taiwan_session_date(requested_at):
        result = refresh_taiwan_price_basis_events(instrument=key, start_date=start, end_date=end)
    else:
        result = refresh_taiwan_annual_basis_report(venue=key.venue, family=family,
            end=end, date_from=start.replace(month=1, day=1), timeout_seconds=20)
    return {k: result.get(k) for k in ("status", "request_count", "error_type", "reason")}


def repair_research_last_trade(db, stock_id):
    from app.market.public_quote_platform import acquire_taiwan_public_last_trade_quote, RealtimePolicy

    result = acquire_taiwan_public_last_trade_quote(db, stock_id=stock_id, policy=RealtimePolicy.PREFER_LIVE)
    db.commit()
    return {"limitations": list(result.limitations), "facts_usable": result.resolved.health.facts_usable,
            "acquisition": result.acquisition.model_dump(mode="json"),
            "persistence": result.persistence.model_dump(mode="json")}
