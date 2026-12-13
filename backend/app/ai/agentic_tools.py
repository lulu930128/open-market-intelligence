from __future__ import annotations

from app.us_market import (
    daily_ohlcv_chart as us_daily_ohlcv_chart,
    fundamentals_store as us_fundamentals_store,
    intraday_projection as us_intraday_projection,
    research_service as us_research_service,
    sec_reports as us_sec_reports,
    source_health as us_source_health,
    watchlist_operations as us_watchlist_operations,
    watchlist_store as us_watchlist_store,
)
from datetime import date, datetime
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session
from app.market.tw_futures import taiwan_futures_daily_pages

from app.ai import agentic_common, agentic_execution, agentic_planning, agentic_policy, freshness, llm
from app.ai import progress_events
from app.ai.question_capabilities import required_us_capabilities, tool_capability
from app.ai.market_context import (
    capability_context,
    crypto_context,
    jp_context,
    kr_context,
    macro_context,
    portfolio_context,
    regional_params,
    regional_watchlist_context,
    resource_context,
    source_health_context,
    us_context,
)
from app.ai.market_context import common as market_context_common
from app.db.models import (
    USCompanyProfile,
    USSecCompanyFact,
)
from app.crypto_market import service as crypto_market_service
from app.crypto_market.assets import get_crypto_asset
from app.crypto_market.source_health import build_crypto_source_health
from app.jp_market import service as jp_market_service
from app.jp_market.sources import normalize_jp_symbol
from app.kr_market import service as kr_market_service
from app.kr_market.sources import normalize_kr_index_id, normalize_kr_symbol
from app.market import stock_selection_refresh
from app.market.cross_market import refresh as cross_market_refresh
from app.market.overnight_impact import scan_us_overnight_impact_gaps
from app.portfolio import service as portfolio_service
from app.portfolio.valuation import read_portfolio_market_valuation
from app.resource_market import service as resource_market_service
from app.resource_market.source_health import build_resource_source_health
from app.us_market.daily_ohlcv_platform import USDailyOhlcvPlatform
from app.us_market.daily_market_state import (
    USInstrumentIdentityUnavailableError,
    requested_us_completed_daily_state,
)
from app.us_market.sources import normalize_us_symbol
from app.us_market.symbols import us_instrument_type
from app.watchlists import backfill_service as watchlist_backfill_service


DEFAULT_TOOL_BUDGET = agentic_policy.DEFAULT_TOOL_BUDGET
MAX_TOOL_CALLS = agentic_policy.MAX_TOOL_CALLS
MAX_EXTERNAL_FETCHES = agentic_policy.MAX_EXTERNAL_FETCHES
MAX_TOTAL_SECONDS = agentic_policy.MAX_TOTAL_SECONDS
PROFILE_STALE_DAYS = agentic_policy.PROFILE_STALE_DAYS
TW_STOCK_REFRESH_KEYS = agentic_policy.TW_STOCK_REFRESH_KEYS
ToolDefinition = agentic_policy.ToolDefinition
ALLOWED_TOOLS = agentic_policy.ALLOWED_TOOLS


_now = agentic_common._now
_today = agentic_common._today


_emit_tool_progress = agentic_execution._emit_tool_progress

_age_days = agentic_common._age_days
_json_value = agentic_common._json_value
_append_source_ref_once = market_context_common.append_source_ref_once
_compact_market_context = market_context_common.compact_market_context
_latest_timestamp_from_rows = market_context_common.latest_timestamp_from_rows


normalize_tool_budget = agentic_policy.normalize_tool_budget
tool_definitions_for_llm = agentic_policy.tool_definitions_for_llm


def _fallback_to_cached(policy: dict[str, Any]) -> bool:
    refresh_policy = policy.get("refresh_policy")
    if not isinstance(refresh_policy, dict):
        return True
    return bool(refresh_policy.get("fallback_to_cached", True))


def _freshness_has_cached_data(value: dict[str, Any]) -> bool:
    for dataset in value.get("datasets") or []:
        if isinstance(dataset, dict) and dataset.get("latest") is not None:
            return True
    return False


def _annotate_timeout_fallback(
    runs: list[dict[str, Any]],
    *,
    cached_data_available: bool,
) -> None:
    for run in runs:
        if run.get("status") != "timeout" or not run.get("fallback_used"):
            continue
        run["cached_data_returned"] = cached_data_available
        summary = run.get("result_summary") if isinstance(run.get("result_summary"), dict) else {}
        summary.update(
            {
                "status": "timeout",
                "fallback_used": True,
                "cached_data_returned": cached_data_available,
            }
        )
        run["result_summary"] = summary


def _latest_profile(db: Session, symbol: str) -> USCompanyProfile | None:
    return us_fundamentals_store.get_us_company_profile(db=db, symbol=symbol)


def _sec_metric_count(db: Session, symbol: str) -> int:
    return int(
        db.query(func.count(USSecCompanyFact.id))
        .filter(USSecCompanyFact.symbol == symbol)
        .scalar()
        or 0
    )


