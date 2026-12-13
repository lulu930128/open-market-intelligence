"""Atomic persistence owner for official Taiwan daily acquisitions."""

from __future__ import annotations

import json
import hashlib
import logging
from datetime import timezone
from decimal import Decimal
from zoneinfo import ZoneInfo
from typing import Literal

from sqlalchemy.orm import Session
from sqlalchemy import inspect

from app.db.postgres_coordination import reserve_market_writes
from app.db.models import (
    DataQualityCheck,
    MarketDailyPrice,
    MarketDailyPriceRevision,
    MarketDailyPriceLineage,
    RawFetchResult,
    SourceRegistry,
    TaiwanIssuedSharesDaily,
    TaiwanPublishedBreadthSnapshot,
)
from app.market.daily_ohlcv_acquisition import StoredDailyReceipt
from app.market.tw_bar_contracts import TAIEX_OFFICIAL_DAILY_SOURCE
from app.market.tw_issued_shares import parse_tpex_issued_shares_payload
from app.market.taiwan_rules import (
    TAIWAN_DAILY_REGULAR_RESEARCH_RELEASE, TAIWAN_DAILY_REGULAR_SCOPE,
    taiwan_daily_price_release_at,
    taiwan_published_breadth_observation_at,
)
from app.market_data.contracts import BarFinalization, BarObservation, Market
from app.market_data.gateway import BarAcquisitionResult
from app.market_data.integration_contracts import (
    DataRequirementV2,
    PersistenceSummary,
    RawFetchReceiptV1,
    RefreshRequirementV1,
)
from app.sources.defaults import (
    TPEX_DAILY_CLOSE_QUOTES_SOURCE_NAME,
    TPEX_DATED_DAILY_QUOTES_SOURCE_NAME,
    TPEX_DAILY_QUOTES_SOURCE_NAME,
    TPEX_MARKET_HIGHLIGHT_SOURCE_NAME,
    TWSE_DAILY_TRADING_SOURCE_NAME,
    TWSE_RWD_DAILY_TRADING_SOURCE_NAME,
)


TAIWAN_TZ = ZoneInfo("Asia/Taipei")
logger = logging.getLogger(__name__)


