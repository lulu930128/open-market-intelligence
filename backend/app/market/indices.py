from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager, ExitStack
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, time, timedelta, timezone
import json
import logging
from os import getpid
from threading import Lock, get_ident
from time import monotonic
from types import SimpleNamespace

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import (
    MarketDailyPrice,
    MarketIndexDailyStat,
    SourceRegistry,
    StockMaster,
    StockProfile,
    TaiwanIssuedSharesDaily,
)
from app.market.index_resolution import (
    TAIWAN_INDEX_RESOLUTION_VERSION,
    normalize_index_acquisition_policy,
    resolve_taiwan_index_truth,
)
from app.market.official_index_platform import read_taiwan_official_index_series
from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository
from app.market.index_parsers import as_float as _as_float
from app.market.index_parsers import as_int as _as_int
from app.market.index_parsers import count_with_limit as _count_with_limit
from app.market.index_parsers import list_value as _list_value
from app.market.index_parsers import TPEX_POST_CLOSE_INDEX_NAMES
from app.market.index_parsers import (
    parse_tpex200_index_list_item as _parse_tpex200_index_list_item,
)
from app.market.index_parsers import (
    parse_tpex50_index_list_item as _parse_tpex50_index_list_item,
)
from app.market.index_parsers import (
    parse_tpex_market_highlight_rows as _parse_tpex_market_highlight_rows,
)
from app.market.index_parsers import parse_tpex_market_daily_rows as _parse_tpex_market_daily_rows
from app.market.index_parsers import (
    parse_tpex_post_close_index_list as _parse_tpex_post_close_index_list,
)
from app.market.index_parsers import parse_trade_date as _parse_trade_date
from app.market.index_parsers import (
    parse_twse_index_daily_ohlc_rows as _parse_twse_index_daily_ohlc_rows,
)
from app.market.index_parsers import (
    parse_twse_market_daily_history_rows as _parse_twse_market_daily_history_rows,
)
from app.market.index_parsers import regular_stock_code as _regular_stock_code
from app.market.index_parsers import signed_change as _signed_change
from app.market.providers import fetch_json as provider_fetch_json
from app.market.providers import http_get
from app.market.providers import tpex, twse, yahoo
from app.market.taiwan_rules import expected_daily_price_date
from app.market.official_index_contract import (
    expected_taiwan_index_close_date,
    taiwan_index_close_release_at,
)
from app.market.index_resolution import project_taiwan_index_headline
from app.market.trading_calendar import (
    TAIWAN_TZ,
    is_taiwan_trading_day,
    latest_released_trading_day,
    taiwan_presentation_session,
)
from app.market.tw_market_breadth_contract import (
    TW_MARKET_BREADTH_STOCK_STATE_VERSION,
    TW_MARKET_BREADTH_VERSION,
    taiwan_breadth_market_session,
)
from app.market.tw_bar_service import (
    TaiwanBarService,
    project_taiwan_index_intraday_bars,
    read_taiwan_index_intraday_bars,
)
from app.observability.provider_fallback import observe_provider_fallback
from app.sources.defaults import (
    TPEX_DAILY_QUOTES_SOURCE_NAME,
    TWSE_DAILY_TRADING_SOURCE_NAME,
)


logger = logging.getLogger(__name__)
TWSE_INDEX_LIST_URL = twse.INDEX_LIST_URL
TWSE_DAILY_QUOTES_URL = twse.DAILY_QUOTES_URL
TWSE_RWD_MI_INDEX_URL = twse.RWD_MI_INDEX_URL
TWSE_INDEX_5S_URL = twse.INDEX_5S_URL
TWSE_INDEX_DAILY_OHLC_URL = twse.INDEX_DAILY_OHLC_URL
TWSE_MARKET_DAILY_URL = twse.MARKET_DAILY_URL
TWSE_MARKET_DAILY_HISTORY_URL = twse.MARKET_DAILY_HISTORY_URL
TWSE_COMPANY_BASIC_URL = twse.COMPANY_BASIC_URL
TPEX_DAILY_INDEX_URL = tpex.DAILY_INDEX_URL
TPEX_DAILY_QUOTES_URL = tpex.DAILY_QUOTES_URL
TPEX_INDEX_5S_URL = tpex.INDEX_5S_URL
TPEX_MARKET_HIGHLIGHT_URL = tpex.MARKET_HIGHLIGHT_URL
# Compatibility name only; the trading calendar owns the timezone identity.
TAIPEI_TZ = TAIWAN_TZ
CACHE_TTL_SECONDS = 45
TWSE_MIS_LIVE_BREADTH_CACHE_TTL_SECONDS = 30
INDEX_LIST_CACHE_TTL_SECONDS = 300
TPEX_INDEX_LIST_TIMEOUT_SECONDS = 10
MAX_INDEX_STAT_FETCH_WORKERS = 4
MAX_TWSE_INDEX_DAILY_OHLC_OVERLAY_MONTHS = 3
MAX_TPEX_INDEX_DAILY_OHLC_OVERLAY_DAYS = 20
FINAL_INDEX_DAILY_OHLC_CACHE_TTL_SECONDS = 6 * 60 * 60
MAX_TPEX_HISTORY_FETCH_DATES = 3_000
TPEX_HISTORY_PERSIST_BATCH_SIZE = 50
TPEX_MARKET_HIGHLIGHT_START_DATE = date(2007, 1, 1)
TAIWAN_INDEX_SESSION_CLOSE_TIME = time(13, 30)
TAIWAN_INDEX_LIVE_REFRESH_START_TIME = time(8, 30)
TAIWAN_INDEX_LIVE_REFRESH_END_TIME = time(13, 40)
TAIWAN_INDEX_RECONCILIATION_END_TIME = time(16, 0)
TAIWAN_INDEX_RECONCILIATION_RETRY_SECONDS = 300

INDEX_CONFIGS = (
    {
        "index_id": "TAIEX",
        "label": "加權指數",
        "short_label": "加權",
        "market": "TWSE",
        "symbol": "^TWII",
        "mis_channel": "tse_t00.tw",
    },
    {
        "index_id": "TPEX",
        "label": "櫃買指數",
        "short_label": "櫃買",
        "market": "TPEX",
        "symbol": "^TWOII",
        "mis_channel": "otc_o00.tw",
    },
)
INDEX_CONFIG_BY_ID = {str(config["index_id"]).upper(): config for config in INDEX_CONFIGS}
INDEX_TIMEFRAME_INTERVALS = {
    "daily": "1d",
    "weekly": "1wk",
    "monthly": "1mo",
}
MAX_INDEX_BARS = 5000

_CACHE: dict[str, object] = {
    "expires_at": 0.0,
    "payload": None,
}
_SUMMARY_REFRESH_LOCK = Lock()
MARKET_INDEX_SUMMARY_CACHE_PATH = settings.runtime_lock_dir / "market-index-summary.json"
_QUOTE_STATS_CACHE: dict[str, dict[str, object]] = {}
_INDEX_OHLC_CACHE: dict[str, dict[str, object]] = {}
_SHARES_CACHE: dict[str, dict[str, object]] = {}
_CONTRIBUTION_CACHE: dict[str, dict[str, object]] = {}
_TWSE_INDEX_5S_CACHE: dict[str, dict[str, object]] = {}
_TWSE_INDEX_DAILY_OHLC_CACHE: dict[str, dict[str, object]] = {}
_FINAL_INDEX_DAILY_OHLC_CACHE: dict[str, dict[str, object]] = {}
TWSE_INDEX_5S_FIELD_BY_INDEX_ID = {
    "TAIEX": "發行量加權股價指數",
    "TPEX": "櫃買指數",
}


def is_taiwan_index_live_refresh_window(now: datetime | None = None) -> bool:
    local_now = now or datetime.now(TAIPEI_TZ)
    if local_now.tzinfo is None:
        local_now = local_now.replace(tzinfo=TAIPEI_TZ)
    else:
        local_now = local_now.astimezone(TAIPEI_TZ)
    return (
        is_taiwan_trading_day(local_now.date())
        and TAIWAN_INDEX_LIVE_REFRESH_START_TIME
        <= local_now.time()
        <= TAIWAN_INDEX_LIVE_REFRESH_END_TIME
    )


def _summary_cache_json_default(value: object) -> str:
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return str(isoformat())
    raise TypeError(f"Unsupported market index cache value: {type(value).__name__}")


