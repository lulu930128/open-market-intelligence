from __future__ import annotations

from app.market.tw_breadth_projection import project_breadth_coverage

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from hashlib import sha256
from math import isfinite
from typing import Any, Iterable

from sqlalchemy import case, func, or_
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import (
    StockMaster,
    StockProfile,
    TaiwanIssuedSharesDaily,
    TaiwanIntradayStockState,
    WatchlistGroup,
    WatchlistItem,
)
from app.market.official_index_platform import read_taiwan_official_index_series
from app.market.tw_bar_service import TaiwanBarService
from app.market.intraday import get_market_intraday_history, _append_completed_session_close_marker
from app.market.index_resolution import project_taiwan_index_headline
from app.market.indices import get_market_index_summary
from app.market.trading_calendar import (
    TAIWAN_SESSION_CLOSE_TIME,
    TAIWAN_TZ,
    previous_taiwan_trading_day,
    taiwan_market_session_phase,
    taiwan_presentation_session,
)
from app.market.service import list_stock_ohlc_chart_data
from app.market.technical_report import build_stock_technical_report
from app.market.tw_workspace_research import (
    TaiwanTechnicalResearchRead, project_dashboard_technical_report,
    project_technical_snapshot, project_tw_workspace_research,
)
from app.market.taiwan_industries import normalize_tw_industry_label
from app.market.tw_intraday_state import (
    INTRADAY_STATE_VERSION,
    build_tw_hot_groups_snapshot,
)
from app.market.tw_watchlist_state import read_taiwan_watchlist_instrument_states
from app.market_data.contracts import AuthorityClass, BarFinalization, SourceLineage
from app.watchlists.service import list_groups


TW_MARKET_DASHBOARD_VERSION = "omi.tw_market_dashboard.v1"
TW_SYMBOL_SEARCH_VERSION = "omi.tw_symbol_search.v1"
TW_STOCK_DASHBOARD_DETAIL_VERSION = "omi.tw_stock_dashboard_detail.v2"
SUPPORTED_MARKETS = ("TWSE", "TPEX")
INDEX_ID_BY_MARKET = {"TWSE": "TAIEX", "TPEX": "TPEX"}
INDEX_ESTIMATE_METHOD_VERSION = "omi.tw_preopen_index_estimate.proxy.v1"
DEFAULT_WATCHLIST_LIMIT = 40
DEFAULT_GROUP_LIMIT = 8
MIN_INDEX_COMPONENT_DATA_COVERAGE = 0.8


class TaiwanDashboardWatchlistGroupNotFoundError(ValueError):
    pass


class TaiwanDashboardStockNotFoundError(ValueError):
    pass


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if isfinite(parsed) else None


def _aware_taipei(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=TAIWAN_TZ)
    return value.astimezone(TAIWAN_TZ)


def _state_as_of(state: TaiwanIntradayStockState) -> datetime:
    return (
        _aware_taipei(state.snapshot_as_of)
        or _aware_taipei(state.event_time)
        or datetime.min.replace(tzinfo=TAIWAN_TZ)
    )


def _stock_state_cadence_seconds() -> int:
    # collect_taiwan_market_breadth_summary publishes TaiwanIntradayStockState.
    return max(30, int(settings.scheduler_taiwan_market_breadth_interval_seconds))


def _freshness_status(
    newest_as_of: datetime | None,
    *,
    now: datetime,
    evidence_trade_date: date | None,
    expected_trade_date: date,
    presentation_state: str,
    completed_session_evidence: bool,
    producer_cadence_seconds: int | None = None,
) -> tuple[str, int | None]:
    if newest_as_of is None:
        return "missing", None
    age_seconds = max(int((now - newest_as_of).total_seconds()), 0)
    if evidence_trade_date != expected_trade_date:
        return "stale", age_seconds
    if (
        presentation_state in {"completed", "previous_session"}
        and completed_session_evidence
    ):
        return "latest_completed_session", age_seconds

    cadence_seconds = max(
        int(
            producer_cadence_seconds
            if producer_cadence_seconds is not None
            else _stock_state_cadence_seconds()
        ),
        30,
    )
    current_threshold_seconds = max(90, cadence_seconds + 60)
    delayed_threshold_seconds = max(600, cadence_seconds * 3)
    if age_seconds <= current_threshold_seconds:
        return "current", age_seconds
    if age_seconds <= delayed_threshold_seconds:
        return "delayed", age_seconds
    return "stale", age_seconds


def _observation(
    state: TaiwanIntradayStockState | None,
    *,
    session_phase: str,
) -> dict[str, Any]:
    if state is None:
        return {
            "status": "unknown",
            "reason": "state_missing",
            "price": None,
            "previous_close": None,
            "change_pct": None,
            "price_semantics": "unavailable",
            "as_of": None,
        }

    previous_close = _number(state.previous_close)
    as_of = _state_as_of(state)
    if session_phase == "preopen":
        price = (
            _number(state.indicative_match_price)
            if state.indicative_match_available
            else None
        )
        semantics = "auction_indicative"
        missing_reason = (
            "indicative_match_missing"
            if price is None
            else "previous_close_missing"
        )
    elif session_phase == "preopen_pending":
        price = None
        semantics = "not_observed"
        missing_reason = "preopen_collection_not_started"
    else:
        price = (
            _number(state.current_price)
            if state.has_actual_trade and state.decision_usable
            else None
        )
        semantics = "actual_trade" if price is not None else "unavailable"
        missing_reason = (
            "actual_trade_missing" if price is None else "previous_close_missing"
        )

    if price is None or previous_close in {None, 0}:
        return {
            "status": "unknown",
            "reason": missing_reason,
            "price": price,
            "previous_close": previous_close,
            "change_pct": None,
            "price_semantics": semantics,
            "as_of": as_of,
        }

    return {
        "status": "observed",
        "reason": None,
        "price": price,
        "previous_close": previous_close,
        "change_pct": ((price - previous_close) / previous_close) * 100,
        "price_semantics": semantics,
        "as_of": as_of,
    }


def _load_universe(db: Session) -> list[StockMaster]:
    return (
        db.query(StockMaster)
        .filter(StockMaster.market.in_(SUPPORTED_MARKETS))
        .filter(StockMaster.instrument_type == "stock")
        .filter(StockMaster.is_active.is_(True))
        .order_by(StockMaster.market.asc(), StockMaster.stock_id.asc())
        .all()
    )


