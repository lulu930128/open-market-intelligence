"""Daily research series for the registered spot assets, without acquisitions."""
from datetime import date, datetime, timedelta, timezone

from app.crypto_market.assets import list_crypto_assets
from app.crypto_market.contract import SPOT, daily_coverage, daily_open, research_instrument
from app.crypto_market.service import list_latest_crypto_ohlcv_bars


DAILY_DEPTH = 22


def _utc(stamp):
    return stamp.astimezone(timezone.utc) if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def read_daily(db, now: datetime) -> list[dict]:
    """One series per registry entry. Never splice quotes, providers or perpetuals."""
    now = _utc(now)
    result = []
    for asset in list_crypto_assets():
        instrument = research_instrument(asset.asset, resource="ohlcv", instrument_type=SPOT)
        row = dict(symbol=asset.asset, name=asset.name, current_ticker=asset.current_ticker or asset.asset,
                   provider=None, pair=None, provider_symbol=None, unit=None, bars=[], status="missing",
                   expected=now.date() - timedelta(days=1))
        result.append(row)
        if not instrument:
            continue
        row.update(provider=instrument.provider, pair=instrument.symbol,
                   provider_symbol=instrument.provider_symbol, unit=instrument.quote_asset)
        if daily_open(instrument.provider, now).hour != 0:
            # A provider-local midnight candle cannot represent a UTC day.
            continue
        bars = list_latest_crypto_ohlcv_bars(
            db, provider=instrument.provider, symbols=[instrument.symbol], instrument_type=SPOT,
            interval="1d", limit=DAILY_DEPTH, closed_only=True, as_of=now,
        )
        qualified = []
        for bar in bars:
            if (bar.base_asset != asset.asset or bar.quote_asset != instrument.quote_asset
                    or _utc(bar.fetched_at) > now):
                continue
            expected_symbol = instrument.provider_symbol
            if instrument.provider_symbol_since and _utc(bar.bar_time) < instrument.provider_symbol_since:
                expected_symbol = instrument.previous_provider_symbol
            if bar.provider_symbol == expected_symbol:
                qualified.append(bar)
        coverage = daily_coverage(instrument.provider, qualified, limit=DAILY_DEPTH, as_of=now)
        row.update(expected=date.fromisoformat(coverage["expected_data_date"]),
                   bars=[(_utc(b.bar_time).date(), b.close_price) for b in qualified])
        if qualified:
            row["status"] = ("stale" if not coverage["current"] else
                             "partial" if coverage["missing_bars"] else "current")
    return result