def scan_us_stock_gaps(
    db: Session,
    symbol: str,
    *,
    question: str = "",
    satisfied_capabilities: set[str] | None = None,
    requested_capabilities: tuple[str, ...] | None = None,
    requested_trade_date: str | None = None,
    session_scope: str = "regular",
    intraday_interval: str = "1m",
    require_daily_close: bool = False,
    corporate_action_params: dict | None = None,
    corporate_action_interval: dict | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    from app.ai.market_date_request import requests_us_daily_close, resolve_us_market_date_request
    from app.us_market.historical_intraday import USIntradayRequestedScope

    evaluated_at = now or _now()
    date_request = resolve_us_market_date_request(
        explicit_value=requested_trade_date,
        requested_capabilities=requested_capabilities or (),
        session_scope=session_scope,
        require_daily_close=require_daily_close or requests_us_daily_close(question),
        now=evaluated_at,
    )
    quote_requires_daily = not date_request.current_quote_allowed
    intraday_request = date_request.intraday_scope
    normalized_symbol = normalize_us_symbol(symbol)
    instrument_type = us_instrument_type(normalized_symbol)
    required_capabilities = (
        {
            requirement
            for capability in requested_capabilities
            for requirement in (
                ("us_daily_price",) if capability == "quote.snapshot" and quote_requires_daily
                else agentic_planning.us_capability_requirements(capability)
            )
        }
        if requested_capabilities is not None
        else set(required_us_capabilities(question, instrument_type=instrument_type))
    )
    satisfied_capabilities = satisfied_capabilities or set()
    needs_daily = "us_daily_price" in required_capabilities
    requested_date = date_request.daily_trade_date
    daily_request = (
        requested_us_completed_daily_state(trade_date=requested_date, now=evaluated_at)
        if requested_date is not None else None
    )
    needs_profile = "us_company_profile" in required_capabilities
    needs_sec = "us_sec_company_fact" in required_capabilities
    needs_corporate_actions = "us_corporate_action" in required_capabilities
    daily_platform_result = None
    missing: list[str] = []
    warnings: list[str] = []
    if needs_daily and (daily_request is None or daily_request.eligible):
        try:
            daily_platform_result = USDailyOhlcvPlatform(db).read(
                symbol=normalized_symbol,
                bars=2,
                now=evaluated_at,
                to_date=requested_date,
            )
        except USInstrumentIdentityUnavailableError as exc:
            # Missing identity is a data gap; contract/DB/programming failures
            # must still propagate rather than masquerading as unavailable.
            warnings.append(str(exc))
    profile = _latest_profile(db, normalized_symbol) if needs_profile else None
    sec_metric_count = _sec_metric_count(db, normalized_symbol) if needs_sec else 0
    corporate_action_count, corporate_action_fetched_at = None, None
    if needs_corporate_actions and instrument_type != "index":
        from app.us_market.corporate_action_history import read_research_action_interval
        if corporate_action_interval is None:
            corporate_action_interval = read_research_action_interval(db, symbol=normalized_symbol, end=requested_date,
                cutoff=evaluated_at, parameters=corporate_action_params)
        if corporate_action_interval.get("facts_usable"):
            corporate_action_count = corporate_action_interval["total_count"]
            corporate_action_fetched_at = corporate_action_interval["as_of"]
    expected_dates: dict[str, Any] = {}
    if daily_request is not None:
        expected_dates["us_daily_request"] = daily_request.model_dump(mode="json")
    canonical_capabilities: dict[str, Any] = {}

    daily_projection = (
        daily_platform_result.projection if daily_platform_result is not None else {}
    )
    latest_daily_date = daily_projection.get("latest_trade_date")
    expected_dates["us_daily_price_latest"] = latest_daily_date
    expected_dates["us_daily_price_expected"] = daily_projection.get(
        "expected_trade_date"
    )
    if (
        "us_daily_price" in required_capabilities
        and (
            daily_platform_result is None
            or not daily_platform_result.postcondition_satisfied
        )
    ):
        missing.append("us_daily_price")
        warnings.append(
            "US daily price does not satisfy the canonical expected-session, lineage, and research-usability postcondition."
        )

    profile_fetched_at = profile.fetched_at if profile else None
    expected_dates["us_company_profile_fetched_at"] = _json_value(profile_fetched_at)
    if instrument_type != "index" and "us_company_profile" in required_capabilities and profile is None:
        missing.append("us_company_profile")
    elif (
        instrument_type != "index"
        and "us_company_profile" in required_capabilities
        and profile_fetched_at
        and _age_days(profile_fetched_at) > PROFILE_STALE_DAYS
    ):
        missing.append("us_company_profile")
        warnings.append("US company profile cache is older than the configured freshness window.")

    expected_dates["us_sec_fact_count"] = sec_metric_count
    if (
        instrument_type != "index"
        and "us_sec_company_fact" in required_capabilities
        and sec_metric_count <= 0
    ):
        missing.append("us_sec_company_fact")
    elif (
        instrument_type != "index"
        and "us_sec_company_fact" in required_capabilities
        and sec_metric_count > 0
    ):
        try:
            financial_contract = us_sec_reports.get_us_sec_financial_contract(
                db=db,
                symbol=normalized_symbol,
                periods=8,
            )
            quality = (
                financial_contract.get("quality")
                if isinstance(financial_contract.get("quality"), dict)
                else {}
            )
            filing_freshness = (
                quality.get("filing_freshness")
                if isinstance(quality.get("filing_freshness"), dict)
                else {}
            )
            expected_dates["us_sec_filing_freshness"] = filing_freshness
            freshness_status = str(quality.get("freshness") or "unknown")
            if freshness_status in {"missing", "stale", "blocked", "failed"}:
                missing.append("us_sec_company_fact")
                warnings.append(
                    "US SEC filing cache is not current for the requested symbol."
                )
            elif quality.get("decision_usable") is not True:
                issues = [
                    str(issue)
                    for issue in quality.get("issues") or []
                    if str(issue).strip()
                ]
                warnings.append(
                    "US SEC facts are cached but the normalized financial contract is partial"
                    + (f": {', '.join(issues[:6])}" if issues else ".")
                )
        except Exception as exc:
            missing.append("us_sec_company_fact")
            warnings.append(f"US SEC financial contract check failed: {exc}")

    if (
        instrument_type != "index"
        and "us_sec_insider_transactions" in required_capabilities
    ):
        try:
            insider_contract = us_sec_reports.get_us_sec_insider_transactions(
                db,
                symbol=normalized_symbol,
                limit=1,
            )
            insider_status = str(insider_contract.get("status") or "missing")
            expected_dates["us_sec_insider_transactions"] = {
                "status": insider_status,
                "as_of": insider_contract.get("as_of"),
            }
            if insider_status in {"missing", "stale", "blocked", "failed"}:
                missing.append("us_sec_insider_transactions")
                warnings.append(
                    "US SEC Form 4 observation is not current for the requested symbol."
                )
            elif insider_status == "partial":
                warnings.append(
                    "US SEC Form 4 evidence is available with visible partial failures."
                )
        except Exception as exc:
            missing.append("us_sec_insider_transactions")
            warnings.append(f"US SEC Form 4 contract check failed: {exc}")

    expected_dates["us_corporate_action_count"] = corporate_action_count
    expected_dates["us_corporate_action_fetched_at"] = _json_value(
        corporate_action_fetched_at
    )
    if (
        instrument_type != "index"
        and "us_corporate_action" in required_capabilities
        and not (corporate_action_interval or {}).get("facts_usable")
    ):
        missing.append("us_corporate_action")

    if "us_intraday_trend" in required_capabilities:
        try:
            intraday_contract = us_intraday_projection.get_us_intraday_trend(
                symbol=normalized_symbol,
                session_scope=session_scope,
                interval=intraday_interval,
                trade_date=requested_trade_date,
                now=evaluated_at,
                db=db,
                persist_history=False,
            )
            expectations = (
                intraday_contract.get("capability_expectation")
                if isinstance(
                    intraday_contract.get("capability_expectation"),
                    dict,
                )
                else {}
            )
            canonical_capabilities = {
                capability_id: dict(projection)
                for capability_id, projection in expectations.items()
                if isinstance(projection, dict)
            }

            def canonical_satisfied(capability_id: str) -> bool:
                if capability_id == "intraday.bars" and intraday_request is not None and intraday_request.scope is USIntradayRequestedScope.COMPLETED_HISTORY:
                    coverage = intraday_contract.get("session_coverage") or {}
                    return coverage.get("coverage_status") == "complete" and intraday_contract.get("is_partial") is False
                projection = canonical_capabilities.get(capability_id) or {}
                if projection.get("requirement_satisfied") is True:
                    return True
                return (
                    projection.get("outcome") == "historical"
                    and projection.get("availability")
                    in {"available", "valid_empty"}
                )

            requested_intraday_capabilities = tuple(
                capability_id
                for capability_id in ("quote.snapshot", "intraday.bars")
                if requested_capabilities is not None
                and capability_id in requested_capabilities
                and not (capability_id == "quote.snapshot" and quote_requires_daily)
            )
            intraday_satisfied = (
                all(
                    canonical_satisfied(capability_id)
                    for capability_id in requested_intraday_capabilities
                )
                if requested_intraday_capabilities
                else any(
                    canonical_satisfied(capability_id)
                    for capability_id in ("quote.snapshot", "intraday.bars")
                )
            )
            if not intraday_satisfied:
                missing.append("us_intraday_trend")
        except Exception as exc:
            missing.append("us_intraday_trend")
            warnings.append(
                f"US canonical intraday capability check failed: {exc}"
            )

    is_current = not missing
    return {
        "kind": "us_stock_freshness",
        "scope": {
            "target": {
                "type": "us_stock",
                "id": normalized_symbol,
                "market": "US",
                "instrument_type": instrument_type,
            }
        },
        "instrument_type": instrument_type,
        "required_capabilities": sorted(required_capabilities),
        "daily_request_eligible": daily_request.eligible if daily_request is not None else True,
        "canonical_capabilities": canonical_capabilities,
        "tool_session_satisfied_capabilities": sorted(satisfied_capabilities),
        "not_applicable": (
            [
                "us_company_profile",
                "us_sec_company_fact",
                "us_sec_insider_transactions",
                "us_corporate_action",
                "us_short_volume",
            ]
            if instrument_type == "index"
            else []
        ),
        "is_current": is_current,
        "stale_stock_count": 0 if is_current else 1,
        "missing": list(dict.fromkeys(missing)),
        "warnings": list(dict.fromkeys(warnings)),
        "expected_dates": expected_dates,
        "refresh_recommended": bool(missing),
        "refresh_endpoint": "/api/ai/ask",
        "refresh_params": {
            "target": {"type": "us_stock", "id": normalized_symbol},
            "allow_external_fetch": True,
        },
    }


def attach_us_overnight_gaps_to_tw_stock_freshness(
    db: Session,
    *,
    stock_id: str,
    stock_freshness: dict[str, Any],
) -> dict[str, Any]:
    merged = dict(stock_freshness)
    try:
        overnight_gaps = scan_us_overnight_impact_gaps(db=db, stock_id=stock_id)
    except Exception as exc:
        warnings = list(merged.get("warnings") or [])
        warnings.append(f"美股隔夜影響 freshness 檢查失敗：{exc}")
        merged["warnings"] = list(dict.fromkeys(warnings))
        return merged

    cross_market = dict(merged.get("cross_market") or {})
    cross_market["us_overnight_impact"] = overnight_gaps
    merged["cross_market"] = cross_market

    if not overnight_gaps.get("is_current", True):
        missing = list(merged.get("missing") or [])
        missing.append("us_overnight_tw_impact")
        merged["missing"] = list(dict.fromkeys(missing))
        warnings = list(merged.get("warnings") or [])
        warnings.extend(overnight_gaps.get("warnings") or [])
        merged["warnings"] = list(dict.fromkeys(warnings))
        expected_dates = dict(merged.get("expected_dates") or {})
        expected_dates["us_overnight_impact"] = (
            overnight_gaps.get("expected_dates") or {}
        ).get("us_daily_price")
        merged["expected_dates"] = expected_dates
        merged["is_current"] = False

    if overnight_gaps.get("refresh_recommended"):
        merged["refresh_recommended"] = True

    return merged


_fallback_plan = agentic_planning._fallback_plan
_overnight_daily_refresh_steps = agentic_planning._overnight_daily_refresh_steps
_fallback_tw_stock_plan = agentic_planning._fallback_tw_stock_plan
_fallback_tw_watchlist_plan = agentic_planning._fallback_tw_watchlist_plan
_planner_input = agentic_planning._planner_input
_normalize_plan_step = agentic_planning._normalize_plan_step
_normalize_plan = agentic_planning._normalize_plan
plan_us_stock_tools = agentic_planning.plan_us_stock_tools
plan_tw_stock_tools = agentic_planning.plan_tw_stock_tools
plan_tw_watchlist_tools = agentic_planning.plan_tw_watchlist_tools

_compact_intraday_points = agentic_execution._compact_intraday_points
_compact_result = agentic_execution._compact_result
_empty_tool_run = agentic_execution._empty_tool_run
_execute_tool = agentic_execution._execute_tool
execute_tool_plan = agentic_execution.execute_tool_plan

def run_us_stock_tool_session(
    *,
    db: Session,
    question: str,
    symbol: str,
    target: dict[str, Any],
    policy: dict[str, Any],
    raw_budget: dict[str, Any] | None,
    requested_capabilities: tuple[str, ...] | None = None,
    requested_trade_date: str | None = None,
    session_scope: str = "regular",
    intraday_interval: str = "1m",
    corporate_action_params: dict | None = None,
    force_selected_capabilities: bool = False,
    progress_callback: progress_events.ProgressCallback | None = None,
) -> dict[str, Any]:
    normalized_symbol = normalize_us_symbol(symbol)
    budget = normalize_tool_budget(raw_budget)
    gaps = scan_us_stock_gaps(
        db,
        normalized_symbol,
        question=question,
        corporate_action_params=corporate_action_params,
        requested_capabilities=requested_capabilities,
        requested_trade_date=requested_trade_date,
        session_scope=session_scope,
        intraday_interval=intraday_interval,
    )
    plan_warnings: list[str] = []

    if budget["max_calls"] <= 0:
        return {
            "tool_plan": {
                "provider": "disabled",
                "reason": "OMI tool budget max_calls is 0.",
                "tool_plan": [],
                "budget": budget,
            },
            "tool_runs": [],
            "warnings": [],
            "freshness": gaps,
        }

    plan, plan_warnings = plan_us_stock_tools(
        question=question,
        symbol=normalized_symbol,
        target=target,
        gaps=gaps,
        budget=budget,
        can_call_llm=bool(policy.get("can_plan_tools")),
        requested_capabilities=requested_capabilities,
        requested_trade_date=requested_trade_date,
        session_scope=session_scope,
        intraday_interval=intraday_interval,
        force_selected_capabilities=force_selected_capabilities,
    )
    plan["budget"] = budget
    runs, run_warnings = execute_tool_plan(
        db=db,
        plan=plan,
        budget=budget,
        can_external_fetch=bool(policy.get("can_external_fetch")),
        us_daily_fill_symbol=normalized_symbol,
        fallback_to_cached=_fallback_to_cached(policy),
        progress_callback=progress_callback,
    )
    _annotate_timeout_fallback(
        runs,
        cached_data_available=_freshness_has_cached_data(gaps),
    )
    satisfied_capabilities = {
        capability
        for run in runs
        if run.get("status") == "success"
        and (capability := tool_capability(run.get("tool"))) is not None
    }
    refreshed_gaps = scan_us_stock_gaps(
        db,
        normalized_symbol,
        question=question,
        corporate_action_params=corporate_action_params,
        satisfied_capabilities=satisfied_capabilities,
        requested_capabilities=requested_capabilities,
        requested_trade_date=requested_trade_date,
        session_scope=session_scope,
        intraday_interval=intraday_interval,
    )
    return {
        "tool_plan": plan,
        "tool_runs": runs,
        "warnings": plan_warnings + run_warnings,
        "freshness": refreshed_gaps,
    }


def run_crypto_asset_tool_session(
    *,
    db: Session,
    asset: str,
    target: dict[str, Any],
    policy: dict[str, Any],
    raw_budget: dict[str, Any] | None,
    requested_capabilities: tuple[str, ...],
    selection: dict[str, Any],
    progress_callback: progress_events.ProgressCallback | None = None,
) -> dict[str, Any]:
    normalized_asset = str(asset or "").strip().upper()
    budget = normalize_tool_budget(raw_budget)
    plan, plan_warnings = agentic_planning.plan_crypto_asset_tools(
        asset=normalized_asset,
        target=target,
        requested_capabilities=requested_capabilities,
        selection=selection,
    )
    plan["budget"] = budget

    if budget["max_calls"] <= 0:
        plan.update(
            {
                "provider": "disabled",
                "reason": "OMI tool budget max_calls is 0.",
                "tool_plan": [],
            }
        )
        return {
            "tool_plan": plan,
            "tool_runs": [],
            "warnings": plan_warnings,
            "freshness": {
                "kind": "crypto_asset_refresh_freshness",
                "is_current": False,
                "missing": list(requested_capabilities),
                "warnings": ["Crypto refresh was disabled by the tool budget."],
            },
        }

    runs, run_warnings = execute_tool_plan(
        db=db,
        plan=plan,
        budget=budget,
        can_external_fetch=bool(policy.get("can_external_fetch")),
        fallback_to_cached=_fallback_to_cached(policy),
        progress_callback=progress_callback,
    )
    attempted_capabilities = {
        str(capability)
        for run in runs
        for capability in (
            (run.get("arguments") or {}).get("requested_capabilities") or []
        )
    }
    successful_capabilities = {
        str(capability)
        for run in runs
        if run.get("status") == "success"
        for capability in (
            (run.get("arguments") or {}).get("requested_capabilities") or []
        )
    }
    refresh_capabilities = {
        capability
        for capability in requested_capabilities
        if capability in agentic_planning.CRYPTO_CAPABILITY_REFRESH_TOOLS
    }
    missing = sorted(refresh_capabilities - successful_capabilities)
    if refresh_capabilities - attempted_capabilities:
        missing = sorted(
            set(missing) | (refresh_capabilities - attempted_capabilities)
        )
    return {
        "tool_plan": plan,
        "tool_runs": runs,
        "warnings": plan_warnings + run_warnings,
        "freshness": {
            "kind": "crypto_asset_refresh_freshness",
            "scope": {
                "target": {
                    "type": "crypto_asset",
                    "id": normalized_asset,
                    "market": "crypto",
                }
            },
            "is_current": not missing,
            "missing": missing,
            "warnings": plan_warnings + run_warnings,
            "refresh_recommended": bool(missing),
        },
    }


def scan_regional_market_gaps(
    db: Session,
    *,
    market: str,
    target_id: str,
    is_index: bool,
    required_bars: int | None = None,
    timeframe: str = "daily",
) -> dict[str, Any]:
    normalized_market = str(market or "").strip().upper()
    if normalized_market == "JP":
        normalized_id = normalize_jp_symbol(target_id)
        source_health = jp_market_service.build_jp_source_health(
            db=db,
            symbol=normalized_id,
            is_index=is_index,
            now=_now(),
        )
        daily_resources = {"daily_price"}
    elif normalized_market == "KR":
        normalized_id = (
            normalize_kr_index_id(target_id)
            if is_index
            else normalize_kr_symbol(target_id)
        )
        source_health = kr_market_service.build_kr_source_health(
            db=db,
            index_id=normalized_id if is_index else None,
            symbol=None if is_index else normalized_id,
            now=_now(),
        )
        daily_resources = {"index_daily_price" if is_index else "daily_price"}
    else:
        raise ValueError("market must be JP or KR.")

    daily_entries = [
        entry
        for entry in source_health.get("entries") or []
        if isinstance(entry, dict)
        and str(entry.get("resource") or "") in daily_resources
    ]
    ready_statuses = {"available", "current", "fresh", "ready"}
    daily_current = any(
        str(entry.get("status") or "").strip().lower() in ready_statuses
        for entry in daily_entries
    )
    latest_dates = [
        str(entry.get("latest_data_date"))
        for entry in daily_entries
        if entry.get("latest_data_date")
    ]
    expected_dates = [
        str(entry.get("expected_data_date"))
        for entry in daily_entries
        if entry.get("expected_data_date")
    ]
    warnings = [
        str(entry.get("reason") or "")
        for entry in daily_entries
        if str(entry.get("status") or "").strip().lower()
        not in ready_statuses
        and str(entry.get("reason") or "").strip()
    ]
    coverage = None
    if required_bars:
        try:
            args = dict(db=db, bars=required_bars, timeframe=timeframe, ensure_history=False)
            if normalized_market == "JP":
                chart = jp_market_service.list_jp_ohlc_chart_data(symbol=normalized_id, **args)
            elif is_index:
                chart = kr_market_service.list_kr_index_ohlc_chart_data(index_id=normalized_id, **args)
            else:
                chart = kr_market_service.list_kr_ohlc_chart_data(symbol=normalized_id, **args)
            coverage = chart.get("coverage_status") or (chart.get("resolved_evidence") or {}).get("coverage_status")
            if coverage is None:
                coverage = "complete" if chart.get("point_count", 0) >= required_bars else "partial"
            daily_current = bool(chart.get("is_current"))
            latest_dates = [str(chart["latest_data_date"])] if chart.get("latest_data_date") else []
            expected_dates = [str(chart["expected_data_date"])] if chart.get("expected_data_date") else []
        except (ValueError, LookupError) as exc:
            coverage = "unknown"
            daily_current = False
            warnings.append(f"Regional daily history could not be verified ({type(exc).__name__}).")
    return {
        "kind": f"{normalized_market.lower()}_regional_freshness",
        "scope": {
            "target": {
                "type": (
                    f"{normalized_market.lower()}_index"
                    if is_index
                    else f"{normalized_market.lower()}_stock"
                ),
                "id": normalized_id,
                "market": normalized_market,
            }
        },
        "is_current": daily_current,
        "coverage_status": coverage,
        "refresh_recommended": not daily_current or coverage not in (None, "complete"),
        "missing": [] if daily_entries and coverage in (None, "complete") else ["daily.ohlcv"],
        "warnings": warnings,
        "latest_data_date": max(latest_dates) if latest_dates else None,
        "expected_data_date": max(expected_dates) if expected_dates else None,
        "source_health": source_health,
    }


def run_regional_market_tool_session(
    *,
    db: Session,
    market: str,
    target_id: str,
    is_index: bool,
    target: dict[str, Any],
    policy: dict[str, Any],
    raw_budget: dict[str, Any] | None,
    existing_freshness: dict[str, Any],
    requested_capabilities: tuple[str, ...] | None = None,
    include_intraday: bool = False,
    force_selected_capabilities: bool = False,
    required_bars: int = 90,
    timeframe: str = "daily",
    refresh_latest: bool = False,
    progress_callback: progress_events.ProgressCallback | None = None,
) -> dict[str, Any]:
    normalized_market = str(market or "").strip().upper()
    budget = normalize_tool_budget(raw_budget)
    requested = set(requested_capabilities or ())
    wants_daily = not requested or "daily.ohlcv" in requested
    wants_intraday = include_intraday and (not requested or bool(requested & {"quote.snapshot", "intraday.bars"}))
    steps: list[dict[str, Any]] = []
    daily_args = {"outputsize": "compact", "bars": required_bars, "timeframe": timeframe,
                  "refresh_requested": refresh_latest or force_selected_capabilities}
    refresh_daily = wants_daily and (daily_args["refresh_requested"] or existing_freshness.get("refresh_recommended"))
    if normalized_market == "JP":
        normalized_id = normalize_jp_symbol(target_id)
        if refresh_daily:
            steps.append(
                {
                    "tool": "jp.refresh_daily_price",
                    "args": {"symbol": normalized_id, "provider": "auto", **daily_args},
                    "reason": "Verify the requested released Japan daily sessions.",
                }
            )
        if wants_intraday:
            steps.append(
                {
                    "tool": "jp.refresh_intraday_trend",
                    "args": {"symbol": normalized_id},
                    "reason": "A bounded current-session Japan quote was selected.",
                }
            )
    elif normalized_market == "KR":
        normalized_id = (
            normalize_kr_index_id(target_id)
            if is_index
            else normalize_kr_symbol(target_id)
        )
        if refresh_daily:
            steps.append(
                {
                    "tool": (
                        "kr.refresh_index_daily_price"
                        if is_index
                        else "kr.refresh_daily_price"
                    ),
                    "args": (
                        {"index_id": normalized_id, **daily_args}
                        if is_index
                        else {"symbol": normalized_id, "provider": "auto", **daily_args}
                    ),
                    "reason": "Verify the requested released Korea daily sessions.",
                }
            )
        if wants_intraday:
            steps.append(
                {
                    "tool": (
                        "kr.refresh_index_intraday_trend"
                        if is_index
                        else "kr.refresh_stock_intraday_trend"
                    ),
                    "args": (
                        {"index_id": normalized_id}
                        if is_index
                        else {"symbol": normalized_id}
                    ),
                    "reason": "Bounded Korea intraday evidence refresh was selected.",
                }
            )
    else:
        raise ValueError("market must be JP or KR.")

    plan = {
        "provider": "deterministic",
        "reason": (
            "Bounded regional refresh selected from canonical freshness and "
            "capability requirements."
        ),
        "target": target,
        "tool_plan": steps[: budget["max_calls"]],
        "budget": budget,
    }
    if budget["max_calls"] <= 0:
        plan.update(
            {
                "provider": "disabled",
                "reason": "OMI tool budget max_calls is 0.",
                "tool_plan": [],
            }
        )
        return {
            "tool_plan": plan,
            "tool_runs": [],
            "warnings": [],
            "freshness": existing_freshness,
        }

    runs, run_warnings = execute_tool_plan(
        db=db,
        plan=plan,
        budget=budget,
        can_external_fetch=bool(policy.get("can_external_fetch")),
        fallback_to_cached=_fallback_to_cached(policy),
        progress_callback=progress_callback,
    )
    refreshed = scan_regional_market_gaps(
        db,
        market=normalized_market,
        target_id=normalized_id,
        is_index=is_index, required_bars=required_bars, timeframe=timeframe,
    )
    return {
        "tool_plan": plan,
        "tool_runs": runs,
        "warnings": run_warnings,
        "freshness": refreshed,
    }


def run_tw_stock_tool_session(
    *,
    db: Session,
    question: str,
    stock_id: str,
    target: dict[str, Any],
    policy: dict[str, Any],
    raw_budget: dict[str, Any] | None,
    existing_freshness: dict[str, Any] | None = None,
    requested_capabilities: tuple[str, ...] | None = None,
    force_selected_capabilities: bool = False,
    progress_callback: progress_events.ProgressCallback | None = None,
    trade_date: str | None = None,
    intraday_interval: str = "1m",
) -> dict[str, Any]:
    normalized_stock_id = str(stock_id or "").strip()
    budget = normalize_tool_budget(raw_budget)
    gaps = existing_freshness or freshness.check_stock_data_freshness(
        db=db,
        stock_id=normalized_stock_id,
    )
    # The v4 stock graph supplies canonical freshness before planning and
    # rereads it after a completed write. A selected bar repair has no US
    # overnight dependency, and background admission is not a fresh result.
    scoped_capabilities = {"daily.ohlcv", "intraday.bars"}
    quantity_gap = (existing_freshness or {}).get("daily_quantity_gap")
    if quantity_gap:
        scoped_capabilities.add("technical.indicators")
    scoped_bar_fill = bool(existing_freshness and requested_capabilities
                           and (policy.get("query_plan") or {}).get("reader_profile") == "capability_graph"
                           and set(requested_capabilities) <= scoped_capabilities)
    if not scoped_bar_fill:
        gaps = attach_us_overnight_gaps_to_tw_stock_freshness(
            db,
            stock_id=normalized_stock_id,
            stock_freshness=gaps,
        )
    overnight_gaps = (
        (gaps.get("cross_market") or {}).get("us_overnight_impact")
        if isinstance(gaps.get("cross_market"), dict)
        else None
    )

    if budget["max_calls"] <= 0:
        return {
            "tool_plan": {
                "provider": "disabled",
                "reason": "OMI tool budget max_calls is 0.",
                "tool_plan": [],
                "budget": budget,
            },
            "tool_runs": [],
            "warnings": [],
            "freshness": gaps,
        }

    plan, plan_warnings = plan_tw_stock_tools(
        question=question,
        stock_id=normalized_stock_id,
        target=target,
        gaps=gaps,
        overnight_gaps=overnight_gaps,
        budget=budget,
        can_call_llm=bool(policy.get("can_plan_tools")),
        requested_capabilities=requested_capabilities,
        force_selected_capabilities=force_selected_capabilities,
        trade_date=trade_date,
    )
    for step in plan.get("tool_plan") or []:
        if step.get("tool") == "tw.refresh_intraday_bars":
            step.setdefault("args", {})["requested_interval"] = intraday_interval
            step.setdefault("args", {})["policy"] = (
                (policy.get("query_plan") or {}).get("realtime_policy") or "prefer_live"
            )
    plan["budget"] = budget
    from time import monotonic
    deadline = policy.get("request_deadline_monotonic")
    if deadline is not None:
        budget["max_total_seconds"] = min(budget["max_total_seconds"], max(0.0, deadline - monotonic()))
        if budget["max_total_seconds"] < 1:
            budget.update(max_calls=0, max_external_fetches=0)
    runs, run_warnings = execute_tool_plan(
        db=db,
        plan=plan,
        budget=budget,
        can_external_fetch=bool(policy.get("can_external_fetch")),
        tw_budget_usage=plan.setdefault("budget_used", {}),
        **({"tw_quantity_demand": (normalized_stock_id, quantity_gap)}
           if quantity_gap and "technical.indicators" in (requested_capabilities or ()) else {}),
        fallback_to_cached=_fallback_to_cached(policy),
        progress_callback=progress_callback,
    )
    _annotate_timeout_fallback(
        runs,
        cached_data_available=_freshness_has_cached_data(gaps),
    )
    refreshed_gaps = gaps
    if not scoped_bar_fill:
        refreshed_gaps = freshness.check_stock_data_freshness(
            db=db,
            stock_id=normalized_stock_id,
        )
        refreshed_gaps = attach_us_overnight_gaps_to_tw_stock_freshness(
            db,
            stock_id=normalized_stock_id,
            stock_freshness=refreshed_gaps,
        )
    return {
        "tool_plan": plan,
        "tool_runs": runs,
        "warnings": plan_warnings + run_warnings,
        "freshness": refreshed_gaps,
    }


def run_tw_watchlist_tool_session(
    *,
    db: Session,
    group_id: int,
    target: dict[str, Any],
    policy: dict[str, Any],
    raw_budget: dict[str, Any] | None,
    existing_freshness: dict[str, Any] | None = None,
    include_children: bool = True,
    enabled_only: bool = True,
    requested_capabilities: tuple[str, ...] | None = None,
    force_selected_capabilities: bool = False,
    progress_callback: progress_events.ProgressCallback | None = None,
) -> dict[str, Any]:
    del target
    budget = normalize_tool_budget(raw_budget)
    gaps = existing_freshness or freshness.check_watchlist_data_freshness(
        db=db,
        group_id=group_id,
        include_children=include_children,
        enabled_only=enabled_only,
    )

    if budget["max_calls"] <= 0:
        return {
            "tool_plan": {
                "provider": "disabled",
                "reason": "OMI tool budget max_calls is 0.",
                "tool_plan": [],
                "budget": budget,
            },
            "tool_runs": [],
            "warnings": [],
            "freshness": gaps,
        }

    plan, plan_warnings = plan_tw_watchlist_tools(
        group_id=group_id,
        gaps=gaps,
        budget=budget,
        include_children=include_children,
        enabled_only=enabled_only,
        requested_capabilities=requested_capabilities,
        force_selected_capabilities=force_selected_capabilities,
    )
    if gaps.get("refresh_recommended") and not plan.get("tool_plan"):
        plan_warnings.append(plan.get("reason") or "No Taiwan watchlist refresh tool was selected.")
    plan["budget"] = budget
    runs, run_warnings = execute_tool_plan(
        db=db,
        plan=plan,
        budget=budget,
        can_external_fetch=bool(policy.get("can_external_fetch")),
        fallback_to_cached=_fallback_to_cached(policy),
        progress_callback=progress_callback,
    )
    _annotate_timeout_fallback(
        runs,
        cached_data_available=_freshness_has_cached_data(gaps),
    )
    refreshed_gaps = freshness.check_watchlist_data_freshness(
        db=db,
        group_id=group_id,
        include_children=include_children,
        enabled_only=enabled_only,
    )
    return {
        "tool_plan": plan,
        "tool_runs": runs,
        "warnings": plan_warnings + run_warnings,
        "freshness": refreshed_gaps,
    }




def _market_data_param(params: dict[str, Any] | None, key: str, default: Any = None) -> Any:
    return regional_params._market_data_param(params, key, default)


def _market_data_int(params: dict[str, Any] | None, key: str, default: int, *, minimum: int, maximum: int) -> int:
    return regional_params._market_data_int(
        params,
        key,
        default,
        minimum=minimum,
        maximum=maximum,
    )


def _market_data_str(params: dict[str, Any] | None, key: str, default: str | None = None) -> str | None:
    return regional_params._market_data_str(params, key, default)


def _market_data_bool(params: dict[str, Any] | None, key: str, default: bool = False) -> bool:
    return regional_params._market_data_bool(params, key, default)


def read_us_stock_context(
    db: Session,
    *,
    symbol: str,
    tool_runs: list[dict[str, Any]] | None = None,
    market_data_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return us_context.read_us_stock_context(
        db=db,
        symbol=symbol,
        tool_runs=tool_runs,
        market_data_params=market_data_params,
        dependencies=us_context.USContextDependencies(
            get_us_quote_snapshot=us_intraday_projection.get_us_quote_snapshot,
            get_us_sec_fundamental_summary=us_sec_reports.get_us_sec_fundamental_summary,
            get_us_sec_financial_contract=us_sec_reports.get_us_sec_financial_contract,
            get_us_sec_insider_transactions=us_sec_reports.get_us_sec_insider_transactions,
            get_us_sec_institutional_holdings=us_sec_reports.get_us_sec_institutional_holdings,
            list_us_corporate_actions=us_fundamentals_store.list_us_corporate_actions,
            list_us_short_volumes=us_fundamentals_store.list_us_short_volumes,
            build_us_source_health=us_source_health.build_us_source_health,
            get_us_intraday_trend=us_intraday_projection.get_us_intraday_trend,
            read_us_daily_ohlcv_chart=us_daily_ohlcv_chart.read_us_daily_ohlcv_chart,
            build_us_market_research=us_research_service.build_us_market_research,
            latest_profile=_latest_profile,
            scan_us_stock_gaps=scan_us_stock_gaps,
            now=_now,
        ),
    )


def read_jp_stock_context(
    db: Session,
    *,
    symbol: str,
    is_index: bool = False,
    tool_runs: list[dict[str, Any]] | None = None,
    market_data_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return jp_context.read_jp_stock_context(
        db=db,
        symbol=symbol,
        is_index=is_index,
        tool_runs=tool_runs,
        market_data_params=market_data_params,
        dependencies=jp_context.JPContextDependencies(
            jp_market_service=jp_market_service,
            now=_now,
        ),
    )


def read_kr_stock_context(
    db: Session,
    *,
    symbol: str,
    is_index: bool = False,
    tool_runs: list[dict[str, Any]] | None = None,
    market_data_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return kr_context.read_kr_stock_context(
        db=db,
        symbol=symbol,
        is_index=is_index,
        tool_runs=tool_runs,
        market_data_params=market_data_params,
        dependencies=kr_context.KRContextDependencies(
            kr_market_service=kr_market_service,
            now=_now,
        ),
    )


def read_crypto_context(
    db: Session,
    *,
    asset: str | None = None,
    tool_runs: list[dict[str, Any]] | None = None,
    market_data_params: dict[str, Any] | None = None,
    context_limit: int = 100,
) -> dict[str, Any]:
    return crypto_context.read_crypto_context(
        db=db,
        asset=asset,
        tool_runs=tool_runs,
        market_data_params=market_data_params,
        context_limit=context_limit,
        dependencies=crypto_context.CryptoContextDependencies(
            crypto_market_service=crypto_market_service,
            get_crypto_asset=get_crypto_asset,
            build_crypto_source_health=build_crypto_source_health,
            now=_now,
        ),
    )


def run_resource_asset_tool_session(
    *, db: Session, symbol: str, policy: dict[str, Any], raw_budget: dict[str, Any],
    requested_capabilities: tuple[str, ...], realtime_policy: str, before_answer: bool,
    required_bars: int = 120, refresh_latest: bool = False,
) -> dict[str, Any]:
    budget = normalize_tool_budget(raw_budget)
    # A literal zero time budget must not be raised to the shared minimum of 1s.
    try:
        if "max_total_seconds" in raw_budget and int(raw_budget["max_total_seconds"]) <= 0:
            budget["max_total_seconds"] = 0
    except (TypeError, ValueError):
        pass  # Invalid values retain the existing normalized default.
    receipt = resource_market_service.refresh_resource_for_answer(
        db, symbol=symbol, allow_external_fetch=policy.get("can_external_fetch") is True,
        realtime_policy=realtime_policy, before_answer=before_answer, budget=budget,
        requested_capabilities=requested_capabilities,
        required_bars=required_bars, refresh_latest=refresh_latest,
    )
    summary = receipt.get("result_summary") or {}
    warnings = [f"Resource refresh failed: {item['message']}" for item in summary.get("errors", [])]
    warnings.extend(summary.get("warnings") or [])
    receipt.update({"provider": "yahoo_chart", "external_fetch": bool(receipt["external_fetches"]),
                    "requested_capabilities": list(requested_capabilities),
                    "error_message": "; ".join(warnings) or receipt.get("reason"),
                    "evidence_status": next((entry.get("status") for entry in
                        (receipt.get("freshness_after") or {}).get("entries", [])
                        if entry.get("resource") == ("ohlcv" if "daily.ohlcv" in requested_capabilities
                                                     else "quote")), "unverified")})
    return {"tool_plan": {"strategy": "bounded_resource_refresh", "budget": budget},
            "tool_runs": [receipt], "warnings": warnings}


def read_resource_asset_context(
    db: Session,
    *,
    symbol: str,
    market_data_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return resource_context.read_resource_asset_context(
        db=db,
        symbol=symbol,
        market_data_params=market_data_params,
        dependencies=resource_context.ResourceContextDependencies(
            resource_service=resource_market_service,
            build_resource_source_health=build_resource_source_health,
            now=_now,
        ),
    )


def read_us_macro_context(
    db: Session,
    *,
    series_id: str,
    market_data_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return macro_context.read_us_macro_context(
        db=db,
        series_id=series_id,
        market_data_params=market_data_params,
        dependencies=macro_context.MacroContextDependencies(
            list_macro_series_observations=us_fundamentals_store.list_macro_series_observations,
            latest_fred_series_receipt=us_fundamentals_store.latest_fred_series_receipt,
            now=_now,
        ),
    )


def read_portfolio_context(
    db: Session,
    *,
    market_data_params: dict[str, Any] | None = None,
    trusted: bool = False,
) -> dict[str, Any]:
    return portfolio_context.read_portfolio_context(
        db=db,
        market_data_params=market_data_params,
        trusted=trusted,
        dependencies=portfolio_context.PortfolioContextDependencies(
            portfolio_service=portfolio_service,
            read_market_valuation=read_portfolio_market_valuation,
            now=_now,
        ),
    )


def read_regional_watchlist_context(
    db: Session,
    *,
    market: str,
    group_id: int,
    include_children: bool = True,
    enabled_only: bool = True,
    rank_by: str = "watchlist",
    sort_order: str = "desc",
    radar_mode: str = "action",
    market_data_params: dict[str, Any] | None = None,
    context_limit: int = 100,
) -> dict[str, Any]:
    return regional_watchlist_context.read_regional_watchlist_context(
        db=db,
        market=market,
        group_id=group_id,
        include_children=include_children,
        enabled_only=enabled_only,
        rank_by=rank_by,
        sort_order=sort_order,
        radar_mode=radar_mode,
        market_data_params=market_data_params,
        context_limit=context_limit,
        dependencies=regional_watchlist_context.RegionalWatchlistDependencies(
            get_us_watchlist_group=us_watchlist_store.get_us_watchlist_group,
            get_us_watchlist_ranking=us_watchlist_operations.get_us_watchlist_ranking,
            get_us_watchlist_technical_radar=us_watchlist_operations.get_us_watchlist_technical_radar,
            jp_market_service=jp_market_service,
            kr_market_service=kr_market_service,
            now=_now,
        ),
    )


def read_unified_source_health_context(
    db: Session,
    *,
    market_data_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result = source_health_context.read_unified_source_health_context(
        db=db,
        market_data_params=market_data_params,
        now=_now,
    )
    filters = result["data"]["filters"]
    if filters.get("market") == "kr" and filters.get("target"):
        from app.kr_market.source_health import read_kr_resolved_dataset_health
        datasets = read_kr_resolved_dataset_health(db, target=filters["target"], now=result["generated_at"])
        result["data"]["resolved_datasets"] = datasets
    return result


def read_capability_status(
    *,
    capability_id: str | None = None,
    market_data_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return capability_context.read_capability_status(
        capability_id=capability_id,
        market_data_params=market_data_params,
        now=_now(),
    )