def _load_state_by_stock(
    db: Session,
    *,
    trade_date: date,
) -> dict[tuple[str, str], TaiwanIntradayStockState]:
    rows = (
        db.query(TaiwanIntradayStockState)
        .filter(TaiwanIntradayStockState.market.in_(SUPPORTED_MARKETS))
        .filter(TaiwanIntradayStockState.trade_date == trade_date)
        .filter(
            TaiwanIntradayStockState.state_contract_version
            == INTRADAY_STATE_VERSION
        )
        .all()
    )
    latest: dict[tuple[str, str], TaiwanIntradayStockState] = {}
    for state in rows:
        key = (state.market, state.stock_id)
        current = latest.get(key)
        if current is None or _state_as_of(state) > _state_as_of(current):
            latest[key] = state
    return latest


def _build_breadth(
    stocks: Iterable[StockMaster],
    state_by_stock: dict[tuple[str, str], TaiwanIntradayStockState],
    *,
    market: str,
    session_phase: str,
) -> dict[str, Any]:
    market_stocks = [stock for stock in stocks if stock.market == market]
    observations = [
        _observation(
            state_by_stock.get((market, stock.stock_id)),
            session_phase=session_phase,
        )
        for stock in market_stocks
    ]
    observed = [item for item in observations if item["status"] == "observed"]
    advance = sum(1 for item in observed if float(item["change_pct"]) > 0)
    decline = sum(1 for item in observed if float(item["change_pct"]) < 0)
    unchanged = len(observed) - advance - decline
    universe = len(market_stocks)
    coverage = advance + decline + unchanged
    unknown = universe - coverage
    unknown_observations = [
        item for item in observations if item["status"] != "observed"
    ]
    raw_reason_counts = Counter(
        str(item.get("reason") or "reason_unknown")
        for item in unknown_observations
    )
    state_missing = raw_reason_counts.get("state_missing", 0)
    reason_unknown = raw_reason_counts.get("reason_unknown", 0)
    state_not_observed = max(unknown - state_missing - reason_unknown, 0)
    as_of_values = [item["as_of"] for item in observed if item["as_of"] is not None]
    warnings: list[str] = []
    if session_phase == "preopen_pending":
        status = "not_observed"
        warnings.append("Taiwan preopen collection has not started yet.")
    elif coverage == 0:
        status = "missing"
        warnings.append(f"No classified {market} observations are available.")
    elif unknown > 0:
        status = "partial"
        warnings.append(
            f"{unknown} of {universe} {market} stocks remain unclassified."
        )
    else:
        status = "ready"

    return {
        "market": market,
        "status": status,
        "session_phase": session_phase,
        "price_semantics": (
            "auction_indicative"
            if session_phase == "preopen"
            else "not_observed"
            if session_phase == "preopen_pending"
            else "actual_trade"
        ),
        "provisional": session_phase in {"preopen", "closing_auction"},
        "decision_usable": session_phase not in {"preopen", "preopen_pending"}
        and coverage > 0,
        "universe": universe,
        "coverage": coverage,
        "advance": advance,
        "decline": decline,
        "unchanged": unchanged,
        "unknown": unknown,
        "coverage_ratio": coverage / universe if universe else 0.0,
        "coverage_reason_counts": {
            "classified": coverage,
            "state_missing": state_missing,
            "state_not_observed": state_not_observed,
            "reason_unknown": reason_unknown,
            "valid_no_trade": None,
            "not_tradable": None,
            "provider_missing": None,
            "mapping_error": None,
        },
        "raw_unknown_reason_counts": dict(sorted(raw_reason_counts.items())),
        "as_of": max(as_of_values) if as_of_values else None,
        "warnings": warnings,
    }


def _project_hot_groups_for_dashboard(
    snapshot: dict[str, Any],
    *,
    session_phase: str,
) -> list[dict[str, Any]]:
    """Project the canonical group snapshot without re-evaluating quality."""

    event_time = snapshot.get("event_time")
    output: list[dict[str, Any]] = []
    for group in snapshot.get("groups") or []:
        if not isinstance(group, dict):
            continue
        if group.get("ranking_eligible") is not True:
            continue
        group_id = str(group.get("group_id") or "")
        group_key = (
            group_id.split(":", 1)[1]
            if ":" in group_id
            else group_id
        )
        universe = int(group.get("member_count") or 0)
        coverage = int(group.get("observed_count") or 0)
        output.append(
            {
                "group_id": f"{group.get('market') or 'TW'}:{group_key}",
                "group_key": group_key or None,
                "label": normalize_tw_industry_label(
                    str(group.get("group_name") or group_key)
                ),
                "market": str(group.get("market") or "TW"),
                "status": str(group.get("status") or snapshot.get("status") or "missing"),
                "universe": universe,
                "coverage": coverage,
                "unknown": max(universe - coverage, 0),
                "coverage_ratio": float(group.get("coverage_ratio") or 0.0),
                "advance_ratio": group.get("advance_ratio"),
                "mean_change_pct": group.get("mean_return_pct"),
                "median_change_pct": group.get("median_return_pct"),
                "dispersion_pct": group.get("return_dispersion_pct"),
                "as_of": (group.get("lineage") or {}).get("latest_event_time") or event_time,
                "lane": group.get("lane", snapshot.get("lane", "actual")),
                "price_semantics": group.get("price_semantics", snapshot.get("price_semantics")),
                "provisional": bool(group.get("provisional")) or session_phase in {"preopen", "closing_auction"},
                "observation_freshness": group.get("observation_freshness"),
                **{key: group.get(key) for key in (
                    "observation_received_freshness", "last_trade_recency", "breadth_usable",
                    "indicative_event_freshness", "reconfirmed_indicative_count",
                    "oldest_ranked_receipt_at", "latest_ranked_receipt_at",
                    "observation_coverage_count", "observation_coverage_ratio",
                    "directional_coverage_count", "directional_coverage_ratio",
                    "directional_unavailable_count", "valid_no_trade_count", "coverage_reason_counts",
                )},
                "facts_usable_for_ranking": group.get("facts_usable_for_ranking") is True,
                "intraday_research_usable": group.get("intraday_research_usable") is True,
                "freshness_member_counts": group.get("freshness_member_counts") or {},
                "delayed_member_count": group.get("delayed_member_count", 0),
                "stale_member_count": group.get("stale_member_count", 0),
                "lineage": group.get("lineage") or {},
                "execution_grade_usable": group.get("execution_grade_usable") is True,
                "decision_usable": group.get("decision_usable") is True,
            }
        )
    return output


def _list_watchlist_groups(groups: list[WatchlistGroup]) -> list[dict[str, Any]]:
    return [
        {
            "group_id": int(group.id),
            "group_name": group.group_name,
            "parent_id": int(group.parent_id) if group.parent_id is not None else None,
            "sort_order": int(group.sort_order),
        }
        for group in groups if group.is_active
    ]


