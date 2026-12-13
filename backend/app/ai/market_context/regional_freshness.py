from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Callable

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.jp_market.daily_projection import read_daily_rows, read_overview_rows
from app.ai.evidence_passport import build_evidence_passport, database_source_name
from app.ai.market_payload_contract import slot_envelope
from app.db.models import (
    CryptoDerivativesMetric,
    CryptoMarketCapSnapshot,
    CryptoOhlcvBar,
    CryptoOrderBookSnapshot,
    CryptoTickerSnapshot,
    JPCompanyFundamental,
    JPDailyPrice,
    JPInvestorType,
    JPMarginInterest,
    JPStockMaster,
    KRCompanyFundamental,
    KRDailyPrice,
    KRInvestorTradeDaily,
    KRStockMaster,
    USCompanyProfile,
    USSecCompanyFact,
    USShortVolumeDaily,
    USStockMaster,
)
from app.jp_market.trading_calendar import expected_jp_daily_price_date
from app.kr_market.trading_calendar import expected_kr_daily_price_date
from app.market.calendar_status import expected_us_trade_date
from app.us_market.daily_ohlcv_platform import USDailyOhlcvPlatform
from app.us_market.full_market_eod import US_FULL_MARKET_EOD_LIFECYCLE


SUPPORTED_REGIONAL_FRESHNESS_MARKETS = {"US", "JP", "KR", "CRYPTO"}


@dataclass(frozen=True)
class RegionalTableSpec:
    name: str
    model: Any
    latest_column: Any
    symbol_column: Any | None = None
    expected_date: Callable[[datetime], date | None] | None = None


