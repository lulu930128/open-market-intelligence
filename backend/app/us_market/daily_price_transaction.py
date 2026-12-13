"""Explicit transaction owner for US daily raw receipts and canonical bars."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal
import json
from sqlalchemy import tuple_
from app.utils.owner_checkpoint import OwnerOutcomeUnknown

from sqlalchemy.orm import Session

from app.db.models import RawFetchResult, SourceRegistry, USDailyPrice, MarketDatasetCoverageCheckpoint
from app.db.postgres_coordination import eod_write_key, reserve_market_writes
from app.market_data.contracts import (
    BarFinalization,
    InstrumentType,
    Market,
    QuantityUnit,
)
from app.market_data.gateway import BarAcquisitionResult
from app.market_data.integration_contracts import (
    BarCapabilityRequest,
    DataRequirementV2,
    PersistenceSummary,
    RawFetchReceiptV1,
    RefreshRequirementV1,
)
from app.us_market.market_data.descriptors import (
    ALPACA_BATCH_DAILY_RESOURCE_ID,
    us_daily_descriptor_for_resource,
    us_provider_auth_type,
)


def _same_value(current: object, incoming: object) -> bool:
    if isinstance(current, datetime) and isinstance(incoming, datetime):
        current_utc = (
            current.replace(tzinfo=timezone.utc)
            if current.tzinfo is None or current.utcoffset() is None
            else current.astimezone(timezone.utc)
        )
        incoming_utc = (
            incoming.replace(tzinfo=timezone.utc)
            if incoming.tzinfo is None or incoming.utcoffset() is None
            else incoming.astimezone(timezone.utc)
        )
        return current_utc == incoming_utc
    return current == incoming


class USDailyPriceTransaction:
    def __init__(self, db: Session) -> None:
        self._db = db

    def reconcile_bar_acquisition(self, acquisition: BarAcquisitionResult) -> str:
        """Read-only proof after an uncertain commit; never replay external IO."""
        from app.us_market.daily_price_eligibility import us_daily_exact_volume

        with self._db.no_autoflush:
            seen = {}
            for receipt in acquisition.receipts:
                raw = (self._db.query(RawFetchResult).join(SourceRegistry)
                       .filter(SourceRegistry.source_name == receipt.source,
                               RawFetchResult.content_hash == receipt.content_hash,
                               RawFetchResult.parser_version == receipt.parser_version, RawFetchResult.url == receipt.url,
                               RawFetchResult.fetched_at == receipt.fetched_at.astimezone(timezone.utc)).first())
                if raw is None:
                    return "unknown"
                seen[(receipt.provider, receipt.source)] = raw.id
            by_key = {}
            keys = [(o.lineage.provider, o.instrument.symbol, o.end_at.date()) for o in acquisition.observations]
            for offset in range(0, len(keys), 250):
                for row in self._db.query(USDailyPrice).populate_existing().filter(
                    tuple_(USDailyPrice.provider, USDailyPrice.symbol, USDailyPrice.trade_date).in_(keys[offset:offset + 250])
                ).all():
                    by_key[(row.provider, row.symbol, row.trade_date)] = row
            for observation, key in zip(acquisition.observations, keys):
                row = by_key.get(key)
                if (row is None or row.raw_payload_hash != observation.lineage.content_hash or row.price_basis != "raw"
                        or row.raw_result_id != seen.get((observation.lineage.provider, observation.lineage.source))
                        or not _same_value(row.fetched_at, observation.lineage.fetched_at)):
                    return "unknown"
                if any(Decimal(str(getattr(row, field))) != getattr(observation, field)
                       for field in ("open_price", "high_price", "low_price", "close_price")):
                    return "unknown"
                if us_daily_exact_volume(row) != (observation.volume.value if observation.volume else None):
                    return "unknown"
        return "committed" if acquisition.receipts else "unknown"

    def _source(self, receipt: RawFetchReceiptV1) -> SourceRegistry:
        source = (
            self._db.query(SourceRegistry)
            .filter(SourceRegistry.source_name == receipt.source)
            .first()
        )
        if source is None:
            descriptor = us_daily_descriptor_for_resource(receipt.resource_id)
            if descriptor.provider_key != receipt.provider:
                raise ValueError("receipt provider/resource registration mismatch")
            source = SourceRegistry(
                source_name=receipt.source,
                source_type="api",
                category="market_data",
                endpoint_url=(receipt.url.partition("?")[0] if receipt.url and
                              receipt.resource_id == ALPACA_BATCH_DAILY_RESOURCE_ID else receipt.url),
                enabled=True,
                priority=descriptor.priority,
                parser_type=receipt.parser_version,
                auth_type=us_provider_auth_type(receipt.provider),
                reliability_level="vendor",
            )
            self._db.add(source)
            self._db.flush()
        return source

    def _raw_receipt(
        self,
        source: SourceRegistry,
        receipt: RawFetchReceiptV1,
    ) -> tuple[RawFetchResult, bool]:
        existing = (
            self._db.query(RawFetchResult)
            .filter(RawFetchResult.source_id == source.id)
            .filter(RawFetchResult.content_hash == receipt.content_hash)
            .filter(RawFetchResult.parser_version == receipt.parser_version)
            .filter(RawFetchResult.url == receipt.url)
            .filter(RawFetchResult.fetched_at == receipt.fetched_at.astimezone(timezone.utc))
            .first()
        )
        if existing is not None:
            return existing, False
        raw = RawFetchResult(
            source_id=source.id,
            fetched_at=receipt.fetched_at.astimezone(timezone.utc),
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
        return raw, True

    def _invalidate_distribution(self, changes: dict[date, set[str]], raw_ids: list[int]) -> None:
        """Invalidate only dependent checkpoints, in the bar-write transaction.

        No GET scan or new revision store. Both the selected date and its next
        session can depend on a corrected row (as price or comparison close).
        """
        from app.market_data.eod_coverage import US_DATASET_ID, US_SCOPE_KEY
        from app.us_market.trading_calendar import next_us_trading_day

        dependencies = defaultdict(set)
        for day, symbols in changes.items():
            dependencies[day].update(symbols)
            dependencies[next_us_trading_day(day)].update(symbols)
        dates = sorted(dependencies)
        for offset in range(0, len(dates), 250):
            rows = self._db.query(MarketDatasetCoverageCheckpoint).populate_existing().filter(
                MarketDatasetCoverageCheckpoint.dataset_id == US_DATASET_ID,
                MarketDatasetCoverageCheckpoint.scope_key == US_SCOPE_KEY,
                MarketDatasetCoverageCheckpoint.expected_trade_date.in_(dates[offset:offset + 250]),
            ).all()
            for row in rows:
                detail = json.loads(row.detail_json or "{}")
                snapshot = detail.get("us_sector_distribution")
                if not isinstance(snapshot, dict):
                    continue
                if "US_DAILY_EVIDENCE_REVISED_REBUILD_REQUIRED" in snapshot.get("limitations", []):
                    continue  # The first committed invalidation already requests a rebuild.
                members = {item.get("symbol") for item in detail.get("symbol_classifications", [])
                           if isinstance(item, dict) and item.get("classification") != "not_eligible"}
                if (members and None not in members and len(members) == row.universe_count
                        and members.isdisjoint(dependencies[row.expected_trade_date])):
                    continue
                snapshot["freshness_status"] = "stale"
                snapshot["status"] = "partial"
                snapshot["limitations"] = list(dict.fromkeys([
                    *snapshot.get("limitations", []), "US_DAILY_EVIDENCE_REVISED_REBUILD_REQUIRED",
                ]))
                snapshot.setdefault("provenance", {})["daily_revision_invalidation"] = {
                    "raw_result_ids": raw_ids,
                    "reason": "US_DAILY_EVIDENCE_REVISED_REBUILD_REQUIRED",
                }
                row.detail_json = json.dumps(detail, ensure_ascii=False)

    def persist_bar_acquisition(
        self,
        requirement: DataRequirementV2 | RefreshRequirementV1,
        acquisition: BarAcquisitionResult,
    ) -> PersistenceSummary:
        if not acquisition.summary.attempted:
            raise ValueError("transaction cannot persist a non-attempted acquisition")
        if isinstance(requirement, DataRequirementV2):
            if not isinstance(requirement.request, BarCapabilityRequest):
                raise ValueError("US daily transaction requires a bar request")
            if requirement.request.price_basis != "raw":
                raise ValueError("US daily canonical persistence currently requires raw prices")

        receipt_index: dict[tuple[str, str], tuple[SourceRegistry, RawFetchResult, str | None]] = {}
        raw_ids: list[int] = []
        receipts_written = 0
        observations_written = 0
        observations_inserted = 0
        observations_updated = 0
        observations_unchanged = 0
        changes: dict[date, set[str]] = defaultdict(set)
        if self._db.new or self._db.dirty or self._db.deleted:
            raise ValueError("US daily transaction requires a clean Session")
        commit_started = False
        batch_daily = any(receipt.resource_id == ALPACA_BATCH_DAILY_RESOURCE_ID for receipt in acquisition.receipts)
        new_prices = []
        try:
            if self._db.get_bind().dialect.name == "postgresql":
                from app.us_market.trading_calendar import next_us_trading_day

                # One date can change today's distribution and the next
                # session's comparison. Reserve both in the same lock order
                # as publication. Lock count scales with dates, not symbols.
                dates = {o.end_at.date() for o in acquisition.observations}
                reserve_market_writes(self._db, {"source:" + r.source for r in acquisition.receipts}
                    | {eod_write_key("US", d) for d in dates | {next_us_trading_day(day) for day in dates}})
            for receipt in acquisition.receipts:
                key = (receipt.provider, receipt.source)
                if key in receipt_index:
                    raise ValueError("duplicate provider/source receipt in acquisition")
                source = self._source(receipt)
                raw, created = self._raw_receipt(source, receipt)
                bar_url = (raw.url.partition("?")[0] if raw.url and
                           receipt.resource_id == ALPACA_BATCH_DAILY_RESOURCE_ID else raw.url)
                receipt_index[key] = (source, raw, bar_url)
                raw_ids.append(raw.id)
                receipts_written += int(created)

            # Bounded batch lookup, not one SELECT per stock. No destructive replacement.
            identities = {(o.lineage.provider, o.instrument.symbol, o.end_at.date()) for o in acquisition.observations}
            if len(identities) != len(acquisition.observations):
                raise ValueError("duplicate canonical observation identity")
            existing = {}
            keys = sorted(identities)
            for offset in range(0, len(keys), 250):
                for row in self._db.query(USDailyPrice).populate_existing().filter(
                    tuple_(USDailyPrice.provider, USDailyPrice.symbol, USDailyPrice.trade_date).in_(keys[offset:offset + 250])
                ).all():
                    existing[(row.provider, row.symbol, row.trade_date)] = row
            for observation in acquisition.observations:
                if observation.instrument.market is not Market.US:
                    raise ValueError("US daily transaction requires market=US")
                if observation.interval != "1d":
                    raise ValueError("US daily transaction requires interval=1d")
                if observation.finalization not in {
                    BarFinalization.FINAL,
                    BarFinalization.CORRECTED,
                }:
                    raise ValueError("US daily transaction requires final/corrected bars")
                key = (
                    observation.lineage.provider,
                    observation.lineage.source,
                )
                source_raw = receipt_index.get(key)
                if source_raw is None:
                    raise ValueError(
                        "canonical observation has no matching raw provider/source receipt"
                    )
                source, raw, bar_url = source_raw
                if observation.lineage.content_hash != raw.content_hash:
                    raise ValueError("canonical observation content hash mismatches receipt")
                if not _same_value(raw.fetched_at, observation.lineage.fetched_at):
                    raise ValueError("US_DAILY_RECEIPT_CLOCK_MISMATCH")
                trade_date = observation.end_at.date()
                row = existing.get((observation.lineage.provider, observation.instrument.symbol, trade_date))
                if row is not None and row.fetched_at is not None:
                    stored_at = row.fetched_at.replace(tzinfo=timezone.utc) if row.fetched_at.tzinfo is None else row.fetched_at
                    if stored_at > observation.lineage.fetched_at:
                        observations_unchanged += 1
                        continue
                    if stored_at == observation.lineage.fetched_at and row.raw_payload_hash != raw.content_hash:
                        raise ValueError("US_DAILY_RECEIPT_TIME_CONFLICT")
                volume_status = observation.volume_status
                if volume_status is None:
                    raise ValueError("US daily canonical bar requires volume_status")
                if observation.instrument.instrument_type is InstrumentType.INDEX:
                    if volume_status != "not_applicable" or observation.volume is not None:
                        raise ValueError(
                            "US index daily volume must be null and not_applicable"
                        )
                elif (
                    volume_status != "observed"
                    or observation.volume is None
                    or observation.volume.unit is not QuantityUnit.SHARE
                ):
                    raise ValueError("stock/ETF daily volume must be observed shares")
                if observation.price_basis != "raw":
                    raise ValueError("US daily canonical bar requires explicit raw price basis")
                exact_volume = observation.volume.value if observation.volume else None
                volume_text = format(exact_volume, "f") if exact_volume is not None else None
                if volume_text is not None and len(volume_text) > 64:
                    raise ValueError("canonical volume exceeds exact storage bound")
                volume = (int(exact_volume) if exact_volume is not None
                          and exact_volume == exact_volume.to_integral_value()
                          and exact_volume <= 9223372036854775807 else None)
                incoming = {
                    "open_price": float(observation.open_price),
                    "high_price": float(observation.high_price),
                    "low_price": float(observation.low_price),
                    "close_price": float(observation.close_price),
                    "trade_volume": volume,
                    "trade_volume_decimal": volume_text,
                    "source_id": source.id,
                    "raw_result_id": raw.id,
                    "raw_payload_hash": raw.content_hash,
                    "fetched_at": raw.fetched_at,
                    "authority": observation.lineage.authority.value,
                    "raw_contract_version": observation.lineage.raw_contract_version,
                    "event_at": observation.lineage.event_at.astimezone(timezone.utc),
                    "finalization": observation.finalization.value,
                    "price_basis": observation.price_basis,
                    "volume_unit": "shares" if exact_volume is not None else None,
                    "volume_status": volume_status,
                }
                if row is None:
                    values = dict(
                        provider=observation.lineage.provider,
                        symbol=observation.instrument.symbol,
                        trade_date=trade_date,
                        currency="USD",
                        source_url=bar_url,
                        **incoming,
                    )
                    if batch_daily:
                        new_prices.append(values)
                    else:
                        self._db.add(USDailyPrice(**values))
                    observations_written += 1
                    observations_inserted += 1
                    changes[trade_date].add(observation.instrument.symbol)
                else:
                    revised = any(not _same_value(getattr(row, name), incoming[name])
                        for name in ("open_price", "high_price", "low_price", "close_price",
                                     "trade_volume_decimal", "price_basis", "volume_status"))
                    if revised or row.finalization == BarFinalization.CORRECTED.value:
                        incoming["finalization"] = BarFinalization.CORRECTED.value
                    unchanged = all(
                        _same_value(getattr(row, name), value)
                        for name, value in incoming.items()
                    )
                    for name, value in incoming.items():
                        setattr(row, name, value)
                    if unchanged:
                        observations_unchanged += 1
                    else:
                        row.source_url = bar_url
                        observations_written += 1
                        observations_updated += 1
                        changes[trade_date].add(observation.instrument.symbol)
            if new_prices:
                self._db.execute(USDailyPrice.__table__.insert(), new_prices)
            if changes:
                self._invalidate_distribution(changes, raw_ids)
            self._db.flush()
            commit_started = True
            self._db.commit()
        except Exception as exc:
            try:
                self._db.rollback()
            except Exception as rollback_exc:
                raise OwnerOutcomeUnknown("US_DAILY_ROLLBACK_OUTCOME_UNKNOWN") from rollback_exc
            if commit_started:
                raise OwnerOutcomeUnknown("US_DAILY_COMMIT_OUTCOME_UNKNOWN_RECONCILE_BEFORE_RETRY") from exc
            raise
        from app.us_market.intraday_read_model_cache import invalidate_us_intraday_read_cache

        for symbol in {symbol for symbols in changes.values() for symbol in symbols}:
            invalidate_us_intraday_read_cache(symbol)
        return PersistenceSummary(
            attempted=True,
            committed=True,
            receipts_written=receipts_written,
            observations_written=observations_written,
            observations_inserted=observations_inserted,
            observations_updated=observations_updated,
            observations_unchanged=observations_unchanged,
            raw_result_ids=tuple(dict.fromkeys(raw_ids)),
            limitations=acquisition.summary.limitations,
        )


__all__ = ["USDailyPriceTransaction"]