def _resolve_watchlist_group(
    groups: list[WatchlistGroup],
    group_id: int | None,
) -> tuple[WatchlistGroup | None, str]:
    if group_id is not None:
        group = next((g for g in groups if g.is_active and g.id == group_id), None)
        if group is None:
            raise TaiwanDashboardWatchlistGroupNotFoundError(
                f"Active watchlist group id={group_id} was not found."
            )
        return group, "explicit_group_id"

    # list_groups already orders roots by sort_order, then id.
    group = next((g for g in groups if g.is_active and g.parent_id is None), None)
    return group, "first_active_root_by_sort_order"


def _build_watchlist(
    db: Session,
    *,
    requested_at: datetime,
    group_id: int | None,
    include_children: bool,
    limit: int,
) -> dict[str, Any]:
    all_groups = list_groups(db=db, is_active=None if include_children else True)
    groups = _list_watchlist_groups(all_groups)
    group, selection_policy = _resolve_watchlist_group(all_groups, group_id)
    selection = {
        "group_id": group.id if group is not None else None,
        "group_name": group.group_name if group is not None else None,
        "selection_policy": selection_policy,
        "include_children": include_children,
        "enabled_only": True,
        "limit": limit,
        "truncated": False,
    }
    if group is None:
        return {
            "status": "missing",
            "groups": groups,
            "selection": selection,
            "items": [],
            "warnings": ["No active root watchlist group is configured."],
        }

    selected_groups = {group.id}
    if include_children:
        # Preserve legacy descendant selection (including inactive children),
        # without one metadata query per watchlist item.
        children = {}
        for child in all_groups:
            children.setdefault(child.parent_id, []).append(child.id)
        pending = [group.id]
        while pending:
            parent = pending.pop()
            for child_id in children.get(parent, ()):
                if child_id not in selected_groups:
                    selected_groups.add(child_id)
                    pending.append(child_id)
    raw_items = [
        {"stock_id": item.stock_id, "stock_name": name, "market": market}
        for item, name, market in db.query(WatchlistItem, StockMaster.stock_name, StockMaster.market)
        .outerjoin(StockMaster, StockMaster.stock_id == WatchlistItem.stock_id)
        .filter(WatchlistItem.group_id.in_(selected_groups), WatchlistItem.enabled.is_(True))
        .order_by(WatchlistItem.priority.asc(), WatchlistItem.id.asc()).limit(limit + 1).all()
    ]
    selection["truncated"] = len(raw_items) > limit
    deduplicated: list[dict[str, Any]] = []
    selected_ids = tuple(dict.fromkeys(
        str(item.get("stock_id") or "") for item in raw_items if item.get("stock_id")
    ))[:limit]
    observations = read_taiwan_watchlist_instrument_states(
        db, instrument_ids=selected_ids, requested_at=requested_at,
    )
    seen: set[str] = set()
    for item in raw_items:
        stock_id = str(item.get("stock_id") or "")
        if not stock_id or stock_id in seen:
            continue
        seen.add(stock_id)
        market = str(item.get("market") or "").upper()
        try:
            observation = observations[stock_id.strip().upper()]
        except KeyError:
            observation = {
                "instrument_type": "unknown",
                "market": market or None,
                "status": "missing",
                "price": None,
                "previous_close": None,
                "change_pct": None,
                "price_semantics": "unavailable",
                "trade_date": None,
                "expected_trade_date": taiwan_presentation_session(requested_at)[
                    "trade_date"
                ],
                "as_of": None,
                "freshness_status": "missing",
                "provider": None,
                "source": None,
                "reason_code": "WATCHLIST_INSTRUMENT_MAPPING_MISSING",
                "warning": "Watchlist instrument is not registered in canonical StockMaster.",
            }
        deduplicated.append(
            {
                "stock_id": stock_id,
                "stock_name": item.get("stock_name"),
                "instrument_type": observation["instrument_type"],
                "market": observation["market"] or market or None,
                "status": observation["status"],
                "price": observation["price"],
                "previous_close": observation["previous_close"],
                "change_pct": observation["change_pct"],
                "price_semantics": observation["price_semantics"],
                "trade_date": observation["trade_date"],
                "expected_trade_date": observation["expected_trade_date"],
                "as_of": observation["as_of"],
                "freshness_status": observation["freshness_status"],
                "provider": observation["provider"],
                "source": observation["source"],
                "reason_code": observation["reason_code"],
                "warning": observation["warning"],
            }
        )
        if len(deduplicated) >= limit:
            break

    usable_statuses = {
        "observed",
        "session_final",
        "official_close",
        "latest_completed_session",
    }
    usable_count = sum(item["status"] in usable_statuses for item in deduplicated)
    return {
        "status": (
            "ready"
            if deduplicated and usable_count == len(deduplicated)
            else "partial"
            if deduplicated
            else "missing"
        ),
        "groups": groups,
        "selection": selection,
        "items": deduplicated,
        "warnings": (
            []
            if usable_count == len(deduplicated)
            else [
                f"{len(deduplicated) - usable_count} watchlist item(s) "
                "do not have usable canonical current or completed-session price evidence."
            ]
        ),
    }


def estimate_cap_weighted_index(
    *,
    baseline_close: float | None,
    components: Iterable[dict[str, Any]],
) -> dict[str, Any]:
    component_rows = list(components)
    eligible: list[tuple[float, float, float | None]] = []
    for component in component_rows:
        shares = _number(component.get("shares"))
        reference_price = _number(component.get("reference_price"))
        observed_price = _number(component.get("observed_price"))
        if shares is None or shares <= 0 or reference_price is None or reference_price <= 0:
            continue
        eligible.append((shares, reference_price, observed_price))

    universe_count = len(component_rows)
    eligible_count = len(eligible)
    observed_count = sum(observed_price is not None for _, _, observed_price in eligible)
    total_reference_cap = sum(shares * reference for shares, reference, _ in eligible)
    observed_reference_cap = sum(
        shares * reference
        for shares, reference, observed_price in eligible
        if observed_price is not None
    )
    market_cap_delta = sum(
        shares * (observed_price - reference)
        for shares, reference, observed_price in eligible
        if observed_price is not None
    )
    component_data_coverage_ratio = (
        eligible_count / universe_count if universe_count else 0.0
    )
    observed_weight = (
        observed_reference_cap / total_reference_cap
        if total_reference_cap > 0
        else None
    )
    uncovered_weight = (
        max(1.0 - observed_weight, 0.0) if observed_weight is not None else None
    )
    estimate_available = (
        baseline_close is not None
        and baseline_close > 0
        and total_reference_cap > 0
        and observed_count > 0
        and component_data_coverage_ratio >= MIN_INDEX_COMPONENT_DATA_COVERAGE
    )
    change_pct = (
        (market_cap_delta / total_reference_cap) * 100
        if estimate_available
        else None
    )
    change = (
        baseline_close * market_cap_delta / total_reference_cap
        if estimate_available
        else None
    )
    estimate = baseline_close + change if change is not None else None
    return {
        "estimate": estimate,
        "change": change,
        "change_pct": change_pct,
        "component_universe_count": universe_count,
        "eligible_component_count": eligible_count,
        "observed_component_count": observed_count,
        "component_data_coverage_ratio": component_data_coverage_ratio,
        "observed_weight": observed_weight,
        "uncovered_weight": uncovered_weight,
        "estimate_available": estimate_available,
    }