def _persist_shared_market_index_summary(payload: dict) -> None:
    path = MARKET_INDEX_SUMMARY_CACHE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(
        f".{path.name}.{getpid()}.{get_ident()}.tmp"
    )
    try:
        temporary_path.write_text(
            json.dumps(
                payload,
                ensure_ascii=False,
                default=_summary_cache_json_default,
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        temporary_path.replace(path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def _load_shared_market_index_summary() -> tuple[dict | None, str | None]:
    path = MARKET_INDEX_SUMMARY_CACHE_PATH
    if not path.exists():
        return None, None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Shared market index summary cache is unreadable: %s", exc)
        return None, f"Shared market index summary cache is unreadable: {exc}"
    if not isinstance(payload, dict) or not isinstance(payload.get("indices"), list):
        return None, "Shared market index summary cache has an invalid payload shape."
    return payload, None


def _summary_payload_as_of(payload: dict | None) -> datetime | None:
    if not isinstance(payload, dict):
        return None
    value = payload.get("as_of")
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    return None


def _sqlite_utc_datetime(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


def _newer_summary_payload(
    memory_payload: dict | None,
    shared_payload: dict | None,
) -> tuple[dict | None, str]:
    if shared_payload is None:
        return memory_payload, "memory_cache"
    if memory_payload is None:
        return shared_payload, "shared_cache"
    memory_as_of = _summary_payload_as_of(memory_payload)
    shared_as_of = _summary_payload_as_of(shared_payload)
    if shared_as_of is not None and (
        memory_as_of is None or shared_as_of > memory_as_of
    ):
        return shared_payload, "shared_cache"
    return memory_payload, "memory_cache"


def market_index_summary_needs_reconciliation(
    payload: dict | None,
    *,
    now: datetime | None = None,
    allow_late: bool = False,
) -> bool:
    local_now = now or datetime.now(TAIPEI_TZ)
    if local_now.tzinfo is None:
        local_now = local_now.replace(tzinfo=TAIPEI_TZ)
    else:
        local_now = local_now.astimezone(TAIPEI_TZ)

    if not is_taiwan_trading_day(local_now.date()):
        return False
    expected_date = expected_taiwan_index_close_date(now=local_now)
    if expected_date != local_now.date() or local_now < taiwan_index_close_release_at(expected_date):
        return False
    if not allow_late and local_now.time() > TAIWAN_INDEX_RECONCILIATION_END_TIME:
        return False
    if not isinstance(payload, dict):
        return True

    items_by_id = {
        str(item.get("index_id") or "").upper(): item
        for item in payload.get("indices") or []
        if isinstance(item, dict)
    }
    session_close = datetime.combine(
        local_now.date(),
        TAIWAN_INDEX_SESSION_CLOSE_TIME,
        tzinfo=TAIPEI_TZ,
    )

    for config in INDEX_CONFIGS:
        item = items_by_id.get(str(config["index_id"]).upper())
        if not isinstance(item, dict):
            return True
        if _parse_trade_date(item.get("time")) != local_now.date():
            return True

        item_as_of = _summary_payload_as_of(item)
        if item_as_of is None or item_as_of.astimezone(TAIPEI_TZ) < session_close:
            return True

        # Consume canonical finality; breadth completion cannot confirm a price.
        headline = project_taiwan_index_headline(item)
        if not isinstance(headline, dict) or not (
            headline.get("official_close_confirmed") is True
            and headline.get("finalization") in {"final", "corrected"}
            and headline.get("authority") == "official_exchange"
            and headline.get("compatibility_fallback") is False
            and _parse_trade_date(headline.get("trade_date")) == expected_date
        ):
            return True

        # Official price confirmation does not complete missing index totals.
        data_core = item.get("data_core")
        official_index = data_core.get("official_index") if isinstance(data_core, dict) else None
        if isinstance(official_index, dict) and official_index.get("status") == "partial":
            return True

        breadth = item.get("breadth")
        breadth_status = _breadth_status_contract(item)
        if not isinstance(breadth, dict) or _breadth_trade_date(breadth) != local_now.date():
            return True
        # Published totals have a distinct official scope and can remain partial
        # for research (for example, no constituent trade value). Reacquisition
        # cannot turn that scope into full_market. Consume receipt completeness
        # without changing directional coverage or decision usability.
        if (breadth.get("price_semantics") == "exchange_published_stock_breadth"
                or breadth.get("published_limits") is not None):
            if not _published_breadth_reconciled(breadth, market=str(config["market"])):
                return True
            continue
        if breadth_status.get("status") != "ready" or breadth_status.get("scope") != "full_market":
            return True

    return False


def _published_breadth_reconciled(breadth: dict, *, market: str) -> bool:
    from app.market_data.contracts import PublishedBreadthLimits

    if not (
        breadth.get("market") == market
        and breadth.get("official") is True
        and breadth.get("provisional") is not True
        and breadth.get("is_provisional") is not True
        and breadth.get("finalization") == "official_final"
        and breadth.get("market_session") == "closed"
        and breadth.get("price_semantics") == "exchange_published_stock_breadth"
        and breadth.get("observation_coverage_status") == "complete"
        and isinstance(breadth.get("raw_result_id"), str)
        and breadth["raw_result_id"].strip()
    ):
        return False
    try:
        limits = PublishedBreadthLimits.model_validate(breadth.get("published_limits"))
    except (TypeError, ValueError):
        return False
    return (limits.universe_count > 0 and limits.scope == breadth.get("scope")
            and limits.universe_count == breadth.get("total_count"))


def _stale_market_index_ids(
    payload: dict,
    *,
    expected_date: date,
) -> list[str]:
    items_by_id = {
        str(item.get("index_id") or "").upper(): item
        for item in payload.get("indices") or []
        if isinstance(item, dict)
    }
    return [
        index_id
        for config in INDEX_CONFIGS
        for index_id in [str(config["index_id"]).upper()]
        for item in [items_by_id.get(index_id)]
        if (
            not isinstance(item, dict)
            or (_parse_trade_date(item.get("time")) or date.min) < expected_date
        )
    ]


def _stale_live_market_index_ids(
    payload: dict,
    *,
    now: datetime,
    stale_after_seconds: int,
) -> list[str]:
    if not is_taiwan_index_live_refresh_window(now):
        return []

    items_by_id = {
        str(item.get("index_id") or "").upper(): item
        for item in payload.get("indices") or []
        if isinstance(item, dict)
    }
    stale_ids: list[str] = []
    for config in INDEX_CONFIGS:
        index_id = str(config["index_id"]).upper()
        item = items_by_id.get(index_id)
        item_as_of = _summary_payload_as_of(item) if isinstance(item, dict) else None
        if item_as_of is None:
            stale_ids.append(index_id)
            continue
        age_seconds = max(
            (now - item_as_of.astimezone(TAIPEI_TZ)).total_seconds(),
            0,
        )
        if age_seconds > stale_after_seconds:
            stale_ids.append(index_id)
    return stale_ids


def _summary_cache_view(
    payload: dict,
    *,
    origin: str,
    now: datetime | None = None,
) -> dict:
    now = now or datetime.now(TAIPEI_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=TAIPEI_TZ)
    else:
        now = now.astimezone(TAIPEI_TZ)
    expected_date = expected_taiwan_index_close_date(now=now)
    as_of = _summary_payload_as_of(payload)
    live_age_seconds = (
        max((now - as_of.astimezone(TAIPEI_TZ)).total_seconds(), 0)
        if as_of is not None
        else None
    )
    live_stale_after = max(
        int(settings.scheduler_taiwan_market_index_interval_seconds) * 3,
        15,
    )
    stale_index_ids = _stale_market_index_ids(
        payload,
        expected_date=expected_date,
    )
    stale_live_index_ids = _stale_live_market_index_ids(
        payload,
        now=now,
        stale_after_seconds=live_stale_after,
    )
    date_is_stale = bool(stale_index_ids)
    live_is_stale = bool(stale_live_index_ids)
    reconciliation_is_needed = market_index_summary_needs_reconciliation(
        payload,
        now=now,
    )
    reconciliation_is_due = reconciliation_is_needed and (
        live_age_seconds is None
        or live_age_seconds >= TAIWAN_INDEX_RECONCILIATION_RETRY_SECONDS
    )
    refresh_recommended = date_is_stale or live_is_stale or reconciliation_is_due
    warnings = list(payload.get("warnings") or [])
    if date_is_stale:
        warnings.append(
            "Index summary cache is missing or older than the expected Taiwan "
            f"trading date for: {', '.join(stale_index_ids)}."
        )
    if live_is_stale:
        warnings.append(
            "Index summary shared cache is stale during the Taiwan live polling "
            f"window for: {', '.join(stale_live_index_ids)}."
        )
    if reconciliation_is_needed:
        warnings.append(
            "Index summary is awaiting bounded post-close reconciliation for the current Taiwan trading date."
        )
    return _with_breadth_status_contract({
        **payload,
        "cache_status": f"stale_{origin}" if refresh_recommended else origin,
        "refresh_recommended": refresh_recommended,
        "warnings": list(dict.fromkeys(str(item) for item in warnings if item)),
    })


def _fetch_json(url: str):
    return provider_fetch_json(url, timeout_seconds=20, request=http_get)


def _moving_average(values: list[float | None], window: int) -> float | None:
    valid_values = [value for value in values[-window:] if value is not None]

    if len(valid_values) < window:
        return None

    return sum(valid_values) / window


def _market_source_name(market: str) -> str:
    if market == "TPEX":
        return TPEX_DAILY_QUOTES_SOURCE_NAME

    return TWSE_DAILY_TRADING_SOURCE_NAME


def _market_breadth_label(market: str, scope: str | None) -> str:
    normalized_market = str(market or "").upper()
    normalized_scope = str(scope or "local_dataset")
    market_label = "上市" if normalized_market == "TWSE" else "上櫃" if normalized_market == "TPEX" else normalized_market

    if normalized_scope == "full_market":
        return f"{market_label}全市場廣度"
    if normalized_scope == "registered_universe":
        return f"{market_label}即時廣度（註冊範圍）"
    if normalized_scope == "omi_sample":
        return "OMI 樣本股廣度"
    return f"{market_label}本機資料集廣度"


def _market_breadth_universe_definition(
    scope: str | None,
    market: str | None = None,
) -> dict[str, object]:
    normalized_scope = str(scope or "local_dataset")
    normalized_market = str(market or "TWSE").upper()
    if normalized_scope == "registered_universe":
        return {
            "authority": "omi_stock_master",
            "inclusion_rule": (
                f"market={normalized_market}, is_active=true, instrument_type=stock, "
                "four_digit_numeric_security_code"
            ),
            "instrument_type_policy": (
                "Non-stock instruments are excluded when StockMaster classifies "
                "them separately; ETF/ETN treatment therefore depends on registry classification."
            ),
            "missing_quote_policy": "unknown_not_unchanged",
            "official_full_market": False,
        }
    if normalized_scope == "full_market":
        return {
            "authority": "exchange_published_market_rows",
            "inclusion_rule": (
                "provider rows with a four-digit numeric security code; the exchange "
                "provider's instrument classification is not redefined by OMI"
            ),
            "instrument_type_policy": "provider_defined",
            "missing_quote_policy": (
                "excluded_from_classified_counts_and_reported_as_coverage_gap"
            ),
            "official_full_market": True,
        }
    return {
        "authority": "local_cached_dataset",
        "inclusion_rule": "rows present in the named local source dataset",
        "instrument_type_policy": "source_defined",
        "missing_quote_policy": "reported_by_available_coverage_fields",
        "official_full_market": False,
    }


def _breadth_status_contract(index_payload: dict) -> dict:
    market = str(index_payload.get("market") or "unknown")
    breadth = index_payload.get("breadth")
    lanes = index_payload.get("breadth_lanes") or {}
    if lanes.get("status") == "pending":
        return {
            "slot": "market_breadth", "status": "pending", "scope": None,
            "source": None, "trade_date": lanes.get("trade_date"),
            "decision_usable": False, "reason": "OFFICIAL_AGGREGATE_PENDING",
            "warnings": list((lanes.get("official_daily") or {}).get("limitations") or []),
        }
    if not isinstance(breadth, dict):
        return {
            "slot": "market_breadth",
            "status": "failed",
            "scope": None,
            "source": None,
            "reason": (
                f"Current {market} market breadth is unavailable; "
                "OMI sample movers must not be substituted for this slot."
            ),
            "warnings": [],
        }

    warnings = [str(item) for item in breadth.get("warnings") or [] if item]
    source = str(breadth.get("source") or "") or None
    raw_status = str(breadth.get("status") or "").strip().lower()
    if raw_status == "pending_regular_session":
        return {
            "slot": "market_breadth",
            "status": "pending",
            "scope": breadth.get("scope"),
            "source": source,
            "market_session": breadth.get("market_session"),
            "decision_usable": False,
            "reason": (
                "Regular-session market breadth is pending; auction indicative "
                "prices are exposed separately and are not formal trades."
            ),
            "warnings": warnings,
        }
    unknown_count = _as_int(breadth.get("unknown_count")) or 0
    missing_count = _as_int(breadth.get("missing_count")) or 0
    is_partial = bool(
        raw_status in {"stale", "partial", "missing", "indicative"}
        or warnings
        or unknown_count > 0
        or missing_count > 0
        or (source and "partial" in source)
    )
    return {
        "slot": "market_breadth",
        "status": "partial" if is_partial else "ready",
        "scope": breadth.get("scope"),
        "source": source,
        "market_session": breadth.get("market_session"),
        "decision_usable": bool(breadth.get("decision_usable")) and not is_partial,
        "reason": (
            "Market breadth has incomplete quote coverage; inspect warnings and coverage fields."
            if is_partial
            else None
        ),
        "warnings": warnings,
    }


def _with_breadth_status_contract(payload: dict) -> dict:
    warnings = [str(item) for item in payload.get("warnings") or [] if item]
    contract_indices: list[dict] = []
    for raw_item in payload.get("indices") or []:
        if not isinstance(raw_item, dict):
            continue
        item = dict(raw_item)
        if isinstance(item.get("breadth"), dict):
            normalized_breadth = {
                **item["breadth"],
                "universe_definition": item["breadth"].get(
                    "universe_definition"
                )
                or _market_breadth_universe_definition(
                    item["breadth"].get("scope"),
                    item["breadth"].get("market") or item.get("market"),
                ),
            }
            normalized_breadth.setdefault("version", TW_MARKET_BREADTH_VERSION)
            normalized_breadth.setdefault(
                "state_contract_version",
                TW_MARKET_BREADTH_STOCK_STATE_VERSION,
            )
            normalized_breadth.setdefault(
                "snapshot_as_of",
                normalized_breadth.get("as_of") or item.get("as_of"),
            )
            normalized_breadth.setdefault(
                "market_session",
                (
                    "post_close"
                    if normalized_breadth.get("scope") == "full_market"
                    else taiwan_breadth_market_session(
                        normalized_breadth.get("snapshot_as_of")
                        if isinstance(
                            normalized_breadth.get("snapshot_as_of"),
                            datetime,
                        )
                        else None
                    )
                ),
            )
            normalized_breadth.setdefault(
                "price_semantics",
                (
                    "official_session_close"
                    if normalized_breadth.get("scope") == "full_market"
                    else "actual_trade_only"
                ),
            )
            normalized_breadth.setdefault(
                "is_provisional",
                normalized_breadth.get("scope") != "full_market",
            )
            item["breadth"] = normalized_breadth
        breadth_status = _breadth_status_contract(item)
        item["breadth_status"] = breadth_status
        if isinstance(item.get("breadth"), dict):
            item["breadth"]["decision_usable"] = bool(
                breadth_status.get("decision_usable")
                or (
                    breadth_status.get("status") == "ready"
                    and item["breadth"].get("scope") == "full_market"
                )
            )
            item["breadth"].setdefault(
                "status",
                "pending_regular_session"
                if breadth_status.get("status") == "pending"
                else breadth_status.get("status"),
            )
        identity = item.get("index_id") or item.get("market") or "Index"
        if breadth_status["status"] == "failed":
            warnings.append(
                f"{identity} market breadth failed: {breadth_status['reason']}"
            )
        elif breadth_status["status"] == "partial":
            warnings.append(f"{identity} market breadth is partial.")
        contract_indices.append(item)
    return {
        **payload,
        "indices": contract_indices,
        "warnings": list(dict.fromkeys(warnings)),
    }


def _latest_market_breadth(db: Session, market: str) -> dict | None:
    source_name = _market_source_name(market)
    latest_trade_date = (
        db.query(func.max(MarketDailyPrice.trade_date))
        .join(SourceRegistry, SourceRegistry.id == MarketDailyPrice.source_id)
        .filter(SourceRegistry.source_name == source_name)
        .scalar()
    )

    if latest_trade_date is None:
        return None

    rows = (
        db.query(MarketDailyPrice.price_change)
        .join(SourceRegistry, SourceRegistry.id == MarketDailyPrice.source_id)
        .filter(SourceRegistry.source_name == source_name)
        .filter(MarketDailyPrice.trade_date == latest_trade_date)
        .all()
    )
    changes = [row.price_change for row in rows]

    return {
        "market": market,
        "scope": "local_dataset",
        "universe_definition": _market_breadth_universe_definition(
            "local_dataset",
            market,
        ),
        "label": _market_breadth_label(market, "local_dataset"),
        "trade_date": latest_trade_date,
        "advance_count": sum(1 for value in changes if value is not None and value > 0),
        "decline_count": sum(1 for value in changes if value is not None and value < 0),
        "unchanged_count": sum(1 for value in changes if value == 0),
        "total_count": len(changes),
        "limit_up_count": None,
        "limit_down_count": None,
        "trade_value": None,
        "source": source_name,
    }


def _quote_limit_counts(close: float | None, change: float | None) -> tuple[int, int]:
    if close is None or change is None:
        return 0, 0

    previous_close = close - change

    if previous_close <= 0:
        return 0, 0

    change_pct = (change / previous_close) * 100

    if change_pct >= 9.5:
        return 1, 0

    if change_pct <= -9.5:
        return 0, 1

    return 0, 0


def _prices_equal(left: float | None, right: float | None) -> bool:
    if left is None or right is None:
        return False

    return abs(left - right) < 0.000001


def _market_index_summary_cache_ttl(indices: list[dict]) -> int:
    for item in indices:
        breadth = item.get("breadth") if isinstance(item, dict) else None

        if not isinstance(breadth, dict):
            continue

        source = str(breadth.get("source") or "")

        if source.startswith("twse_mis"):
            return TWSE_MIS_LIVE_BREADTH_CACHE_TTL_SECONDS

    return CACHE_TTL_SECONDS


def _market_quote_breadth_from_rows(
    *,
    market: str,
    rows: list[dict],
    code_key: str,
    close_key: str,
    change_key: str,
    trade_value_key: str,
    date_key: str,
    source: str,
) -> dict | None:
    trade_date = _parse_trade_date(rows[0].get(date_key)) if rows else None
    advance_count = 0
    decline_count = 0
    unchanged_count = 0
    total_count = 0
    trade_value = sum(
        value
        for row in rows
        if isinstance(row, dict)
        for value in [_as_int(row.get(trade_value_key))]
        if value is not None
    )

    for row in rows:
        if _regular_stock_code(row.get(code_key)) is None:
            continue

        close = _as_float(row.get(close_key))
        change = _as_float(row.get(change_key))

        if change is None:
            continue

        total_count += 1

        if change > 0:
            advance_count += 1
        elif change < 0:
            decline_count += 1
        else:
            unchanged_count += 1

    if total_count == 0:
        return None

    return {
        "market": market,
        "scope": "full_market",
        "universe_definition": _market_breadth_universe_definition(
            "full_market",
            market,
        ),
        "label": _market_breadth_label(market, "full_market"),
        "trade_date": trade_date,
        "advance_count": advance_count,
        "decline_count": decline_count,
        "unchanged_count": unchanged_count,
        "total_count": total_count,
        "limit_up_count": None,
        "limit_down_count": None,
        "trade_value": trade_value,
        "source": source,
    }


def _twse_rwd_mi_index_url(trade_date: date) -> str:
    return (
        f"{TWSE_RWD_MI_INDEX_URL}?date={trade_date:%Y%m%d}"
        "&type=ALLBUT0999&response=json"
    )


def _find_twse_rwd_table(payload: dict, title_fragment: str) -> dict | None:
    tables = payload.get("tables") if isinstance(payload, dict) else None
    if not isinstance(tables, list):
        return None

    for table in tables:
        if not isinstance(table, dict):
            continue
        title = str(table.get("title") or "")
        if title_fragment in title:
            return table

    return None


def _fetch_twse_rwd_market_quote_breadth(trade_date: date | None = None) -> dict | None:
    requested_date = trade_date or datetime.now(TAIPEI_TZ).date()
    payload = _fetch_json(_twse_rwd_mi_index_url(requested_date))

    if not isinstance(payload, dict) or payload.get("stat") != "OK":
        return None

    payload_date = _parse_trade_date(payload.get("date")) or requested_date
    breadth_table = _find_twse_rwd_table(payload, "漲跌證券數合計")
    stats_table = _find_twse_rwd_table(payload, "大盤統計資訊")
    advance_count = decline_count = unchanged_count = None
    limit_up_count = limit_down_count = None
    trade_value = None

    if isinstance(breadth_table, dict):
        fields = breadth_table.get("fields") or []
        rows = breadth_table.get("data") or []
        stock_column = fields.index("股票") if "股票" in fields else 2

        for row in rows:
            if not isinstance(row, list) or len(row) <= stock_column:
                continue

            label = str(row[0] or "")
            count, limit_count = _count_with_limit(row[stock_column])
            if "上漲" in label:
                advance_count = count
                limit_up_count = limit_count
            elif "下跌" in label:
                decline_count = count
                limit_down_count = limit_count
            elif "持平" in label:
                unchanged_count = count

    if isinstance(stats_table, dict):
        for row in stats_table.get("data") or []:
            if not isinstance(row, list) or len(row) < 2:
                continue
            if str(row[0]).startswith("總計"):
                trade_value = _as_int(row[1])
                break

    if advance_count is None and decline_count is None and unchanged_count is None:
        return None

    total_count = sum(
        value
        for value in (advance_count, decline_count, unchanged_count)
        if value is not None
    )

    return {
        "market": "TWSE",
        "scope": "full_market",
        "universe_definition": _market_breadth_universe_definition(
            "full_market",
            "TWSE",
        ),
        "label": _market_breadth_label("TWSE", "full_market"),
        "trade_date": payload_date,
        "advance_count": advance_count or 0,
        "decline_count": decline_count or 0,
        "unchanged_count": unchanged_count or 0,
        "total_count": total_count,
        "limit_up_count": limit_up_count,
        "limit_down_count": limit_down_count,
        "trade_value": trade_value,
        "source": "twse_rwd_mi_index",
    }


def _fetch_market_quote_breadth(market: str) -> dict | None:
    cached = _QUOTE_STATS_CACHE.get(market)

    if cached and monotonic() < float(cached["expires_at"]):
        payload = cached.get("payload")

        if isinstance(payload, dict):
            return payload

    if market == "TPEX":
        payload = _fetch_json(TPEX_DAILY_QUOTES_URL)
        rows = payload if isinstance(payload, list) else []
        result = _market_quote_breadth_from_rows(
            market=market,
            rows=rows,
            code_key="SecuritiesCompanyCode",
            close_key="Close",
            change_key="Change",
            trade_value_key="TransactionAmount",
            date_key="Date",
            source="tpex_openapi_mainboard_quotes",
        )
    else:
        try:
            result = _fetch_twse_rwd_market_quote_breadth()
        except Exception as exc:
            observe_provider_fallback(
                exc,
                operation="indices.twse_rwd_breadth_primary",
            )
            result = None

        if result is None:
            payload = _fetch_json(TWSE_DAILY_QUOTES_URL)
            rows = payload if isinstance(payload, list) else []
            result = _market_quote_breadth_from_rows(
                market=market,
                rows=rows,
                code_key="Code",
                close_key="ClosingPrice",
                change_key="Change",
                trade_value_key="TradeValue",
                date_key="Date",
                source="twse_openapi_stock_day_all",
            )

    if result is not None:
        _QUOTE_STATS_CACHE[market] = {
            "expires_at": monotonic() + CACHE_TTL_SECONDS,
            "payload": result,
        }

    return result


def _breadth_trade_date(payload: dict | None) -> date | None:
    if not isinstance(payload, dict):
        return None

    value = payload.get("trade_date")
    return value if isinstance(value, date) else _parse_trade_date(value)


def _is_plausible_market_breadth(payload: dict | None) -> bool:
    if not isinstance(payload, dict):
        return False

    market = str(payload.get("market") or "")
    minimum_count = 500 if market == "TWSE" else 250 if market == "TPEX" else 1
    total_count = _as_int(payload.get("total_count"))
    return total_count is not None and total_count >= minimum_count


def _resolve_market_breadth(
    db: Session,
    market: str,
    *,
    target_trade_date: date | None = None,
) -> dict | None:
    from app.market.official_breadth_platform import (
        read_taiwan_official_breadth, project_taiwan_official_breadth,
    )
    result = read_taiwan_official_breadth(db, venue=market, trade_date=target_trade_date)
    payload = project_taiwan_official_breadth(result)
    return payload if payload["status"] != "missing" else None


def _market_breadth_target_date(now: datetime | None = None) -> date:
    local_now = now or datetime.now(TAIPEI_TZ)
    if local_now.tzinfo is None:
        local_now = local_now.replace(tzinfo=TAIPEI_TZ)
    else:
        local_now = local_now.astimezone(TAIPEI_TZ)
    if (
        is_taiwan_trading_day(local_now.date())
        and local_now.time() >= TAIWAN_INDEX_LIVE_REFRESH_START_TIME
    ):
        return local_now.date()
    return expected_daily_price_date(now=local_now)


def _fetch_recent_index_trade_values(market: str) -> dict[date, int]:
    index_id = "TPEX" if market == "TPEX" else "TAIEX"
    return {
        item["trade_date"]: item["trade_value"]
        for item in _fetch_recent_market_index_daily_stats(index_id=index_id, market=market)
        if item.get("trade_value") is not None
    }


def _twse_market_daily_history_url(month_start: date) -> str:
    return f"{TWSE_MARKET_DAILY_HISTORY_URL}?date={month_start:%Y%m%d}&response=json"


def _fetch_twse_market_daily_stats_for_month(month_start: date) -> tuple[list[dict], str]:
    url = _twse_market_daily_history_url(month_start)
    payload = _fetch_json(url)
    return _parse_twse_market_daily_history_rows(payload), url


def _tpex_market_highlight_url(trade_date: date) -> str:
    return (
        f"{TPEX_MARKET_HIGHLIGHT_URL}"
        f"?date={trade_date:%Y/%m/%d}&response=json"
    )


def _fetch_tpex_market_daily_stat_for_date(
    trade_date: date,
) -> tuple[list[dict], str]:
    payload = tpex.fetch_market_highlight_payload(
        trade_date,
        timeout_seconds=20,
    )
    return (
        _parse_tpex_market_highlight_rows(
            payload,
            expected_trade_date=trade_date,
        ),
        _tpex_market_highlight_url(trade_date),
    )


def _fetch_recent_market_index_daily_stats(index_id: str, market: str) -> list[dict]:
    if market == "TPEX":
        payload = _fetch_json(TPEX_DAILY_INDEX_URL)
        return _parse_tpex_market_daily_rows(payload)

    payload = _fetch_json(TWSE_MARKET_DAILY_URL)
    return _parse_twse_market_daily_history_rows(payload)


def _month_start(value: date) -> date:
    return date(value.year, value.month, 1)


def _fetch_twse_index_daily_ohlc_for_month(
    month_start: date,
) -> dict[date, dict]:
    normalized_month = _month_start(month_start)
    cache_key = normalized_month.isoformat()
    cached = _TWSE_INDEX_DAILY_OHLC_CACHE.get(cache_key)

    if cached and monotonic() < float(cached["expires_at"]):
        cached_rows = cached.get("rows")
        if isinstance(cached_rows, dict):
            return {
                trade_date: dict(values)
                for trade_date, values in cached_rows.items()
                if isinstance(trade_date, date) and isinstance(values, dict)
            }

    payload = twse.fetch_index_daily_ohlc_payload(
        normalized_month,
        timeout_seconds=20,
        request=http_get,
    )
    rows = {
        row["trade_date"]: row
        for row in _parse_twse_index_daily_ohlc_rows(payload)
        if (
            isinstance(row.get("trade_date"), date)
            and _month_start(row["trade_date"]) == normalized_month
        )
    }
    if not rows:
        raise ValueError(
            "TWSE official daily index OHLC payload has no rows for "
            f"{normalized_month:%Y-%m}."
        )

    _TWSE_INDEX_DAILY_OHLC_CACHE[cache_key] = {
        "expires_at": monotonic() + INDEX_LIST_CACHE_TTL_SECONDS,
        "rows": rows,
    }
    return {trade_date: dict(values) for trade_date, values in rows.items()}


def _month_starts_between(from_date: date, to_date: date) -> list[date]:
    current = _month_start(from_date)
    end_month = _month_start(to_date)
    months: list[date] = []

    while current <= end_month:
        months.append(current)
        if current.month == 12:
            current = date(current.year + 1, 1, 1)
        else:
            current = date(current.year, current.month + 1, 1)

    return months


def _persist_market_index_daily_stats(
    db: Session,
    *,
    index_id: str,
    market: str,
    rows: list[dict],
    source: str,
    source_url: str | None,
) -> dict:
    inserted_count = 0
    updated_count = 0
    skipped_platform_owned_count = 0

    for row in rows:
        trade_date = row.get("trade_date")
        if not isinstance(trade_date, date):
            continue

        values = {
            "market": market,
            "trade_volume": row.get("trade_volume"),
            "trade_value": row.get("trade_value"),
            "transaction_count": row.get("transaction_count"),
            "close_value": row.get("close_value"),
            "price_change": row.get("price_change"),
            "source": source,
            "source_url": source_url,
        }
        existing = (
            db.query(MarketIndexDailyStat)
            .filter(MarketIndexDailyStat.index_id == index_id)
            .filter(MarketIndexDailyStat.trade_date == trade_date)
            .first()
        )

        if existing is None:
            db.add(
                MarketIndexDailyStat(
                    index_id=index_id,
                    trade_date=trade_date,
                    **values,
                )
            )
            inserted_count += 1
            continue

        if existing.source_id is not None or existing.raw_result_id is not None:
            # Canonical Data Core owns rows carrying raw-receipt lineage.  A
            # legacy fetch has no receipt for its incoming fields, so merging
            # it into the same row would make the retained lineage untruthful.
            skipped_platform_owned_count += 1
            continue

        changed = False
        for key, value in values.items():
            if getattr(existing, key) != value:
                setattr(existing, key, value)
                changed = True

        if changed:
            updated_count += 1

    try:
        db.commit()
    except Exception:
        db.rollback()
        raise

    return {
        "inserted_count": inserted_count,
        "updated_count": updated_count,
        "skipped_platform_owned_count": skipped_platform_owned_count,
    }


def _existing_index_stat_months(
    db: Session,
    *,
    index_id: str,
    from_date: date,
    to_date: date,
) -> set[date]:
    rows = (
        db.query(MarketIndexDailyStat.trade_date)
        .filter(MarketIndexDailyStat.index_id == index_id)
        .filter(MarketIndexDailyStat.trade_date >= from_date)
        .filter(MarketIndexDailyStat.trade_date <= to_date)
        .all()
    )
    return {_month_start(row.trade_date) for row in rows}


def _existing_index_stat_dates(
    db: Session,
    *,
    index_id: str,
    from_date: date,
    to_date: date,
) -> set[date]:
    rows = (
        db.query(MarketIndexDailyStat.trade_date)
        .filter(MarketIndexDailyStat.index_id == index_id)
        .filter(MarketIndexDailyStat.trade_date >= from_date)
        .filter(MarketIndexDailyStat.trade_date <= to_date)
        .all()
    )
    return {row.trade_date for row in rows}


def _tpex_market_highlight_candidate_dates(
    *,
    from_date: date,
    to_date: date,
) -> list[date]:
    current = max(from_date, TPEX_MARKET_HIGHLIGHT_START_DATE)
    dates: list[date] = []
    while current <= to_date:
        if is_taiwan_trading_day(current):
            dates.append(current)
        current += timedelta(days=1)
    return dates


def _fetch_and_persist_tpex_market_daily_history(
    db: Session,
    *,
    index_id: str,
    market: str,
    from_date: date,
    to_date: date,
) -> dict:
    candidates = _tpex_market_highlight_candidate_dates(
        from_date=from_date,
        to_date=to_date,
    )
    if len(candidates) > MAX_TPEX_HISTORY_FETCH_DATES:
        raise ValueError(
            "TPEX historical daily-stat refresh exceeds the bounded limit of "
            f"{MAX_TPEX_HISTORY_FETCH_DATES} candidate trading dates."
        )

    existing_dates = _existing_index_stat_dates(
        db=db,
        index_id=index_id,
        from_date=from_date,
        to_date=to_date,
    )
    fetch_dates = [value for value in candidates if value not in existing_dates]
    pending_rows: list[dict] = []
    errors: list[dict] = []
    successful_months: set[date] = set()
    inserted_count = 0
    updated_count = 0
    skipped_platform_owned_count = 0
    completed_count = 0

    with ThreadPoolExecutor(max_workers=MAX_INDEX_STAT_FETCH_WORKERS) as executor:
        futures = {
            executor.submit(_fetch_tpex_market_daily_stat_for_date, value): value
            for value in fetch_dates
        }
        for future in as_completed(futures):
            trade_date = futures[future]
            try:
                rows, _source_url = future.result()
                successful_months.add(_month_start(trade_date))
                if rows:
                    pending_rows.extend(rows)
                    if len(pending_rows) >= TPEX_HISTORY_PERSIST_BATCH_SIZE:
                        counts = _persist_market_index_daily_stats(
                            db=db,
                            index_id=index_id,
                            market=market,
                            rows=pending_rows,
                            source="tpex_after_trading_highlight",
                            source_url=TPEX_MARKET_HIGHLIGHT_URL,
                        )
                        inserted_count += counts["inserted_count"]
                        updated_count += counts["updated_count"]
                        skipped_platform_owned_count += counts[
                            "skipped_platform_owned_count"
                        ]
                        pending_rows = []
            except Exception as exc:
                errors.append(
                    {
                        "date": trade_date.isoformat(),
                        "error_message": str(exc),
                    }
                )
            finally:
                completed_count += 1
                if (
                    completed_count % TPEX_HISTORY_PERSIST_BATCH_SIZE == 0
                    or completed_count == len(fetch_dates)
                ):
                    logger.info(
                        "TPEX daily-stat backfill progress completed=%s/%s "
                        "inserted=%s updated=%s errors=%s",
                        completed_count,
                        len(fetch_dates),
                        inserted_count,
                        updated_count,
                        len(errors),
                    )

    if pending_rows:
        counts = _persist_market_index_daily_stats(
            db=db,
            index_id=index_id,
            market=market,
            rows=pending_rows,
            source="tpex_after_trading_highlight",
            source_url=TPEX_MARKET_HIGHLIGHT_URL,
        )
        inserted_count += counts["inserted_count"]
        updated_count += counts["updated_count"]
        skipped_platform_owned_count += counts["skipped_platform_owned_count"]

    requested_months = set(
        _month_starts_between(from_date=from_date, to_date=to_date)
    )
    fetch_months = {_month_start(value) for value in fetch_dates}
    return {
        "source": "tpex_after_trading_highlight",
        "fetched_month_count": len(successful_months),
        "skipped_existing_month_count": len(requested_months - fetch_months),
        "inserted_count": inserted_count,
        "updated_count": updated_count,
        "skipped_platform_owned_count": skipped_platform_owned_count,
        "errors": errors,
    }


def _ensure_market_index_daily_stat_coverage(
    db: Session,
    *,
    index_id: str,
    market: str,
    from_date: date,
    to_date: date,
) -> dict | None:
    months = _month_starts_between(from_date=from_date, to_date=to_date)
    existing_months = _existing_index_stat_months(
        db=db,
        index_id=index_id,
        from_date=from_date,
        to_date=to_date,
    )
    missing_months = [month for month in months if month not in existing_months]
    fetch_months = list(missing_months)
    current_month = _month_start(datetime.now(TAIPEI_TZ).date())
    latest_requested_month = _month_start(to_date)
    if (
        index_id == "TAIEX"
        and latest_requested_month == current_month
        and latest_requested_month in months
        and latest_requested_month not in fetch_months
    ):
        fetch_months.append(latest_requested_month)

    result = {
        "status": "success",
        "index_id": index_id,
        "market": market,
        "source": None,
        "requested_month_count": len(months),
        "fetched_month_count": 0,
        "skipped_existing_month_count": len(months) - len(fetch_months),
        "inserted_count": 0,
        "updated_count": 0,
        "skipped_platform_owned_count": 0,
        "errors": [],
    }

    if index_id == "TPEX":
        history = _fetch_and_persist_tpex_market_daily_history(
            db=db,
            index_id=index_id,
            market=market,
            from_date=from_date,
            to_date=to_date,
        )
        result["source"] = history["source"]
        result["fetched_month_count"] += history["fetched_month_count"]
        result["skipped_existing_month_count"] = history[
            "skipped_existing_month_count"
        ]
        result["inserted_count"] += history["inserted_count"]
        result["updated_count"] += history["updated_count"]
        result["skipped_platform_owned_count"] += history[
            "skipped_platform_owned_count"
        ]
        result["errors"].extend(history["errors"])

    if index_id == "TAIEX" and fetch_months:
        result["source"] = "twse_rwd_fmtqik"
        with ThreadPoolExecutor(max_workers=MAX_INDEX_STAT_FETCH_WORKERS) as executor:
            futures = {
                executor.submit(_fetch_twse_market_daily_stats_for_month, month): month
                for month in fetch_months
            }

            for future in as_completed(futures):
                month = futures[future]
                try:
                    rows, source_url = future.result()
                    counts = _persist_market_index_daily_stats(
                        db=db,
                        index_id=index_id,
                        market=market,
                        rows=rows,
                        source="twse_rwd_fmtqik",
                        source_url=source_url,
                    )
                    result["fetched_month_count"] += 1
                    result["inserted_count"] += counts["inserted_count"]
                    result["updated_count"] += counts["updated_count"]
                    result["skipped_platform_owned_count"] += counts[
                        "skipped_platform_owned_count"
                    ]
                except Exception as exc:
                    db.rollback()
                    result["errors"].append(
                        {
                            "month": month.strftime("%Y-%m"),
                            "error_message": str(exc),
                        }
                    )

    try:
        recent_rows = _fetch_recent_market_index_daily_stats(index_id=index_id, market=market)
        if recent_rows:
            recent_source = (
                "tpex_openapi_daily_trading_index"
                if market == "TPEX"
                else "twse_openapi_fmtqik"
            )
            counts = _persist_market_index_daily_stats(
                db=db,
                index_id=index_id,
                market=market,
                rows=recent_rows,
                source=recent_source,
                source_url=TPEX_DAILY_INDEX_URL if market == "TPEX" else TWSE_MARKET_DAILY_URL,
            )
            result["source"] = result["source"] or recent_source
            result["inserted_count"] += counts["inserted_count"]
            result["updated_count"] += counts["updated_count"]
            result["skipped_platform_owned_count"] += counts[
                "skipped_platform_owned_count"
            ]
    except Exception as exc:
        db.rollback()
        result["errors"].append(
            {
                "source": "recent_market_index_daily_stats",
                "error_message": str(exc),
            }
        )

    if result["errors"]:
        result["status"] = "partial_success" if result["fetched_month_count"] else "error"

    if (
        result["fetched_month_count"] == 0
        and result["inserted_count"] == 0
        and result["updated_count"] == 0
        and not result["errors"]
    ):
        return None

    result["message"] = (
        f"Index daily stats refreshed: fetched {result['fetched_month_count']} month(s), "
        f"inserted {result['inserted_count']}, updated {result['updated_count']}."
    )
    return result


def ensure_market_index_daily_stat_coverage(
    db: Session,
    *,
    index_id: str,
    market: str,
    from_date: date,
    to_date: date,
) -> dict | None:
    return _ensure_market_index_daily_stat_coverage(
        db=db,
        index_id=index_id,
        market=market,
        from_date=from_date,
        to_date=to_date,
    )


def _index_stat_period_key(value: date, timeframe: str) -> date:
    if timeframe == "weekly":
        return value - timedelta(days=value.weekday())

    if timeframe == "monthly":
        return _month_start(value)

    return value


def _index_stat_query_range(timeframe: str, from_date: date, to_date: date) -> tuple[date, date]:
    if timeframe == "weekly":
        return (
            _index_stat_period_key(from_date, timeframe),
            _index_stat_period_key(to_date, timeframe) + timedelta(days=6),
        )

    if timeframe == "monthly":
        start = _month_start(from_date)
        end_month = _month_start(to_date)
        if end_month.month == 12:
            next_month = date(end_month.year + 1, 1, 1)
        else:
            next_month = date(end_month.year, end_month.month + 1, 1)
        return start, next_month - timedelta(days=1)

    return from_date, to_date


def _add_nullable_sum(current: int | None, value: int | None) -> int | None:
    if value is None:
        return current

    return value if current is None else current + value


def _load_market_index_stat_values(
    db: Session,
    *,
    index_id: str,
    timeframe: str,
    from_date: date,
    to_date: date,
) -> dict[date, dict]:
    rows = (
        db.query(MarketIndexDailyStat)
        .filter(MarketIndexDailyStat.index_id == index_id)
        .filter(MarketIndexDailyStat.trade_date >= from_date)
        .filter(MarketIndexDailyStat.trade_date <= to_date)
        .order_by(MarketIndexDailyStat.trade_date.asc())
        .all()
    )
    values_by_period: defaultdict[date, dict] = defaultdict(
        lambda: {
            "trade_volume": None,
            "trade_value": None,
            "transaction_count": None,
        }
    )

    for row in rows:
        key = _index_stat_period_key(row.trade_date, timeframe)
        values = values_by_period[key]
        values["trade_volume"] = _add_nullable_sum(values["trade_volume"], row.trade_volume)
        values["trade_value"] = _add_nullable_sum(values["trade_value"], row.trade_value)
        values["transaction_count"] = _add_nullable_sum(
            values["transaction_count"],
            row.transaction_count,
        )

    return dict(values_by_period)


def _apply_market_index_stat_values(
    points: list[dict],
    *,
    timeframe: str,
    values_by_period: dict[date, dict],
) -> None:
    for point in points:
        point_time = point.get("time")
        if not isinstance(point_time, date):
            continue

        values = values_by_period.get(_index_stat_period_key(point_time, timeframe))
        if values is None:
            continue

        if values.get("trade_volume") is not None:
            point["volume"] = values["trade_volume"]
        point["trade_value"] = values.get("trade_value")
        point["transaction_count"] = values.get("transaction_count")


def _latest_market_index_daily_stat(
    db: Session,
    *,
    index_id: str,
) -> MarketIndexDailyStat | None:
    return (
        db.query(MarketIndexDailyStat)
        .filter(MarketIndexDailyStat.index_id == index_id)
        .order_by(MarketIndexDailyStat.trade_date.desc())
        .first()
    )


def read_market_index_daily_stat(
    db: Session,
    *,
    index_id: str,
    trade_date: date,
) -> MarketIndexDailyStat | None:
    """Read one persisted index daily statistic without acquisition or writes."""

    normalized_index_id = str(index_id or "").strip().upper()
    if normalized_index_id not in INDEX_CONFIG_BY_ID:
        supported = ", ".join(sorted(INDEX_CONFIG_BY_ID))
        raise ValueError(f"index_id must be one of: {supported}.")
    return (
        db.query(MarketIndexDailyStat)
        .filter(MarketIndexDailyStat.index_id == normalized_index_id)
        .filter(MarketIndexDailyStat.trade_date == trade_date)
        .filter(MarketIndexDailyStat.close_value.isnot(None))
        .order_by(MarketIndexDailyStat.id.desc())
        .first()
    )


def _market_index_daily_stats_after(
    db: Session,
    *,
    index_id: str,
    after_date: date | None,
    to_date: date,
) -> list[MarketIndexDailyStat]:
    query = (
        db.query(MarketIndexDailyStat)
        .filter(MarketIndexDailyStat.index_id == index_id)
        .filter(MarketIndexDailyStat.trade_date <= to_date)
        .filter(MarketIndexDailyStat.close_value.isnot(None))
        .order_by(MarketIndexDailyStat.trade_date.asc())
    )

    if after_date is not None:
        query = query.filter(MarketIndexDailyStat.trade_date > after_date)

    return query.all()


def _market_index_point_from_daily_stat(
    row: MarketIndexDailyStat,
    *,
    previous_close: float | None,
) -> dict | None:
    close = row.close_value

    if close is None:
        return None

    # MarketIndexDailyStat only owns close/change and aggregate activity.  A
    # previous close is not an opening value, and the two closes cannot define
    # the session high/low.  Keep unavailable OHLC explicit until an official
    # OHLC source overlays the row.
    del previous_close

    return {
        "time": row.trade_date,
        "open": None,
        "high": None,
        "low": None,
        "close": close,
        "volume": row.trade_volume,
        "trade_value": row.trade_value,
        "transaction_count": row.transaction_count,
    }


def _market_index_point_from_daily_ohlc(
    row: MarketIndexDailyStat,
    ohlc: dict,
) -> dict | None:
    open_value = _as_float(ohlc.get("open"))
    high_value = _as_float(ohlc.get("high"))
    low_value = _as_float(ohlc.get("low"))
    close_value = _as_float(ohlc.get("close"))
    if (
        open_value is None
        or high_value is None
        or low_value is None
        or close_value is None
    ):
        return None
    if high_value < max(open_value, close_value):
        return None
    if low_value > min(open_value, close_value):
        return None

    return {
        "time": row.trade_date,
        "open": open_value,
        "high": high_value,
        "low": low_value,
        "close": close_value,
        "volume": row.trade_volume,
        "trade_value": row.trade_value,
        "transaction_count": row.transaction_count,
    }


def _append_official_market_index_daily_points(
    db: Session,
    points: list[dict],
    *,
    index_id: str,
    to_date: date,
) -> dict | None:
    latest_point_date = points[-1].get("time") if points else None
    latest_point_date = latest_point_date if isinstance(latest_point_date, date) else None
    existing_dates = {
        point["time"]
        for point in points
        if isinstance(point.get("time"), date)
    }

    rows = _market_index_daily_stats_after(
        db=db,
        index_id=index_id,
        after_date=latest_point_date,
        to_date=to_date,
    )
    if not rows:
        return None

    official_ohlc_by_date: dict[date, dict] = {}
    overlay_errors: list[str] = []
    bounded_months: set[date] = set()
    if index_id == "TAIEX":
        requested_months = sorted({_month_start(row.trade_date) for row in rows})
        bounded_months = set(
            requested_months[-MAX_TWSE_INDEX_DAILY_OHLC_OVERLAY_MONTHS:]
        )
        for month in sorted(bounded_months):
            try:
                official_ohlc_by_date.update(
                    _fetch_twse_index_daily_ohlc_for_month(month)
                )
            except Exception as exc:
                observe_provider_fallback(
                    exc,
                    operation="indices.official_daily_ohlc_overlay",
                )
                overlay_errors.append(f"{month:%Y-%m}: {exc}")
    else:
        bounded_rows = rows[-MAX_TPEX_INDEX_DAILY_OHLC_OVERLAY_DAYS:]
        bounded_dates = {row.trade_date for row in bounded_rows}
        future_dates: dict[object, date] = {}
        with ThreadPoolExecutor(max_workers=MAX_INDEX_STAT_FETCH_WORKERS) as executor:
            for row in bounded_rows:
                future = executor.submit(
                    _fetch_twse_index_5s_ohlc,
                    INDEX_CONFIG_BY_ID[index_id],
                    row.trade_date,
                )
                future_dates[future] = row.trade_date

            for future in as_completed(future_dates):
                trade_date = future_dates[future]
                try:
                    official_ohlc = future.result()
                    if official_ohlc is not None:
                        official_ohlc_by_date[trade_date] = official_ohlc
                except Exception as exc:
                    observe_provider_fallback(
                        exc,
                        operation="indices.tpex_official_daily_ohlc_overlay",
                    )
                    overlay_errors.append(f"{trade_date.isoformat()}: {exc}")

        overlay_errors.sort()

    merged_dates: list[date] = []
    missing_dates: list[date] = []
    for row in rows:
        if row.trade_date in existing_dates:
            continue

        point = _market_index_point_from_daily_ohlc(
            row,
            official_ohlc_by_date.get(row.trade_date) or {},
        )
        if point is None:
            missing_dates.append(row.trade_date)
            continue

        points.append(point)
        existing_dates.add(row.trade_date)
        merged_dates.append(row.trade_date)

    requested_dates = [row.trade_date for row in rows]
    status = (
        "success"
        if len(merged_dates) == len(requested_dates)
        else "partial"
        if merged_dates
        else "unavailable"
    )
    return {
        "status": status,
        "provider": (
            twse.INDEX_DAILY_OHLC_PROVIDER
            if index_id == "TAIEX"
            else tpex.INDEX_5S_PROVIDER
        ),
        "source": (
            "twse_indices_report_mi_5mins_hist"
            if index_id == "TAIEX"
            else "tpex_index_5s_derived_daily_ohlc"
        ),
        "source_url": (
            TWSE_INDEX_DAILY_OHLC_URL
            if index_id == "TAIEX"
            else TPEX_INDEX_5S_URL
        ),
        "requested_date_count": len(requested_dates),
        "merged_date_count": len(merged_dates),
        "merged_dates": [value.isoformat() for value in merged_dates],
        "missing_dates": [value.isoformat() for value in missing_dates],
        "bounded_months": [value.isoformat() for value in sorted(bounded_months)],
        "bounded_dates": (
            []
            if index_id == "TAIEX"
            else [value.isoformat() for value in sorted(bounded_dates)]
        ),
        "errors": overlay_errors,
    }


def _apply_latest_official_market_index_stat(
    db: Session,
    *,
    config: dict,
    payload: dict,
) -> None:
    index_id = str(config["index_id"])
    latest_stat = _latest_market_index_daily_stat(db, index_id=index_id)

    if latest_stat is None or latest_stat.close_value is None:
        return

    payload_time = payload.get("time")
    if isinstance(payload_time, date) and latest_stat.trade_date < payload_time:
        return

    previous_close = payload.get("previous_close")
    point = _market_index_point_from_daily_stat(
        latest_stat,
        previous_close=_as_float(previous_close),
    )

    if point is None:
        return

    try:
        official_ohlc = _fetch_twse_index_5s_ohlc(config, latest_stat.trade_date)
    except Exception as exc:
        observe_provider_fallback(exc, operation="indices.official_ohlc_overlay")
        official_ohlc = None

    if official_ohlc is not None:
        point.update(
            {
                "open": official_ohlc.get("open"),
                "high": official_ohlc.get("high"),
                "low": official_ohlc.get("low"),
                "close": latest_stat.close_value or official_ohlc.get("close"),
            }
        )
    elif _parse_trade_date(payload_time) == latest_stat.trade_date:
        point.update(
            {
                "open": _as_float(payload.get("open")),
                "high": _as_float(payload.get("high")),
                "low": _as_float(payload.get("low")),
            }
        )

    points = payload.get("points")
    if isinstance(points, list):
        matching_point = next(
            (
                existing
                for existing in points
                if isinstance(existing, dict) and existing.get("time") == latest_stat.trade_date
            ),
            None,
        )
        if isinstance(matching_point, dict):
            matching_point.update(
                {
                    key: value
                    for key, value in point.items()
                    if value is not None or key not in {"open", "high", "low"}
                }
            )
        else:
            points.append(point)
            del points[:-90]

    close = point["close"]
    official_previous_close = (
        close - latest_stat.price_change
        if latest_stat.price_change is not None
        else _as_float(previous_close)
    )
    change = (
        close - official_previous_close
        if official_previous_close not in (None, 0)
        else latest_stat.price_change
    )
    change_pct = (
        (change / official_previous_close) * 100
        if change is not None and official_previous_close not in (None, 0)
        else None
    )
    ma20 = _moving_average(
        [
            _as_float(item.get("close"))
            for item in points
            if isinstance(points, list) and isinstance(item, dict)
        ],
        20,
    ) if isinstance(points, list) else payload.get("ma20")
    price_vs_ma20 = (
        ((close - ma20) / ma20) * 100
        if close is not None and ma20 not in (None, 0)
        else None
    )
    as_of = datetime.combine(latest_stat.trade_date, time(13, 30), tzinfo=TAIPEI_TZ)

    payload.update(
        {
            "source": f"{payload.get('source') or 'index_chart'}+market_index_daily_stat",
            "as_of": as_of,
            "time": latest_stat.trade_date,
            "open": point["open"],
            "high": point["high"],
            "low": point["low"],
            "close": close,
            "previous_close": official_previous_close,
            "change": change,
            "change_pct": change_pct,
            "volume": point["volume"],
            "estimated_volume": _estimate_session_volume(
                volume=point["volume"],
                as_of=as_of,
            ),
            "trade_value": point["trade_value"],
            "estimated_trade_value": _estimate_session_volume(
                volume=point["trade_value"],
                as_of=as_of,
            ),
            "ma20": ma20,
            "price_vs_ma20": price_vs_ma20,
        }
    )


def _index_range_for(timeframe: str, bars: int) -> str:
    if timeframe == "monthly":
        return "max"

    if timeframe == "weekly":
        return "10y" if bars <= 520 else "max"

    if bars <= 180:
        return "1y"
    if bars <= 520:
        return "2y"
    if bars <= 1300:
        return "5y"
    if bars <= 2600:
        return "10y"
    return "max"


def _estimate_session_volume(
    volume: int | None,
    as_of: datetime | None,
) -> int | None:
    if volume is None or as_of is None:
        return volume

    current_time = as_of.astimezone(TAIPEI_TZ)
    session_start = datetime.combine(current_time.date(), time(9, 0), tzinfo=TAIPEI_TZ)
    session_end = datetime.combine(current_time.date(), time(13, 30), tzinfo=TAIPEI_TZ)

    if current_time <= session_start or current_time >= session_end:
        return volume

    elapsed_seconds = max((current_time - session_start).total_seconds(), 60)
    session_seconds = (session_end - session_start).total_seconds()

    return int(volume * session_seconds / elapsed_seconds)


def _fetch_yahoo_index_points(
    config: dict,
    range_value: str,
    interval: str,
) -> tuple[list[dict], dict, timezone]:
    symbol = str(config["symbol"])
    payload = yahoo.fetch_index_chart_payload(
        symbol=symbol,
        range_value=range_value,
        interval=interval,
        timeout_seconds=20,
        request=http_get,
    )
    result = (payload.get("chart", {}).get("result") or [None])[0]

    if not result:
        raise ValueError("Yahoo chart payload has no result.")

    meta = result.get("meta") or {}
    quote_values = ((result.get("indicators") or {}).get("quote") or [{}])[0]
    timestamps = result.get("timestamp") or []
    offset = int(meta.get("gmtoffset") or 28800)
    tz = timezone(timedelta(seconds=offset))
    opens = quote_values.get("open") or []
    highs = quote_values.get("high") or []
    lows = quote_values.get("low") or []
    closes = quote_values.get("close") or []
    volumes = quote_values.get("volume") or []
    points: list[dict] = []

    for index, timestamp in enumerate(timestamps):
        close = _as_float(_list_value(closes, index))

        if close is None:
            continue

        point_date = datetime.fromtimestamp(int(timestamp), tz=tz).date()
        points.append(
            {
                "time": point_date,
                "open": _as_float(_list_value(opens, index)),
                "high": _as_float(_list_value(highs, index)),
                "low": _as_float(_list_value(lows, index)),
                "close": close,
                "volume": _as_int(_list_value(volumes, index)),
                "trade_value": None,
                "transaction_count": None,
            }
        )

    return points, meta, tz


def _aggregate_monthly_points(points: list[dict]) -> list[dict]:
    monthly_points: list[dict] = []
    current_key: tuple[int, int] | None = None
    current_points: list[dict] = []

    def append_current_month() -> None:
        if not current_points:
            return

        first_point = current_points[0]
        last_point = current_points[-1]
        highs = [
            point["high"]
            for point in current_points
            if point.get("high") is not None
        ]
        lows = [
            point["low"]
            for point in current_points
            if point.get("low") is not None
        ]
        volumes = [
            point["volume"]
            for point in current_points
            if point.get("volume") is not None
        ]

        monthly_points.append(
            {
                "time": last_point["time"],
                "open": first_point["open"] or first_point["close"],
                "high": max(highs) if highs else last_point["close"],
                "low": min(lows) if lows else last_point["close"],
                "close": last_point["close"],
                "volume": sum(volumes) if volumes else None,
                "trade_value": None,
                "transaction_count": None,
            }
        )

    for point in points:
        point_time = point["time"]
        month_key = (point_time.year, point_time.month)

        if current_key is not None and month_key != current_key:
            append_current_month()
            current_points = []

        current_key = month_key
        current_points.append(point)

    append_current_month()
    return monthly_points


def _merge_monthly_points(point_sets: list[list[dict]]) -> list[dict]:
    merged: dict[tuple[int, int], dict] = {}

    for points in point_sets:
        for point in points:
            point_time = point["time"]
            merged[(point_time.year, point_time.month)] = point

    return [merged[key] for key in sorted(merged)]


def _fetch_yahoo_monthly_index_points(config: dict) -> list[dict]:
    monthly_point_sets: list[list[dict]] = []
    errors: list[Exception] = []

    # Yahoo's max-range payload for ^TWOII can stop at 2024. Merge it with a
    # recent 10-year daily payload so long monthly views keep older history
    # without losing current bars.
    for range_value in ("max", "10y"):
        try:
            daily_points, _meta, _tz = _fetch_yahoo_index_points(
                config=config,
                range_value=range_value,
                interval="1d",
            )
        except Exception as exc:
            errors.append(exc)
            continue

        monthly_point_sets.append(_aggregate_monthly_points(daily_points))

    if monthly_point_sets:
        return _merge_monthly_points(monthly_point_sets)

    raise errors[-1] if errors else ValueError("Yahoo chart payload has no monthly points.")


def _fetch_yahoo_index(config: dict) -> dict:
    symbol = str(config["symbol"])
    points, meta, tz = _fetch_yahoo_index_points(
        config=config,
        range_value="6mo",
        interval="1d",
    )
    closes_for_average = [point["close"] for point in points]
    latest_point = points[-1] if points else None
    previous_close = None

    if len(points) >= 2:
        previous_close = points[-2]["close"]
    else:
        previous_close = _as_float(meta.get("chartPreviousClose"))

    close = latest_point["close"] if latest_point else None
    change = (
        close - previous_close
        if close is not None and previous_close is not None
        else None
    )
    change_pct = (
        (change / previous_close) * 100
        if change is not None and previous_close not in (None, 0)
        else None
    )
    ma20 = _moving_average(closes_for_average, 20)
    price_vs_ma20 = (
        ((close - ma20) / ma20) * 100
        if close is not None and ma20 not in (None, 0)
        else None
    )
    regular_market_time = _as_int(meta.get("regularMarketTime"))
    as_of = (
        datetime.fromtimestamp(regular_market_time, tz=tz)
        if regular_market_time is not None
        else datetime.combine(latest_point["time"], datetime.min.time(), tzinfo=tz)
        if latest_point
        else None
    )
    latest_volume = latest_point["volume"] if latest_point else None

    return {
        "index_id": config["index_id"],
        "label": config["label"],
        "short_label": config["short_label"],
        "market": config["market"],
        "symbol": symbol,
        "source": "yahoo_finance_chart",
        "as_of": as_of,
        "time": latest_point["time"] if latest_point else None,
        "open": latest_point["open"] if latest_point else None,
        "high": latest_point["high"] if latest_point else None,
        "low": latest_point["low"] if latest_point else None,
        "close": close,
        "previous_close": previous_close,
        "change": change,
        "change_pct": change_pct,
        "volume": latest_volume,
        "estimated_volume": _estimate_session_volume(
            volume=latest_volume,
            as_of=as_of,
        ),
        "trade_value": None,
        "estimated_trade_value": None,
        "ma20": ma20,
        "price_vs_ma20": price_vs_ma20,
        "point_count": len(points),
        "points": points[-90:],
        "error_message": None,
    }


def _fetch_twse_index_5s_intraday(
    config: dict,
    *,
    trade_date: date | None = None,
) -> dict:
    index_id = str(config["index_id"]).upper()
    field_name = TWSE_INDEX_5S_FIELD_BY_INDEX_ID.get(index_id)

    if not field_name:
        raise ValueError(f"Official 5-second index series is not configured for {index_id}.")

    requested_date = trade_date
    if requested_date is None:
        presentation = taiwan_presentation_session(datetime.now(TAIPEI_TZ))
        requested_date = presentation["trade_date"]
    cache_key = f"{index_id}:{requested_date.isoformat()}"
    cached = _TWSE_INDEX_5S_CACHE.get(cache_key)

    if cached and monotonic() < float(cached["expires_at"]):
        payload = cached.get("payload")

        if isinstance(payload, dict):
            return payload

    if index_id == "TAIEX":
        raw_payload = twse.fetch_index_5s_payload(
            requested_date,
            timeout_seconds=20,
            request=http_get,
        )
        if not isinstance(raw_payload, dict) or raw_payload.get("stat") != "OK":
            raise ValueError("TWSE 5-second index payload is unavailable.")
        fields = raw_payload.get("fields") or []
        rows = raw_payload.get("data") or []
        source = "twse_index_5s"
        provider = twse.INDEX_5S_PROVIDER
        release_timing = "session"
    else:
        raw_payload = tpex.fetch_index_5s_payload(
            requested_date,
            timeout_seconds=20,
            request=http_get,
        )
        if (
            not isinstance(raw_payload, dict)
            or str(raw_payload.get("stat") or "").lower() != "ok"
        ):
            raise ValueError("TPEX 5-second post-close index payload is unavailable.")
        table = next(
            (
                item
                for item in raw_payload.get("tables") or []
                if isinstance(item, dict)
                and field_name in (item.get("fields") or [])
                and isinstance(item.get("data"), list)
            ),
            None,
        )
        if table is None:
            raise ValueError("TPEX 5-second post-close index table is unavailable.")
        fields = table.get("fields") or []
        rows = table.get("data") or []
        source = "tpex_index_5s"
        provider = tpex.INDEX_5S_PROVIDER
        release_timing = "post_close"

    if field_name not in fields:
        raise ValueError(f"Official 5-second index field '{field_name}' not found.")

    value_index = fields.index(field_name)
    parsed_payload_date = _parse_trade_date(raw_payload.get("date"))
    if parsed_payload_date is not None and parsed_payload_date != requested_date:
        raise ValueError(
            "Official 5-second index payload returned "
            f"{parsed_payload_date.isoformat()} for requested "
            f"{requested_date.isoformat()}."
        )
    payload_date = parsed_payload_date or requested_date
    points: list[dict] = []
    closing_summary_value: float | None = None

    for row in rows:
        if not isinstance(row, list) or len(row) <= value_index:
            continue

        raw_time = str(row[0]).strip()
        if raw_time == "99:99:99":
            closing_summary_value = _as_float(row[value_index])
            continue

        parts = raw_time.split(":")
        if len(parts) != 3:
            continue

        try:
            point_time = datetime.combine(
                payload_date,
                time(int(parts[0]), int(parts[1]), int(parts[2])),
                tzinfo=TAIPEI_TZ,
            )
        except ValueError:
            continue

        price = _as_float(row[value_index])
        if price is None:
            continue

        points.append(
            {
                "time": point_time.isoformat(),
                "price": price,
                "volume": None,
                "open": price,
                "high": price,
                "low": price,
            }
        )

    if not points:
        raise ValueError("Official 5-second index payload has no usable points.")

    # A 13:30 point proves only that the provider series reached the session
    # boundary.  It does not prove official-close publication or
    # reconciliation.  Only an explicit provider closing-summary record may
    # mark this intraday series complete; the official daily owner remains the
    # sole source of an official/final close.
    session_finalized = closing_summary_value is not None

    payload = {
        "stock_id": config["index_id"],
        "symbol": config["symbol"],
        "source": source,
        "source_provenance": {
            "provider": provider,
            "resource": "index_intraday",
            "official": True,
            "release_timing": release_timing,
            "trade_date": payload_date.isoformat(),
            "raw_row_count": len(rows),
            "usable_point_count": len(points),
            "closing_summary_value": closing_summary_value,
            "closing_summary_time": (
                "provider_sentinel_99:99:99"
                if closing_summary_value is not None
                else None
            ),
        },
        "provider": provider,
        "interval": "5s",
        "trade_date": payload_date.isoformat(),
        "coverage_status": (
            "post_close_final_series"
            if index_id == "TPEX" and session_finalized
            else "current_session_series"
            if session_finalized
            else "current_session_partial"
        ),
        "is_partial": not session_finalized,
        "volume_unit": None,
        "volume_semantics": "not_provided_for_cash_index",
        "previous_close": points[0]["price"],
        "point_count": len(points),
        "points": points,
    }
    _TWSE_INDEX_5S_CACHE[cache_key] = {
        "expires_at": monotonic() + CACHE_TTL_SECONDS,
        "payload": payload,
    }
    return payload


def _build_mis_snapshot_time(date_text: str | None, time_text: str | None) -> str | None:
    if not date_text or not time_text:
        return None

    try:
        if len(date_text) == 8 and date_text.isdigit():
            snapshot_date = date(
                int(date_text[:4]),
                int(date_text[4:6]),
                int(date_text[6:8]),
            )
        else:
            parsed_date = _parse_trade_date(date_text)
            if parsed_date is None:
                return None
            snapshot_date = parsed_date

        parts = [int(part) for part in str(time_text).split(":")]
        if len(parts) != 3:
            return None
        return datetime.combine(
            snapshot_date,
            time(parts[0], parts[1], parts[2]),
            tzinfo=TAIPEI_TZ,
        ).isoformat()
    except (TypeError, ValueError):
        return None


def _point_datetime(point: dict) -> datetime | None:
    point_time = point.get("time")
    if not point_time:
        return None

    try:
        return datetime.fromisoformat(str(point_time))
    except ValueError:
        return None


def _official_index_session_points(payload: dict) -> list[tuple[datetime, dict]]:
    timestamped_points = sorted(
        (
            (point_time, point)
            for point in payload.get("points") or []
            if isinstance(point, dict)
            for point_time in [_point_datetime(point)]
            if point_time is not None and _as_float(point.get("price")) is not None
        ),
        key=lambda item: item[0],
    )
    if len(timestamped_points) < 2:
        return timestamped_points

    first_time, first_point = timestamped_points[0]
    second_time, _ = timestamped_points[1]
    previous_close = _as_float(payload.get("previous_close"))
    first_price = _as_float(first_point.get("price"))
    first_clock = first_time.astimezone(TAIPEI_TZ).time().replace(tzinfo=None)
    second_clock = second_time.astimezone(TAIPEI_TZ).time().replace(tzinfo=None)
    is_opening_reference = (
        previous_close is not None
        and first_price == previous_close
        and first_clock == time(9, 0)
        and second_clock.hour == 9
        and second_clock.minute == 0
        and second_time > first_time
    )
    return timestamped_points[1:] if is_opening_reference else timestamped_points


def _fetch_twse_index_5s_ohlc(config: dict, trade_date: date) -> dict | None:
    index_id = str(config["index_id"]).upper()
    cache_key = f"{index_id}:{trade_date.isoformat()}"
    cached = _FINAL_INDEX_DAILY_OHLC_CACHE.get(cache_key)
    if cached and monotonic() < float(cached["expires_at"]):
        cached_ohlc = cached.get("ohlc")
        if isinstance(cached_ohlc, dict):
            return dict(cached_ohlc)

    payload = _fetch_twse_index_5s_intraday(config, trade_date=trade_date)
    session_points = _official_index_session_points(payload)
    prices = [
        price
        for _, point in session_points
        for price in [_as_float(point.get("price"))]
        if price is not None
    ]
    if not prices:
        return None

    provenance = (
        payload.get("source_provenance")
        if isinstance(payload.get("source_provenance"), dict)
        else {}
    )
    closing_summary = _as_float(provenance.get("closing_summary_value"))
    close = closing_summary if closing_summary is not None else prices[-1]
    range_prices = [*prices, close]
    ohlc = {
        "open": prices[0],
        "high": max(range_prices),
        "low": min(range_prices),
        "close": close,
    }
    if payload.get("is_partial") is False:
        _FINAL_INDEX_DAILY_OHLC_CACHE[cache_key] = {
            "expires_at": monotonic() + FINAL_INDEX_DAILY_OHLC_CACHE_TTL_SECONDS,
            "ohlc": ohlc,
        }
    return dict(ohlc)


def _apply_latest_official_index_snapshot(
    *,
    config: dict,
    payload: dict,
    now: datetime | None = None,
) -> bool:
    index_id = str(config.get("index_id") or "").upper()
    if index_id not in TWSE_INDEX_5S_FIELD_BY_INDEX_ID:
        return False

    local_now = now or datetime.now(TAIPEI_TZ)
    if local_now.tzinfo is None:
        local_now = local_now.replace(tzinfo=TAIPEI_TZ)
    else:
        local_now = local_now.astimezone(TAIPEI_TZ)
    payload_trade_date = _parse_trade_date(payload.get("time"))
    target_trade_date = (
        local_now.date()
        if is_taiwan_trading_day(local_now.date()) and local_now.time() >= time(8, 55)
        else payload_trade_date
    )
    if target_trade_date is None:
        return False

    official = _fetch_twse_index_5s_intraday(
        config,
        trade_date=target_trade_date,
    )
    raw_points = official.get("points") if isinstance(official, dict) else None
    timestamped_points = sorted(
        (
            (point_time, point)
            for point in raw_points or []
            if isinstance(point, dict)
            for point_time in [_point_datetime(point)]
            if point_time is not None and _as_float(point.get("price")) is not None
        ),
        key=lambda item: item[0],
    )
    if not timestamped_points:
        return False

    latest_as_of, latest_point = timestamped_points[-1]
    if latest_as_of.tzinfo is None:
        latest_as_of = latest_as_of.replace(tzinfo=TAIPEI_TZ)
    else:
        latest_as_of = latest_as_of.astimezone(TAIPEI_TZ)
    if latest_as_of.date() != target_trade_date:
        return False

    current_as_of = _summary_payload_as_of(payload)
    if current_as_of is not None and latest_as_of <= current_as_of.astimezone(TAIPEI_TZ):
        return False

    session_points = _official_index_session_points(official)
    session_prices = [
        price
        for _, point in session_points
        for price in [_as_float(point.get("price"))]
        if price is not None
    ]
    if not session_prices:
        return False

    close = _as_float(latest_point.get("price"))
    if close is None:
        return False
    previous_close = _as_float(official.get("previous_close")) or _as_float(
        payload.get("previous_close")
    )
    open_value = session_prices[0]
    official_is_final = (
        official.get("is_partial") is False
        or "final" in str(official.get("coverage_status") or "").lower()
    )
    high_candidates = [max(session_prices)]
    low_candidates = [min(session_prices)]
    if not official_is_final:
        payload_high = _as_float(payload.get("high"))
        payload_low = _as_float(payload.get("low"))
        if payload_high is not None:
            high_candidates.append(payload_high)
        if payload_low is not None:
            low_candidates.append(payload_low)
    high = max(high_candidates)
    low = min(low_candidates)
    change = close - previous_close if previous_close is not None else _as_float(payload.get("change"))
    change_pct = (
        (change / previous_close) * 100
        if change is not None and previous_close not in (None, 0)
        else None
    )

    points = payload.get("points")
    if isinstance(points, list):
        daily_point = next(
            (
                point
                for point in points
                if isinstance(point, dict)
                and _parse_trade_date(point.get("time")) == target_trade_date
            ),
            None,
        )
        snapshot_point = {
            "time": target_trade_date,
            "open": open_value,
            "high": high,
            "low": low,
            "close": close,
            "volume": payload.get("volume"),
            "trade_value": payload.get("trade_value"),
            "transaction_count": (
                daily_point.get("transaction_count")
                if isinstance(daily_point, dict)
                else None
            ),
        }
        if isinstance(daily_point, dict):
            daily_point.update(snapshot_point)
        else:
            points.append(snapshot_point)
            del points[:-90]

    ma20 = (
        _moving_average(
            [
                _as_float(point.get("close"))
                for point in points
                if isinstance(point, dict)
            ],
            20,
        )
        if isinstance(points, list)
        else payload.get("ma20")
    )
    price_vs_ma20 = (
        ((close - ma20) / ma20) * 100
        if ma20 not in (None, 0)
        else None
    )
    source = str(payload.get("source") or "index_chart")
    official_snapshot_source = (
        f"{str(official.get('source') or 'official_index_5s')}_snapshot"
    )
    if official_snapshot_source not in source:
        source = f"{source}+{official_snapshot_source}"

    payload.update(
        {
            "source": source,
            "as_of": latest_as_of,
            "time": target_trade_date,
            "open": open_value,
            "high": high,
            "low": low,
            "close": close,
            "previous_close": previous_close,
            "change": change,
            "change_pct": change_pct,
            "estimated_volume": _estimate_session_volume(
                volume=payload.get("volume"),
                as_of=latest_as_of,
            ),
            "ma20": ma20,
            "price_vs_ma20": price_vs_ma20,
            "point_count": len(points) if isinstance(points, list) else payload.get("point_count"),
        }
    )
    return True


def _point_time_key(point: dict) -> tuple[str, str] | None:
    parsed = _point_datetime(point)
    if parsed is None:
        return None

    return parsed.strftime("%Y%m%d"), parsed.strftime("%H:%M:%S")


def _index_intraday_payload_trade_date(payload: dict) -> date | None:
    explicit = _parse_trade_date(payload.get("trade_date"))
    if explicit is not None:
        return explicit

    point_dates = [
        point_time.astimezone(TAIPEI_TZ).date()
        for point in payload.get("points") or []
        if isinstance(point, dict)
        for point_time in [_point_datetime(point)]
        if point_time is not None
    ]
    return max(point_dates, default=None)


def _merge_index_intraday_snapshot(base: dict, snapshot: dict) -> dict:
    snapshot_points = snapshot.get("points") or []
    if not snapshot_points:
        return base
    if not (base.get("points") or []):
        return snapshot

    base_trade_date = _index_intraday_payload_trade_date(base)
    snapshot_trade_date = _index_intraday_payload_trade_date(snapshot)
    if (
        base_trade_date is not None
        and snapshot_trade_date is not None
        and base_trade_date != snapshot_trade_date
    ):
        if snapshot_trade_date < base_trade_date:
            return base

        warning = (
            f"Discarded {base_trade_date.isoformat()} intraday fallback before "
            f"using newer {snapshot_trade_date.isoformat()} snapshot."
        )
        return {
            **snapshot,
            "warnings": [
                *[str(item) for item in snapshot.get("warnings") or [] if item],
                warning,
            ],
        }

    merged = {
        **base,
        "trade_date": (
            snapshot_trade_date or base_trade_date
        ).isoformat()
        if snapshot_trade_date or base_trade_date
        else None,
        "previous_close": snapshot.get("previous_close") or base.get("previous_close"),
        "points": [dict(point) for point in base.get("points") or []],
    }
    snapshot_point = dict(snapshot_points[-1])
    snapshot_time = _point_datetime(snapshot_point)
    base_times = [
        point_time
        for point in merged["points"]
        for point_time in [_point_datetime(point)]
        if point_time is not None
    ]
    latest_base_time = max(base_times, default=None)
    if (
        snapshot_time is not None
        and latest_base_time is not None
        and snapshot_time < latest_base_time
    ):
        return base

    snapshot_key = _point_time_key(snapshot_point)
    replaced = False

    if snapshot_key is not None:
        for index, point in enumerate(merged["points"]):
            if _point_time_key(point) == snapshot_key:
                merged["points"][index] = snapshot_point
                replaced = True
                break

    if not replaced:
        merged["points"].append(snapshot_point)
        merged["points"].sort(key=lambda item: str(item.get("time") or ""))

    if snapshot_point.get("volume") is not None:
        snapshot_point["provider_volume_unit"] = "provider_units"
        snapshot_point["volume_status"] = "provider_specific"
        merged["volume_unit"] = "provider_units"
        merged["provider_volume_unit"] = "provider_units"
        merged["canonical_volume_unit"] = None
        merged["volume_status"] = "provider_specific"
        merged["volume_semantics"] = (
            "snapshot_provider_value_not_market_trade_value"
        )

    merged["point_count"] = len(merged["points"])
    merged["source"] = (
        "yahoo_finance_chart_twse_mis_snapshot"
        if base.get("source") == "yahoo_finance_chart"
        else f"{base.get('source') or 'intraday'}_twse_mis_snapshot"
    )
    return merged


def _unavailable_index(config: dict, error: Exception) -> dict:
    return {
        "index_id": config["index_id"],
        "label": config["label"],
        "short_label": config["short_label"],
        "market": config["market"],
        "symbol": config["symbol"],
        "source": "unavailable",
        "as_of": None,
        "time": None,
        "open": None,
        "high": None,
        "low": None,
        "close": None,
        "previous_close": None,
        "change": None,
        "change_pct": None,
        "volume": None,
        "estimated_volume": None,
        "trade_value": None,
        "estimated_trade_value": None,
        "ma20": None,
        "price_vs_ma20": None,
        "point_count": 0,
        "points": [],
        "error_message": str(error),
    }


def _twse_index_display_name(name: str) -> str:
    if name == "發行量加權股價指數":
        return "加權指數"

    if name.endswith("類指數"):
        return name.removesuffix("類指數")

    return name


def _include_twse_index_name(name: str) -> bool:
    if not name or "報酬" in name:
        return False

    return name == "發行量加權股價指數" or name.endswith("類指數")


def _parse_twse_index_list(payload: object) -> list[dict]:
    rows = payload if isinstance(payload, list) else []
    items: list[dict] = []

    for row in rows:
        name = str(row.get("指數") or "").strip()

        if not _include_twse_index_name(name):
            continue

        change = _signed_change(row.get("漲跌"), row.get("漲跌點數"))
        change_pct = _signed_change(row.get("漲跌"), row.get("漲跌百分比"))
        items.append(
            {
                "market": "TWSE",
                "name": _twse_index_display_name(name),
                "close": _as_float(row.get("收盤指數")),
                "change": change,
                "change_pct": change_pct,
                "trade_date": _parse_trade_date(row.get("日期")),
            }
        )

    return items


def _fetch_twse_index_list() -> list[dict]:
    return _parse_twse_index_list(_fetch_json(TWSE_INDEX_LIST_URL))


def _acquire_twse_index_directory() -> tuple[list[dict], object]:
    payload = _fetch_json(TWSE_INDEX_LIST_URL)
    return _parse_twse_index_list(payload), payload


def _tpex_main_index_list_item(payload) -> dict | None:
    rows = payload if isinstance(payload, list) else []
    dated_rows = [
        (_parse_trade_date(row.get("Date")), row)
        for row in rows
        if isinstance(row, dict)
    ]
    dated_rows = [(trade_date, row) for trade_date, row in dated_rows if trade_date]
    latest_row = max(dated_rows, key=lambda item: item[0])[1] if dated_rows else None

    if latest_row is None:
        return None

    close = _as_float(latest_row.get("TPExIndex"))
    change = _as_float(latest_row.get("Change"))
    change_pct = None

    if close is not None and change is not None:
        previous_close = close - change

        if previous_close != 0:
            change_pct = (change / previous_close) * 100

    return {
        "market": "TPEX",
        "name": "櫃買指數",
        "close": close,
        "change": change,
        "change_pct": change_pct,
        "trade_date": _parse_trade_date(latest_row.get("Date")),
    }


def _unavailable_tpex_index_list_item(name: str) -> dict:
    return {
        "market": "TPEX",
        "name": name,
        "close": None,
        "change": None,
        "change_pct": None,
        "trade_date": None,
    }


def _acquire_tpex_index_directory() -> tuple[list[dict], dict[str, object]]:
    requested_trade_date = latest_released_trading_day(
        release_time=TAIWAN_INDEX_LIVE_REFRESH_END_TIME,
        now=datetime.now(TAIPEI_TZ),
    )
    fetchers = {
        "market_daily": lambda: tpex.fetch_json(
            TPEX_DAILY_INDEX_URL,
            timeout_seconds=TPEX_INDEX_LIST_TIMEOUT_SECONDS,
        ),
        "post_close_indices": lambda: tpex.fetch_index_5s_payload(
            requested_trade_date,
            timeout_seconds=TPEX_INDEX_LIST_TIMEOUT_SECONDS,
        ),
        "tpex50": lambda: tpex.fetch_tpex50_index_history_payload(
            timeout_seconds=TPEX_INDEX_LIST_TIMEOUT_SECONDS,
        ),
        "tpex200": lambda: tpex.fetch_tpex200_close_payload(
            timeout_seconds=TPEX_INDEX_LIST_TIMEOUT_SECONDS,
        ),
    }
    payloads: dict[str, object] = {}
    with ThreadPoolExecutor(max_workers=len(fetchers)) as executor:
        futures = {
            executor.submit(fetcher): source_name
            for source_name, fetcher in fetchers.items()
        }
        for future in as_completed(futures):
            source_name = futures[future]
            try:
                payloads[source_name] = future.result()
            except Exception as exc:
                logger.warning(
                    "TPEx index-list source unavailable. source=%s error=%s",
                    source_name,
                    exc,
                )

    post_close_items = _parse_tpex_post_close_index_list(
        payloads.get("post_close_indices"),
        expected_trade_date=requested_trade_date,
    )
    post_close_by_name = {
        str(item.get("name") or ""): item for item in post_close_items
    }
    main_item = post_close_by_name.get("櫃買指數") or _tpex_main_index_list_item(
        payloads.get("market_daily")
    )
    tpex50_item = _parse_tpex50_index_list_item(payloads.get("tpex50"))
    tpex200_item = _parse_tpex200_index_list_item(payloads.get("tpex200"))

    items = [
        main_item or _unavailable_tpex_index_list_item("櫃買指數"),
        tpex200_item or _unavailable_tpex_index_list_item("富櫃200指數"),
        tpex50_item or _unavailable_tpex_index_list_item("富櫃五十指數"),
        *[
            post_close_by_name.get(name) or _unavailable_tpex_index_list_item(name)
            for name in TPEX_POST_CLOSE_INDEX_NAMES
            if name != "櫃買指數"
        ],
    ]
    return items, payloads


def _fetch_tpex_index_list() -> list[dict]:
    items, _payloads = _acquire_tpex_index_directory()
    return items


def get_market_index_list(
    market: str = "TWSE",
    limit: int = 80,
    *,
    db: Session | None = None,
) -> dict:
    normalized_market = market.upper()

    if normalized_market not in {"TWSE", "TPEX"}:
        raise ValueError("market must be one of: TWSE, TPEX.")

    if limit <= 0:
        raise ValueError("limit must be greater than 0.")

    own_session = db is None
    if db is None:
        from app.db.session import SessionLocal

        db = SessionLocal()
    try:
        from app.market.tw_index_directory import TaiwanIndexDirectoryRepository

        return TaiwanIndexDirectoryRepository(db).read(
            market=normalized_market,
            limit=limit,
        )
    finally:
        if own_session:
            db.close()


def refresh_market_index_list(
    market: str = "TWSE",
    limit: int = 80,
    *,
    db: Session | None = None,
) -> dict:
    normalized_market = market.upper()
    if normalized_market not in {"TWSE", "TPEX"}:
        raise ValueError("market must be one of: TWSE, TPEX.")
    if limit <= 0:
        raise ValueError("limit must be greater than 0.")

    if normalized_market == "TPEX":
        items, raw_payload = _acquire_tpex_index_directory()
    else:
        items, raw_payload = _acquire_twse_index_directory()
    own_session = db is None
    if db is None:
        from app.db.session import SessionLocal

        db = SessionLocal()
    try:
        from app.market.tw_index_directory import (
            TaiwanIndexDirectoryRepository,
            TaiwanIndexDirectoryTransaction,
        )

        fetched_at = datetime.now(TAIPEI_TZ)
        TaiwanIndexDirectoryTransaction(db).persist(
            market=normalized_market,
            items=items,
            fetched_at=fetched_at,
            raw_payload=raw_payload,
        )
        return TaiwanIndexDirectoryRepository(db).read(
            market=normalized_market,
            limit=limit,
            requested_at=fetched_at,
        )
    finally:
        if own_session:
            db.close()


def _index_intraday_capabilities() -> dict[str, bool]:
    return {
        "supports_volume": False,
        "supports_vwap": False,
        "supports_price_limit": False,
        "supports_quote_depth": False,
    }


def _project_index_intraday_contract(payload: dict) -> dict:
    raw_points = sorted(
        (
            dict(point)
            for point in payload.get("points") or []
            if isinstance(point, dict)
            and _point_datetime(point) is not None
            and _as_float(point.get("price")) is not None
        ),
        key=lambda point: str(point.get("time") or ""),
    )
    source_interval = str(
        payload.get("source_interval") or payload.get("interval") or "snapshot"
    )
    source_point_count = int(
        payload.get("source_point_count") or len(raw_points)
    )
    source_provenance = payload.get("source_provenance")
    provenance = (
        dict(source_provenance) if isinstance(source_provenance, dict) else {}
    )
    provider = str(
        payload.get("provider")
        or provenance.get("provider")
        or payload.get("source")
        or "market_index_intraday"
    )
    trade_date = _index_intraday_payload_trade_date(payload)
    if trade_date is None and raw_points:
        trade_date = max(
            point_time.astimezone(TAIPEI_TZ).date()
            for point in raw_points
            for point_time in [_point_datetime(point)]
            if point_time is not None
        )

    base_contract = {
        **payload,
        "source_provenance": provenance or source_provenance,
        "interval": "1m",
        "source_interval": source_interval,
        "effective_interval": "1m",
        "source_point_count": source_point_count,
        "capabilities": _index_intraday_capabilities(),
        "projection_version": "tw.index.intraday.minute.v1",
    }
    if trade_date is None or not raw_points:
        return {
            **base_contract,
            "point_count": 0,
            "points": [],
            "current_observation": None,
            "observations": [],
        }

    session_points = [
        point
        for point in raw_points
        if (point_time := _point_datetime(point)) is not None
        and point_time.astimezone(TAIPEI_TZ).date() == trade_date
    ]
    opening_reference_id: int | None = None
    if "index_5s" in str(payload.get("source") or "").lower():
        usable_points = [
            point
            for _, point in _official_index_session_points(
                {**payload, "points": session_points}
            )
        ]
        if len(usable_points) + 1 == len(session_points):
            usable_point_ids = {id(point) for point in usable_points}
            opening_reference = next(
                (
                    point
                    for point in session_points
                    if id(point) not in usable_point_ids
                ),
                None,
            )
            opening_reference_id = (
                id(opening_reference) if opening_reference is not None else None
            )

    post_close_points: list[tuple[datetime, dict]] = []
    plot_source_points: list[tuple[datetime, dict]] = []
    for point in session_points:
        point_time = _point_datetime(point)
        if point_time is None or id(point) == opening_reference_id:
            continue
        local_time = point_time.astimezone(TAIPEI_TZ)
        local_clock = local_time.time().replace(tzinfo=None)
        if local_clock > time(13, 30):
            post_close_points.append((local_time, point))
        elif time(9, 0) <= local_clock <= time(13, 30):
            plot_source_points.append((local_time, point))

    closing_summary = _as_float(provenance.get("closing_summary_value"))
    raw_close_points = [
        (point_time, point)
        for point_time, point in plot_source_points
        if point_time.time().replace(tzinfo=None) == time(13, 30)
    ]
    raw_close_value = (
        _as_float(raw_close_points[-1][1].get("price"))
        if raw_close_points
        else None
    )
    raw_close_official = bool(
        raw_close_points
        and raw_close_points[-1][1].get("official") is True
        and raw_close_points[-1][1].get("provisional") is not True
        and str(raw_close_points[-1][1].get("finalization") or "")
        in {"final", "corrected", "official_final"}
    )
    close_is_official = bool(provenance.get("official")) or raw_close_official
    index_id = str(payload.get("stock_id") or "").upper()
    post_close_value = (
        _as_float(post_close_points[-1][1].get("price"))
        if post_close_points
        else None
    )
    canonical_close = (
        closing_summary
        if index_id == "TPEX" and closing_summary is not None
        else post_close_value
        if index_id == "TPEX" and post_close_value is not None
        else raw_close_value
    )
    canonical_close_time = datetime.combine(
        trade_date,
        time(13, 30),
        tzinfo=TAIPEI_TZ,
    )
    if raw_close_value is not None:
        provenance["raw_1330_value"] = raw_close_value
    if canonical_close is not None:
        provenance["canonical_close_value"] = canonical_close
        provenance["canonical_close_time"] = canonical_close_time.isoformat()
        if raw_close_points:
            for _, point in raw_close_points:
                point.update(
                    {
                        "price": canonical_close,
                        "open": canonical_close,
                        "high": canonical_close,
                        "low": canonical_close,
                    }
                )
        elif closing_summary is not None or post_close_points:
            close_point = {
                "time": canonical_close_time.isoformat(),
                "price": canonical_close,
                "volume": None,
                "open": canonical_close,
                "high": canonical_close,
                "low": canonical_close,
            }
            plot_source_points.append((canonical_close_time, close_point))

    minute_buckets: dict[datetime, list[dict]] = {}
    for point_time, point in sorted(plot_source_points, key=lambda item: item[0]):
        bucket_time = point_time.replace(second=0, microsecond=0)
        minute_buckets.setdefault(bucket_time, []).append(point)

    projected_points: list[dict] = []
    for bucket_time, bucket_points in sorted(minute_buckets.items()):
        first = bucket_points[0]
        last = bucket_points[-1]
        first_price = _as_float(first.get("price"))
        last_price = _as_float(last.get("price"))
        if first_price is None or last_price is None:
            continue
        highs = [
            value
            for point in bucket_points
            for value in [
                _as_float(point.get("high")) or _as_float(point.get("price"))
            ]
            if value is not None
        ]
        lows = [
            value
            for point in bucket_points
            for value in [
                _as_float(point.get("low")) or _as_float(point.get("price"))
            ]
            if value is not None
        ]
        local_clock = bucket_time.time().replace(tzinfo=None)
        if local_clock == time(13, 30) and (
            bool(provenance.get("official"))
            or (
                last.get("official") is True
                and last.get("provisional") is not True
                and str(last.get("finalization") or "")
                in {"final", "corrected", "official_final"}
            )
        ):
            bar_type = "official_close_marker"
            source_event_type = "official_close"
            price_semantics = "official_index_close"
            indicator_eligible = False
        elif local_clock == time(13, 30):
            bar_type = "session_close_marker"
            source_event_type = "session_close"
            price_semantics = "session_close_index_value"
            indicator_eligible = False
        elif time(13, 25) <= local_clock < time(13, 30):
            bar_type = "closing_auction"
            source_event_type = "indicative_index_value"
            price_semantics = "indicative_index_value"
            indicator_eligible = False
        else:
            bar_type = "regular_interval"
            source_event_type = "official_index_value"
            price_semantics = "official_index_value"
            indicator_eligible = True
        projected_points.append(
            {
                "time": bucket_time.isoformat(),
                "price": last_price,
                "volume": None,
                "open": _as_float(first.get("open")) or first_price,
                "high": max(highs, default=last_price),
                "low": min(lows, default=last_price),
                "close": last_price,
                "bar_type": bar_type,
                "source_event_type": source_event_type,
                "display_eligible": True,
                "indicator_eligible": indicator_eligible,
                "price_semantics": price_semantics,
                "provider": last.get("provider") or provider,
                "source": last.get("source") or payload.get("source"),
                "official": last.get("official") is True,
                "provisional": last.get("provisional") is True,
                "finalization": last.get("finalization"),
            }
        )

    observations = [
        {
            "value": _as_float(point.get("price")),
            "observed_at": point_time.isoformat(),
            "confirmed_at": point_time.isoformat(),
            "price_semantics": "post_close_confirmation",
            "provider": provider,
            "freshness_status": "post_close",
            "decision_usable": False,
        }
        for point_time, point in post_close_points
        if _as_float(point.get("price")) is not None
    ]
    if closing_summary is not None and not observations:
        observations.append(
            {
                "value": closing_summary,
                "observed_at": canonical_close_time.isoformat(),
                "confirmed_at": None,
                "price_semantics": "provider_closing_summary",
                "provider": provider,
                "freshness_status": "post_close_final",
                "decision_usable": True,
            }
        )

    confirmed_at = (
        post_close_points[-1][0].isoformat() if post_close_points else None
    )
    if canonical_close is not None:
        current_observation = {
            "value": canonical_close,
            "observed_at": canonical_close_time.isoformat(),
            "confirmed_at": confirmed_at,
            "price_semantics": (
                "official_index_close"
                if close_is_official
                else "session_close_index_value"
            ),
            "provider": provider,
            "freshness_status": (
                "post_close_final" if close_is_official else "session_final"
            ),
            "decision_usable": True,
        }
    elif plot_source_points:
        latest_time, latest_point = max(plot_source_points, key=lambda item: item[0])
        latest_clock = latest_time.time().replace(tzinfo=None)
        is_indicative = time(13, 25) <= latest_clock < time(13, 30)
        current_observation = {
            "value": _as_float(latest_point.get("price")),
            "observed_at": latest_time.isoformat(),
            "confirmed_at": None,
            "price_semantics": (
                "indicative_index_value" if is_indicative else "official_index_value"
            ),
            "provider": provider,
            "freshness_status": "provisional" if is_indicative else "current",
            "decision_usable": not is_indicative,
        }
    else:
        current_observation = None

    provenance.update(
        {
            "source_interval": source_interval,
            "effective_interval": "1m",
            "source_point_count": source_point_count,
            "projected_point_count": len(projected_points),
        }
    )
    return {
        **base_contract,
        "source_provenance": provenance,
        "trade_date": trade_date.isoformat(),
        "point_count": len(projected_points),
        "points": projected_points,
        "current_observation": current_observation,
        "observations": observations,
    }


def _finalize_index_intraday_contract(payload: dict) -> dict:
    payload = _project_index_intraday_contract(payload)
    points = [
        dict(point)
        for point in payload.get("points") or []
        if isinstance(point, dict)
    ]
    if not points:
        return {
            **payload,
            "bar_contract_version": "tw.intraday.bars.v2",
            "point_count": 0,
            "points": [],
            "bar_type_counts": {},
            "partial_bar_count": 0,
            "finalized_bar_count": 0,
            "indicator_eligible_count": 0,
            "post_close_summary_count": len(payload.get("observations") or []),
        }

    # Keep bar classification aligned with stock intraday semantics while
    # preserving the index provider's explicit no-volume contract.
    from app.market.intraday import _enrich_intraday_contract

    enriched, _ = _enrich_intraday_contract(
        points,
        interval=str(payload.get("interval") or "1m"),
        source=str(payload.get("source") or "market_index_intraday"),
    )
    bar_type_counts: dict[str, int] = {}
    for raw_point, point in zip(points, enriched, strict=False):
        bar_type = str(point.get("bar_type") or "provider_irregular")
        point["display_eligible"] = raw_point.get("display_eligible", True)
        point["price_semantics"] = raw_point.get("price_semantics")
        if bar_type == "closing_auction":
            point["finalized"] = False
            point["is_partial"] = True
            point["indicator_eligible"] = False
        elif bar_type == "official_close_marker":
            point["finalized"] = True
            point["is_partial"] = False
            point["indicator_eligible"] = False
        elif bar_type == "session_close_marker":
            point["finalized"] = True
            point["is_partial"] = False
            point["indicator_eligible"] = False
        bar_type_counts[bar_type] = bar_type_counts.get(bar_type, 0) + 1
        if raw_point.get("volume") is None:
            for key in (
                "volume_shares",
                "volume_lots",
                "canonical_volume_unit",
                "provider_volume_unit",
                "approx_trade_value",
            ):
                point.pop(key, None)
            point["volume_status"] = "not_provided"
            point["trade_value_status"] = "not_provided"

    return {
        **payload,
        "bar_contract_version": "tw.intraday.bars.v2",
        "point_count": len(enriched),
        "points": enriched,
        "bar_type_counts": bar_type_counts,
        "partial_bar_count": sum(
            1 for point in enriched if point.get("is_partial") is True
        ),
        "finalized_bar_count": sum(
            1 for point in enriched if point.get("finalized") is True
        ),
        "indicator_eligible_count": sum(
            1
            for point in enriched
            if point.get("indicator_eligible") is True
        ),
        "post_close_summary_count": sum(
            1
            for observation in payload.get("observations") or []
            if observation.get("price_semantics")
            in {"post_close_confirmation", "provider_closing_summary"}
        ),
    }


def get_market_index_intraday(
    index_id: str,
    acquisition_policy: str = "cache_only",
    *,
    db: Session | None = None,
) -> dict:
    """Project the canonical resolved index series without provider side effects."""

    normalized_index_id = str(index_id or "").strip().upper()
    config = INDEX_CONFIG_BY_ID.get(normalized_index_id)
    if config is None:
        supported = ", ".join(sorted(INDEX_CONFIG_BY_ID))
        raise ValueError(f"index_id must be one of: {supported}.")
    requested_policy = normalize_index_acquisition_policy(acquisition_policy)
    own_session = db is None
    if db is None:
        from app.db.session import SessionLocal

        db = SessionLocal()
    try:
        from app.market.tw_bar_service import read_taiwan_index_intraday_bars
        from app.market.tw_current_market_platform import (
            project_taiwan_current_index,
            read_taiwan_current_index,
        )

        now = datetime.now(TAIPEI_TZ)
        session = taiwan_presentation_session(now)
        trade_date = session["trade_date"]
        series = read_taiwan_index_intraday_bars(
            db,
            index_id=normalized_index_id,
            requested_at=now,
        )
        result = read_taiwan_current_index(db, index_id=normalized_index_id)
        current = project_taiwan_current_index(result)
        points = [
            {
                "time": bar.start_at,
                "price": float(bar.close_price),
                "open": float(bar.open_price),
                "high": float(bar.high_price),
                "low": float(bar.low_price),
                "close": float(bar.close_price),
                "volume": None,
                "provider": bar.lineage.provider,
                "source": bar.lineage.source,
                "event_at": bar.lineage.event_at,
                "finalization": bar.finalization.value,
                "official": False,
                "provisional": bar.finalization.value == "provisional",
            }
            for bar in series.bars
        ]
        source_components = list(
            dict.fromkeys(
                (
                    bar.lineage.provider,
                    bar.lineage.source,
                    bar.lineage.authority.value,
                )
                for bar in series.bars
            )
        )
        series_payload = {
            "stock_id": normalized_index_id,
            "source": "taiwan_bar_service",
            "provider": (
                series.bars[-1].lineage.provider
                if series.bars
                else "unavailable"
            ),
            "source_components": [
                {
                    "provider": provider,
                    "source": source,
                    "authority": authority,
                }
                for provider, source, authority in source_components
            ],
            "source_interval": "1m",
            "interval": "1m",
            "trade_date": trade_date,
            "coverage_status": series.history.history_status.value,
            "is_partial": any(
                item.coverage_status.value != "ready"
                for item in series.session_resolution
            ),
            "previous_close": current.get("previous_close"),
            "source_point_count": len(points),
            "points": points,
            "series_coverage": {
                "status": series.history.history_status.value,
                "expected_minute_count": sum(
                    item.expected_by_trading_policy
                    for item in series.bucket_coverage
                ),
                "resolved_minute_count": len(points),
                "rejected_candidate_count": sum(
                    len(item.rejected_candidate_reasons)
                    for item in series.session_resolution
                ),
                "limitations": list(series.limitations),
                "series_revision": series.identity.series_revision,
            },
            "warnings": list(series.limitations),
        }
        payload = _finalize_index_intraday_contract(
            {
                **series_payload,
                "symbol": config["symbol"],
                "volume_unit": None,
                "volume_semantics": "not_available_for_index_series",
            }
        )
        return {
            **payload,
            "acquisition_policy": "cache_only",
            "requested_acquisition_policy": requested_policy,
            "acquisition_status": result.acquisition.status.value,
            "canonical_observation": current,
            "decision_usable": current.get("decision_usable") is True,
            "resolution": current.get("resolved_health"),
            "warnings": list(
                dict.fromkeys(
                    [
                        *payload.get("warnings", []),
                        *current.get("limitations", []),
                        *(
                            ["GET_ACQUISITION_POLICY_OVERRIDDEN_TO_CACHE_ONLY"]
                            if requested_policy not in {"cache_only", "unspecified"}
                            else []
                        ),
                    ]
                )
            ),
            "replay_semantics": "canonical_current_index_observation_series",
            "read_path_side_effects": False,
        }
    finally:
        if own_session:
            db.close()


def _fetch_twse_shares_by_code() -> dict[str, int]:
    cached = _SHARES_CACHE.get("TWSE")

    if cached and monotonic() < float(cached["expires_at"]):
        shares = cached.get("shares")

        if isinstance(shares, dict):
            return shares

    payload = _fetch_json(TWSE_COMPANY_BASIC_URL)
    rows = payload if isinstance(payload, list) else []
    shares_by_code: dict[str, int] = {}

    for row in rows:
        if not isinstance(row, dict):
            continue

        code = _regular_stock_code(row.get("公司代號"))

        if code is None:
            continue

        shares = _as_int(row.get("已發行普通股數或TDR原股發行股數"))

        if shares is None:
            paid_in_capital = _as_int(row.get("實收資本額"))
            shares = int(paid_in_capital / 10) if paid_in_capital else None

        if shares is not None and shares > 0:
            shares_by_code[code] = shares

    _SHARES_CACHE["TWSE"] = {
        "expires_at": monotonic() + INDEX_LIST_CACHE_TTL_SECONDS,
        "shares": shares_by_code,
    }
    return shares_by_code


def _quote_row_change_pct(close: float | None, change: float | None) -> float | None:
    if close is None or change is None:
        return None

    previous_close = close - change

    if previous_close == 0:
        return None

    return (change / previous_close) * 100


def _market_index_item_for_contribution(market: str) -> dict | None:
    items = _fetch_tpex_index_list() if market == "TPEX" else _fetch_twse_index_list()
    return items[0] if items else None


def _source_contribution_quote_rows(market: str) -> tuple[list[dict], dict[str, int], str, dict[str, str]]:
    if market == "TPEX":
        payload = _fetch_json(TPEX_DAILY_QUOTES_URL)
        rows = payload if isinstance(payload, list) else []
        shares_by_code = {
            code: shares
            for row in rows
            if isinstance(row, dict)
            for code in [_regular_stock_code(row.get("SecuritiesCompanyCode"))]
            for shares in [_as_int(row.get("Capitals"))]
            if code is not None and shares is not None and shares > 0
        }
        return rows, shares_by_code, "tpex_openapi_mainboard_quotes", {
            "code": "SecuritiesCompanyCode",
            "name": "CompanyName",
            "close": "Close",
            "change": "Change",
            "trade_value": "TransactionAmount",
            "date": "Date",
        }

    payload = _fetch_json(TWSE_DAILY_QUOTES_URL)
    rows = payload if isinstance(payload, list) else []
    return rows, _fetch_twse_shares_by_code(), "twse_openapi_stock_day_all+t187ap03_L", {
        "code": "Code",
        "name": "Name",
        "close": "ClosingPrice",
        "change": "Change",
        "trade_value": "TradeValue",
        "date": "Date",
    }


def _local_contribution_quote_rows(
    db: Session,
    *,
    market: str,
    shares_by_code: dict[str, int],
) -> tuple[list[dict], dict[str, int], str, dict[str, str]]:
    daily_repository = TaiwanOfficialDailyBarRepository(db)
    latest_trade_date = daily_repository.latest_market_contribution_date(
        venue=market,
        expected_date=expected_daily_price_date(now=datetime.now(TAIWAN_TZ)),
    )
    canonical_source = f"tw.daily.ohlcv:{market}"

    if latest_trade_date is None:
        return [], shares_by_code, canonical_source, {
            "code": "stock_id",
            "name": "stock_name",
            "close": "close_price",
            "change": "price_change",
            "trade_value": "trade_value",
            "date": "trade_date",
        }

    contribution_rows = daily_repository.load_market_contribution_rows(
        trade_date=latest_trade_date,
        venue=market,
        max_rows=5000,
    )
    persisted_shares: dict[str, int] = {}
    if market == "TWSE":
        profile_rows = (
            db.query(StockProfile.stock_id, StockProfile.issued_shares)
            .join(StockMaster, StockMaster.stock_id == StockProfile.stock_id)
            .filter(func.upper(StockMaster.market) == market)
            .filter(StockMaster.is_active.is_(True))
            .filter(func.lower(StockMaster.instrument_type).in_(("stock", "unknown")))
            .filter(StockProfile.issued_shares.isnot(None))
            .filter(StockProfile.issued_shares > 0)
            .all()
        )
        persisted_shares = {
            str(stock_id): int(issued_shares)
            for stock_id, issued_shares in profile_rows
        }
    else:
        shares_date = (
            db.query(func.max(TaiwanIssuedSharesDaily.trade_date))
            .filter(TaiwanIssuedSharesDaily.market == market)
            .filter(TaiwanIssuedSharesDaily.trade_date <= latest_trade_date)
            .scalar()
        )
        if shares_date is not None:
            persisted_shares = {
                str(stock_id): int(issued_shares)
                for stock_id, issued_shares in (
                    db.query(
                        TaiwanIssuedSharesDaily.stock_id,
                        TaiwanIssuedSharesDaily.issued_shares,
                    )
                    .filter(TaiwanIssuedSharesDaily.market == market)
                    .filter(TaiwanIssuedSharesDaily.trade_date == shares_date)
                    .all()
                )
            }
    resolved_shares = {**persisted_shares, **shares_by_code}
    payload_rows = [
        {
            "stock_id": row.stock_id,
            "stock_name": row.stock_name,
            "close_price": row.close_price,
            "price_change": (
                row.price_change if row.price_change is not None else None
            ),
            "trade_value": (
                row.trade_value if row.trade_value is not None else None
            ),
            "trade_date": row.trade_date,
        }
        for row in contribution_rows
    ]
    return payload_rows, resolved_shares, canonical_source, {
        "code": "stock_id",
        "name": "stock_name",
        "close": "close_price",
        "change": "price_change",
        "trade_value": "trade_value",
        "date": "trade_date",
    }


def _contribution_quote_rows(
    market: str,
    db: Session | None = None,
) -> tuple[list[dict], dict[str, int], str, dict[str, str]]:
    source_rows: list[dict] = []
    source_shares_by_code: dict[str, int] = {}
    source = ""
    source_keys: dict[str, str] = {
        "code": "stock_id",
        "name": "stock_name",
        "close": "close_price",
        "change": "price_change",
        "trade_value": "trade_value",
        "date": "trade_date",
    }
    source_trade_date: date | None = None

    try:
        source_rows, source_shares_by_code, source, source_keys = _source_contribution_quote_rows(
            market
        )
        source_trade_date = (
            _parse_trade_date(source_rows[0].get(source_keys["date"]))
            if source_rows
            else None
        )
    except Exception as exc:
        observe_provider_fallback(exc, operation="indices.contribution_source_rows")
        source_rows = []

    if db is not None:
        local_rows, local_shares_by_code, local_source, local_keys = _local_contribution_quote_rows(
            db,
            market=market,
            shares_by_code=source_shares_by_code,
        )
        local_trade_date = (
            _parse_trade_date(local_rows[0].get(local_keys["date"]))
            if local_rows
            else None
        )

        if local_rows and (
            source_trade_date is None
            or local_trade_date is None
            or local_trade_date >= source_trade_date
        ):
            return local_rows, local_shares_by_code, local_source, local_keys

    if source_rows:
        return source_rows, source_shares_by_code, source, source_keys

    if db is not None:
        return _local_contribution_quote_rows(
            db,
            market=market,
            shares_by_code=source_shares_by_code,
        )

    return source_rows, source_shares_by_code, source or "unavailable", source_keys


INDEX_CONTRIBUTION_MIN_COVERAGE_RATIO = 0.8


def assess_market_index_contribution_quality(
    payload: dict,
    *,
    expected_trade_date: date | str | None = None,
) -> dict:
    """Attach market-owned usability semantics to a contribution estimate."""

    projected = dict(payload)
    observed_date = _parse_trade_date(payload.get("trade_date"))
    expected_date = _parse_trade_date(expected_trade_date)
    universe_count = int(payload.get("component_universe_count") or 0)
    covered_count = int(payload.get("covered_component_count") or 0)
    coverage_ratio = _as_float(payload.get("coverage_ratio"))
    reconciliation_status = str(
        payload.get("reconciliation_status") or "unavailable"
    )
    confidence = str(payload.get("confidence") or "low").lower()
    reason_codes: list[str] = []
    if observed_date is None:
        reason_codes.append("TRADE_DATE_MISSING")
    elif expected_date is not None and observed_date != expected_date:
        reason_codes.append("TRADE_DATE_MISMATCH")
    if universe_count <= 0:
        reason_codes.append("COMPONENT_UNIVERSE_EMPTY")
    if covered_count <= 0:
        reason_codes.append("COVERED_COMPONENTS_EMPTY")
    if (
        coverage_ratio is None
        or coverage_ratio < INDEX_CONTRIBUTION_MIN_COVERAGE_RATIO
    ):
        reason_codes.append("COVERAGE_BELOW_MINIMUM")
    if reconciliation_status != "within_tolerance":
        reason_codes.append("RECONCILIATION_NOT_WITHIN_TOLERANCE")
    if confidence not in {"medium", "high"}:
        reason_codes.append("CONFIDENCE_TOO_LOW")
    if payload.get("estimated_total_contribution_points") is None:
        reason_codes.append("CONTRIBUTION_ESTIMATE_UNAVAILABLE")

    decision_usable = not reason_codes
    current_for_requested_session = bool(
        expected_date is not None
        and observed_date == expected_date
        and decision_usable
    )
    projected.update(
        {
            "status": (
                "ready"
                if decision_usable
                else "partial"
                if covered_count > 0 or observed_date is not None
                else "unavailable"
            ),
            "availability_status": (
                "available"
                if payload.get("estimated_total_contribution_points")
                is not None
                else "unavailable"
            ),
            "is_complete": decision_usable,
            "decision_usable": decision_usable,
            "current_for_requested_session": current_for_requested_session,
            "reason_codes": reason_codes,
            "quality": {
                "owner": "app.market.indices",
                "expected_trade_date": (
                    expected_date.isoformat() if expected_date else None
                ),
                "observed_trade_date": (
                    observed_date.isoformat() if observed_date else None
                ),
                "minimum_coverage_ratio": (
                    INDEX_CONTRIBUTION_MIN_COVERAGE_RATIO
                ),
                "coverage_ratio": coverage_ratio,
                "components_missing_issued_shares": int(
                    payload.get("components_missing_issued_shares") or 0
                ),
                "issued_shares_evidence_source": payload.get(
                    "issued_shares_evidence_source"
                ),
                "reconciliation_status": reconciliation_status,
                "confidence": confidence,
            },
        }
    )
    return projected


def get_market_index_contributions(
    index_id: str,
    limit: int = 20,
    db: Session | None = None,
    *,
    allow_provider_io: bool = False,
    expected_trade_date: date | str | None = None,
) -> dict:
    normalized_index_id = index_id.upper()
    config = INDEX_CONFIG_BY_ID.get(normalized_index_id)

    if config is None:
        supported = ", ".join(sorted(INDEX_CONFIG_BY_ID))
        raise ValueError(f"index_id must be one of: {supported}.")

    if limit <= 0:
        raise ValueError("limit must be greater than 0.")

    normalized_limit = min(limit, 100)
    cache_key = f"{normalized_index_id}:{normalized_limit}"
    cached = _CONTRIBUTION_CACHE.get(cache_key) if db is None else None

    if cached and monotonic() < float(cached["expires_at"]):
        payload = cached.get("payload")

        if isinstance(payload, dict):
            return assess_market_index_contribution_quality(
                payload,
                expected_trade_date=expected_trade_date,
            )

    market = str(config["market"])
    if allow_provider_io:
        rows, shares_by_code, source, keys = _contribution_quote_rows(
            market,
            db=db,
        )
        try:
            index_item = _market_index_item_for_contribution(market)
        except Exception as exc:
            observe_provider_fallback(
                exc,
                operation="indices.contribution_index_quote",
            )
            index_item = None
    elif db is not None:
        cached_shares = _SHARES_CACHE.get(market) or {}
        shares_by_code = (
            dict(cached_shares.get("shares") or {})
            if monotonic() < float(cached_shares.get("expires_at") or 0)
            else {}
        )
        rows, shares_by_code, source, keys = _local_contribution_quote_rows(
            db,
            market=market,
            shares_by_code=shares_by_code,
        )
        index_item = None
    else:
        rows, shares_by_code, source, keys, index_item = [], {}, "unavailable", {}, None
    index_close = _as_float(index_item.get("close")) if index_item else None
    index_change = _as_float(index_item.get("change")) if index_item else None
    trade_date = _parse_trade_date(rows[0].get(keys["date"])) if rows else None
    if db is not None:
        latest_stat = _latest_market_index_daily_stat(db, index_id=normalized_index_id)
        if (
            latest_stat is not None
            and latest_stat.trade_date == trade_date
            and latest_stat.close_value is not None
        ):
            index_close = latest_stat.close_value
            index_change = latest_stat.price_change
    candidates: list[dict] = []
    component_universe_count = 0
    components_missing_issued_shares = 0
    total_market_value = 0.0

    for row in rows:
        if not isinstance(row, dict):
            continue

        code = _regular_stock_code(row.get(keys["code"]))

        if code is None:
            continue
        component_universe_count += 1

        shares = shares_by_code.get(code)
        close = _as_float(row.get(keys["close"]))
        change = _as_float(row.get(keys["change"]))

        if shares is None or shares <= 0:
            components_missing_issued_shares += 1
            continue
        if close is None or change is None:
            continue

        market_value = close * shares
        market_value_change = change * shares
        total_market_value += market_value
        candidates.append(
            {
                "stock_id": code,
                "stock_name": row.get(keys["name"]),
                "close": close,
                "change": change,
                "change_pct": _quote_row_change_pct(close=close, change=change),
                "market_value": market_value,
                "market_value_change": market_value_change,
                "trade_value": _as_int(row.get(keys["trade_value"])),
                "currency": "TWD",
                "price_unit": "TWD",
                "market_value_unit": "TWD",
                "trade_value_unit": "TWD",
                "contribution_unit": "index_points",
            }
        )

    for candidate in candidates:
        candidate["contribution_points"] = (
            candidate["market_value_change"] * index_close / total_market_value
            if index_close is not None and total_market_value > 0
            else None
        )

    positive = sorted(
        [item for item in candidates if (item.get("contribution_points") or 0) > 0],
        key=lambda item: item["contribution_points"] or 0,
        reverse=True,
    )[:normalized_limit]
    negative = sorted(
        [item for item in candidates if (item.get("contribution_points") or 0) < 0],
        key=lambda item: item["contribution_points"] or 0,
    )[:normalized_limit]
    estimated_total_contribution_points = sum(
        float(item["contribution_points"])
        for item in candidates
        if item.get("contribution_points") is not None
    )
    residual_points = (
        float(index_change) - estimated_total_contribution_points
        if index_change is not None
        else None
    )
    residual_pct = (
        abs(residual_points) / abs(float(index_change)) * 100
        if residual_points is not None and float(index_change) != 0
        else None
    )
    coverage_ratio = (
        len(candidates) / component_universe_count
        if component_universe_count
        else None
    )
    reconciliation_status = (
        "unavailable"
        if residual_pct is None
        else "within_tolerance"
        if residual_pct <= 5
        else "outside_tolerance"
    )
    confidence = (
        "high"
        if coverage_ratio is not None
        and coverage_ratio >= 0.95
        and reconciliation_status == "within_tolerance"
        else "medium"
        if coverage_ratio is not None and coverage_ratio >= 0.8
        else "low"
    )

    def ranked(items: list[dict]) -> list[dict]:
        return [
            {
                "rank": index + 1,
                "stock_id": item["stock_id"],
                "stock_name": item["stock_name"],
                "close": item["close"],
                "change": item["change"],
                "change_pct": item["change_pct"],
                "contribution_points": item["contribution_points"],
                "market_value_change": item["market_value_change"],
                "trade_value": item["trade_value"],
                "currency": item["currency"],
                "price_unit": item["price_unit"],
                "market_value_unit": item["market_value_unit"],
                "trade_value_unit": item["trade_value_unit"],
                "contribution_unit": item["contribution_unit"],
            }
            for index, item in enumerate(items)
        ]

    payload = {
        "index_id": normalized_index_id,
        "market": market,
        "source": source,
        "method": "estimated_market_cap_weight",
        "method_version": "v1",
        "is_official": False,
        "currency": "TWD",
        "price_unit": "TWD",
        "market_value_unit": "TWD",
        "trade_value_unit": "TWD",
        "contribution_unit": "index_points",
        "as_of": datetime.now(TAIPEI_TZ),
        "trade_date": trade_date,
        "index_close": index_close,
        "index_change": index_change,
        "total_market_value": total_market_value if total_market_value > 0 else None,
        "component_universe_count": component_universe_count,
        "covered_component_count": len(candidates),
        "components_missing_issued_shares": components_missing_issued_shares,
        "issued_shares_evidence_source": (
            "stock_profile.issued_shares"
            if market == "TWSE"
            else "taiwan_issued_shares_daily"
        ),
        "coverage_ratio": coverage_ratio,
        "estimated_total_contribution_points": (
            estimated_total_contribution_points
            if candidates and index_close is not None
            else None
        ),
        "actual_index_change_points": index_change,
        "residual_points": residual_points,
        "residual_pct": residual_pct,
        "reconciliation_status": reconciliation_status,
        "confidence": confidence,
        "component_policy": "regular_four_digit_cash_equities_only",
        "corporate_action_adjustment": "not_applied",
        "positive": ranked(positive),
        "negative": ranked(negative),
    }
    if db is None and allow_provider_io:
        _CONTRIBUTION_CACHE[cache_key] = {
            "expires_at": monotonic() + INDEX_LIST_CACHE_TTL_SECONDS,
            "payload": payload,
        }
    return assess_market_index_contribution_quality(
        payload,
        expected_trade_date=expected_trade_date,
    )


def refresh_market_index_contributions(
    index_id: str,
    limit: int = 20,
    db: Session | None = None,
) -> dict:
    """Explicit compatibility acquisition for contribution presentation."""

    cache_key = f"{index_id.strip().upper()}:{min(limit, 100)}"
    _CONTRIBUTION_CACHE.pop(cache_key, None)
    return get_market_index_contributions(
        index_id=index_id,
        limit=limit,
        db=db,
        allow_provider_io=True,
    )


def _market_index_chart_freshness(
    points: list[dict],
    *,
    timeframe: str,
    now: datetime | None = None,
) -> dict:
    latest_value = points[-1].get("time") if points else None
    if isinstance(latest_value, datetime):
        latest_data_date = latest_value.date()
    else:
        latest_data_date = latest_value if isinstance(latest_value, date) else None

    local_now = now or datetime.now(TAIPEI_TZ)
    expected_data_date = expected_taiwan_index_close_date(now=local_now)
    if latest_data_date is None:
        return {
            "latest_data_date": None,
            "expected_data_date": expected_data_date,
            "freshness_status": "missing",
            "is_current": False,
            "refresh_recommended": True,
        }

    is_current = (
        _index_stat_period_key(latest_data_date, timeframe)
        >= _index_stat_period_key(expected_data_date, timeframe)
    )
    return {
        "latest_data_date": latest_data_date,
        "expected_data_date": expected_data_date,
        "freshness_status": "current" if is_current else "stale",
        "is_current": is_current,
        "refresh_recommended": not is_current,
    }


def _cached_market_index_close_points(
    db: Session,
    *,
    index_id: str,
    timeframe: str,
    bars: int,
) -> list[dict]:
    multiplier = 1 if timeframe == "daily" else 7 if timeframe == "weekly" else 31
    results = read_taiwan_official_index_series(
        db,
        index_id=index_id,
        limit=min(bars * multiplier, MAX_INDEX_BARS),
    )
    grouped: dict[date, list] = defaultdict(list)
    for result in results:
        observation = result.resolved.market_index
        if observation is not None:
            grouped[
                _index_stat_period_key(observation.trade_date, timeframe)
            ].append(observation)

    points: list[dict] = []
    for period_observations in grouped.values():
        latest = period_observations[-1]
        points.append(
            {
                "time": latest.trade_date,
                "open": None,
                "high": None,
                "low": None,
                "close": float(latest.close_value),
                "volume": sum(
                    int(observation.trade_volume.value)
                    for observation in period_observations
                    if observation.trade_volume is not None
                )
                or None,
                "trade_value": sum(
                    int(observation.trade_value)
                    for observation in period_observations
                    if observation.trade_value is not None
                )
                or None,
                "transaction_count": sum(
                    observation.transaction_count
                    for observation in period_observations
                    if observation.transaction_count is not None
                )
                or None,
            }
        )
    return points[-bars:]


def get_market_index_ohlc_chart_data(
    index_id: str,
    timeframe: str = "daily",
    bars: int = 90,
    db: Session | None = None,
) -> dict:
    normalized_index_id = index_id.upper()
    if normalized_index_id not in INDEX_CONFIG_BY_ID:
        supported = ", ".join(sorted(INDEX_CONFIG_BY_ID))
        raise ValueError(f"index_id must be one of: {supported}.")
    if timeframe not in INDEX_TIMEFRAME_INTERVALS:
        raise ValueError("timeframe must be one of: daily, weekly, monthly.")
    if bars <= 0 or bars > MAX_INDEX_BARS:
        raise ValueError(f"bars must be between 1 and {MAX_INDEX_BARS}.")

    interval = {"daily": "1d", "weekly": "1w", "monthly": "1mo"}[timeframe]
    bar_result = (
        TaiwanBarService(db).read_bars(
            instrument_id=normalized_index_id,
            interval=interval,
            limit=bars,
            include_partial=True,
        )
        if db is not None
        else None
    )
    points = [
        {
            "time": item.start_at.astimezone(TAIPEI_TZ).date(),
            "open": float(item.open_price),
            "high": float(item.high_price),
            "low": float(item.low_price),
            "close": float(item.close_price),
            "volume": (
                int(item.volume.value) if item.volume is not None else None
            ),
            "trade_value": (
                int(item.turnover_value)
                if item.turnover_value is not None
                else None
            ),
            "transaction_count": item.trade_count,
            "finalization": item.finalization.value,
        }
        for item in (bar_result.bars if bar_result is not None else ())
    ]
    today = datetime.now(TAIPEI_TZ).date()
    from_date = points[0]["time"] if points else today
    to_date = points[-1]["time"] if points else today
    freshness = _market_index_chart_freshness(points, timeframe=timeframe)
    available_bar_count = len(points)
    missing_session_count = max(bars - available_bar_count, 0)
    coverage_status = (
        "complete"
        if missing_session_count == 0
        else "insufficient_history"
        if available_bar_count > 0
        else "missing"
    )
    bootstrap_recommended = bool(
        timeframe == "daily" and normalized_index_id in {"TAIEX", "TPEX"}
        and coverage_status != "complete"
    )
    coverage_limitations = []
    if coverage_status != "complete":
        coverage_limitations.append("TW_INDEX_HISTORY_INSUFFICIENT")
    if bootstrap_recommended:
        coverage_limitations.append("TW_INDEX_DAILY_BOOTSTRAP_RECOMMENDED")
    payload = {
        "stock_id": normalized_index_id,
        "timeframe": timeframe,
        "bars": bars,
        "requested_bar_count": bars,
        "available_bar_count": available_bar_count,
        "returned_point_count": available_bar_count,
        "earliest_available_trade_date": points[0]["time"] if points else None,
        "latest_available_trade_date": points[-1]["time"] if points else None,
        "expected_minimum_bar_count": bars,
        "missing_session_count": missing_session_count,
        "coverage_status": coverage_status,
        "bootstrap_recommended": bootstrap_recommended,
        "limitations": coverage_limitations,
        "bars_legacy_count": bars,
        "deprecated_fields": ["bars"],
        "lookback_days": max((to_date - from_date).days, 0),
        "from_date": from_date,
        "to_date": to_date,
        "point_count": len(points),
        "points": points,
        "backfill": {
            "status": "recommended" if bootstrap_recommended else "not_requested",
            "reason": "read_path_is_side_effect_free",
            "refresh_route": (
                f"POST /api/market/indices/{normalized_index_id}/ohlc/refresh"
            ),
        },
        "data_quality": (
            coverage_status
            if coverage_status != "complete"
            else bar_result.history.history_status.value
            if bar_result is not None
            else "missing"
        ),
        "warnings": list(
            dict.fromkeys(
                (
                    *(bar_result.limitations if bar_result is not None else ()),
                    *(bar_result.warnings if bar_result is not None else ()),
                    *coverage_limitations,
                )
            )
        ),
        "series_fingerprint": (
            bar_result.identity.series_fingerprint
            if bar_result is not None
            else None
        ),
        "series_revision": (
            bar_result.identity.series_revision if bar_result is not None else None
        ),
        "compatibility_owner": "TaiwanBarService",
        **freshness,
    }
    return payload


def refresh_market_index_ohlc_chart_data(
    index_id: str,
    timeframe: str = "daily",
    bars: int = 90,
    db: Session | None = None,
) -> dict:
    normalized_index_id = index_id.upper()
    if normalized_index_id not in INDEX_CONFIG_BY_ID:
        supported = ", ".join(sorted(INDEX_CONFIG_BY_ID))
        raise ValueError(f"index_id must be one of: {supported}.")
    if timeframe not in INDEX_TIMEFRAME_INTERVALS:
        raise ValueError("timeframe must be one of: daily, weekly, monthly.")
    if bars <= 0 or bars > MAX_INDEX_BARS:
        raise ValueError(f"bars must be between 1 and {MAX_INDEX_BARS}.")
    if db is None:
        raise ValueError("index OHLC refresh requires a database session")

    refresh_status: dict[str, object] = {
        "status": "not_requested",
        "base_interval": "1d",
        "reason": "legacy_index_ohlc_route_is_cache_only",
        "canonical_refresh_owner": (
            "refresh_taiex_official_daily_bar"
            if normalized_index_id == "TAIEX"
            else "tpex_completed_daily_materializer"
        ),
        "limitations": ["LEGACY_INDEX_OHLC_REFRESH_DEPRECATED"],
    }
    payload = get_market_index_ohlc_chart_data(
        normalized_index_id,
        timeframe=timeframe,
        bars=bars,
        db=db,
    )
    payload["backfill"] = refresh_status
    return payload


def _market_index_summary(
    db: Session,
    *,
    force_refresh: bool,
    refresh_daily_stats: bool = False,
) -> dict:
    if not force_refresh:
        memory_payload = _CACHE["payload"]
        memory_payload = memory_payload if isinstance(memory_payload, dict) else None
        shared_payload, shared_cache_error = _load_shared_market_index_summary()
        cached_payload, cache_origin = _newer_summary_payload(
            memory_payload,
            shared_payload,
        )

        if isinstance(cached_payload, dict):
            _CACHE["payload"] = cached_payload
            _CACHE["expires_at"] = monotonic() + _market_index_summary_cache_ttl(
                cached_payload.get("indices") or []
            )
            view = _summary_cache_view(cached_payload, origin=cache_origin)
            if shared_cache_error:
                view["warnings"] = list(
                    dict.fromkeys([*view.get("warnings", []), shared_cache_error])
                )
            return view

        expected_date = expected_taiwan_index_close_date()
        local_indices: list[dict] = []
        local_updated_at: list[datetime] = []

        for config in INDEX_CONFIGS:
            rows = (
                db.query(MarketIndexDailyStat)
                .filter(MarketIndexDailyStat.index_id == str(config["index_id"]))
                .filter(MarketIndexDailyStat.close_value.isnot(None))
                .order_by(MarketIndexDailyStat.trade_date.desc())
                .limit(90)
                .all()
            )
            rows.reverse()
            points: list[dict] = []
            previous_close: float | None = None
            for row in rows:
                point = _market_index_point_from_daily_stat(
                    row,
                    previous_close=previous_close,
                )
                if point is None:
                    continue
                points.append(point)
                previous_close = _as_float(point.get("close"))

            if not rows or not points:
                local_indices.append(
                    _unavailable_index(
                        config,
                        ValueError("No cached index summary is available."),
                    )
                )
                continue

            latest_row = rows[-1]
            latest_point = points[-1]
            close = _as_float(latest_point.get("close"))
            change = _as_float(latest_row.price_change)
            prior_close = close - change if close is not None and change is not None else None
            change_pct = (
                (change / prior_close) * 100
                if change is not None and prior_close not in (None, 0)
                else None
            )
            ma20 = _moving_average([_as_float(point.get("close")) for point in points], 20)
            price_vs_ma20 = (
                ((close - ma20) / ma20) * 100
                if close is not None and ma20 not in (None, 0)
                else None
            )
            breadth = _latest_market_breadth(db=db, market=str(config["market"]))
            if _breadth_trade_date(breadth) != latest_row.trade_date:
                breadth = None

            aware_updated_at = _sqlite_utc_datetime(latest_row.updated_at)
            if aware_updated_at is not None:
                local_updated_at.append(aware_updated_at)
            local_indices.append(
                {
                    "index_id": config["index_id"],
                    "label": config["label"],
                    "short_label": config["short_label"],
                    "market": config["market"],
                    "symbol": config["symbol"],
                    "source": latest_row.source or "market_index_daily_stat",
                    "as_of": aware_updated_at,
                    "time": latest_row.trade_date,
                    "open": latest_point.get("open"),
                    "high": latest_point.get("high"),
                    "low": latest_point.get("low"),
                    "close": close,
                    "previous_close": prior_close,
                    "change": change,
                    "change_pct": change_pct,
                    "volume": latest_row.trade_volume,
                    "estimated_volume": None,
                    "trade_value": latest_row.trade_value,
                    "estimated_trade_value": None,
                    "ma20": ma20,
                    "price_vs_ma20": price_vs_ma20,
                    "point_count": len(points),
                    "points": points,
                    "breadth": breadth,
                    "error_message": None,
                }
            )

        local_payload = {"indices": local_indices}
        stale_index_ids = _stale_market_index_ids(
            local_payload,
            expected_date=expected_date,
        )
        refresh_recommended = bool(stale_index_ids)
        warnings = [shared_cache_error] if shared_cache_error else []
        if refresh_recommended:
            warnings.append(
                "Local index cache is missing or older than the expected Taiwan "
                f"trading date for: {', '.join(stale_index_ids)}."
            )
        return _with_breadth_status_contract({
            "as_of": max(local_updated_at, default=datetime.now(TAIPEI_TZ)),
            "source": "market_index_daily_stat",
            "indices": local_indices,
            "cache_status": "local_cache",
            "refresh_recommended": refresh_recommended,
            "warnings": warnings,
        })

    indices: list[dict] = []
    breadth_target_date = _market_breadth_target_date()

    for config in INDEX_CONFIGS:
        try:
            index_payload = _fetch_yahoo_index(config)
        except Exception as exc:
            observe_provider_fallback(exc, operation="indices.summary_yahoo")
            index_payload = _unavailable_index(config, exc)

        try:
            latest_yahoo_date = index_payload.get("time")
            coverage_start = (
                latest_yahoo_date
                if isinstance(latest_yahoo_date, date)
                else datetime.now(TAIPEI_TZ).date() - timedelta(days=14)
            )
            if refresh_daily_stats:
                _ensure_market_index_daily_stat_coverage(
                    db=db,
                    index_id=str(config["index_id"]),
                    market=str(config["market"]),
                    from_date=coverage_start,
                    to_date=datetime.now(TAIPEI_TZ).date(),
                )
            _apply_latest_official_market_index_stat(
                db=db,
                config=config,
                payload=index_payload,
            )
        except Exception:
            logger.exception(
                "Market index coverage refresh failed index_id=%s market=%s",
                config["index_id"],
                config["market"],
            )
            db.rollback()

        try:
            _apply_latest_official_index_snapshot(
                config=config,
                payload=index_payload,
            )
        except Exception as exc:
            observe_provider_fallback(
                exc,
                operation="indices.official_index_snapshot_overlay",
            )

        index_trade_date = index_payload.get("time")
        index_trade_date = index_trade_date if isinstance(index_trade_date, date) else None
        market_breadth = _resolve_market_breadth(
            db=db,
            market=str(config["market"]),
            target_trade_date=breadth_target_date,
        )
        trade_value = index_payload.get("trade_value")
        if (
            isinstance(market_breadth, dict)
            and _breadth_trade_date(market_breadth) == index_trade_date
            and market_breadth.get("trade_value") is not None
        ):
            trade_value = market_breadth.get("trade_value")
        try:
            official_trade_value = _fetch_recent_index_trade_values(str(config["market"])).get(
                index_payload.get("time")
            )

            if official_trade_value is not None:
                trade_value = official_trade_value
        except Exception as exc:
            observe_provider_fallback(exc, operation="indices.summary_trade_value")

        index_payload["breadth"] = market_breadth
        index_payload["trade_value"] = trade_value
        index_payload["estimated_trade_value"] = _estimate_session_volume(
            volume=trade_value,
            as_of=index_payload.get("as_of"),
        )
        indices.append(index_payload)

    expected_date = expected_taiwan_index_close_date()
    stale_index_ids = _stale_market_index_ids(
        {"indices": indices},
        expected_date=expected_date,
    )
    warnings = (
        [
            "Refreshed index summary is still missing or older than the expected "
            f"Taiwan trading date for: {', '.join(stale_index_ids)}."
        ]
        if stale_index_ids
        else []
    )
    payload = _with_breadth_status_contract({
        "as_of": datetime.now(TAIPEI_TZ),
        "source": "yahoo_finance_chart",
        "indices": indices,
        "cache_status": "live",
        "refresh_recommended": bool(stale_index_ids),
        "warnings": warnings,
    })
    _CACHE["payload"] = payload
    _CACHE["expires_at"] = monotonic() + _market_index_summary_cache_ttl(indices)
    try:
        _persist_shared_market_index_summary(payload)
    except Exception as exc:
        logger.warning("Failed to persist shared market index summary cache: %s", exc)
        payload["warnings"] = [
            *payload["warnings"],
            f"Shared market index summary cache persistence failed: {exc}",
        ]
    return payload


def _attach_completed_data_core_evidence(
    db: Session,
    payload: dict,
    *,
    requested_at: datetime | None = None,
    allow_universe_fallback: bool = True,
    indices_only: bool = False,
) -> dict:
    from app.market.tw_dashboard_data_core import attach_taiwan_dashboard_data_core

    return _with_breadth_status_contract(
        attach_taiwan_dashboard_data_core(
            db,
            payload,
            requested_at=requested_at,
            allow_universe_fallback=allow_universe_fallback,
            indices_only=indices_only,
        )
    )


def _shared_current_market_summary(
    db: Session,
    *,
    requested_at: datetime | None = None,
    allow_universe_fallback: bool = True,
    indices_only: bool = False,
    include_trade_value: bool = False,
) -> dict:
    from app.market.tw_current_market_platform import (
        project_taiwan_current_trade_value,
        project_taiwan_current_breadth,
        project_taiwan_current_index,
        read_taiwan_current_breadth,
        read_taiwan_current_index,
        read_taiwan_breadth_lanes,
        read_taiwan_completed_auction_breadth,
    )

    now = requested_at or datetime.now(TAIPEI_TZ)
    from app.market.calendar_status import build_taiwan_calendar_status

    calendar_status = build_taiwan_calendar_status(now=now)
    items: list[dict] = []
    warnings: list[str] = []
    completed_session_ohlc: dict[str, dict[str, object]] = {}
    for config in INDEX_CONFIGS:
        index_id = str(config["index_id"])
        venue = str(config["market"])
        index_result = read_taiwan_current_index(
            db,
            index_id=index_id,
            requested_at=now,
        )
        current = project_taiwan_current_index(index_result)
        amount = {}
        breadth = {}
        breadth_payload = None
        completed_auctions = []
        breadth_lanes = {}
        if not indices_only or include_trade_value:
            amount = project_taiwan_current_trade_value(read_taiwan_current_index(
                db, index_id=index_id, requested_at=now, require_trade_value=True))
        if not indices_only:
            breadth_result = read_taiwan_current_breadth(
                db,
                venue=venue,
                requested_at=now,
            )
            breadth = project_taiwan_current_breadth(breadth_result)
            completed_auctions = read_taiwan_completed_auction_breadth(
                db, venue=venue, requested_at=now,
            )
            breadth_lanes = read_taiwan_breadth_lanes(db, venue=venue, requested_at=now)
            breadth["latest_completed_auctions"] = completed_auctions
            breadth_lanes["current_registered"] = breadth
            if breadth.get("status") == "missing":
                breadth_payload = None
            else:
                breadth_payload = breadth
            if breadth_lanes["selected_lane"] == "official_daily":
                breadth_payload = (
                    breadth_lanes["official_daily"]
                    if breadth_lanes["status"] == "selected" else None
                )
        close = _as_float(current.get("close"))
        change = _as_float(current.get("change"))
        previous_close = _as_float(current.get("previous_close"))
        change_pct = (
            change / previous_close * 100
            if change is not None and previous_close not in {None, 0}
            else None
        )
        completed_daily: dict[str, object] = {}
        try:
            daily_series = TaiwanBarService(db).read_bars(
                instrument_id=index_id,
                interval="1d",
                limit=2,
                include_partial=False,
                requested_at=now,
            )
            if daily_series.bars:
                daily_bar = daily_series.bars[-1]
                daily_state = daily_series.bar_states[-1]
                previous_daily_bar = (
                    daily_series.bars[-2]
                    if len(daily_series.bars) >= 2
                    else None
                )
                completed_daily = {
                    "completed_daily_close": float(daily_bar.close_price),
                    "completed_daily_trade_date": daily_bar.start_at.astimezone(
                        TAIPEI_TZ
                    ).date(),
                    "completed_daily_event_time": daily_bar.lineage.event_at,
                    "completed_daily_source": daily_bar.lineage.source,
                    "completed_daily_provider": daily_bar.lineage.provider,
                    "completed_daily_authority": daily_bar.lineage.authority.value,
                    "completed_daily_finalization": daily_bar.finalization.value,
                    "completed_daily_official": daily_state.official,
                    "completed_daily_release_status": daily_state.release_status.value,
                    "completed_daily_reconciliation_status": (
                        daily_state.reconciliation_status.value
                    ),
                    "completed_daily_qualified": daily_state.technical_eligible,
                    "completed_daily_previous_close": (
                        float(previous_daily_bar.close_price)
                        if previous_daily_bar is not None
                        else None
                    ),
                    "completed_daily_previous_close_trade_date": (
                        previous_daily_bar.start_at.astimezone(TAIPEI_TZ).date()
                        if previous_daily_bar is not None
                        else None
                    ),
                    "completed_daily_previous_close_source": (
                        previous_daily_bar.lineage.source
                        if previous_daily_bar is not None
                        else None
                    ),
                    "completed_daily_previous_close_provider": (
                        previous_daily_bar.lineage.provider
                        if previous_daily_bar is not None
                        else None
                    ),
                    "completed_daily_previous_close_authority": (
                        previous_daily_bar.lineage.authority.value
                        if previous_daily_bar is not None
                        else None
                    ),
                    "completed_daily_previous_close_finalization": (
                        previous_daily_bar.finalization.value
                        if previous_daily_bar is not None
                        else None
                    ),
                }
                completed_session_ohlc[index_id] = {
                    "trade_date": daily_bar.start_at.astimezone(TAIPEI_TZ)
                    .date()
                    .isoformat(),
                    "open": float(daily_bar.open_price),
                    "high": float(daily_bar.high_price),
                    "low": float(daily_bar.low_price),
                    "close": float(daily_bar.close_price),
                }
        except Exception as exc:
            observe_provider_fallback(
                exc,
                operation="indices.summary_completed_daily_projection",
            )
        item_limitations = [
            *current.get("limitations", []),
            *breadth.get("limitations", []),
        ]
        warnings.extend(str(value) for value in item_limitations if value)
        item = {
                "index_id": index_id,
                "label": config["label"],
                "short_label": config["short_label"],
                "market": venue,
                "symbol": config["symbol"],
                "source": current.get("source") or "unavailable",
                "provider": current.get("provider"),
                "as_of": current.get("as_of"),
                "time": current.get("trade_date"),
                "open": None,
                "high": None,
                "low": None,
                "close": close,
                "previous_close": previous_close,
                "previous_close_trade_date": current.get("previous_close_trade_date"),
                "previous_close_source": current.get("previous_close_source"),
                "previous_close_provider": current.get("previous_close_provider"),
                "previous_close_authority": current.get("previous_close_authority"),
                "previous_close_finalization": current.get("previous_close_finalization"),
                "change": change,
                "change_pct": change_pct,
                "volume": None,
                "estimated_volume": None,
                "trade_value": amount.get("trade_value"),
                "trade_value_observation": amount,
                "estimated_trade_value": None,
                "ma20": None,
                "price_vs_ma20": None,
                "point_count": 0,
                "points": [],
                "breadth": breadth_payload,
                "latest_completed_auctions": completed_auctions,
                "error_message": None if close is not None else "Current canonical cache is missing.",
                "acquisition_policy": "cache_only",
                "current_observation": current,
                "decision_usable": current.get("decision_usable") is True,
                "resolution": current.get("resolved_health"),
                "breadth_lanes": breadth_lanes,
                "current_data_core": {
                    "index": current,
                    "trade_value": amount,
                    "breadth": breadth,
                },
                **completed_daily,
            }
        items.append(item)
    payload = _attach_completed_data_core_evidence(
        db,
        {
            "as_of": now,
            "source": "shared_market_data_core",
            "indices": items,
            "cache_status": "canonical_cache",
            "refresh_recommended": any(item.get("close") is None for item in items),
            "warnings": list(dict.fromkeys(warnings)),
            "acquisition_policy": "cache_only",
        },
        requested_at=now,
        allow_universe_fallback=allow_universe_fallback, indices_only=indices_only,
    )
    resolved_items: list[dict] = []
    for raw_item in payload.get("indices") or []:
        item = dict(raw_item)
        index_id = str(item.get("index_id") or "").strip().upper()
        try:
            intraday = project_taiwan_index_intraday_bars(
                read_taiwan_index_intraday_bars(
                    db,
                    index_id=index_id,
                    requested_at=now,
                )
            )
        except Exception as exc:
            observe_provider_fallback(
                exc,
                operation="indices.summary_canonical_intraday_resolution",
            )
            intraday = None
        resolution = resolve_taiwan_index_truth(
            intraday=intraday,
            index_snapshot=item,
            calendar_status=calendar_status,
            index_id=index_id,
            acquisition_policy="cache_only",
        ).model_dump(mode="json")
        selected = resolution.get("current_observation")
        if isinstance(selected, dict):
            selected_close = _as_float(selected.get("value"))
            selected_trade_date = str(selected.get("trade_date") or "")
            selected_ohlc: dict[str, object] | None = None
            selected_candidate = resolution.get("selected_candidate")
            if selected_candidate in {"completed_daily_bar", "official_close"}:
                candidate_ohlc = completed_session_ohlc.get(index_id)
                if (
                    candidate_ohlc is not None
                    and candidate_ohlc.get("trade_date") == selected_trade_date
                    and selected_close is not None
                    and _as_float(candidate_ohlc.get("close")) == selected_close
                ):
                    selected_ohlc = candidate_ohlc
            elif selected_candidate == "intraday_last_trade" and isinstance(
                intraday, dict
            ):
                session_bars = [
                    bar
                    for bar in intraday.get("bars", [])
                    if isinstance(bar, dict)
                    and str(bar.get("start_at") or "").startswith(selected_trade_date)
                ]
                if session_bars and selected_close is not None:
                    intraday_close = _as_float(session_bars[-1].get("close_price"))
                    if intraday_close == selected_close:
                        opens = [_as_float(bar.get("open_price")) for bar in session_bars]
                        highs = [_as_float(bar.get("high_price")) for bar in session_bars]
                        lows = [_as_float(bar.get("low_price")) for bar in session_bars]
                        if all(value is not None for value in (*opens, *highs, *lows)):
                            selected_ohlc = {
                                "open": opens[0],
                                "high": max(value for value in highs if value is not None),
                                "low": min(value for value in lows if value is not None),
                                "close": selected_close,
                            }
            item["open"] = selected_ohlc.get("open") if selected_ohlc else None
            item["high"] = selected_ohlc.get("high") if selected_ohlc else None
            item["low"] = selected_ohlc.get("low") if selected_ohlc else None
            item["close"] = selected_close
            item["previous_close"] = resolution.get("selected_previous_close")
            item["previous_close_trade_date"] = resolution.get(
                "selected_previous_close_trade_date"
            )
            item["previous_close_source"] = resolution.get(
                "selected_previous_close_source"
            )
            item["previous_close_provider"] = resolution.get(
                "selected_previous_close_provider"
            )
            item["previous_close_authority"] = resolution.get(
                "selected_previous_close_authority"
            )
            item["previous_close_finalization"] = resolution.get(
                "selected_previous_close_finalization"
            )
            item["previous_close_status"] = resolution.get(
                "selected_previous_close_status"
            )
            item["change"] = resolution.get("selected_change")
            item["change_pct"] = resolution.get("selected_change_pct")
            item["time"] = selected.get("trade_date")
            item["source"] = selected.get("source") or item["source"]
            item["as_of"] = selected.get("observed_at") or item["as_of"]
        else:
            item["open"] = None
            item["high"] = None
            item["low"] = None
            item["close"] = None
            item["previous_close"] = None
            item["previous_close_trade_date"] = None
            item["previous_close_source"] = None
            item["previous_close_provider"] = None
            item["previous_close_authority"] = None
            item["previous_close_finalization"] = None
            item["previous_close_status"] = "missing"
            item["change"] = None
            item["change_pct"] = None
        item["current_observation"] = selected
        item["official_close"] = {
            "status": resolution["official_close_status"],
            "value": resolution["official_close_price"],
            "trade_date": resolution["official_close_trade_date"],
            "source": resolution["official_close_source"],
        }
        item["decision_usable"] = resolution["decision_usable"]
        item["resolution"] = resolution
        item["resolution_version"] = resolution["resolution_version"]
        item["resolution_id"] = resolution["resolution_id"]
        resolved_items.append(item)
    return {
        **payload,
        "resolution_version": TAIWAN_INDEX_RESOLUTION_VERSION,
        "indices": resolved_items,
    }


def get_market_index_summary(
    db: Session,
    force_refresh: bool = False,
    *,
    requested_at: datetime | None = None,
    allow_universe_fallback: bool = True,
    indices_only: bool = False,
    include_trade_value: bool = False,
) -> dict:
    if force_refresh:
        logger.warning(
            "Deprecated force_refresh on GET market index summary was ignored; use the explicit POST refresh route."
        )
    from app.market.exchange_calendar_cache import exchange_calendar_read_scope
    from app.market.tw_current_market_repository import summary_read_scope
    with exchange_calendar_read_scope(), summary_read_scope():
        return _shared_current_market_summary(db, requested_at=requested_at,
                                              allow_universe_fallback=allow_universe_fallback, indices_only=indices_only,
                                              include_trade_value=include_trade_value)


def refresh_market_index_summary(
    db: Session,
    *,
    refresh_daily_stats: bool = False,
) -> dict:
    return _refresh_current_market_summary(
        db,
        refresh_indices=True,
        refresh_breadth=True,
        refresh_daily_stats=refresh_daily_stats,
    )


def refresh_current_market_index_snapshots(db: Session) -> dict:
    """Refresh current indices without triggering full-universe breadth I/O."""

    return _refresh_current_market_summary(
        db,
        refresh_indices=True,
        refresh_breadth=False,
        refresh_daily_stats=False,
    )


def refresh_current_market_breadth_snapshots(db: Session, *, venue: str | None = None) -> dict:
    """Refresh full-universe breadth on its independent bounded cadence."""

    return _refresh_current_market_summary(
        db,
        refresh_indices=False,
        refresh_breadth=True,
        refresh_daily_stats=False,
        breadth_venue=venue,
    )


@contextmanager
def current_market_summary_phase(db: Session, phase: str):
    """Record only the current scheduler invocation's local diagnostic clock."""
    trace = db.info.get("tw_summary_phase_timing")
    if not isinstance(trace, dict):
        yield
        return
    previous = trace.get("phase")
    trace["phase"] = phase
    started = monotonic()
    status = "success"
    try:
        yield
    except BaseException:
        status = "error"
        trace["status"] = "error"
        trace.setdefault("failed_phase", phase)
        raise
    finally:
        row = trace["phases"].setdefault(phase, {"wall_ms": 0.0, "calls": 0, "status": "success"})
        row["wall_ms"] = round(row["wall_ms"] + (monotonic() - started) * 1000, 3)
        row["calls"] += 1
        if status == "error":
            row["status"] = status
        trace["phase"] = previous


def _timed_current_acquisition(db: Session, port, method: str, phase: str):
    if not isinstance(db.info.get("tw_summary_phase_timing"), dict):
        return port

    def acquire(*args, **kwargs):
        with current_market_summary_phase(db, phase):
            acquired = getattr(port, method)(*args, **kwargs)
            counts = db.info["tw_summary_phase_timing"]["counts"].setdefault(
                phase, {"receipts": 0, "observations": 0, "external_calls": 0, "statuses": {}})
            counts["receipts"] += len(acquired.receipts)
            counts["observations"] += len(acquired.observations)
            if acquired.summary.external_calls is None or counts["external_calls"] is None:
                counts["external_calls"] = None
            else:
                counts["external_calls"] += acquired.summary.external_calls
            status = acquired.summary.status.value
            counts["statuses"][status] = counts["statuses"].get(status, 0) + 1
            if method == "acquire_market_breadth_observations":
                counts["venue_evidence"] = [
                    {"venue": obs.venue, "universe": obs.universe_count,
                     "received": diag.received_count, "complete": diag.acquisition_complete,
                     "attempt_status": diag.latest_attempt_status, "skipped_batches": diag.skipped_batch_count,
                     "receipt_evidence_id": diag.receipt_evidence_id}
                    for obs in acquired.observations if (diag := obs.acquisition_diagnostics) is not None
                ]
            return acquired

    return SimpleNamespace(**{method: acquire})


class _SummaryPersistencePort:
    """The existing summary mutex protects only the original owner's callback."""

    def __init__(self, db: Session):
        from app.market.tw_current_market_transaction import TaiwanCurrentMarketTransaction
        self._db = db
        self._owner = TaiwanCurrentMarketTransaction(db)

    def _persist(self, method, requirement, acquisition):
        with ExitStack() as stack:
            with current_market_summary_phase(self._db, "summary_mutex_wait"):
                stack.enter_context(_SUMMARY_REFRESH_LOCK)
            with current_market_summary_phase(self._db, "canonical_persistence_callback"):
                return getattr(self._owner, method)(requirement, acquisition)

    def persist_market_index_acquisition(self, requirement, acquisition):
        return self._persist("persist_market_index_acquisition", requirement, acquisition)

    def persist_market_breadth_acquisition(self, requirement, acquisition):
        return self._persist("persist_market_breadth_acquisition", requirement, acquisition)


def _refresh_current_market_summary(
    db: Session,
    *,
    refresh_indices: bool,
    refresh_breadth: bool,
    refresh_daily_stats: bool,
    breadth_venue: str | None = None,
) -> dict:
    from app.market.tw_current_market_operations import (
        build_current_market_executors,
    )
    from app.market.tw_current_market_platform import (
        refresh_taiwan_current_breadth,
        refresh_taiwan_current_index,
    )

    transaction_port = _SummaryPersistencePort(db)
    now = datetime.now(TAIPEI_TZ)
    with current_market_summary_phase(db, "executor_build"):
        index_acquisition, breadth_acquisition = build_current_market_executors(
            db,
            clock=lambda: datetime.now(TAIPEI_TZ),
            **({"breadth_interval_seconds": int(settings.scheduler_taiwan_market_breadth_interval_seconds)}
               if breadth_venue is not None else {}),
        )
    refresh_limitations: list[str] = []
    for config in INDEX_CONFIGS:
        if refresh_indices:
            with current_market_summary_phase(db, f"index_refresh_{config['index_id']}"):
                index_result = refresh_taiwan_current_index(
                    db,
                    index_id=str(config["index_id"]),
                    requested_at=now,
                    acquisition=_timed_current_acquisition(db, index_acquisition,
                        "acquire_market_index_observations", f"index_acquisition_{config['index_id']}"),
                    require_trade_value=True,
                    transaction_port=transaction_port,
                    completion_clock=lambda: datetime.now(TAIPEI_TZ),
                )
            refresh_limitations.extend(index_result.limitations)
        if refresh_breadth and (breadth_venue is None or config["market"] == breadth_venue):
            with current_market_summary_phase(db, f"breadth_refresh_{config['market']}"):
                breadth_result = refresh_taiwan_current_breadth(
                    db,
                    venue=str(config["market"]),
                    transaction_port=transaction_port,
                    requested_at=now,
                    acquisition=_timed_current_acquisition(db, breadth_acquisition,
                        "acquire_market_breadth_observations", f"breadth_acquisition_{config['market']}"),
                    completion_clock=lambda: datetime.now(TAIPEI_TZ),
                )
            refresh_limitations.extend(breadth_result.limitations)
    with current_market_summary_phase(db, "current_summary_reread"):
        payload = _shared_current_market_summary(db, requested_at=datetime.now(TAIPEI_TZ))
    payload["acquisition_policy"] = "prefer_live"
    payload["cache_status"] = (
        "canonical_refresh"
        if refresh_indices and refresh_breadth
        else "canonical_index_refresh"
        if refresh_indices
        else "canonical_breadth_refresh"
    )
    payload["warnings"] = list(
        dict.fromkeys(
            [
                *payload.get("warnings", []),
                *refresh_limitations,
                *(
                    ["DAILY_STATS_REFRESH_REQUIRES_DEDICATED_ROUTE"]
                    if refresh_daily_stats
                    else []
                ),
            ]
        )
    )
    return payload


def refresh_market_index_daily_stats(
    db: Session,
    *,
    index_id: str,
    from_date: date,
    to_date: date,
) -> dict:
    normalized_index_id = index_id.upper()
    config = INDEX_CONFIG_BY_ID.get(normalized_index_id)
    if config is None:
        supported = ", ".join(sorted(INDEX_CONFIG_BY_ID))
        raise ValueError(f"index_id must be one of: {supported}.")
    if from_date > to_date:
        raise ValueError("from_date must be on or before to_date.")
    result = ensure_market_index_daily_stat_coverage(
        db=db,
        index_id=normalized_index_id,
        market=str(config["market"]),
        from_date=from_date,
        to_date=to_date,
    )
    if result is not None:
        return result
    return {
        "status": "no_changes",
        "index_id": normalized_index_id,
        "market": str(config["market"]),
        "source": None,
        "requested_month_count": len(
            _month_starts_between(from_date=from_date, to_date=to_date)
        ),
        "fetched_month_count": 0,
        "skipped_existing_month_count": len(
            _month_starts_between(from_date=from_date, to_date=to_date)
        ),
        "inserted_count": 0,
        "updated_count": 0,
        "skipped_platform_owned_count": 0,
        "errors": [],
        "message": "Index daily stats are already current for the requested range.",
    }
