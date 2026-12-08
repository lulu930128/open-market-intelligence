"""Project the current Native session's callback evidence into the public quote store."""

from datetime import datetime
import logging

from sqlalchemy.orm import Session

from app.db.models import TaiwanStockQuoteSnapshot
from app.market.providers.kgi_canonical import KGI_PROVIDER
from app.market.providers.kgi_realtime_acquisition import native_trade_acquisition
from app.market.public_quote_platform import build_taiwan_public_quote_requirement
from app.market.public_quote_transaction import TaiwanPublicQuoteTransaction, native_same_event_skip
from app.market.tw_instrument import resolve_taiwan_instrument
from app.market_data.policies import RealtimePolicy


logger = logging.getLogger(__name__)


def project_native_ticks(db: Session, snapshot: dict, *, now: datetime) -> list[dict]:
    """Use an owned Session. Each successful trade commits through the quote transaction."""
    if not (
        snapshot.get("environment") == "PRODUCTION"
        and snapshot.get("contract_version") == "omi.native.inventory.v1"
        and snapshot.get("market") == "tw"
        and snapshot.get("session_connected") is True and snapshot.get("session_current") is True
        and snapshot.get("startup_id") and type(snapshot.get("session_generation")) is int
        and isinstance(snapshot.get("ticks"), list)
    ):
        return []
    results = []
    for tick in snapshot["ticks"]:
        if (not isinstance(tick, dict)
                or type(tick.get("session_generation")) is not int
                or any(not tick.get(k) or tick[k] != snapshot.get(k)
                       for k in ("startup_id", "trade_date"))
                or tick["session_generation"] != snapshot["session_generation"]):
            results.append({"status": "rejected", "reason": "KGI_NATIVE_SESSION_MISMATCH"})
            continue
        try:
            instrument = resolve_taiwan_instrument(db, tick.get("symbol"))
            acquisition = native_trade_acquisition(instrument, tick, fetched_at=now)
            event = acquisition.observations[0].lineage.event_at
            previous = db.query(TaiwanStockQuoteSnapshot).filter_by(
                provider=KGI_PROVIDER, stock_id=instrument.symbol, quote_time=event,
            ).one_or_none()
            reason = native_same_event_skip(previous, tick) if previous is not None else None
            if reason:
                results.append({"status": "unchanged", "reason": reason,
                                "raw_result_id": previous.raw_result_id})
                continue
            requirement = build_taiwan_public_quote_requirement(
                instrument=instrument, policy=RealtimePolicy.PREFER_LIVE, requested_at=now,
            )
            db.rollback()  # release the reader before starting the owned write
            saved = TaiwanPublicQuoteTransaction(db).persist_quote_acquisition(requirement, acquisition)
            results.append({
                "status": "written" if saved.observations_written else "unchanged",
                "raw_result_id": saved.raw_result_ids[0], "limitations": saved.limitations,
            })
        except Exception as exc:
            # Isolate symbols and keep account data, raw payloads and SQL parameters out of logs.
            reason = str(exc) if type(exc) is ValueError and str(exc).startswith("KGI_NATIVE_") else type(exc).__name__
            logger.warning("Native market tick projection failed (%s)", reason)
            results.append({"status": "rejected", "reason": reason})
        finally:
            db.rollback()
    return results
