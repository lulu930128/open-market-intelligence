"""Explicitly compare one dated candidate read under one read-only PostgreSQL snapshot."""

from datetime import datetime, time, timezone
from hashlib import sha256
import json
import os
from time import perf_counter
from zoneinfo import ZoneInfo

from fastapi.encoders import jsonable_encoder
from sqlalchemy import text

from app.config import settings
from app.db.market_history import _catalog, historical_request, history_reader_preparation
from app.db.session import database_binding_metadata
from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository
from app.market.intraday_repository import TaiwanIntradayBarRepository
from app.market.tw_intraday_platform import build_taiwan_intraday_requirement
from app.market_data.candidate_repository import DailyBarCandidateQuery
from app.market_data.contracts import InstrumentKey, InstrumentType, Market
from app.market_data.policies import RealtimePolicy
from app.us_market.daily_market_state import resolve_us_instrument_identity
from app.us_market.daily_price_repository import USDailyBarRepository
from app.us_market.intraday_platform import USIntradayMarketPlatform
from app.us_market.intraday_repository import USIntradayBarRepository


def inspect_history(db, *, region, symbol, day, interval, venue):
    now = datetime.now(timezone.utc)
    zone = ZoneInfo("Asia/Taipei" if region == "TW" else "America/New_York")
    report = {
        "pid": os.getpid(),
        "enabled": settings.market_history_cold_enabled,
        "reader_preparation": history_reader_preparation(),
        "configured_root": str(settings.omi_cold_storage_root)
        if settings.omi_cold_storage_root
        else None,
        "binding": database_binding_metadata(),
        "at": now.isoformat(),
        "region": region,
        "symbol": symbol,
        "day": day,
        "interval": interval,
        "manifest": None,
    }
    if db.get_bind().dialect.name != "postgresql" or day >= now.astimezone(zone).date():
        raise ValueError(
            "One historical local date and a published PostgreSQL database are required"
        )
    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    if report["enabled"] and report["reader_preparation"] != "unavailable":
        try:
            catalog = _catalog(settings.cold_category_path("history"))
            report["manifest"] = {
                k: catalog[k]
                for k in ("run_id", "contract", "publication", "as_of", "status")
            }
        except (OSError, KeyError, TypeError, ValueError):
            report["manifest_status"] = "unavailable"
    if region == "US":
        identity = resolve_us_instrument_identity(db, symbol)
        instrument = identity.instrument
    else:
        instrument = InstrumentKey(
            market=Market.TW,
            symbol=symbol,
            venue=venue,
            instrument_type=InstrumentType.STOCK,
        )
    if interval == "1d":
        q = DailyBarCandidateQuery(
            instrument=instrument, start_date=day, end_date=day, max_rows=500
        )

        def read():
            owner = (
                TaiwanOfficialDailyBarRepository(db, available_at=now)
                if region == "TW"
                else USDailyBarRepository(db)
            )
            return owner.load_daily_bars(q)
    elif region == "TW":
        q = build_taiwan_intraday_requirement(
            instrument=instrument,
            interval="1m",
            range_value="1d",
            policy=RealtimePolicy.CACHE_ONLY,
            requested_at=now,
            acquiring=False,
            target_trade_date=day,
        )

        def read():
            return TaiwanIntradayBarRepository(db).read_bar_candidates(q)
    else:
        start = datetime.combine(day, time(9, 30), zone)
        end = datetime.combine(day, time(16), zone)
        q = USIntradayMarketPlatform(db)._bar_requirement(
            identity,
            now=now,
            bars=500,
            history_days=None,
            allow_acquisition=False,
            require_live=False,
            max_provider_calls=0,
            start_at=start,
            end_at=end,
        )

        def read():
            return USIntradayBarRepository(db).read_bar_candidates(q)

    def sample():
        db.info["market_history_observations"] = []
        try:
            begin = perf_counter()
            value = read()
            elapsed = round((perf_counter() - begin) * 1000, 3)
            encoded = json.dumps(
                jsonable_encoder(value),
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            observations = db.info["market_history_observations"]
            return dict(
                sha256=sha256(encoded.encode()).hexdigest(),
                milliseconds=elapsed,
                observations=observations,
                archive_rows=sum(s["archive_rows"] for s in observations),
                hot_rows=sum(s["hot_rows"] for s in observations),
                fallback_rows=sum(
                    s["hot_rows"]
                    for s in observations
                    if s["reason"]
                    in {
                        "manifest_unavailable",
                        "reader_initialization_failed",
                        "partition_unavailable",
                        "source_identity_or_epoch",
                        "hot_or_revision_mismatch",
                        "pit_value_or_version_mismatch",
                    }
                ),
                candidates=len(value.series if interval == "1d" else value.candidates),
                bars=sum(
                    len(s.bars)
                    for s in (value.series if interval == "1d" else value.candidates)
                ),
            )
        finally:
            db.info.pop("market_history_observations", None)

    report["ssd"] = sample()
    with historical_request(db, region, day):
        report["selected"] = sample()
    report["value_equal"] = report["ssd"]["sha256"] == report["selected"]["sha256"]
    return report