def finish_orphaned_daily_lineage_cascades(connection, manifest, *, recovering=False):
    """Complete only audited acquired-lineage cascades under a stopped maintenance owner."""
    from types import SimpleNamespace
    from app.market.daily_price_repository import TPEX_DAILY_PARSER_VERSION, verified_daily_receipt_content
    from app.market.providers.tw_official_daily import TPEX_DAILY_RESOURCE_ID, endpoint_for_resource

    if not connection.in_transaction or connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise RuntimeError("LINEAGE_REPAIR_REQUIRES_FK_WRITE_TRANSACTION")
    fk = list(connection.execute("PRAGMA foreign_key_list(market_daily_price_lineage)"))
    if not any((r[2], r[3], r[4], r[6]) == ("market_daily_price", "daily_price_id", "id", "CASCADE") for r in fk):
        raise RuntimeError("LINEAGE_CASCADE_CONTRACT_CHANGED")
    if connection.execute("""SELECT 1 FROM pragma_table_list AS t, pragma_foreign_key_list(t.name) AS f
            WHERE t.schema='main' AND f."table"='market_daily_price_lineage' LIMIT 1""").fetchone():
        raise RuntimeError("LINEAGE_HAS_EXTERNAL_REFERENCE_CONTRACT")
    rows = [item["lineage"] for item in manifest["rows"]]
    if not rows or len({r["id"] for r in rows}) != len(rows):
        raise ValueError("LINEAGE_EVIDENCE_ROW_IDENTITIES_INVALID")
    expected = {row["id"]: row for row in rows}
    live = {row["id"]: dict(row) for row in connection.execute("""SELECT l.* FROM market_daily_price_lineage l
            WHERE NOT EXISTS (SELECT 1 FROM market_daily_price p WHERE p.id=l.daily_price_id)""")}
    if live != expected and not (recovering and not live):
        raise RuntimeError("LINEAGE_ORPHAN_SET_CHANGED")
    digests = {}
    for row in rows:
        if (row["evidence_kind"] != "acquired" or row["source_interval"] != "1d" or
                any(row[key] is not None for key in ("component_content_hashes_json",
                    "component_raw_result_ids_json", "materialization_version"))):
            raise RuntimeError("LINEAGE_EVIDENCE_KIND_CHANGED")
        raw_id = row["raw_result_id"]
        if raw_id not in digests:
            raw = connection.execute("""SELECT r.*, s.source_name FROM raw_fetch_result r
                    JOIN source_registry s ON s.id=r.source_id WHERE r.id=?""", (raw_id,)).fetchone()
            if (raw is None or raw["source_name"] != TPEX_DAILY_QUOTES_SOURCE_NAME
                    or raw["parser_version"] != TPEX_DAILY_PARSER_VERSION
                    or raw["url"] != endpoint_for_resource(TPEX_DAILY_RESOURCE_ID)
                    or not verified_daily_receipt_content(SimpleNamespace(**dict(raw)))):
                raise RuntimeError("LINEAGE_RAW_BODY_UNVERIFIED")
            digests[raw_id] = raw["content_hash"]
        if digests[raw_id] != row["lineage_digest"] or digests[raw_id] != manifest["raw_receipts"][str(raw_id)]["sha256"]:
            raise RuntimeError("LINEAGE_RAW_REFERENCE_CHANGED")
    if not live:
        for row in rows:
            if connection.execute("""SELECT 1 FROM market_daily_price_lineage WHERE id=? OR daily_price_id=?
                    UNION ALL SELECT 1 FROM market_daily_price WHERE id=? LIMIT 1""",
                    (row["id"], row["daily_price_id"], row["daily_price_id"])).fetchone():
                raise RuntimeError("LINEAGE_REPAIR_IDENTITY_REUSED")
        return {"deleted": len(rows), "recovered_commit": True, "raw_receipts": len(digests)}
    deleted = connection.executemany("""DELETE FROM market_daily_price_lineage
            WHERE id=? AND daily_price_id=? AND NOT EXISTS (SELECT 1 FROM market_daily_price WHERE id=?)""",
            [(r["id"], r["daily_price_id"], r["daily_price_id"]) for r in rows]).rowcount
    if deleted != len(rows) or connection.execute("PRAGMA foreign_key_check(market_daily_price_lineage)").fetchone():
        raise RuntimeError("LINEAGE_REPAIR_VALIDATION_FAILED")
    return {"deleted": deleted, "recovered_commit": False, "raw_receipts": len(digests)}


def _persist_published_breadth(db: Session, raw: RawFetchResult, trade_date, *, venue: str = "TWSE") -> str | None:
    from app.parsers.twse_published_breadth import PublishedBreadthNoData, parse_twse_published_breadth, parse_tpex_published_breadth

    if not inspect(db.connection()).has_table(TaiwanPublishedBreadthSnapshot.__tablename__):
        return "PUBLISHED_BREADTH_SCHEMA_PENDING"
    existing = db.query(TaiwanPublishedBreadthSnapshot).filter_by(raw_result_id=raw.id).first()
    if existing is not None:
        return existing.error_code
    payload = None
    error = None
    try:
        fetched_at = raw.fetched_at.replace(tzinfo=timezone.utc) if raw.fetched_at.tzinfo is None else raw.fetched_at
        if fetched_at < taiwan_published_breadth_observation_at(trade_date):
            raise ValueError("OFFICIAL_AGGREGATE_NOT_RELEASED")
        if not raw.raw_text or hashlib.sha256(raw.raw_text.encode("utf-8")).hexdigest() != raw.content_hash:
            raise ValueError("TWSE_AGGREGATE_RECEIPT_HASH_MISMATCH")
        parser = parse_twse_published_breadth if venue == "TWSE" else parse_tpex_published_breadth
        payload = parser(raw.raw_text, trade_date=trade_date).model_dump_json()
    except PublishedBreadthNoData as exc:
        error = str(exc)
    except (ValueError, TypeError) as exc:
        logger.warning("Published breadth receipt %s rejected: %s", raw.id, exc)
        error = "OFFICIAL_AGGREGATE_RECEIPT_REJECTED"
    db.add(TaiwanPublishedBreadthSnapshot(venue=venue, trade_date=trade_date,
        raw_result_id=raw.id, payload_json=payload, error_code=error))
    return error


