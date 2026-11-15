"""Range-bound corporate-action receipts and analysis-price derivation.

Coverage means all API pages observed at a recorded knowledge time, not a
guarantee that a vendor will never publish a late correction. Reads never IO.
"""
from datetime import date, datetime, timezone
import json
import math

from app.db.models import MarketDatasetCoverageCheckpoint, RawFetchResult, SourceRegistry
from app.research.trade_proposal import content_hash
from app.us_market.market_data.descriptors import US_CORPORATE_ACTION_DATASET

VERSION = "us.corporate_actions.coverage.v1"
LIMITATIONS = ["PROVIDER_EVENT_PUBLICATION_MAY_BE_DELAYED", "COVERAGE_AS_OF_FETCH_TIME", "CORPORATE_ACTION_QUERY_USES_PROCESS_DATE"]


def read_coverage(db, *, symbol, start, end, cutoff):
    rows = db.query(MarketDatasetCoverageCheckpoint).filter(
        MarketDatasetCoverageCheckpoint.dataset_id == US_CORPORATE_ACTION_DATASET,
        MarketDatasetCoverageCheckpoint.scope_key == f"US:{symbol}",
        MarketDatasetCoverageCheckpoint.expected_trade_date >= end,
        MarketDatasetCoverageCheckpoint.checked_at <= cutoff).order_by(
            MarketDatasetCoverageCheckpoint.checked_at.desc()).limit(20).all()
    for row in rows:
        detail = json.loads(row.detail_json)
        if (detail.get("version") == VERSION and detail["from_date"] <= str(start)
                and detail["to_date"] >= str(end) and detail.get("pages_complete") is True):
            return {**detail, "checkpoint_id": row.id, "status": row.status}
    return {"status": "unknown", "reason_codes": ["CORPORATE_ACTION_INTERVAL_PROOF_MISSING"], "events": []}


def persist_coverage(db, *, symbols, start, end, receipts, events):
    """Explicit transaction; append a range checkpoint only after the last page."""
    if not receipts or db.new or db.dirty or db.deleted:
        raise ValueError("CORPORATE_ACTION_COVERAGE_REQUIRES_CLEAN_SESSION_AND_RECEIPTS")
    checked = max(r.fetched_at for r in receipts)
    db.rollback()
    with db.begin():
        source = db.query(SourceRegistry).filter(SourceRegistry.source_name == "alpaca.corporate_actions").first()
        if source is None:
            source = SourceRegistry(source_name="alpaca.corporate_actions", source_type="api", category="market_data",
                endpoint_url="https://data.alpaca.markets/v1/corporate-actions", enabled=True, priority=100,
                parser_type="alpaca.corporate_actions.v1", auth_type="api_key", reliability_level="vendor")
            db.add(source)
            db.flush()
        raw_ids = []
        for receipt in receipts:
            raw = db.query(RawFetchResult).filter(RawFetchResult.source_id == source.id,
                RawFetchResult.content_hash == receipt.content_hash,
                RawFetchResult.fetched_at == receipt.fetched_at.astimezone(timezone.utc)).first()
            if raw is None:
                raw = RawFetchResult(source_id=source.id, fetched_at=receipt.fetched_at, url=receipt.url,
                    method="GET", status_code=200, content_type="application/json", content_hash=receipt.content_hash,
                    raw_text=receipt.raw_text, parser_version=receipt.parser_version)
                db.add(raw)
                db.flush()
            raw_ids.append(raw.id)
        for symbol in symbols:
            selected = {str(e.get("id") or content_hash(e)): e for e in events if e["requested_symbol"] == symbol}
            detail = {"version": VERSION, "symbol": symbol, "provider": "alpaca",
                "from_date": str(start), "to_date": str(end), "query_date_basis": "process_date",
                "pages_complete": True, "page_count": len(receipts), "raw_result_ids": raw_ids,
                "fetched_at": checked.isoformat(), "events": list(selected.values()),
                "reason_codes": [], "limitations": LIMITATIONS}
            digest = content_hash(detail)
            existing = db.query(MarketDatasetCoverageCheckpoint.id).filter(
                MarketDatasetCoverageCheckpoint.dataset_id == US_CORPORATE_ACTION_DATASET,
                MarketDatasetCoverageCheckpoint.scope_key == f"US:{symbol}",
                MarketDatasetCoverageCheckpoint.universe_hash == digest).first()
            if existing:
                continue
            db.add(MarketDatasetCoverageCheckpoint(checkpoint_version=VERSION,
                dataset_id=US_CORPORATE_ACTION_DATASET, market="US", scope_kind="instrument_history",
                scope_key=f"US:{symbol}", expected_trade_date=end, latest_data_date=end,
                universe_source="enabled_us_watchlist", universe_hash=digest, universe_count=1,
                current_count=1, partial_count=0, stale_count=0, missing_count=0, status="complete",
                repair_status="complete", repair_provider="alpaca", attempted_count=1, succeeded_count=1,
                detail_json=json.dumps(detail, sort_keys=True), checked_at=checked))
    return raw_ids


