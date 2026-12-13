"""Atomic transaction owner for Taiwan current-session index and breadth."""

from __future__ import annotations

from datetime import datetime, timezone
import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.postgres_coordination import reserve_market_writes
from app.db.models import (
    RawFetchResult,
    SourceRegistry,
    TaiwanCurrentBreadthSnapshot,
    TaiwanCurrentIndexSnapshot,
    utc_now,
)
from app.market.tw_current_market_capabilities import (
    TW_CURRENT_BREADTH_CAPABILITY_ID,
    TW_CURRENT_INDEX_CAPABILITY_ID,
    current_source_binding,
)
from app.market_data.contracts import (
    MarketBreadthObservation,
    MarketIndexObservation,
    Quantity,
)
from app.market_data.gateway import (
    MarketBreadthAcquisitionResult,
    MarketIndexAcquisitionResult,
)
from app.market_data.integration_contracts import (
    DataRequirementV2,
    DatasetCapabilityRequest,
    DatasetTarget,
    PersistenceSummary,
    RawFetchReceiptV1,
)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("current market lineage timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


def _integer(quantity: Quantity | None) -> int | None:
    if quantity is None:
        return None
    if quantity.value != quantity.value.to_integral_value():
        raise ValueError("current index volume must be integral")
    return int(quantity.value)


class TaiwanCurrentMarketTransaction:
    def __init__(self, db: Session) -> None:
        self._db = db

    def _source(self, receipt: RawFetchReceiptV1, capability: str) -> SourceRegistry:
        binding = current_source_binding(
            provider=receipt.provider,
            source=receipt.source,
            capability_id=capability,
        )
        if (
            binding is None
            or receipt.resource_id != binding.descriptor.resource_id
            or receipt.parser_version != binding.parser_version
        ):
            raise ValueError("unsupported Taiwan current market receipt identity")
        source = (
            self._db.query(SourceRegistry)
            .filter(SourceRegistry.source_name == receipt.source)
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
                reliability_level=binding.descriptor.authority.value,
            )
            self._db.add(source)
            self._db.flush()
        return source

    def _raw(self, source: SourceRegistry, receipt: RawFetchReceiptV1) -> RawFetchResult:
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
        # The flush has preserved any caller work in this same transaction.
        # Refresh only the health clocks before comparing a potentially stale
        # identity-map SourceRegistry; do not expire/rollback the caller unit.
        self._db.refresh(source, attribute_names=["last_success_at", "last_error_at", "last_error_message"])
        success_at = source.last_success_at
        error_at = source.last_error_at
        if success_at is not None and success_at.tzinfo is None:
            success_at = success_at.replace(tzinfo=timezone.utc)
        if error_at is not None and error_at.tzinfo is None:
            error_at = error_at.replace(tzinfo=timezone.utc)
        if receipt.error_message is None:
            if success_at is None or fetched_at > success_at:
                source.last_success_at = fetched_at
            if error_at is None or fetched_at > error_at:
                source.last_error_at = None
                source.last_error_message = None
        elif (success_at is None or fetched_at >= success_at) and (error_at is None or fetched_at >= error_at):
            source.last_error_at = fetched_at
            source.last_error_message = receipt.error_message
        return raw

    def retain_index_history_receipt(self, receipt: RawFetchReceiptV1) -> int:
        """Persist the original dated HTTP response once, including its real fetch clock."""
        from app.db.write_coordination import run_with_sqlite_write_retry

        def publish():
            from app.db.postgres_coordination import reserve_market_writes
            reserve_market_writes(self._db, ["source:" + receipt.source])
            binding = current_source_binding(provider=receipt.provider, source=receipt.source)
            if not binding or binding.descriptor.resource_id not in {
                "tw.fugle.index.intraday_candles", "tw.fugle.index.historical_candles"
            }:
                raise ValueError("unsupported index turnover candle receipt")
            source = self._source(receipt, binding.descriptor.capability_id)
            prior = self._db.query(RawFetchResult.id, RawFetchResult.raw_text).filter_by(source_id=source.id, url=receipt.url,
                parser_version=receipt.parser_version, content_hash=receipt.content_hash, method="GET", status_code=200,
                error_message=None).order_by(RawFetchResult.id.desc()).first()
            equivalent = prior and prior.raw_text == receipt.raw_text and receipt.error_message is None
            rid = prior.id if equivalent else self._raw(source, receipt).id
            self._db.commit()
            return rid
        return run_with_sqlite_write_retry(self._db, publish, reserve_writer=True, reset_session_before_attempt=True)

    @staticmethod
    def _validate_identity(
        requirement: DataRequirementV2,
        observation: MarketIndexObservation | MarketBreadthObservation,
        receipt: RawFetchReceiptV1,
        capability: str,
    ) -> None:
        if not isinstance(requirement.target, DatasetTarget):
            raise ValueError("current market transaction requires dataset target")
        if requirement.request.capability_id != capability:
            raise ValueError("current market transaction capability mismatch")
        if (
            observation.lineage.provider != receipt.provider
            or observation.lineage.source != receipt.source
            or observation.lineage.content_hash != receipt.content_hash
            or observation.lineage.raw_contract_version != receipt.parser_version
        ):
            raise ValueError("current market observation raw identity mismatch")
        if observation.lineage.event_at is None:
            raise ValueError("current market observation requires event_at")

    def _upsert_index(
        self,
        requirement: DataRequirementV2,
        observation: MarketIndexObservation,
        *,
        source: SourceRegistry,
        raw: RawFetchResult,
        receipt: RawFetchReceiptV1,
    ) -> bool:
        self._validate_identity(
            requirement,
            observation,
            receipt,
            TW_CURRENT_INDEX_CAPABILITY_ID,
        )
        if observation.index_id != requirement.target.scope_key:
            raise ValueError("current index observation crossed target")
        event_at = observation.lineage.event_at
        existing = (
            self._db.query(TaiwanCurrentIndexSnapshot)
            .filter(TaiwanCurrentIndexSnapshot.provider == receipt.provider)
            .filter(TaiwanCurrentIndexSnapshot.source == receipt.source)
            .filter(TaiwanCurrentIndexSnapshot.index_id == observation.index_id)
            .filter(TaiwanCurrentIndexSnapshot.event_at == event_at)
            .populate_existing()
            .first()
        )
        if existing is not None:
            stored_fetch = existing.fetched_at
            if stored_fetch.tzinfo is None:
                stored_fetch = stored_fetch.replace(tzinfo=timezone.utc)
            if stored_fetch > receipt.fetched_at:
                return True
        values = {
            "source_id": source.id,
            "raw_result_id": raw.id,
            "provider": receipt.provider,
            "source": receipt.source,
            "authority": observation.lineage.authority.value,
            "raw_contract_version": observation.lineage.raw_contract_version,
            "index_id": observation.index_id,
            "venue": observation.venue,
            "trade_date": observation.trade_date,
            "event_at": event_at,
            "received_at": _as_utc(observation.lineage.received_at or receipt.fetched_at),
            "fetched_at": _as_utc(receipt.fetched_at),
            "session": observation.session.value,
            "close_value": float(observation.close_value),
            "price_change": float(observation.price_change),
            "previous_close_reference_json": (observation.previous_close_reference.model_dump_json()
                                              if observation.previous_close_reference else None),
            "trade_volume": _integer(observation.trade_volume),
            "trade_volume_unit": (
                observation.trade_volume.unit.value
                if observation.trade_volume is not None
                else None
            ),
            "trade_value": (
                int(observation.trade_value)
                if observation.trade_value is not None
                else None
            ),
            "currency": observation.currency,
            "transaction_count": observation.transaction_count,
            "observation_state": observation.state.value,
            "value_semantics": observation.value_semantics,
            "finalization": observation.finalization.value,
            "official": observation.official,
            "provisional": observation.provisional,
        }
        unchanged = existing is not None and all(
            getattr(existing, key) == value
            for key, value in values.items()
            if key not in {"raw_result_id", "fetched_at", "received_at"}
        )
        if existing is None:
            self._db.add(TaiwanCurrentIndexSnapshot(**values))
        else:
            for key, value in values.items():
                setattr(existing, key, value)
            existing.updated_at = utc_now()
        return unchanged

    def _upsert_breadth(
        self,
        requirement: DataRequirementV2,
        observation: MarketBreadthObservation,
        *,
        source: SourceRegistry,
        raw: RawFetchResult,
        receipt: RawFetchReceiptV1,
    ) -> bool:
        self._validate_identity(
            requirement,
            observation,
            receipt,
            TW_CURRENT_BREADTH_CAPABILITY_ID,
        )
        if observation.venue != requirement.target.scope_key:
            raise ValueError("current breadth observation crossed target")
        event_at = observation.lineage.event_at
        existing = (
            self._db.query(TaiwanCurrentBreadthSnapshot)
            .filter(TaiwanCurrentBreadthSnapshot.provider == receipt.provider)
            .filter(TaiwanCurrentBreadthSnapshot.source == receipt.source)
            .filter(TaiwanCurrentBreadthSnapshot.venue == observation.venue)
            .filter(TaiwanCurrentBreadthSnapshot.event_at == event_at)
            .populate_existing()
            .first()
        )
        if existing is not None:
            stored_fetch = existing.fetched_at
            if stored_fetch.tzinfo is None:
                stored_fetch = stored_fetch.replace(tzinfo=timezone.utc)
            if stored_fetch > receipt.fetched_at:
                return True
        decision_usable = (
            observation.state.value == "available"
            and observation.directional_unavailable_count == 0
        )
        values = {
            "source_id": source.id,
            "raw_result_id": raw.id,
            "provider": receipt.provider,
            "source": receipt.source,
            "authority": observation.lineage.authority.value,
            "raw_contract_version": observation.lineage.raw_contract_version,
            "venue": observation.venue,
            "trade_date": observation.trade_date,
            "event_at": event_at,
            "received_at": _as_utc(observation.lineage.received_at or receipt.fetched_at),
            "fetched_at": _as_utc(receipt.fetched_at),
            "session": observation.session.value,
            "scope": observation.scope,
            "universe_source": observation.universe_source,
            "universe_count": observation.universe_count,
            "advance_count": observation.advance_count,
            "decline_count": observation.decline_count,
            "unchanged_count": observation.unchanged_count,
            "received_unclassified_count": observation.unknown_count,
            "not_received_count": observation.missing_count,
            "price_states_json": json.dumps({
                code: state.model_copy(update={"lineage": state.lineage.model_copy(
                    update={"raw_receipt_id": f"raw_fetch_result:{raw.id}"}
                )}).model_dump(mode="json") if state.lineage.content_hash == observation.lineage.content_hash
                else state.model_dump(mode="json")
                for code, state in observation.price_states.items()
            }),
            "limits_json": observation.limits.model_dump_json() if observation.limits else None,
            "classification_diagnostics_json": json.dumps(observation.classification_diagnostics),
            "trade_value": (
                int(observation.trade_value)
                if observation.trade_value is not None
                else None
            ),
            "currency": observation.currency,
            "observation_state": observation.state.value,
            "price_semantics": observation.price_semantics,
            "auction_observation_json": (
                observation.auction.model_copy(update={"lineage": observation.auction.lineage.model_copy(
                    update={"raw_receipt_id": f"raw_fetch_result:{raw.id}"},
                )}).model_dump_json() if observation.auction else None
            ),
            "acquisition_diagnostics_json": (
                observation.acquisition_diagnostics.model_dump_json()
                if observation.acquisition_diagnostics else None
            ),
            "official": observation.official,
            "provisional": observation.provisional,
            "decision_usable": decision_usable,
            "limitations_json": json.dumps(
                [
                    code
                    for condition, code in (
                        (observation.unknown_count > observation.valid_no_trade_count, "RECEIVED_UNCLASSIFIED"),
                        (observation.missing_count > 0, "UNIVERSE_NOT_RECEIVED"),
                        (observation.trade_value is None, "TRADE_VALUE_UNAVAILABLE"),
                    )
                    if condition
                ]
                + [
                    "TW_BREADTH_COVERAGE_REASONS:"
                    + json.dumps(
                        observation.coverage_reason_counts,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                    "TW_BREADTH_TRADE_VALUE:" + json.dumps({
                        "trade_value_semantics": observation.trade_value_semantics,
                        "trade_value_is_estimate": observation.trade_value_is_estimate,
                    }, sort_keys=True)
                ]
            ),
        }
        unchanged = existing is not None and all(
            getattr(existing, key) == value
            for key, value in values.items()
            if key not in {"raw_result_id", "fetched_at", "received_at"}
        )
        if existing is None:
            self._db.add(TaiwanCurrentBreadthSnapshot(**values))
        else:
            for key, value in values.items():
                setattr(existing, key, value)
            existing.updated_at = utc_now()
        return unchanged

    def _persist(
        self,
        requirement: DataRequirementV2,
        acquisition: MarketIndexAcquisitionResult | MarketBreadthAcquisitionResult,
        *,
        capability: str,
    ) -> PersistenceSummary:
        if not isinstance(requirement.request, DatasetCapabilityRequest):
            raise ValueError("current market transaction requires dataset capability")
        if requirement.request.capability_id != capability:
            raise ValueError("current market transaction capability mismatch")
        if not acquisition.summary.attempted:
            raise ValueError("transaction cannot persist non-attempted acquisition")
        stored: dict[tuple[str, str], tuple[SourceRegistry, RawFetchResult, RawFetchReceiptV1]] = {}
        raw_ids: list[int] = []
        written = unchanged = 0
        reused = set()
        try:
            # Acquisition is complete. Pin fresh precedence reads by obtaining
            # SQLite write admission inside this owner, never in a read path.
            # Borrowed physical transactions keep their existing unit; a stale
            # read snapshot fails/rolls back normally and is never replayed here.
            connection = self._db.connection()
            if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            reserve_market_writes(self._db, ("source:" + r.source for r in acquisition.receipts))
            for receipt in acquisition.receipts:
                key = (receipt.provider, receipt.source)
                if key in stored or key in reused:
                    raise ValueError("duplicate current market provider/source receipt")
                source = self._source(receipt, capability)
                if (capability == TW_CURRENT_BREADTH_CAPABILITY_ID and acquisition.summary.external_calls == 0
                        and "PROVIDER_CACHE_REUSED" in acquisition.summary.limitations):
                    for observation in acquisition.observations:
                        if (observation.lineage.provider, observation.lineage.source) != key:
                            continue
                        self._validate_identity(requirement, observation, receipt, capability)
                        if observation.venue != requirement.target.scope_key:
                            raise ValueError("current breadth observation crossed target")
                        diagnostics = observation.acquisition_diagnostics
                        if not diagnostics or not diagnostics.receipt_evidence_id:
                            continue
                        # The digest includes the venue scan UUID. A different
                        # transport with identical prices still gets its own receipt.
                        # Bound the lookup by this acquisition's digest before testing
                        # provenance. SQLite otherwise scans a venue's receipt history
                        # in id order while the current-market transaction owns the writer.
                        raw = RawFetchResult
                        matches = select(raw.id, raw.source_id, raw.url, raw.method,
                            raw.parser_version, raw.error_message).where(
                            raw.content_hash == receipt.content_hash
                        ).cte("digest_receipts").prefix_with("MATERIALIZED", dialect="sqlite")
                        prior_id = self._db.scalar(select(matches.c.id).where(
                            matches.c.source_id == source.id, matches.c.url == receipt.url,
                            matches.c.method == receipt.method, matches.c.parser_version == receipt.parser_version,
                            matches.c.error_message.is_(None),
                        ).order_by(matches.c.id).limit(1))
                        if prior_id is not None:
                            raw_ids.append(prior_id)
                            reused.add(key)
                            break
                    if key in reused:
                        continue
                raw = self._raw(source, receipt)
                stored[key] = (source, raw, receipt)
                raw_ids.append(raw.id)
            for observation in acquisition.observations:
                if (observation.lineage.provider, observation.lineage.source) in reused:
                    unchanged += 1
                    continue
                matched = stored.get(
                    (observation.lineage.provider, observation.lineage.source)
                )
                if matched is None:
                    raise ValueError("current market observation has no raw receipt")
                source, raw, receipt = matched
                is_unchanged = (
                    self._upsert_index(
                        requirement,
                        observation,
                        source=source,
                        raw=raw,
                        receipt=receipt,
                    )
                    if isinstance(observation, MarketIndexObservation)
                    else self._upsert_breadth(
                        requirement,
                        observation,
                        source=source,
                        raw=raw,
                        receipt=receipt,
                    )
                )
                if is_unchanged:
                    unchanged += 1
                else:
                    written += 1
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        return PersistenceSummary(
            attempted=True,
            committed=True,
            receipts_written=len(acquisition.receipts) - len(reused),
            observations_written=written,
            observations_unchanged=unchanged,
            raw_result_ids=tuple(raw_ids),
            limitations=acquisition.summary.limitations,
        )

    def persist_market_index_acquisition(
        self,
        requirement: DataRequirementV2,
        acquisition: MarketIndexAcquisitionResult,
    ) -> PersistenceSummary:
        return self._persist(
            requirement,
            acquisition,
            capability=TW_CURRENT_INDEX_CAPABILITY_ID,
        )

    def persist_market_breadth_acquisition(
        self,
        requirement: DataRequirementV2,
        acquisition: MarketBreadthAcquisitionResult,
    ) -> PersistenceSummary:
        return self._persist(
            requirement,
            acquisition,
            capability=TW_CURRENT_BREADTH_CAPABILITY_ID,
        )


__all__ = ["TaiwanCurrentMarketTransaction"]