@dataclass(frozen=True)
class _IndexBaseline:
    close_value: Decimal
    trade_date: date
    lineage: SourceLineage


def _latest_index_baseline(
    db: Session,
    *,
    index_id: str,
    trade_date: date,
    requested_at: datetime | None = None,
) -> _IndexBaseline | None:
    previous_session = previous_taiwan_trading_day(
        trade_date,
        include_value=False,
    )
    effective_requested_at = requested_at or datetime.now(TAIWAN_TZ)
    # Use the same release/receipt-qualified daily Gateway as the index
    # headline. Legacy FMTQIK stats without receipt FKs remain ineligible.
    series = TaiwanBarService(db).read_bars(
        instrument_id=index_id,
        interval="1d",
        from_time=datetime.combine(previous_session, time.min, tzinfo=TAIWAN_TZ),
        to_time=datetime.combine(previous_session, time(23, 59, 59), tzinfo=TAIWAN_TZ),
        limit=1,
        include_partial=False,
        requested_at=effective_requested_at,
    )
    for bar, state in zip(series.bars, series.bar_states, strict=True):
        if (
            bar.start_at.astimezone(TAIWAN_TZ).date() == previous_session
            and bar.lineage.authority is AuthorityClass.EXCHANGE
            and bar.finalization in {BarFinalization.FINAL, BarFinalization.CORRECTED}
            and state.official
            and state.release_status.value == "released"
            and state.technical_eligible
            and bar.lineage.raw_receipt_id
            and bar.lineage.content_hash
        ):
            return _IndexBaseline(bar.close_price, previous_session, bar.lineage)
    results = read_taiwan_official_index_series(
        db,
        index_id=index_id,
        to_date=previous_session,
        limit=1,
        requested_at=effective_requested_at,
    )
    return next(
        (
            _IndexBaseline(
                result.resolved.market_index.close_value,
                result.resolved.market_index.trade_date,
                result.resolved.market_index.lineage,
            )
            for result in reversed(results)
            if result.resolved.market_index is not None
            and result.resolved.market_index.trade_date == previous_session
        ),
        None,
    )


def _build_index_estimates(
    db: Session,
    stocks: Iterable[StockMaster],
    state_by_stock: dict[tuple[str, str], TaiwanIntradayStockState],
    *,
    session_phase: str,
    trade_date: date,
    requested_at: datetime | None = None,
) -> list[dict[str, Any]]:
    stock_rows = list(stocks)
    stock_ids = [stock.stock_id for stock in stock_rows]
    profiles = (
        db.query(StockProfile)
        .filter(StockProfile.stock_id.in_(stock_ids))
        .all()
        if stock_ids
        else []
    )
    profile_by_stock = {profile.stock_id: profile for profile in profiles}
    shares_date = db.query(func.max(TaiwanIssuedSharesDaily.trade_date)).filter(
        TaiwanIssuedSharesDaily.market == "TPEX",
        TaiwanIssuedSharesDaily.trade_date <= trade_date,
    ).scalar()
    tpex_shares = {
        row.stock_id: row.issued_shares
        for row in db.query(TaiwanIssuedSharesDaily).filter(
            TaiwanIssuedSharesDaily.market == "TPEX",
            TaiwanIssuedSharesDaily.trade_date == shares_date,
        ).all()
    } if shares_date is not None else {}
    estimates: list[dict[str, Any]] = []
    for market in SUPPORTED_MARKETS:
        index_id = INDEX_ID_BY_MARKET[market]
        baseline = _latest_index_baseline(
            db,
            index_id=index_id,
            trade_date=trade_date,
            requested_at=requested_at,
        )
        components: list[dict[str, Any]] = []
        shares_dates: list[date] = []
        for stock in stock_rows:
            if stock.market != market:
                continue
            state = state_by_stock.get((market, stock.stock_id))
            observation = _observation(state, session_phase=session_phase)
            profile = profile_by_stock.get(stock.stock_id)
            if market == "TPEX" and shares_date is not None:
                shares_dates.append(shares_date)
            elif profile is not None and profile.report_date is not None:
                shares_dates.append(profile.report_date)
            components.append(
                {
                    "shares": (
                        tpex_shares.get(stock.stock_id) if market == "TPEX"
                        else profile.issued_shares if profile is not None else None
                    ),
                    "reference_price": (
                        state.previous_close if state is not None else None
                    ),
                    "observed_price": (
                        observation["price"]
                        if observation["status"] == "observed"
                        else None
                    ),
                }
            )
        estimate = estimate_cap_weighted_index(
            baseline_close=_number(baseline.close_value) if baseline else None,
            components=components,
        )
        warnings: list[str] = []
        limitations = [
            "The component universe uses active StockMaster stocks as a proxy and is not an official dated constituent file.",
            "Corporate-action and divisor adjustments are not yet verified for this snapshot.",
            "Missing indicative quotes contribute zero price delta without renormalizing observed weights.",
        ]
        if not estimate["estimate_available"]:
            warnings.append(
                "The provisional estimate is unavailable because baseline or component data coverage is insufficient."
            )
        if estimate["uncovered_weight"] not in {None, 0.0}:
            warnings.append(
                f"{float(estimate['uncovered_weight']) * 100:.2f}% of eligible reference weight has no classified quote."
            )
        estimates.append(
            {
                "index_id": index_id,
                "market": market,
                "status": "partial" if estimate["estimate_available"] else "unavailable",
                "estimate": estimate["estimate"],
                "change": estimate["change"],
                "change_pct": estimate["change_pct"],
                "baseline_close": _number(baseline.close_value) if baseline else None,
                "baseline_trade_date": baseline.trade_date if baseline else None,
                "component_universe_count": estimate["component_universe_count"],
                "eligible_component_count": estimate["eligible_component_count"],
                "observed_component_count": estimate["observed_component_count"],
                "component_data_coverage_ratio": estimate[
                    "component_data_coverage_ratio"
                ],
                "observed_weight": estimate["observed_weight"],
                "uncovered_weight": estimate["uncovered_weight"],
                "constituent_as_of": None,
                "shares_as_of": max(shares_dates) if shares_dates else None,
                "divisor_adjustment_status": "not_verified",
                "methodology_version": INDEX_ESTIMATE_METHOD_VERSION,
                "component_universe_source": "stock_master.active_stock_proxy",
                "provisional": True,
                "official": False,
                "decision_usable": False,
                "warnings": warnings,
                "limitations": limitations,
            }
        )
    return estimates