def _json_value(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def _us_expected(now: datetime) -> date | None:
    return expected_us_trade_date("us_daily_price", now=now)


def _jp_expected(now: datetime) -> date | None:
    return expected_jp_daily_price_date(now=now)


def _kr_expected(now: datetime) -> date | None:
    return expected_kr_daily_price_date(now=now)


REGIONAL_TABLE_SPECS: dict[str, tuple[RegionalTableSpec, ...]] = {
    "US": (
        RegionalTableSpec("us_stock_master", USStockMaster, USStockMaster.last_seen_at, USStockMaster.symbol),
        RegionalTableSpec("us_daily_price", None, None, None, _us_expected),
        RegionalTableSpec("us_company_profile", USCompanyProfile, USCompanyProfile.fetched_at, USCompanyProfile.symbol),
        RegionalTableSpec("us_sec_company_fact", USSecCompanyFact, USSecCompanyFact.filed_date, USSecCompanyFact.symbol),
        RegionalTableSpec("us_corporate_action", None, None, None, _us_expected),
        RegionalTableSpec("us_short_volume_daily", USShortVolumeDaily, USShortVolumeDaily.trade_date, USShortVolumeDaily.symbol, _us_expected),
    ),
    "JP": (
        RegionalTableSpec("jp_stock_master", JPStockMaster, JPStockMaster.last_seen_at, JPStockMaster.symbol),
        RegionalTableSpec("jp_daily_price", JPDailyPrice, JPDailyPrice.trade_date, JPDailyPrice.symbol, _jp_expected),
        RegionalTableSpec("jp_company_fundamental", JPCompanyFundamental, JPCompanyFundamental.disclosed_date, JPCompanyFundamental.symbol),
        RegionalTableSpec("jp_margin_interest", JPMarginInterest, JPMarginInterest.report_date, JPMarginInterest.symbol),
        RegionalTableSpec("jp_investor_type", JPInvestorType, JPInvestorType.published_date),
    ),
    "KR": (
        RegionalTableSpec("kr_stock_master", KRStockMaster, KRStockMaster.last_seen_at, KRStockMaster.symbol),
        RegionalTableSpec("kr_daily_price", KRDailyPrice, KRDailyPrice.trade_date, KRDailyPrice.symbol, _kr_expected),
        RegionalTableSpec("kr_company_fundamental", KRCompanyFundamental, KRCompanyFundamental.disclosed_date, KRCompanyFundamental.symbol),
        RegionalTableSpec("kr_investor_trade_daily", KRInvestorTradeDaily, KRInvestorTradeDaily.trade_date, KRInvestorTradeDaily.symbol, _kr_expected),
    ),
    "CRYPTO": (
        RegionalTableSpec("crypto_ticker_snapshot", CryptoTickerSnapshot, CryptoTickerSnapshot.event_time, CryptoTickerSnapshot.symbol),
        RegionalTableSpec("crypto_order_book_snapshot", CryptoOrderBookSnapshot, CryptoOrderBookSnapshot.event_time, CryptoOrderBookSnapshot.symbol),
        RegionalTableSpec("crypto_ohlcv_bar", CryptoOhlcvBar, CryptoOhlcvBar.bar_time, CryptoOhlcvBar.symbol),
        RegionalTableSpec("crypto_derivatives_metric", CryptoDerivativesMetric, CryptoDerivativesMetric.event_time, CryptoDerivativesMetric.symbol),
        RegionalTableSpec("crypto_market_cap_snapshot", CryptoMarketCapSnapshot, CryptoMarketCapSnapshot.last_updated, CryptoMarketCapSnapshot.symbol),
    ),
}


def _table_state(
    db: Session,
    *,
    spec: RegionalTableSpec,
    symbol: str | None,
    checked_at: datetime,
    us_coverage=None,
) -> dict[str, Any]:
    if spec.name == "us_corporate_action":
        from app.us_market.corporate_action_history import read_market_action_interval, read_research_action_interval
        expected = _us_expected(checked_at)
        if expected is None:
            return {"expected": None, "latest": None, "row_count": 0,
                    "availability": "missing", "freshness": "unknown"}
        if symbol:
            proof = read_research_action_interval(db, symbol=symbol, end=expected, cutoff=checked_at)
        else:
            proof = read_market_action_interval(db, coverage=us_coverage, cutoff=checked_at)
        usable = proof["facts_usable"]
        observed = proof["coverage_status"] == "partial"
        return {
            "expected": expected.isoformat(), "latest": proof["coverage_end"] if usable else None,
            "row_count": proof["total_count"], "availability": "available" if usable else
            "partial" if observed else "missing",
            "freshness": "current" if usable else "unknown" if observed else "missing",
            **{key: proof[key] for key in ("coverage_start", "coverage_end", "coverage_status", "source_scope",
               "as_of", "checkpoint_id", "raw_result_ids", "empty_result_is_valid", "listing_status",
               "expected_symbols", "covered_symbols", "observed_event_count", "warnings") if key in proof},
        }
    if spec.name == "jp_daily_price" and settings.jp_canonical_daily_mode == "on":
        expected = _jp_expected(checked_at)
        if symbol:
            rows = read_daily_rows(db, symbol=symbol, limit=90, requested_at=checked_at)
            latest = rows[0].trade_date if rows else None
            count = len(rows)
            current = bool(rows and latest == expected and rows[0].research_usable)
        else:
            snapshot = read_overview_rows(db, expected_trade_date=expected, requested_at=checked_at)
            latest = max((rows[0]["trade_date"] for rows in snapshot.values()), default=None)
            count = len(snapshot)
            # A snapshot of observed symbols cannot establish full-universe coverage.
            current = False
        return {"latest": _json_value(latest), "row_count": count,
                "availability": "available" if count else "missing",
                "freshness": "missing" if not count else "unknown" if not symbol else "current" if current else "stale",
                "expected": _json_value(expected)}
    if spec.name == "us_daily_price":
        expected = _us_expected(checked_at)
        if expected is None:
            return {
                "latest": None,
                "row_count": 0,
                "availability": "missing",
                "freshness": "missing",
                "expected": None,
            }
        if symbol:
            try:
                result = USDailyOhlcvPlatform(db).read(
                    symbol=symbol,
                    bars=90,
                    now=checked_at,
                    to_date=expected,
                )
            except (LookupError, ValueError):
                latest = None
                row_count = 0
                current = False
            else:
                latest = result.projection.get("latest_trade_date")
                row_count = len(result.result.resolved.bars)
                current = result.postcondition_satisfied
        else:
            coverage = us_coverage
            latest = coverage.latest_data_date
            row_count = len(coverage.current_symbols)
            current = bool(coverage.members) and not (
                coverage.partial_symbols
                or coverage.stale_symbols
                or coverage.missing_symbols
            )
        availability = "available" if latest is not None and row_count > 0 else "missing"
        return {
            "latest": _json_value(latest),
            "row_count": row_count,
            "availability": availability,
            "freshness": (
                "missing" if availability == "missing" else "current" if current else "stale"
            ),
            "expected": _json_value(expected),
        }
    # All registered tables have non-null primary keys. COUNT(*) preserves
    # exact cardinality and allows an index-only scan of the date column.
    query = db.query(func.max(spec.latest_column), func.count()).select_from(spec.model)
    if symbol and spec.symbol_column is not None:
        query = query.filter(spec.symbol_column == symbol)
    latest, row_count = query.one()
    count = int(row_count or 0)
    availability = "available" if latest is not None and count > 0 else "missing"
    expected = spec.expected_date(checked_at) if spec.expected_date is not None else None
    if availability == "missing":
        freshness = "missing"
    elif expected is None:
        freshness = "unknown"
    elif isinstance(latest, date) and latest >= expected:
        freshness = "current"
    else:
        freshness = "stale"
    return {
        "latest": _json_value(latest),
        "row_count": count,
        "availability": availability,
        "freshness": freshness,
        "expected": _json_value(expected),
    }


def read_regional_data_freshness(
    db: Session,
    *,
    market: str,
    symbol: str | None = None,
    now: Callable[[], datetime],
) -> dict[str, Any]:
    normalized_market = str(market or "").strip().upper()
    if normalized_market not in SUPPORTED_REGIONAL_FRESHNESS_MARKETS:
        raise ValueError(f"Unsupported data freshness market: {market}")
    normalized_symbol = str(symbol or "").strip().upper() or None
    checked_at = now()
    us_coverage = None
    if normalized_market == "US" and not normalized_symbol and (day := _us_expected(checked_at)):
        us_coverage = US_FULL_MARKET_EOD_LIFECYCLE.compute_coverage(
            db, expected_trade_date=day, available_at=checked_at,
        )
    tables = {
        spec.name: _table_state(
            db,
            spec=spec,
            symbol=normalized_symbol,
            checked_at=checked_at,
            us_coverage=us_coverage,
        )
        for spec in REGIONAL_TABLE_SPECS[normalized_market]
    }
    missing = [name for name, info in tables.items() if info["availability"] == "missing"]
    stale = [name for name, info in tables.items() if info["freshness"] == "stale"]
    unknown = [name for name, info in tables.items() if info["freshness"] == "unknown"]
    overall_freshness = (
        "missing"
        if missing
        else "stale"
        if stale
        else "unknown"
        if unknown
        else "current"
    )
    warnings: list[str] = []
    if stale:
        warnings.append(f"Stale {normalized_market} local datasets: {', '.join(stale)}.")
    if unknown:
        warnings.append(
            f"Freshness or coverage is unverified for {normalized_market}: {', '.join(unknown)}."
        )
    slot_status = {
        "current": "ready",
        "stale": "stale",
        "unknown": "partial",
        "missing": "missing",
    }
    slots = {
        name: slot_envelope(
            status=slot_status[info["freshness"]],
            capability=f"local_table_{name}",
            payload_ref=f"tables.{name}",
            payload_level="compact",
            as_of=info["latest"],
            missing=[name] if info["availability"] == "missing" else None,
            warnings=(
                [f"availability={info['availability']}; freshness={info['freshness']}"]
                if info["freshness"] != "current"
                else None
            ),
        )
        for name, info in tables.items()
    }
    target = {
        "type": "data_freshness",
        "id": normalized_symbol,
        "label": f"{normalized_market} data freshness",
        "market": normalized_market,
    }
    compact = {
        "kind": "data_freshness_compact_evidence",
        "version": "market_compact_evidence.v1",
        "payload_level": "compact",
        "target": target,
        "status": overall_freshness,
        "tables": tables,
        "freshness_by_domain": {
            name: info["freshness"]
            for name, info in tables.items()
        },
        "slots": slots,
    }
    as_of_values = [str(info["latest"]) for info in tables.values() if info["latest"]]
    envelope = {
        "kind": "data_freshness",
        "generated_at": checked_at,
        "as_of": max(as_of_values) if as_of_values else None,
        "scope": {"market": normalized_market, "symbol": normalized_symbol},
        "data": {
            "status": overall_freshness,
            "tables": tables,
            "compact": compact,
            "slots": slots,
        },
        "missing": missing,
        "warnings": warnings,
        "source_refs": [
            {"type": "database", "name": database_source_name(db.get_bind().dialect.name), "market": normalized_market}
        ],
    }
    envelope["evidence_passport"] = build_evidence_passport(
        kind="data_freshness",
        as_of=envelope["as_of"],
        source_refs=envelope["source_refs"],
        missing=missing,
        warnings=warnings,
        freshness={
            "status": overall_freshness,
            "is_current": False if stale else True if not missing and not unknown else None,
            "missing": missing,
            "warnings": warnings,
        },
    )
    return envelope


__all__ = [
    "SUPPORTED_REGIONAL_FRESHNESS_MARKETS",
    "read_regional_data_freshness",
]
