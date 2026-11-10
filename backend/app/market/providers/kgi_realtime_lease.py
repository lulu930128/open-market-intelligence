"""KGI implementation port for the shared persistent viewer-lease owner."""

from __future__ import annotations

from app.market.providers.kgi_canonical import KGI_PROVIDER
from app.market.providers.kgi_superpy import (
    acquire_kgi_superpy_quote_lease,
    get_kgi_superpy_quote_lease_summary,
    get_kgi_superpy_quote_runtime_status,
    get_kgi_superpy_quote_snapshot,
    get_kgi_superpy_market_stream_snapshot,
    heartbeat_kgi_superpy_quote_lease,
    release_kgi_superpy_quote_lease,
)
from app.market.providers.kgi_realtime_acquisition import (
    KgiRealtimeAcquisitionAdapter,
    KgiRealtimeProviderSnapshot,
)
from app.market_data.contracts import (
    ConnectionStatus,
    EnablementStatus,
    EntitlementStatus,
    EvidenceFreshness,
    OperationalStatus,
    ProviderResourceHealth,
)
from app.market_data.integration_contracts import DataRequirementV2, InstrumentTarget
from app.market_data.provider_catalog import ProviderResourceRouteV2
from app.market_data.research_lease import (
    ViewerLeaseOwnerKind,
    ViewerLeasePortSummary,
    ViewerLeaseState,
)


class KgiRealtimeQuoteLeasePort:
    @property
    def provider_key(self) -> str:
        return KGI_PROVIDER

    def health(self, requirement: DataRequirementV2) -> ProviderResourceHealth:
        status = get_kgi_superpy_quote_runtime_status()
        enabled = bool(status.get("enabled"))
        configured = bool(status.get("configured"))
        running = bool(status.get("process_running"))
        # Process identity is not a broker connection or live market evidence.
        # This reads the existing per-instrument buffer; never acquires a lease.
        snapshot = get_kgi_superpy_quote_snapshot(requirement.target.instrument.symbol)
        quote_status = snapshot.status
        live = running and quote_status == "live" and snapshot.quote is not None
        return ProviderResourceHealth(
            provider=KGI_PROVIDER,
            market=requirement.target.instrument.market,
            capability=requirement.request.capability_id,
            enablement=(
                EnablementStatus.ENABLED if enabled else EnablementStatus.DISABLED
            ),
            connection=(
                ConnectionStatus.CONNECTED
                if live
                else ConnectionStatus.DEGRADED
                if running and quote_status in {"unavailable", "reconnecting", "reconnect_failed"}
                else ConnectionStatus.UNKNOWN
                if running
                else ConnectionStatus.DISCONNECTED
                if enabled
                else ConnectionStatus.NOT_APPLICABLE
            ),
            entitlement=(
                EntitlementStatus.UNKNOWN
            ),
            operational=(
                OperationalStatus.HEALTHY
                if live
                else OperationalStatus.UNAVAILABLE
                if not configured or quote_status == "unavailable"
                else OperationalStatus.DEGRADED
                if quote_status in {"stale", "reconnecting", "reconnect_failed"}
                else OperationalStatus.UNKNOWN
            ),
            freshness=(
                EvidenceFreshness.LIVE if live else EvidenceFreshness.STALE
                if quote_status == "stale" else EvidenceFreshness.MISSING
            ),
            checked_at=requirement.requested_at,
            detail_code=str(quote_status or status.get("status") or "UNKNOWN").upper(),
        )

    def acquire(
        self,
        requirement: DataRequirementV2,
        route: ProviderResourceRouteV2,
        *,
        owner_kind: ViewerLeaseOwnerKind,
    ) -> ViewerLeaseState:
        if not isinstance(requirement.target, InstrumentTarget):
            raise ValueError("KGI viewer lease requires instrument target")
        if route.provider_key != self.provider_key or not route.subscription_allowed:
            raise ValueError("KGI viewer lease received an invalid shared route")
        return ViewerLeaseState.model_validate(
            acquire_kgi_superpy_quote_lease(
                requirement.target.instrument.symbol,
                owner_kind=owner_kind,
            )
        )

    def heartbeat(self, lease_id: str) -> ViewerLeaseState | None:
        state = heartbeat_kgi_superpy_quote_lease(lease_id)
        return ViewerLeaseState.model_validate(state) if state is not None else None

    def release(self, lease_id: str) -> ViewerLeaseState | None:
        state = release_kgi_superpy_quote_lease(lease_id)
        return ViewerLeaseState.model_validate(state) if state is not None else None

    def summary(self) -> ViewerLeasePortSummary:
        return ViewerLeasePortSummary.model_validate(
            get_kgi_superpy_quote_lease_summary()
        )

    def acquisition_adapter(self, *, clock) -> KgiRealtimeAcquisitionAdapter:
        def read_snapshot(symbol: str) -> KgiRealtimeProviderSnapshot:
            snapshot = get_kgi_superpy_quote_snapshot(symbol)
            stream = get_kgi_superpy_market_stream_snapshot(
                symbol,
                recent_trade_limit=1,
                auction_limit=1,
                kbar_limit=1,
            )
            recent_trades = stream.get("recent_trades")
            latest_trade = (
                recent_trades[0]
                if isinstance(recent_trades, list) and recent_trades
                else None
            )
            return KgiRealtimeProviderSnapshot(
                quote=snapshot.quote,
                status=snapshot.status,
                error=snapshot.error,
                latest_trade=latest_trade,
            )

        return KgiRealtimeAcquisitionAdapter(read_snapshot, clock=clock)

    def quote_snapshot(self, stock_id: str):
        """Read the existing bounded buffer; never starts provider IO."""
        return get_kgi_superpy_quote_snapshot(stock_id)

    def market_stream_snapshot(
        self,
        stock_id: str,
        *,
        recent_trade_limit: int = 40,
        auction_limit: int = 40,
        kbar_limit: int = 60,
        diagnostic_limit: int = 0,
    ) -> dict:
        return get_kgi_superpy_market_stream_snapshot(
            stock_id,
            recent_trade_limit=recent_trade_limit,
            auction_limit=auction_limit,
            kbar_limit=kbar_limit,
            diagnostic_limit=diagnostic_limit,
        )


__all__ = ["KgiRealtimeQuoteLeasePort"]
