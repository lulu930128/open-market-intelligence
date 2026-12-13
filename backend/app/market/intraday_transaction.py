"""Atomic transaction owner for canonical Taiwan intraday bars."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.db.postgres_coordination import reserve_market_writes
from app.db.models import (
    MarketIntradayBar,
    MarketIntradayBarLineage,
    RawFetchResult,
    SourceRegistry,
)
from app.market.tw_instrument import resolve_taiwan_instrument
from app.market.tw_intraday_capabilities import (
    TW_INTRADAY_BARS_CAPABILITY_ID,
    intraday_source_binding,
)
from app.market_data.contracts import BarObservation, Market, Quantity
from app.market_data.gateway import BarAcquisitionResult
from app.market_data.integration_contracts import (
    BarCapabilityRequest,
    DataRequirementV2,
    InstrumentTarget,
    PersistenceSummary,
    RawFetchReceiptV1,
)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("intraday lineage timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


def _number(value: Decimal | None) -> float | None:
    return float(value) if value is not None else None


def _integer(quantity: Quantity | None) -> int | None:
    if quantity is None:
        return None
    if quantity.value != quantity.value.to_integral_value():
        raise ValueError("intraday volume must contain integral shares")
    return int(quantity.value)


class TaiwanIntradayBarTransaction:
    def __init__(self, db: Session) -> None:
        self._db = db

    def _source(self, receipt: RawFetchReceiptV1) -> SourceRegistry:
        binding = intraday_source_binding(
            provider=receipt.provider,
            source=receipt.source,
            resource_id=receipt.resource_id,
        )
        if binding is None or receipt.parser_version != binding.parser_version:
            raise ValueError("unsupported Taiwan intraday receipt identity")
        source = (
            self._db.query(SourceRegistry)
            .filter(SourceRegistry.source_name == receipt.source)
            .populate_existing()
            .first()
        )
        if source is None:
            source = SourceRegistry(
                source_name=receipt.source,
                source_type=binding.source_type,
                category="market_data",
                endpoint_url=receipt.url,
                enabled=True,
                priority=binding.descriptor.priority,
                parser_type=binding.parser_version,
                auth_type=binding.auth_type,
                reliability_level=binding.reliability_level,
            )
            self._db.add(source)
            self._db.flush()
        return source

    def _raw(
        self,
        source: SourceRegistry,
        receipt: RawFetchReceiptV1,
    ) -> RawFetchResult:
        fetched_at = _as_utc(receipt.fetched_at)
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
        clocks = [v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v
                  for v in (source.last_success_at, source.last_error_at) if v is not None]
        if clocks and max(clocks) > fetched_at:
            return raw
        if receipt.error_message is None:
            source.last_success_at = fetched_at
            source.last_error_at = None
            source.last_error_message = None
        else:
            source.last_error_at = fetched_at
            source.last_error_message = receipt.error_message
        return raw

    @staticmethod
    def _validate_observation(
        requirement: DataRequirementV2,
        observation: BarObservation,
        receipt: RawFetchReceiptV1,
    ) -> None:
        if not isinstance(requirement.target, InstrumentTarget):
            raise ValueError("intraday transaction requires instrument target")
        if observation.instrument != requirement.target.instrument:
            raise ValueError("intraday observation crossed requested instrument")
        if observation.instrument.market is not Market.TW:
            raise ValueError("intraday transaction requires market=TW")
        if requirement.request.interval != "1m" or observation.interval != "1m":
            raise ValueError("TW_BASE_BAR_INTERVAL_REQUIRED")
        if observation.interval != requirement.request.interval:
            raise ValueError("intraday observation interval mismatch")
        if (
            observation.start_at.second != 0
            or observation.start_at.microsecond != 0
            or observation.end_at - observation.start_at != timedelta(minutes=1)
        ):
            raise ValueError("Taiwan canonical 1m bar is not minute-grid aligned")
        if (
            observation.lineage.provider != receipt.provider
            or observation.lineage.source != receipt.source
            or observation.lineage.content_hash != receipt.content_hash
        ):
            raise ValueError("intraday observation raw identity mismatch")
        parser = observation.lineage.raw_contract_version
        if not (
            parser == receipt.parser_version
            or parser.startswith(f"{receipt.parser_version}+")
        ):
            raise ValueError("intraday observation parser identity mismatch")
        if observation.lineage.event_at is None:
            raise ValueError("intraday observation requires event_at")

    def _time_key(self, value: datetime) -> datetime:
        # SQLite stores the supplied local wall time, PostgreSQL stores the instant.
        return value.replace(tzinfo=None) if self._db.get_bind().dialect.name == "sqlite" else value

    def _load_existing(self, instrument, observations):
        # Stream, current and historical HTTP share a provider and uniqueness
        # key. Reserve it before reading. One typed projection avoids loading
        # two ORM graphs and issuing one UPDATE per existing minute.
        parent, lineage = MarketIntradayBar.__table__, MarketIntradayBarLineage.__table__
        times_by_provider = {}
        for bar in observations:
            times_by_provider.setdefault(bar.lineage.provider, set()).add(bar.start_at)
        existing = {}
        for provider, times in times_by_provider.items():
            ordered = sorted(times)
            page_size = len(ordered) if self._db.get_bind().dialect.name == "postgresql" else 400
            for offset in range(0, len(ordered), page_size):
                query = select(parent, lineage.c.fetched_at).outerjoin(
                    lineage, lineage.c.bar_id == parent.c.id
                ).where(
                    parent.c.provider == provider, parent.c.stock_id == instrument.symbol,
                    parent.c.interval == "1m", parent.c.bar_time.in_(ordered[offset:offset + page_size]),
                )
                for row in self._db.connection().execute(query).mappings():
                    if (row.canonical_market != Market.TW.value or row.venue != instrument.venue
                            or row.instrument_type != instrument.instrument_type.value):
                        raise ValueError("INTRADAY_BAR_IDENTITY_CONFLICT")
                    existing[(provider, self._time_key(row.bar_time))] = row
        return existing

    @staticmethod
    def _values(observation, source, raw, receipt):
        parent = {
            "source_id": source.id, "provider": receipt.provider, "stock_id": observation.instrument.symbol,
            "market": observation.instrument.venue, "canonical_market": Market.TW.value,
            "venue": observation.instrument.venue, "instrument_type": observation.instrument.instrument_type.value,
            "symbol": observation.instrument.symbol, "interval": observation.interval, "bar_time": observation.start_at,
            "open_price": _number(observation.open_price), "high_price": _number(observation.high_price),
            "low_price": _number(observation.low_price), "close_price": _number(observation.close_price),
            "trade_volume": _integer(observation.volume),
            "trade_value": int(observation.turnover_value) if observation.turnover_value is not None else None,
            "source": receipt.source, "source_url": receipt.url,
        }
        lineage = {
            "source_id": source.id, "raw_result_id": raw.id, "provider": receipt.provider, "source": receipt.source,
            "authority": observation.lineage.authority.value,
            "raw_contract_version": observation.lineage.raw_contract_version,
            "event_at": observation.lineage.event_at,
            "received_at": _as_utc(observation.lineage.received_at or receipt.fetched_at),
            "fetched_at": _as_utc(receipt.fetched_at), "finalization": observation.finalization.value,
            "source_interval": "1m", "calculation_version": None, "component_raw_result_ids_json": None,
        }
        return parent, lineage

    def _write_observations(self, instrument, observations, stored):
        existing = self._load_existing(instrument, observations)
        new, changed, unchanged = 0, 0, 0
        parents, evidence = {}, {}
        for bar in observations:
            source, raw, receipt = stored[(bar.lineage.provider, bar.lineage.source)]
            key = receipt.provider, self._time_key(bar.start_at)
            previous = existing.get(key)
            if previous is not None and previous.fetched_at is not None:
                before = previous.fetched_at
                if before.tzinfo is None:
                    before = before.replace(tzinfo=timezone.utc)
                if before > receipt.fetched_at:
                    unchanged += 1
                    continue
            values, lineage = self._values(bar, source, raw, receipt)
            if key in parents:
                if parents[key] != values or evidence[key] != lineage:
                    raise ValueError("INTRADAY_DUPLICATE_MINUTE_CONFLICT")
                unchanged += 1
                continue
            if previous is None:
                new += 1
            elif all(previous[k] == v for k, v in values.items() if k != "bar_time"):
                unchanged += 1
            else:
                changed += 1
            parents[key] = values
            evidence[key] = lineage
        if not parents:
            return new, changed, unchanged

        connection = self._db.connection()
        insert = pg_insert if connection.dialect.name == "postgresql" else sqlite_insert
        table = MarketIntradayBar.__table__
        stmt = insert(table)
        keys = ("provider", "stock_id", "interval", "bar_time")
        stmt = stmt.on_conflict_do_update(
            index_elements=keys,
            set_={k: stmt.excluded[k] for k in (*next(iter(parents.values())), "updated_at") if k not in keys},
            where=(table.c.canonical_market == Market.TW.value) & (table.c.venue == instrument.venue)
                  & (table.c.instrument_type == instrument.instrument_type.value),
        ).returning(table.c.provider, table.c.bar_time, table.c.id)
        # RETURNING order is not a contract. Bind children by natural key.
        links = [dict(evidence[(provider, self._time_key(stamp))], bar_id=row_id)
                 for provider, stamp, row_id in connection.execute(stmt, list(parents.values()))]
        if len(links) != len(parents):
            raise ValueError("INTRADAY_BAR_IDENTITY_CONFLICT")
        link = MarketIntradayBarLineage.__table__
        stmt = insert(link)
        stmt = stmt.on_conflict_do_update(
            index_elements=["bar_id"],
            set_={k: stmt.excluded[k] for k in (*links[0], "updated_at") if k != "bar_id"},
            where=link.c.fetched_at <= stmt.excluded.fetched_at,
        ).returning(link.c.bar_id)
        if len(connection.execute(stmt, links).all()) != len(links):
            # Never commit a newer lineage paired with an older parent.
            raise ValueError("INTRADAY_LINEAGE_REVISION_CHANGED")
        return new, changed, unchanged

    def persist_bar_acquisition(
        self,
        requirement: DataRequirementV2,
        acquisition: BarAcquisitionResult,
    ) -> PersistenceSummary:
        if not isinstance(requirement.request, BarCapabilityRequest) or (
            requirement.request.capability_id != TW_INTRADAY_BARS_CAPABILITY_ID
        ):
            raise ValueError("intraday transaction capability mismatch")
        if not acquisition.summary.attempted:
            raise ValueError("transaction cannot persist non-attempted acquisition")
        inserted = updated = unchanged = 0
        raw_ids: list[int] = []
        stored: dict[tuple[str, str], tuple[SourceRegistry, RawFetchResult, RawFetchReceiptV1]] = {}
        try:
            reserve_market_writes(self._db, {"source:" + r.source for r in acquisition.receipts} |
                {f"tw-bar:{b.lineage.provider}:{b.instrument.symbol}" for b in acquisition.observations})
            for receipt in acquisition.receipts:
                key = (receipt.provider, receipt.source)
                if key in stored:
                    raise ValueError("duplicate intraday provider/source receipt")
                source = self._source(receipt)
                raw = self._raw(source, receipt)
                stored[key] = (source, raw, receipt)
                raw_ids.append(raw.id)
            if acquisition.observations:
                if not isinstance(requirement.target, InstrumentTarget):
                    raise ValueError("intraday transaction requires instrument target")
                instrument = resolve_taiwan_instrument(self._db, requirement.target.instrument.symbol)
                for bar in acquisition.observations:
                    matched = stored.get((bar.lineage.provider, bar.lineage.source))
                    if matched is None:
                        raise ValueError("intraday observation has no raw receipt")
                    self._validate_observation(requirement, bar, matched[2])
                    if instrument != bar.instrument:
                        raise ValueError("intraday observation instrument identity mismatch")
                inserted, updated, unchanged = self._write_observations(instrument, acquisition.observations, stored)
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        return PersistenceSummary(
            attempted=True,
            committed=True,
            receipts_written=len(acquisition.receipts),
            observations_written=inserted + updated,
            observations_inserted=inserted,
            observations_updated=updated,
            observations_unchanged=unchanged,
            raw_result_ids=tuple(raw_ids),
            limitations=acquisition.summary.limitations,
        )


__all__ = ["TaiwanIntradayBarTransaction"]
