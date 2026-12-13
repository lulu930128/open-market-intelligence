"""Range-bound corporate-action receipts and analysis-price derivation.

Coverage means all API pages observed at a recorded knowledge time, not a
guarantee that a vendor will never publish a late correction. Reads never IO.
"""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import math
from sqlalchemy import DateTime, bindparam, func, text

from app.db.postgres_coordination import reserve_market_writes
from app.db.query_expressions import json_integer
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
        MarketDatasetCoverageCheckpoint.checked_at <= cutoff,
        func.json_extract(MarketDatasetCoverageCheckpoint.detail_json, "$.version") == VERSION,
        func.json_extract(MarketDatasetCoverageCheckpoint.detail_json, "$.from_date") <= str(start),
        json_integer(MarketDatasetCoverageCheckpoint.detail_json, "$.pages_complete") == 1,
    ).order_by(MarketDatasetCoverageCheckpoint.checked_at.desc(), MarketDatasetCoverageCheckpoint.id.desc())
    for row in rows:
        detail = json.loads(row.detail_json)
        if _covers(detail, symbol=symbol, start=start, end=end):
            return {**detail, "checkpoint_id": row.id, "status": row.status}
    return {"status": "unknown", "reason_codes": ["CORPORATE_ACTION_INTERVAL_PROOF_MISSING"], "events": []}


def _covers(detail, *, symbol, start, end):
    return (detail.get("version") == VERSION and detail.get("symbol") == symbol
            and detail.get("query_date_basis") == "process_date"
            and detail.get("pages_complete") is True and bool(detail.get("raw_result_ids"))
            and isinstance(detail.get("events"), list)
            and str(detail.get("from_date")) <= str(start) and str(detail.get("to_date") or "") >= str(end))


def read_research_action_interval(db, *, symbol, end, cutoff, parameters=None):
    from calendar import monthrange
    from app.us_market.daily_market_state import expected_us_completed_daily_state
    from app.us_market.history_platform import required_dates
    parameters = parameters or {}
    end = end or expected_us_completed_daily_state(now=cutoff).expected_trade_date
    years = parameters.get("years")
    if type(years) is int and 1 <= years <= 10:
        year = end.year - years
        start = end.replace(year=year, day=min(end.day, monthrange(year, end.month)[1]))
    else:
        start = min(required_dates(end, max(1, min(int(parameters.get("bars") or 90), 2000))))
    return read_action_interval(db, symbol=symbol, start=start, end=end, cutoff=cutoff, limit=parameters.get("limit", 20))


def read_action_interval(db, *, symbol, start, end, cutoff, limit=20):
    """Project the exact provider process-date interval and its coverage proof."""
    if start > end or not 1 <= limit <= 200:
        raise ValueError("US_CORPORATE_ACTION_INTERVAL_INVALID")
    proof = read_coverage(db, symbol=symbol, start=start, end=end, cutoff=cutoff)
    complete = proof["status"] == "complete"
    dated = [event for event in proof["events"] if event.get("process_date")]
    unknown_dates = len(proof["events"]) - len(dated)
    events = sorted((event for event in dated if str(start) <= event["process_date"] <= str(end)),
                    key=lambda event: (event["process_date"], str(event.get("id", ""))), reverse=True)
    usable = complete and not unknown_dates
    return {"schema_version": "us.corporate.actions.v1", "market": "US",
            "symbol": symbol, "provider": proof.get("provider"), "coverage_start": str(start),
            "coverage_end": str(end), "status": "complete" if usable else "partial" if complete else "unknown",
            "coverage_status": "complete" if usable else "partial" if complete else "unknown",
            "source_scope": "provider_process_date_interval", "as_of": proof.get("fetched_at"),
            "empty_result_is_valid": usable and not events, "facts_usable": usable, "decision_usable": False,
            "total_count": len(events) if usable else None, "result_count": len(events[:limit]),
            "actions": events[:limit], "checkpoint_id": proof.get("checkpoint_id"),
            "raw_result_ids": proof.get("raw_result_ids", []), "undated_event_count": unknown_dates,
            "warnings": [*proof.get("limitations", []), *proof.get("reason_codes", [])]}


def market_interval_proofs(db, *, symbols, start, end, cutoff, observed_since=None):
    """Latest complete process-date proof for each member, as known at cutoff."""
    fields = MarketDatasetCoverageCheckpoint
    query = db.query(fields.scope_key, fields.detail_json).filter(
        fields.dataset_id == US_CORPORATE_ACTION_DATASET, fields.status == "complete",
        fields.expected_trade_date >= end, fields.checked_at <= cutoff,
        func.json_extract(fields.detail_json, "$.version") == VERSION,
        func.json_extract(fields.detail_json, "$.from_date") <= start.isoformat(),
        json_integer(fields.detail_json, "$.pages_complete") == 1)
    if observed_since is not None:
        query = query.filter(fields.checked_at >= observed_since)
    members = set(symbols)
    proofs = {}
    for key, detail in query.order_by(fields.checked_at.desc(), fields.id.desc()).yield_per(256):
        symbol = key.removeprefix("US:")
        if symbol in members and symbol not in proofs:
            payload = json.loads(detail)
            if _covers(payload, symbol=symbol, start=start, end=end):
                proofs[symbol] = payload
    return proofs