def _build_resolved_indices(
    db: Session,
    *, requested_at: datetime | None = None,
    allow_universe_fallback: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[str]]:
    try:
        summary = get_market_index_summary(db) if requested_at is None and allow_universe_fallback else get_market_index_summary(
            db, requested_at=requested_at, allow_universe_fallback=allow_universe_fallback,
        )
    except Exception as exc:
        return [], {}, [f"Resolved Taiwan index cache is unavailable: {exc}"]

    resolved: list[dict[str, Any]] = []
    resolved_breadth: dict[str, dict[str, Any]] = {}
    for raw_item in summary.get("indices") or []:
        if not isinstance(raw_item, dict):
            continue
        headline = project_taiwan_index_headline(raw_item)
        if headline is not None:
            resolved.append(
                {
                    **headline,
                    "market": str(raw_item.get("market") or ""),
                }
            )
        raw_breadth = raw_item.get("breadth")
        lanes = raw_item.get("breadth_lanes") or {}
        if lanes.get("status") == "pending":
            market = str(raw_item.get("market") or "")
            resolved_breadth[market] = {
                "market": market, "status": "pending", "session_phase": "closed",
                "price_semantics": "unavailable", "provisional": True,
                "official": False, "finalization": "unknown", "decision_usable": False,
                "selected_lane": lanes.get("selected_lane"),
                "selection_reason": lanes.get("reason"),
                "session_semantics": "latest_completed_session",
                "trade_date": lanes.get("trade_date"),
                "universe": None, "coverage": None, "advance": None,
                "decline": None, "unchanged": None, "unknown": None,
                "coverage_ratio": None,
                "current_registered": lanes.get("current_registered"),
                "warnings": list((lanes.get("official_daily") or {}).get("limitations") or []),
            }
            continue
        if not isinstance(raw_breadth, dict):
            continue
        market = str(raw_breadth.get("market") or raw_item.get("market") or "")
        if not market:
            continue
        coverage_projection = project_breadth_coverage(raw_breadth)
        partition = coverage_projection["classification_summary"]
        advance = int(raw_breadth.get("advance_count") or 0)
        decline = int(raw_breadth.get("decline_count") or 0)
        unchanged = int(raw_breadth.get("unchanged_count") or 0)
        coverage = partition["classified"]
        universe = int(raw_breadth.get("total_count", raw_breadth.get("universe_count", coverage)))
        unknown = universe - coverage
        not_received = partition["not_received"]
        received_unclassified = partition["received_unclassified"]
        reason_unknown = unknown - (not_received or 0) - (received_unclassified or 0)
        resolved_breadth[market] = {
            **coverage_projection,
            "limits": raw_breadth.get("limits"),
            "limit_up_count": raw_breadth.get("limit_up_count"),
            "limit_down_count": raw_breadth.get("limit_down_count"),
            "classification_diagnostics": raw_breadth.get("classification_diagnostics") or {},
            "auction_breadth": raw_breadth.get("auction_breadth"),
            "acquisition_diagnostics": raw_breadth.get("acquisition_diagnostics"),
            "observation_received_at": raw_breadth.get("observation_received_at"),
            "observation_received_freshness": raw_breadth.get("observation_received_freshness"),
            "last_trade_recency": raw_breadth.get("last_trade_recency"),
            "market": market,
            "status": str(raw_breadth.get("status") or "missing"),
            "session_phase": str(
                raw_breadth.get("market_session") or "unknown"
            ),
            "price_semantics": str(
                raw_breadth.get("price_semantics") or "unavailable"
            ),
            "provisional": bool(raw_breadth.get("is_provisional")),
            "official": bool(raw_breadth.get("official")),
            "finalization": raw_breadth.get("finalization") or "provisional",
            "session_semantics": raw_breadth.get("session_semantics"),
            "selected_lane": lanes.get("selected_lane"),
            "selection_reason": lanes.get("reason"),
            "provider": raw_breadth.get("provider"),
            "raw_result_id": raw_breadth.get("raw_result_id"),
            "published_limits": raw_breadth.get("published_limits"),
            "current_registered": lanes.get("current_registered"),
            "decision_usable": bool(raw_breadth.get("decision_usable")),
            "universe": universe,
            "coverage": coverage,
            "advance": advance,
            "decline": decline,
            "unchanged": unchanged,
            "unknown": unknown,
            "coverage_ratio": (
                coverage / universe if universe else 0.0
            ),
            "coverage_reason_counts": {
                "classified": coverage,
                "not_received": not_received,
                "received_unclassified": received_unclassified,
                "reason_unknown": reason_unknown,
            },
            "raw_unknown_reason_counts": {
                key: value
                for key, value in {
                    "not_received": not_received,
                    "received_unclassified": received_unclassified,
                    "reason_unknown": reason_unknown,
                }.items()
                if value is not None and value > 0
            },
            "as_of": raw_breadth.get("snapshot_as_of")
            or raw_breadth.get("as_of"),
            "scope": raw_breadth.get("scope"),
            "source": raw_breadth.get("source"),
            "trade_date": raw_breadth.get("trade_date"),
            "failed_batch_count": (
                int(raw_breadth.get("failed_batch_count") or 0)
                if "failed_batch_count" in raw_breadth
                else None
            ),
            "warnings": [
                str(warning) for warning in raw_breadth.get("warnings") or []
            ],
        }
    warnings = [str(warning) for warning in summary.get("warnings") or []]
    if not resolved:
        warnings.append("No resolved Taiwan index evidence is available in cache.")
    return resolved, resolved_breadth, list(dict.fromkeys(warnings))