def _source_defaults(receipt: RawFetchReceiptV1) -> dict[str, object]:
    from app.market.providers.tw_official_daily import ODD_LOT_REPORTS, TPEX_REGULAR_ACTIVITY_SOURCE, odd_lot_source
    if receipt.source not in {
        *(odd_lot_source(*key) for key in ODD_LOT_REPORTS),
        TPEX_REGULAR_ACTIVITY_SOURCE,
        TPEX_DATED_DAILY_QUOTES_SOURCE_NAME,
        TPEX_DAILY_CLOSE_QUOTES_SOURCE_NAME,
        TWSE_DAILY_TRADING_SOURCE_NAME,
        TWSE_RWD_DAILY_TRADING_SOURCE_NAME,
        TPEX_DAILY_QUOTES_SOURCE_NAME,
        TPEX_MARKET_HIGHLIGHT_SOURCE_NAME,
        TAIEX_OFFICIAL_DAILY_SOURCE,
    }:
        raise ValueError(f"unsupported Taiwan official daily source: {receipt.source}")
    return {
        "source_name": receipt.source,
        "source_type": "api",
        "category": "market_data",
        "endpoint_url": receipt.url,
        "enabled": True,
        "priority": (
            30
            if receipt.source == TPEX_DATED_DAILY_QUOTES_SOURCE_NAME
            else 5
            if receipt.source == TWSE_RWD_DAILY_TRADING_SOURCE_NAME
            else 20
            if receipt.source in {TWSE_DAILY_TRADING_SOURCE_NAME, TPEX_DAILY_CLOSE_QUOTES_SOURCE_NAME}
            else 10
        ),
        "parser_type": receipt.parser_version,
        "auth_type": "none",
        "reliability_level": "official",
    }


def _decimal_equal(current: float | int | None, incoming: Decimal | None) -> bool:
    if current is None or incoming is None:
        return current is None and incoming is None
    return Decimal(str(current)) == incoming


def _integer(value: Decimal | None) -> int | None:
    if value is None:
        return None
    if value != value.to_integral_value():
        raise ValueError("canonical daily integer field contains a fractional value")
    return int(value)


def _upsert_tpex_issued_shares(
    db: Session,
    *,
    source: SourceRegistry,
    raw: RawFetchResult,
) -> int:
    records = parse_tpex_issued_shares_payload(raw.raw_text or "")
    written = 0
    for record in records:
        row = (
            db.query(TaiwanIssuedSharesDaily)
            .filter(TaiwanIssuedSharesDaily.market == record.venue)
            .filter(TaiwanIssuedSharesDaily.stock_id == record.symbol)
            .filter(TaiwanIssuedSharesDaily.trade_date == record.trade_date)
            .first()
        )
        if row is None:
            row = TaiwanIssuedSharesDaily(
                market=record.venue,
                stock_id=record.symbol,
                trade_date=record.trade_date,
                issued_shares=record.issued_shares,
                source_id=source.id,
                raw_result_id=raw.id,
                authority="exchange",
            )
            db.add(row)
            written += 1
            continue
        if (
            row.issued_shares != record.issued_shares
            or row.source_id != source.id
            or row.raw_result_id != raw.id
            or row.authority != "exchange"
        ):
            row.issued_shares = record.issued_shares
            row.source_id = source.id
            row.raw_result_id = raw.id
            row.authority = "exchange"
            written += 1
    return written


