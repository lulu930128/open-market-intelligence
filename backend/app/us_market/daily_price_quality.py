"""Review and repair US daily price quality through the existing price store."""
from __future__ import annotations

import time

from app.db.models import USDailyPrice
from app.us_market.daily_ohlcv_platform import refresh_us_daily_ohlcv
from app.us_market.price_store import _us_daily_price_sample
from app.us_market.sources import normalize_us_symbol
from app.us_market.watchlist_workflows import ProgressCallback
from sqlalchemy.orm import Session


def repair_us_daily_price_quality(
    db: Session,
    *,
    symbol: str | None = None,
    dry_run: bool = True,
    limit: int = 1000,
    refresh: bool = False,
    outputsize: str = "compact",
    adjusted: bool = False,
    sleep_seconds: float = 0.0,
    progress_callback: ProgressCallback | None = None,
) -> dict:
    if limit <= 0:
        raise ValueError("limit must be greater than 0.")

    if outputsize not in {"compact", "full"}:
        raise ValueError("outputsize must be one of: compact, full.")

    normalized_symbol = normalize_us_symbol(symbol) if symbol else None
    query = (
        db.query(USDailyPrice)
        .filter(USDailyPrice.provider == "yahoo_chart")
        .filter(USDailyPrice.source_url.ilike("%range=max%"))
    )

    if normalized_symbol is not None:
        query = query.filter(USDailyPrice.symbol == normalized_symbol)

    total_dirty_count = query.count()
    candidates = (
        query.order_by(
            USDailyPrice.symbol.asc(),
            USDailyPrice.trade_date.asc(),
            USDailyPrice.id.asc(),
        )
        .limit(limit)
        .all()
    )
    affected_symbols = sorted({row.symbol for row in candidates})
    sample_rows = [_us_daily_price_sample(row) for row in candidates[:25]]
    deleted_count = 0
    refresh_results: list[dict] = []
    errors: list[dict] = []

    if candidates and not dry_run:
        for row in candidates:
            db.delete(row)

        db.commit()
        deleted_count = len(candidates)

    if refresh and not dry_run and affected_symbols:
        total = len(affected_symbols)

        if progress_callback is not None:
            progress_callback(0, total, "Repairing US daily price quality.")

        for index, affected_symbol in enumerate(affected_symbols, start=1):
            try:
                result = refresh_us_daily_ohlcv(
                    db=db,
                    symbol=affected_symbol,
                    outputsize=outputsize,
                    adjusted=adjusted,
                )
                refresh_results.append(result)
            except Exception as exc:
                db.rollback()
                errors.append(
                    {
                        "symbol": affected_symbol,
                        "message": str(exc),
                    }
                )

            if progress_callback is not None:
                progress_callback(index, total, f"Repaired {index}/{total} US symbols.")

            if index < total and sleep_seconds > 0:
                time.sleep(sleep_seconds)

    if total_dirty_count == 0:
        status_value = "empty"
    elif dry_run:
        status_value = "dry_run"
    elif errors and deleted_count == 0:
        status_value = "error"
    elif errors:
        status_value = "partial_success"
    else:
        status_value = "success"

    if dry_run:
        message = "US daily price quality repair dry-run completed."
    elif deleted_count:
        message = "US daily price quality repair completed."
    else:
        message = "No matching US daily price rows required repair."

    remaining_dirty_count = (
        total_dirty_count
        if dry_run
        else max(total_dirty_count - deleted_count, 0)
    )

    return {
        "status": status_value,
        "dry_run": dry_run,
        "symbol": normalized_symbol,
        "provider": "yahoo_chart",
        "limit": limit,
        "total_dirty_count": total_dirty_count,
        "candidate_count": len(candidates),
        "remaining_dirty_count": remaining_dirty_count,
        "affected_symbol_count": len(affected_symbols),
        "deleted_count": deleted_count,
        "refreshed_symbol_count": len(refresh_results),
        "refresh_error_count": len(errors),
        "affected_symbols": affected_symbols,
        "sample_rows": sample_rows,
        "refresh_results": refresh_results,
        "errors": errors,
        "message": message,
    }