def read_market_action_interval(db, *, coverage, cutoff):
    """Market comparisons use the two completed sessions of the EOD lifecycle."""
    from app.us_market.trading_calendar import previous_us_trading_day, us_daily_price_finalization_time

    end = coverage.expected_trade_date
    start = previous_us_trading_day(end, include_value=False)
    members = {member.symbol for member in coverage.members}
    directory = next((entry for entry in coverage.provider_diagnostics
                      if entry.get("resource") == "nasdaq_listing_directory"), {})
    proofs = market_interval_proofs(db, symbols=members, start=start, end=end, cutoff=cutoff,
                                    observed_since=us_daily_price_finalization_time(end))
    dated = [proof for proof in proofs.values() if all(event.get("process_date") for event in proof["events"])]
    total = sum(1 for proof in dated for event in proof["events"]
                if str(start) <= event["process_date"] <= str(end))
    complete = bool(members and len(dated) == len(members) and directory.get("status") == "source_dated")
    return {"coverage_start": str(start), "coverage_end": str(end),
            "coverage_status": "complete" if complete else "partial" if proofs else "unknown",
            "source_scope": "provider_process_date_interval", "listing_status": directory.get("status"),
            "expected_symbols": len(members), "covered_symbols": len(dated),
            "observed_event_count": total, "total_count": total if complete else None,
            "empty_result_is_valid": complete and total == 0, "facts_usable": complete,
            "as_of": max((p.get("fetched_at") for p in dated if p.get("fetched_at")), default=None),
            "warnings": LIMITATIONS}


@dataclass(frozen=True)
class AnnouncedAction:
    event: dict
    checkpoint_id: int
    fetched_at: datetime
    raw_result_ids: list[int]
    first_seen_at: datetime


def announced_actions(db, *, start, end, cutoff, symbol=None) -> tuple[AnnouncedAction, ...]:
    """Select positive announcements by ex-date from the last covering process-date proof."""
    return action_snapshot(db, start=start, end=end, cutoff=cutoff, symbol=symbol)[0]


def action_snapshot(db, *, start, end, cutoff, symbol=None, proof_start=None):
    """Return effective actions and optional comparison-interval receipts at one knowledge cutoff."""
    flag = "omi_json_integer" if db.get_bind().dialect.name == "postgresql" else "json_extract"
    # A rename can be recorded under either ticker. Narrow the *scopes*,
    # never the individual receipts: a subsequent empty page may revoke an
    # earlier action. Escaped JSON always proceeds to the exact JSON predicates.
    # A market-wide interval request still needs every proof.
    scope_filter = ""
    params = {}
    if symbol and proof_start is None:
        scope_filter = """
              AND scope_key IN (
                SELECT candidate.scope_key FROM market_dataset_coverage_checkpoint candidate
                WHERE candidate.dataset_id = :dataset AND candidate.status = 'complete'
                  AND candidate.checked_at <= :cutoff
                  AND (candidate.detail_json LIKE :quoted ESCAPE '!' OR candidate.detail_json LIKE :escaped ESCAPE '!')
              )
        """
        quoted = json.dumps(symbol, ensure_ascii=False)
        params.update(quoted="%" + quoted.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%",
                      escaped="%\\%")
    rows = db.execute(text(f"""
        WITH proofs AS (
            SELECT id, scope_key, checked_at, detail_json, CAST(expected_trade_date AS TEXT) AS until_day,
                   json_extract(detail_json, '$.from_date') AS from_day
            FROM market_dataset_coverage_checkpoint
            WHERE dataset_id = :dataset AND status = 'complete' AND checked_at <= :cutoff
              {scope_filter}
              AND json_extract(detail_json, '$.version') = :version
              AND {flag}(detail_json, '$.pages_complete') = 1
        ), matching AS (
            SELECT p.id, p.scope_key, p.checked_at, json_extract(p.detail_json, '$.raw_result_ids') AS raw_ids,
                   e.value, json_extract(e.value,'$.process_date') AS process_day,
                   min(p.checked_at) OVER (PARTITION BY json_extract(e.value,'$.id')) AS first_seen
            FROM proofs AS p CROSS JOIN json_each(p.detail_json, '$.events') AS e
            WHERE coalesce(json_extract(e.value, '$.ex_date'), json_extract(e.value, '$.effective_date')) BETWEEN :start AND :end
              AND json_extract(e.value, '$.process_date') BETWEEN p.from_day AND p.until_day
              AND (CAST(:symbol AS TEXT) IS NULL OR :symbol IN (json_extract(e.value,'$.symbol'),
                     json_extract(e.value,'$.old_symbol'), json_extract(e.value,'$.new_symbol')))
        )
        SELECT m.id AS id, m.checked_at AS checked_at, m.raw_ids, m.value, m.first_seen, m.scope_key FROM matching AS m
        WHERE NOT EXISTS (
            SELECT 1 FROM proofs AS n WHERE n.scope_key = m.scope_key
              AND (n.checked_at, n.id) > (m.checked_at, m.id)
              AND m.process_day BETWEEN n.from_day AND n.until_day
        )
        UNION ALL
        SELECT id, checked_at, json_extract(detail_json, '$.raw_result_ids'), NULL, NULL, scope_key
        FROM proofs WHERE CAST(:proof_start AS TEXT) IS NOT NULL AND from_day <= :proof_start AND until_day >= :end
        ORDER BY checked_at DESC, id DESC
    """).bindparams(bindparam("cutoff", type_=DateTime(timezone=True))), {**params,
           "dataset": US_CORPORATE_ACTION_DATASET, "version": VERSION, "symbol": symbol,
           "start": start.isoformat(), "end": end.isoformat(), "proof_start": proof_start.isoformat() if proof_start else None,
           "cutoff": cutoff.astimezone(timezone.utc)})
    events = {}
    interval = {}
    for checkpoint, stamp, raw_ids, record, first_seen, scope_key in rows:
        if record is None:
            key = scope_key.removeprefix("US:")
            if key not in interval:
                interval[key] = json.loads(raw_ids)
            continue
        event = json.loads(record)
        if event.get("id") and (event.get("symbol") or event.get("requested_symbol")):
            if not event.get("symbol"):
                event["symbol"] = event["requested_symbol"]
            events.setdefault(event["id"], AnnouncedAction(
                event=event, checkpoint_id=checkpoint, fetched_at=_stored_instant(stamp),
                raw_result_ids=json.loads(raw_ids), first_seen_at=_stored_instant(first_seen),
            ))
    return tuple(events.values()), interval