def build_tw_market_dashboard(
    db: Session,
    *,
    watchlist_group_id: int | None = None,
    include_watchlist_children: bool = True,
    watchlist_limit: int = DEFAULT_WATCHLIST_LIMIT,
    group_limit: int = DEFAULT_GROUP_LIMIT,
    now: datetime | None = None,
) -> dict[str, Any]:
    checked_at = _aware_taipei(now) or datetime.now(TAIWAN_TZ)
    presentation = taiwan_presentation_session(checked_at)
    trade_date = presentation["trade_date"]
    assert isinstance(trade_date, date)
    session_phase = taiwan_market_session_phase(checked_at)
    stocks = _load_universe(db)
    state_by_stock = _load_state_by_stock(db, trade_date=trade_date)
    state_times = [_state_as_of(state) for state in state_by_stock.values()]
    oldest_as_of = min(state_times) if state_times else None
    newest_as_of = max(state_times) if state_times else None
    freshness_status, max_age_seconds = _freshness_status(
        newest_as_of,
        now=checked_at,
        evidence_trade_date=(
            max(state.trade_date for state in state_by_stock.values())
            if state_by_stock
            else None
        ),
        expected_trade_date=trade_date,
        presentation_state=str(presentation["state"]),
        completed_session_evidence=any(
            (
                _aware_taipei(state.event_time)
                or _state_as_of(state)
            ).time()
            >= TAIWAN_SESSION_CLOSE_TIME
            for state in state_by_stock.values()
        ),
    )
    breadth = {
        market: _build_breadth(
            stocks,
            state_by_stock,
            market=market,
            session_phase=session_phase,
        )
        for market in SUPPORTED_MARKETS
    }
    for market, item in breadth.items():
        # This sibling field remains only for dashboard-v1 compatibility.
        # It must never compete with the canonical resolved breadth owner.
        item["decision_usable"] = False
        item["deprecated"] = True
        item["canonical_ref"] = f"resolved_breadth.{market}"
    hot_group_snapshot = build_tw_hot_groups_snapshot(
        db,
        limit=group_limit,
        generated_at=checked_at,
        include_watchlist_groups=False,
    )
    hot_groups = _project_hot_groups_for_dashboard(
        hot_group_snapshot,
        session_phase=session_phase,
    )
    watchlist = _build_watchlist(
        db,
        requested_at=checked_at,
        group_id=watchlist_group_id,
        include_children=include_watchlist_children,
        limit=watchlist_limit,
    )
    indices = _build_index_estimates(
        db,
        stocks,
        state_by_stock,
        session_phase=session_phase,
        trade_date=trade_date,
        requested_at=checked_at,
    ) if session_phase == "preopen" else []
    (
        resolved_indices,
        resolved_breadth,
        resolved_index_warnings,
    ) = _build_resolved_indices(db, requested_at=checked_at)
    trade_date_floor = datetime.combine(
        trade_date,
        time.min,
        tzinfo=TAIWAN_TZ,
    )
    state_version = max(
        int(trade_date_floor.timestamp() * 1000),
        int(newest_as_of.timestamp() * 1000) if newest_as_of else 0,
    )
    snapshot_seed = "|".join(
        (
            TW_MARKET_DASHBOARD_VERSION,
            trade_date.isoformat(),
            session_phase,
            str(state_version),
            str(watchlist["selection"]["group_id"]),
        )
    )
    warnings = [
        warning
        for item in resolved_breadth.values()
        for warning in item["warnings"]
    ]
    warnings.extend(watchlist["warnings"])
    warnings.extend(resolved_index_warnings)
    warnings.extend(str(item) for item in hot_group_snapshot.get("warnings") or [])
    if freshness_status in {"delayed", "stale", "missing"}:
        warnings.append(f"Dashboard snapshot freshness is {freshness_status}.")
    if any(item["status"] != "partial" for item in indices):
        warnings.append("One or more provisional index estimates are unavailable.")
    warnings = list(dict.fromkeys(warnings))
    return {
        "kind": "omi.tw_market_dashboard",
        "version": TW_MARKET_DASHBOARD_VERSION,
        "snapshot_id": sha256(snapshot_seed.encode("utf-8")).hexdigest()[:24],
        "state_version": state_version,
        "trade_date": trade_date,
        "session": {
            "phase": session_phase,
            "presentation_state": str(presentation["state"]),
            "trade_date": trade_date,
            "is_current_trading_day": bool(
                presentation["is_current_trading_day"]
            ),
            "next_transition_at": presentation["next_transition_at"],
        },
        "as_of": newest_as_of,
        "indices": indices,
        "resolved_indices": resolved_indices,
        "headline_index_field": "resolved_indices",
        "breadth": breadth,
        "resolved_breadth": resolved_breadth,
        "headline_breadth_field": "resolved_breadth",
        "hot_groups": hot_groups,
        "watchlist": watchlist,
        "freshness": {
            "status": freshness_status,
            "basis": (
                "completed_session_date"
                if freshness_status == "latest_completed_session"
                else "producer_cadence"
            ),
            "cache_only": True,
            "oldest_as_of": oldest_as_of,
            "newest_as_of": newest_as_of,
            "max_age_seconds": max_age_seconds,
            "source": "taiwan_intraday_stock_state",
            "producer_cadence_seconds": _stock_state_cadence_seconds(),
        },
        "warnings": warnings,
        "limitations": [
            "The dashboard read path is cache-only and never triggers provider refresh.",
            "Preopen observations and all index estimates are provisional and not decision-usable.",
            "The legacy indices field contains proxy estimates; resolved_indices is the authoritative headline projection.",
            "The legacy breadth field is deprecated and never decision-usable; resolved_breadth preserves the canonical index-summary breadth owner and scope.",
            "Hot groups are a compatibility projection of the canonical scheduler-owned intraday group snapshot.",
        ],
    }


def search_tw_dashboard_symbols(
    db: Session,
    *,
    keyword: str,
    limit: int = 20,
) -> dict[str, Any]:
    normalized = str(keyword or "").strip()
    if not normalized:
        raise ValueError("keyword must not be empty.")
    escaped = (
        normalized.replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )
    pattern = f"%{escaped}%"
    prefix = f"{escaped}%"
    rows = (
        db.query(StockMaster)
        .filter(func.upper(StockMaster.market).in_(SUPPORTED_MARKETS))
        .filter(func.lower(StockMaster.instrument_type).in_(("stock", "etf")))
        .filter(StockMaster.is_active.is_(True))
        .filter(
            or_(
                StockMaster.stock_id.ilike(pattern, escape="\\"),
                StockMaster.stock_name.ilike(pattern, escape="\\"),
            )
        )
        .order_by(
            case((StockMaster.stock_id == normalized, 0), else_=1),
            case(
                (StockMaster.stock_id.ilike(prefix, escape="\\"), 0),
                else_=1,
            ),
            StockMaster.stock_id.asc(),
        )
        .limit(limit)
        .execution_options(autoflush=False)
        .all()
    )
    items = [
        {
            "stock_id": row.stock_id,
            "stock_name": row.stock_name,
            "market": row.market,
            "industry": row.industry,
        }
        for row in rows
    ]
    return {
        "kind": "omi.tw_symbol_search",
        "version": TW_SYMBOL_SEARCH_VERSION,
        "query": normalized,
        "count": len(items),
        "limit": limit,
        "items": items,
    }