class TaiwanOfficialDailyTransaction:
    """Persist receipts and canonical rows in one explicit SQLAlchemy transaction."""

    def __init__(self, db: Session) -> None:
        self._db = db

    def _source(self, receipt: RawFetchReceiptV1) -> SourceRegistry:
        source = (
            self._db.query(SourceRegistry)
            .filter(SourceRegistry.source_name == receipt.source)
            .first()
        )
        if source is None:
            source = SourceRegistry(**_source_defaults(receipt))
            self._db.add(source)
            self._db.flush()
        if source.source_name != receipt.source:
            raise ValueError("receipt source identity mismatch")
        return source

    def _raw_receipt(
        self,
        source: SourceRegistry,
        receipt: RawFetchReceiptV1,
    ) -> RawFetchResult:
        fetched_at = receipt.fetched_at.astimezone(timezone.utc)
        if isinstance(receipt, StoredDailyReceipt):
            existing = self._db.get(RawFetchResult, receipt.raw_result_id)
            if (existing is None or existing.source_id != source.id or existing.content_hash != receipt.content_hash
                    or existing.parser_version != receipt.parser_version or existing.raw_text != receipt.raw_text
                    or existing.fetched_at.replace(tzinfo=timezone.utc) != fetched_at):
                raise ValueError("Stored daily receipt identity changed")
            return existing
        raw = RawFetchResult(
            source_id=source.id,
            fetched_at=fetched_at,
            url=receipt.url,
            method=receipt.method,
            status_code=receipt.status_code,
            content_type=receipt.content_type,
            content_hash=receipt.content_hash,
            raw_text=receipt.raw_text,
            parser_version=receipt.parser_version,
            error_message=receipt.error_message,
        )
        self._db.add(raw)
        self._db.flush()
        source.last_success_at = fetched_at if receipt.error_message is None else source.last_success_at
        if receipt.error_message is None:
            source.last_error_at = None
            source.last_error_message = None
        else:
            source.last_error_at = fetched_at
            source.last_error_message = receipt.error_message
        return raw

    def _quality_check(
        self,
        *,
        source: SourceRegistry,
        raw: RawFetchResult,
        receipt: RawFetchReceiptV1,
        observation_count: int,
        limitations: tuple[str, ...],
    ) -> None:
        if receipt.error_message:
            quality_status = "error"
            message = receipt.error_message
        elif observation_count == 0:
            quality_status = "warning"
            message = "Official daily receipt persisted with no accepted target observation."
        elif limitations:
            quality_status = "warning"
            message = "Official daily receipt persisted with explicit limitations."
        else:
            quality_status = "valid"
            message = "Official daily receipt and canonical target observation are valid."
        duplicate = (
            self._db.query(RawFetchResult.id)
            .filter(RawFetchResult.source_id == source.id)
            .filter(RawFetchResult.content_hash == receipt.content_hash)
            .filter(RawFetchResult.id != raw.id)
            .first()
            is not None
        )
        self._db.add(
            DataQualityCheck(
                source_id=source.id,
                raw_result_id=raw.id,
                status=quality_status,
                check_name="data_core_official_daily_receipt",
                message=message,
                row_count=observation_count,
                is_duplicate=duplicate,
                detail_json=json.dumps(
                    {
                        "provider": receipt.provider,
                        "resource_id": receipt.resource_id,
                        "parser_version": receipt.parser_version,
                        "limitations": list(limitations),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            )
        )

    def _retain_daily_revision(self, row: MarketDailyPrice) -> None:
        if row.raw_result_id is not None and self._db.get(
            MarketDailyPriceRevision, (row.id, row.raw_result_id)
        ) is None:
            self._db.add(MarketDailyPriceRevision(**{
                column.name: getattr(row, column.name)
                for column in MarketDailyPrice.__table__.columns
            }))
            self._db.flush()

    def persist_reported_activity(self, day, diagnostics):
        """Keep exact full-share activity from the EOD qualifier without creating prices."""
        from app.market.providers.tw_official_daily import (
            FULL_SHARE_ACTIVITY_DESCRIPTORS, parser_version_for_resource, source_name_for_resource)
        for report in diagnostics:
            activity = report.get("full_share_activity")
            if not activity:
                continue
            raw = self._db.query(RawFetchResult.id, RawFetchResult.source_id, RawFetchResult.fetched_at,
                RawFetchResult.content_hash, RawFetchResult.parser_version).filter_by(id=report["raw_result_id"]).one()
            source = self._db.get(SourceRegistry, raw.source_id)
            descriptor = FULL_SHARE_ACTIVITY_DESCRIPTORS.get(report.get("resource_id"))
            if (descriptor is None or source is None or not source.enabled
                    or report.get("venue") not in descriptor.venue_scope or report.get("trade_date") != day.isoformat()
                    or source.source_name != source_name_for_resource(descriptor.resource_id)
                    or report["source"] != source.source_name or raw.content_hash != report.get("content_hash")
                    or raw.parser_version != parser_version_for_resource(descriptor.resource_id)):
                raise ValueError("Full-share activity source changed")
            rows = {row.stock_id: row for row in self._db.query(MarketDailyPrice).filter(
                MarketDailyPrice.source_id == source.id, MarketDailyPrice.trade_date == day,
                MarketDailyPrice.stock_id.in_(tuple(activity))).all()}
            for symbol, fact in activity.items():
                row = rows.get(symbol)
                if row is not None:
                    if row.raw_result_id == raw.id or any(value is not None for value in
                            (row.open_price, row.high_price, row.low_price, row.close_price)):
                        continue
                    previous = self._db.get(RawFetchResult, row.raw_result_id) if row.raw_result_id else None
                    if previous is not None and (previous.fetched_at, previous.id) > (raw.fetched_at, raw.id):
                        continue
                    self._retain_daily_revision(row)
                else:
                    row = MarketDailyPrice(stock_id=symbol, source_id=source.id, trade_date=day)
                    self._db.add(row)
                row.raw_result_id = raw.id
                row.canonical_market, row.venue, row.instrument_type = "TW", report["venue"], fact["instrument_type"]
                row.official, row.authority, row.finalization, row.release_status = True, "exchange", "final", "released"
                row.reconciliation_status = "pending"
                row.trade_volume, row.trade_value, row.transaction_count = fact["volume"], fact["turnover"], fact["count"]
                self._db.flush()
                self._retain_daily_revision(row)

    def upsert_official_bar(
        self,
        observation: BarObservation,
        *,
        source: SourceRegistry,
        raw: RawFetchResult,
    ) -> Literal["inserted", "updated", "unchanged"]:
        if observation.instrument.market is not Market.TW:
            raise ValueError("Taiwan daily transaction requires market=TW")
        if observation.interval != "1d":
            raise ValueError("Taiwan daily transaction requires interval=1d")
        if observation.finalization not in {
            BarFinalization.FINAL,
            BarFinalization.CORRECTED,
        }:
            raise ValueError("Taiwan daily transaction requires final/corrected bars")
        if not observation.instrument.symbol.strip():
            raise ValueError("Taiwan daily observation requires instrument symbol")
        if not observation.instrument.venue:
            raise ValueError("Taiwan daily observation requires instrument venue")
        trade_date = observation.end_at.astimezone(TAIWAN_TZ).date()
        volume = _integer(observation.volume.value) if observation.volume else None
        trade_value = _integer(observation.turnover_value)
        row = (
            self._db.query(MarketDailyPrice)
            .filter(MarketDailyPrice.source_id == source.id)
            .filter(MarketDailyPrice.stock_id == observation.instrument.symbol)
            .filter(MarketDailyPrice.trade_date == trade_date)
            .first()
        )
        incoming = {
            "source_id": source.id,
            "raw_result_id": raw.id,
            "trade_date": trade_date,
            "stock_id": observation.instrument.symbol,
            "stock_name": observation.instrument_name,
            "canonical_market": Market.TW.value,
            "venue": observation.instrument.venue,
            "instrument_type": observation.instrument.instrument_type.value,
            "trade_volume": volume,
            "trade_value": trade_value,
            "open_price": observation.open_price,
            "high_price": observation.high_price,
            "low_price": observation.low_price,
            "close_price": observation.close_price,
            "transaction_count": observation.trade_count,
            "price_change": observation.price_change,
            "authority": observation.lineage.authority.value,
            "finalization": observation.finalization.value,
            "official": observation.lineage.authority.value == "exchange",
            "release_status": TAIWAN_DAILY_REGULAR_RESEARCH_RELEASE if (
                observation.derivation_kind == TAIWAN_DAILY_REGULAR_SCOPE
                and "OFFICIAL_FINAL_PENDING" in observation.limitations
            ) else "released",
            "reconciliation_status": "pending",
            "derivation_kind": observation.derivation_kind,
            "aggregation_version": None,
        }
        unchanged = False
        inserted = row is None
        if row is None:
            row = MarketDailyPrice(
                **{
                    **incoming,
                    "open_price": float(observation.open_price),
                    "high_price": float(observation.high_price),
                    "low_price": float(observation.low_price),
                    "close_price": float(observation.close_price),
                    "price_change": (
                        float(observation.price_change)
                        if observation.price_change is not None
                        else None
                    ),
                },
            )
            self._db.add(row)
        else:
            existing_final = row.release_status != TAIWAN_DAILY_REGULAR_RESEARCH_RELEASE
            protect_final = existing_final and incoming["release_status"] == TAIWAN_DAILY_REGULAR_RESEARCH_RELEASE
            if (not protect_final and row.release_status == "released" and row.official
                    and row.raw_result_id is not None and row.raw_result_id != raw.id):
                previous = self._db.get(RawFetchResult, row.raw_result_id)
                protect_final = (previous is not None and previous.parser_version == raw.parser_version
                                 and previous.fetched_at.replace(tzinfo=timezone.utc) > raw.fetched_at.replace(tzinfo=timezone.utc))
            if protect_final:
                from app.market.daily_price_repository import TaiwanOfficialDailyBarRepository
                if TaiwanOfficialDailyBarRepository(self._db).has_qualified_final_row(
                        row=row, instrument=observation.instrument):
                    return "unchanged"  # Preserve final identity/revision; raw receipt remains durable.
            # Retain the actual old canonical values before changing its receipt
            # or OHLC. A later acquisition must not rewrite historical knowledge.
            self._retain_daily_revision(row)
            unchanged = (
                (row.stock_name == incoming["stock_name"] or incoming["stock_name"] is None)
                and row.trade_volume == volume
                and row.trade_value == trade_value
                and _decimal_equal(row.open_price, observation.open_price)
                and _decimal_equal(row.high_price, observation.high_price)
                and _decimal_equal(row.low_price, observation.low_price)
                and _decimal_equal(row.close_price, observation.close_price)
                and row.transaction_count == observation.trade_count
                and _decimal_equal(row.price_change, observation.price_change)
                and all(getattr(row, key) == incoming[key] for key in (
                    "canonical_market", "venue", "instrument_type", "authority", "finalization",
                    "official", "release_status", "reconciliation_status", "derivation_kind", "aggregation_version",
                ))
            )
            for key, value in incoming.items():
                if key == "stock_name" and value is None:
                    continue
                setattr(row, key, value)
            row.open_price = float(observation.open_price)
            row.high_price = float(observation.high_price)
            row.low_price = float(observation.low_price)
            row.close_price = float(observation.close_price)
            row.price_change = (
                float(observation.price_change)
                if observation.price_change is not None
                else None
            )
        self._db.flush()
        self._retain_daily_revision(row)
        lineage = (
            self._db.query(MarketDailyPriceLineage)
            .filter(MarketDailyPriceLineage.daily_price_id == row.id)
            .first()
        )
        if lineage is None:
            lineage = MarketDailyPriceLineage(daily_price_id=row.id)
            self._db.add(lineage)
        lineage.raw_result_id = raw.id
        lineage.evidence_kind = "acquired"
        lineage.source_interval = "1d"
        lineage.materialization_version = None
        lineage.component_raw_result_ids_json = None
        lineage.component_content_hashes_json = None
        lineage.lineage_digest = observation.lineage.content_hash
        return "inserted" if inserted else "unchanged" if unchanged else "updated"

    def persist_bar_acquisition(
        self,
        _requirement: DataRequirementV2 | RefreshRequirementV1,
        acquisition: BarAcquisitionResult,
    ) -> PersistenceSummary:
        if not acquisition.summary.attempted:
            raise ValueError("transaction cannot persist a non-attempted acquisition")
        receipts_by_source: dict[tuple[str, str], tuple[SourceRegistry, RawFetchResult]] = {}
        raw_ids: list[int] = []
        written = 0
        unchanged = 0
        inserted = 0
        updated = 0
        limitations = list(acquisition.summary.limitations)
        try:
            reserve_market_writes(self._db, ("source:" + r.source for r in acquisition.receipts))
            for receipt in acquisition.receipts:
                key = (receipt.provider, receipt.source)
                if key in receipts_by_source:
                    raise ValueError("acquisition contains duplicate provider/source receipts")
                source = self._source(receipt)
                raw = self._raw_receipt(source, receipt)
                receipts_by_source[key] = (source, raw)
                raw_ids.append(raw.id)
                if receipt.source == TPEX_DAILY_QUOTES_SOURCE_NAME and not receipt.error_message and not isinstance(receipt, StoredDailyReceipt):
                    _upsert_tpex_issued_shares(
                        self._db,
                        source=source,
                        raw=raw,
                    )

            observations_by_source: dict[tuple[str, str], int] = {}
            for observation in acquisition.observations:
                key = (
                    observation.lineage.provider,
                    observation.lineage.source,
                )
                source_raw = receipts_by_source.get(key)
                if source_raw is None:
                    raise ValueError(
                        "canonical observation has no matching raw provider/source receipt"
                    )
                source, raw = source_raw
                outcome = self.upsert_official_bar(
                    observation,
                    source=source,
                    raw=raw,
                )
                observations_by_source[key] = observations_by_source.get(key, 0) + 1
                if outcome == "unchanged":
                    unchanged += 1
                else:
                    written += 1
                    inserted += int(outcome == "inserted")
                    updated += int(outcome == "updated")

            for receipt in acquisition.receipts:
                key = (receipt.provider, receipt.source)
                source, raw = receipts_by_source[key]
                if (receipt.source == TWSE_RWD_DAILY_TRADING_SOURCE_NAME
                    and receipt.provider == "twse_rwd" and receipt.resource_id == "MI_INDEX_ALLBUT0999"
                    and receipt.status_code == 200 and not receipt.error_message):
                    dates = {bar.end_at.astimezone(TAIWAN_TZ).date() for bar in acquisition.observations
                        if bar.lineage.source == receipt.source
                        and "OFFICIAL_FINAL_PENDING" not in bar.limitations
                        and bar.finalization in {BarFinalization.FINAL, BarFinalization.CORRECTED}}
                    # The independently parsed published aggregate can qualify
                    # while these same-receipt daily bars remain regular research.
                    if not dates:
                        early_dates = {bar.end_at.astimezone(TAIWAN_TZ).date() for bar in acquisition.observations
                            if bar.lineage.source == receipt.source and "OFFICIAL_FINAL_PENDING" in bar.limitations}
                        if len(early_dates) == 1:
                            try:
                                body = json.loads(raw.raw_text or "{}")
                                tables = body.get("tables", []) if isinstance(body, dict) else []
                                if any(isinstance(table, dict) and table.get("title") == "漲跌證券數合計"
                                       for table in tables):
                                    dates = early_dates
                            except (ValueError, TypeError):
                                limitations.append("OFFICIAL_AGGREGATE_RECEIPT_REJECTED")
                                logger.warning("Early breadth receipt %s has invalid JSON tables", raw.id)
                    if (not dates and isinstance(_requirement, RefreshRequirementV1)
                        and _requirement.dataset_id == "tw.market_breadth.daily"
                        and _requirement.from_date == _requirement.to_date
                        and getattr(_requirement.target, "scope_key", None) == "TWSE"):
                        dates = {_requirement.to_date}
                    if len(dates) == 1:
                        issue = _persist_published_breadth(self._db, raw, next(iter(dates)))
                        if issue:
                            limitations.append(issue)
                        else:
                            observations_by_source[key] = max(1, observations_by_source.get(key, 0))
                if (receipt.source == TPEX_MARKET_HIGHLIGHT_SOURCE_NAME
                    and receipt.provider == "tpex_openapi" and receipt.resource_id == "tpex_after_trading_highlight"
                    and receipt.parser_version == "tpex_published_breadth.v1"
                    and receipt.status_code == 200 and not receipt.error_message):
                    if (not isinstance(_requirement, RefreshRequirementV1)
                        or _requirement.from_date != _requirement.to_date
                        or getattr(_requirement.target, "scope_key", None) != "TPEX"):
                        raise ValueError("published TPEx breadth requires an exact venue/date refresh requirement")
                    issue = _persist_published_breadth(self._db, raw, _requirement.to_date, venue="TPEX")
                    if issue:
                        limitations.append(issue)
                    else:
                        observations_by_source[key] = 1
                if isinstance(receipt, StoredDailyReceipt):
                    continue
                self._quality_check(
                    source=source,
                    raw=raw,
                    receipt=receipt,
                    observation_count=observations_by_source.get(key, 0),
                    limitations=tuple(limitations),
                )
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise

        return PersistenceSummary(
            attempted=True,
            committed=True,
            receipts_written=sum(not isinstance(r, StoredDailyReceipt) for r in acquisition.receipts),
            observations_written=written,
            observations_inserted=inserted,
            observations_updated=updated,
            observations_unchanged=unchanged,
            raw_result_ids=tuple(raw_ids),
            limitations=tuple(dict.fromkeys(limitations)),
        )


__all__ = ["TaiwanOfficialDailyTransaction"]