def analysis_prices(points, coverage, *, basis):
    """Backward adjustment anchored to the requested completed session.

    Raw bars remain untouched. Unsupported/incomplete actions explicitly block
    research. Cash distributions adjust prices; splits also normalize volume.
    """
    output = [dict(p) for p in points]
    if coverage.get("status") != "complete":
        return output, ["CORPORATE_ACTION_INTERVAL_PROOF_MISSING"]
    if not points:
        return output, ["DAILY_HISTORY_MISSING"]
    first = str(points[0]["time"])
    raw_by_date = {str(p["time"]): p for p in points}
    actions, reasons = [], []
    for event in coverage["events"]:
        # The acquiring company's own outstanding shares are not converted by
        # a merger of the acquiree. Economic dilution is a real price change,
        # not a mechanical adjustment of the acquirer's historical OHLC.
        if (event["kind"] in {"stock_mergers", "cash_mergers", "stock_and_cash_mergers"}
                and event.get("acquirer_symbol") == event.get("requested_symbol")
                and event.get("acquiree_symbol")
                and event["acquiree_symbol"] != event["requested_symbol"]):
            continue
        day = event.get("ex_date") or event.get("effective_date")
        kind = event["kind"]
        if not day:
            reasons.append("CORPORATE_ACTION_EFFECTIVE_DATE_UNKNOWN")
            continue
        if not first < day <= str(basis):
            continue
        try:
            if kind in {"forward_splits", "reverse_splits"}:
                old, new = float(event["old_rate"]), float(event["new_rate"])
                factor = old / new
                volume_factor = new / old
            elif kind == "cash_dividends":
                prior = max((d for d in raw_by_date if d < day), default=None)
                if prior is None:
                    raise ValueError("missing prior close")
                rate = float(event["rate"])
                if rate < 0:
                    raise ValueError("negative dividend")
                factor, volume_factor = (float(raw_by_date[prior]["close"]) - rate) / float(raw_by_date[prior]["close"]), 1
            else:
                reasons.append("CORPORATE_ACTION_ADJUSTMENT_UNSUPPORTED:" + kind)
                continue
            if not math.isfinite(factor) or not 0 < factor or not math.isfinite(volume_factor) or volume_factor <= 0:
                raise ValueError("invalid factor")
            actions.append((day, factor, volume_factor))
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            reasons.append("CORPORATE_ACTION_ADJUSTMENT_INVALID")
    # Mixed same-day actions need explicit ordering evidence; never guess it.
    if len({a[0] for a in actions}) != len(actions):
        reasons.append("CORPORATE_ACTION_SAME_DAY_ORDER_UNKNOWN")
    if reasons:
        return output, sorted(set(reasons))
    for day, factor, volume_factor in actions:
        for point in output:
            if str(point["time"]) < day:
                for field in ("open", "high", "low", "close"):
                    point[field] *= factor
                if point.get("volume") is not None:
                    point["volume"] *= volume_factor
    return output, []