def build_dashboard_moving_average_series(
    points: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    rows = list(points)
    periods = (5, 20, 60)
    output: list[dict[str, Any]] = []
    eligible_closes: list[float] = []
    for row in rows:
        raw_time = row.get("time")
        item: dict[str, Any] = {
            "time": raw_time.isoformat()
            if isinstance(raw_time, (date, datetime))
            else str(raw_time or "")
        }
        close = _number(row.get("close"))
        if row.get("indicator_eligible") is not False and close is not None:
            eligible_closes.append(close)
        for period in periods:
            window = eligible_closes[-period:]
            item[f"ma{period}"] = (
                sum(window) / period
                if len(window) == period
                else None
            )
        output.append(item)
    return output


def _dashboard_point_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        aware_value = _aware_taipei(value)
        return aware_value.date() if aware_value is not None else None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _dashboard_previous_close(
    points: Iterable[dict[str, Any]],
    *,
    trade_date: date | None,
) -> float | None:
    for point in reversed(list(points)):
        point_date = _dashboard_point_date(point.get("time"))
        if trade_date is not None and (point_date is None or point_date >= trade_date):
            continue
        close = _number(point.get("close"))
        if close is not None:
            return close
    return None


def _dashboard_intraday_chart(
    db: Session,
    *,
    stock_id: str,
    bars: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    history = get_market_intraday_history(
        db=db,
        stock_id=stock_id,
        interval="1m",
        range_value="5d",
        refresh=False,
    )
    # The history series intentionally contains continuous bars only. Today
    # also presents the canonical close event, without inserting a fake 1m bar
    # or counting the event toward indicator/continuous coverage.
    display_points = _append_completed_session_close_marker(
        db, stock_id=stock_id, points=history.get("points") or [],
    )
    dated_points: list[tuple[date, dict[str, Any]]] = []
    for point in display_points:
        raw_time = point.get("time")
        try:
            parsed_time = (
                raw_time
                if isinstance(raw_time, datetime)
                else datetime.fromisoformat(str(raw_time))
            )
        except (TypeError, ValueError):
            continue
        point_time = _aware_taipei(parsed_time)
        if point_time is None:
            continue
        dated_points.append((point_time.date(), point))

    presentation = taiwan_presentation_session()
    trade_date = presentation["trade_date"]
    last_available = max((item[0] for item in dated_points), default=None)
    previous_date = max((item[0] for item in dated_points if item[0] < trade_date), default=None)
    full_session_points = [
        point
        for point_date, point in dated_points
        if point_date == trade_date
    ]
    session_points = full_session_points[-bars:]
    source = str(history.get("source") or "market_intraday_bar_cache")
    volume_semantics = str(
        history.get("volume_semantics")
        or "latest_trade_date_interval_bar_sum"
    )
    coverage = history.get("series_coverage") or {}
    if str(coverage.get("trade_date")) != str(trade_date):
        coverage = {}
    verified_empty = (coverage.get("expected_bucket_count", 0) > 0
                      and coverage.get("missing_bucket_count") == 0
                      and coverage.get("snapshot_bar_count") == 0)
    cache_matches = str(history.get("cache_trade_date")) == str(trade_date)
    chart = {
        "source": source,
        "interval": str(history.get("effective_interval") or "1m"),
        "trade_date": trade_date,
        "session_relation": "current_session" if presentation["is_current_trading_day"] else "previous_session",
        "presentation_state": presentation["state"],
        "status": str(coverage.get("status") or "partial") if session_points else "verified_no_trade" if verified_empty else "missing",
        "last_available_session_date": last_available,
        "previous_session": {"trade_date": previous_date, "points": [point for day, point in dated_points if day == previous_date][-bars:]} if previous_date else None,
        "point_count": len(session_points),
        "cache_status": str(history.get("cache_status") or "persisted_miss") if cache_matches else "persisted_miss",
        "cache_hit": cache_matches and bool(history.get("cache_hit")),
        "volume_unit": str(history.get("canonical_volume_unit") or "shares"),
        "volume_semantics": volume_semantics,
        "series_coverage": coverage or None,
        "coverage_scope": "resolver_series_before_display_slice",
        "cache_trade_date": trade_date if cache_matches else None,
        "cache_latest_time": history.get("cache_latest_time") if cache_matches else None,
        "resolved_health": {"status": coverage.get("status"), "series_revision": coverage.get("snapshot_revision")} if coverage else None,
        "limitations": history.get("limitations") or [],
        "points": session_points,
    }
    return chart, {
        "source": source,
        "previous_close": None,
        "point_count": len(full_session_points),
        "points": [
            {
                **point,
                "price": point.get("close"),
            }
            for point in full_session_points
        ],
    }


def _build_tw_stock_chart(
    db: Session,
    *,
    stock_id: str,
    timeframe: str = "daily",
    bars: int = 90,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    normalized_stock_id = str(stock_id or "").strip()
    normalized_timeframe = str(timeframe or "daily").strip().lower()
    stock = (
        db.query(StockMaster)
        .filter(StockMaster.stock_id == normalized_stock_id)
        .filter(func.upper(StockMaster.market).in_(SUPPORTED_MARKETS))
        .filter(func.lower(StockMaster.instrument_type).in_(("stock", "etf")))
        .filter(StockMaster.is_active.is_(True))
        .first()
    )
    if stock is None:
        raise TaiwanDashboardStockNotFoundError(
            f"Active Taiwan stock or ETF id='{normalized_stock_id}' was not found."
        )
    if normalized_timeframe not in {"today", "daily", "weekly", "monthly"}:
        raise ValueError(
            "timeframe must be one of: today, daily, weekly, monthly."
        )

    historical_timeframe = (
        "daily" if normalized_timeframe == "today" else normalized_timeframe
    )
    historical_bars = min(bars, 90) if normalized_timeframe == "today" else bars
    include_intraday = normalized_timeframe == "daily"
    chart = list_stock_ohlc_chart_data(
        db=db,
        stock_id=normalized_stock_id,
        timeframe=historical_timeframe,
        bars=historical_bars,
        ensure_history=False,
        include_intraday=include_intraday,
        allow_early_regular=normalized_timeframe in {"daily", "today"},
    )
    intraday_chart = None
    intraday_override = None
    # A display-only provisional day is never an input to completed MA.
    moving_average_points = [point for point in chart.get("points") or []
                             if point.get("official_final") is not False]
    if normalized_timeframe == "today":
        intraday_chart, intraday_override = _dashboard_intraday_chart(
            db,
            stock_id=normalized_stock_id,
            bars=bars,
        )
        daily_points = chart.get("points") or []
        intraday_override["previous_close"] = _dashboard_previous_close(
            daily_points,
            trade_date=intraday_chart.get("trade_date"),
        )
        moving_average_points = intraday_chart.get("points") or []

    warnings = list(
        dict.fromkeys(
            [
                *[str(value) for value in chart.get("warnings") or []],
                *(
                    ["Cached intraday history is unavailable for the latest session."]
                    if normalized_timeframe == "today"
                    and not (intraday_chart or {}).get("points")
                    else []
                ),
            ]
        )
    )
    return {
        "kind": "omi.tw_stock_chart",
        "version": "omi.tw_stock_chart.v1",
        "stock_id": normalized_stock_id,
        "stock_name": stock.stock_name,
        "instrument_type": str(stock.instrument_type or "unknown").lower(),
        "market": stock.market,
        "timeframe": normalized_timeframe,
        "bars": bars,
        "cache_only": True,
        "chart": chart,
        "intraday_chart": intraday_chart,
        "moving_averages": build_dashboard_moving_average_series(
            moving_average_points
        ),
        "warnings": warnings,
        "limitations": [
            "This read path uses cached local OHLC and intraday evidence only.",
            "The today timeframe uses the calendar-owned presentation session; previous-session evidence is separate and never refreshes providers.",
            "Missing or stale history is returned truthfully and never backfilled by this GET request.",
        ],
    }, intraday_override


def build_tw_stock_chart(
    db: Session, *, stock_id: str, timeframe: str = "daily", bars: int = 90,
) -> dict[str, Any]:
    with db.no_autoflush:
        return _build_tw_stock_chart(db, stock_id=stock_id, timeframe=timeframe, bars=bars)[0]


def build_tw_stock_research(
    db: Session, *, stock_id: str, timeframe: str = "daily", projection: str = "full",
    technical_scope: dict[str, Any] | None = None, max_response_bytes: int = 65536,
) -> dict[str, Any]:
    if projection not in {"full", "workspace", "technical"}:
        raise ValueError("projection must be one of: full, workspace, technical.")
    with db.no_autoflush:
        normalized = str(stock_id or "").strip()
        stock = db.query(StockMaster).filter(
            StockMaster.stock_id == normalized, func.upper(StockMaster.market).in_(SUPPORTED_MARKETS),
            func.lower(StockMaster.instrument_type).in_(("stock", "etf")), StockMaster.is_active.is_(True),
        ).first()
        if stock is None:
            raise TaiwanDashboardStockNotFoundError(f"Active Taiwan stock or ETF id='{normalized}' was not found.")
        if projection == "technical":
            from app.market.technical_evidence import build_tw_stock_technical_evidence
            from app.market.technical_read_contract import TechnicalReadError, json_bytes
            from app.market.tw_corporate_events import get_taiwan_stock_event_history
            interval = {"today": "1m", "daily": "1d", "weekly": "1w", "monthly": "1mo"}.get(timeframe)
            if interval is None:
                raise ValueError("Unsupported Taiwan technical timeframe.")
            scope = {"intervals": [interval], **(technical_scope or {})}
            if not scope.get("cursor"):
                scope.setdefault("include_partial", timeframe == "today")
            history = get_taiwan_stock_event_history(normalized, market=stock.market, years=10,
                max_results=200, event_types={"ex_dividend"})
            evidence = build_tw_stock_technical_evidence(db=db, stock_id=normalized,
                requested_capabilities={"technical.indicators"}, corporate_event_history=history,
                technical_scope=scope, max_response_bytes=max_response_bytes)
            technical = project_technical_snapshot(evidence.get("indicators") or {
                "status": "missing", "stock_id": normalized, "decision_usable": False,
                "missing": evidence.get("missing") or [], "timeframes": {},
            })
            snapshot = technical.get("timeframes", {}).get(interval if timeframe == "today" else timeframe, {})
            result = TaiwanTechnicalResearchRead(stock_id=normalized, timeframe=timeframe,
                max_bytes=max_response_bytes, technical=technical,
                technical_summary={**(snapshot.get("completed") or {}),
                    "basis": "daily_indicator" if timeframe == "daily" else "indicator"},
                warnings=evidence.get("warnings") or [],
                limitations=["Completed numerical snapshot; full report is available by explicit workspace/full projection.",
                             "Audit records use revision-pinned technical.indicators detail/series pages; no acquisition is performed."]
            ).model_dump(mode="json")
            size = len(json_bytes(result))
            if size > max_response_bytes:
                raise TechnicalReadError("RESPONSE_BUDGET_TOO_SMALL", minimum_required_bytes=size,
                                         max_response_bytes=max_response_bytes)
            return result
        technical = build_stock_technical_report(
            db=db, stock_id=normalized, timeframe=timeframe,
            include_intraday=timeframe in {"daily", "today"},
        )
        result = {
            "kind": "omi.tw_stock_research", "version": "omi.tw_stock_research.v1",
            "stock_id": normalized, "timeframe": timeframe, "cache_only": True,
            "technical": technical, "warnings": technical.get("warnings") or [],
        }
        return project_tw_workspace_research(result) if projection == "workspace" else result


def build_tw_dashboard_stock_detail(
    db: Session, *, stock_id: str, timeframe: str = "daily", bars: int = 90,
) -> dict[str, Any]:
    # Public v2 compatibility composes the same chart with its original report
    # input, including full-session intraday scope for today's volume analysis.
    with db.no_autoflush:
        chart, intraday_override = _build_tw_stock_chart(db, stock_id=stock_id, timeframe=timeframe, bars=bars)
        technical = build_stock_technical_report(
            db=db, stock_id=chart["stock_id"], timeframe=chart["timeframe"],
            include_intraday=chart["timeframe"] in {"daily", "today"},
            intraday_override=intraday_override,
        )
        return {
            **chart, "kind": "omi.tw_stock_dashboard_detail", "version": TW_STOCK_DASHBOARD_DETAIL_VERSION,
            "technical": project_dashboard_technical_report(technical),
            "warnings": list(dict.fromkeys([*chart["warnings"], *technical.get("warnings", [])])),
            "limitations": [
                "This read path uses cached local OHLC, intraday, and technical evidence only.",
                "Daily quality states are grouped. Read stock research with projection=full for dated states and receipt lineage.",
                *chart["limitations"][1:],
            ],
        }


__all__ = [
    "DEFAULT_GROUP_LIMIT",
    "DEFAULT_WATCHLIST_LIMIT",
    "INDEX_ESTIMATE_METHOD_VERSION",
    "TW_MARKET_DASHBOARD_VERSION",
    "TW_STOCK_DASHBOARD_DETAIL_VERSION",
    "TW_SYMBOL_SEARCH_VERSION",
    "TaiwanDashboardWatchlistGroupNotFoundError",
    "TaiwanDashboardStockNotFoundError",
    "build_dashboard_moving_average_series",
    "build_tw_dashboard_stock_detail",
    "build_tw_market_dashboard",
    "build_tw_stock_chart",
    "build_tw_stock_research",
    "estimate_cap_weighted_index",
    "search_tw_dashboard_symbols",
]