def _stored_instant(value):
    instant = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return instant.astimezone(timezone.utc) if instant.tzinfo else instant.replace(tzinfo=timezone.utc)


def split_price_factor(event):
    try:
        old, new = Decimal(str(event["old_rate"])), Decimal(str(event["new_rate"]))
        if not old.is_finite() or not new.is_finite() or old <= 0 or new <= 0:
            raise ValueError("invalid split rates")
        return old / new
    except (KeyError, InvalidOperation) as exc:
        raise ValueError("invalid split rates") from exc


def persist_coverage(db, *, symbols, start, end, receipts, events, scope="enabled_us_watchlist", pages_complete=True):
    """Explicit transaction; append a range checkpoint only after the last page."""
    if not receipts or db.new or db.dirty or db.deleted:
        raise ValueError("CORPORATE_ACTION_COVERAGE_REQUIRES_CLEAN_SESSION_AND_RECEIPTS")
    checked = max(r.fetched_at for r in receipts)
    db.rollback()
    with db.begin():
        connection = db.connection()
        if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        reserve_market_writes(db, ["source:alpaca.corporate_actions"])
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
                RawFetchResult.content_hash == receipt.content_hash, RawFetchResult.url == receipt.url,
                RawFetchResult.fetched_at == receipt.fetched_at.astimezone(timezone.utc)).first()
            if raw is None:
                raw = RawFetchResult(source_id=source.id, fetched_at=receipt.fetched_at, url=receipt.url,
                    method="GET", status_code=200, content_type="application/json", content_hash=receipt.content_hash,
                    raw_text=receipt.raw_text, parser_version=receipt.parser_version)
                db.add(raw)
                db.flush()
            raw_ids.append(raw.id)
        if not pages_complete:
            return raw_ids
        by_symbol = defaultdict(dict)
        for event in events:
            by_symbol[event["requested_symbol"]][str(event.get("id") or content_hash(event))] = event
        fields = MarketDatasetCoverageCheckpoint
        existing = set(db.query(fields.scope_key, fields.universe_hash).filter(
            fields.dataset_id == US_CORPORATE_ACTION_DATASET, fields.expected_trade_date == end,
            fields.checked_at == checked))
        inserts = []
        for symbol in dict.fromkeys(symbols):
            detail = {"version": VERSION, "symbol": symbol, "provider": "alpaca",
                "from_date": str(start), "to_date": str(end), "query_date_basis": "process_date",
                "pages_complete": True, "page_count": len(receipts), "raw_result_ids": raw_ids,
                "fetched_at": checked.isoformat(), "events": list(by_symbol[symbol].values()),
                "reason_codes": [], "limitations": LIMITATIONS}
            digest = content_hash(detail)
            if (f"US:{symbol}", digest) in existing:
                continue
            inserts.append(dict(checkpoint_version=VERSION,
                dataset_id=US_CORPORATE_ACTION_DATASET, market="US", scope_kind="instrument_history",
                scope_key=f"US:{symbol}", expected_trade_date=end, latest_data_date=end,
                universe_source=scope, universe_hash=digest, universe_count=1,
                current_count=1, partial_count=0, stale_count=0, missing_count=0, status="complete",
                repair_status="complete", repair_provider="alpaca", attempted_count=1, succeeded_count=1,
                detail_json=json.dumps(detail, sort_keys=True), checked_at=checked))
        if inserts:
            db.execute(fields.__table__.insert(), inserts)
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
                split_factor = split_price_factor(event)
                factor, volume_factor = float(split_factor), float(1 / split_factor)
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
