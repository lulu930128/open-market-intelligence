"""Shared causal structure evidence for RIGHT and consolidation research.

Only completed, owner-qualified points enter here. No indicator calculation,
provider access, persistence or trade direction is owned by this module.
"""
from datetime import date
import hashlib

from pydantic import BaseModel, ConfigDict


class MarketStructure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)
    structure_id: str
    start: date
    end: date
    upper: float
    lower: float
    method: str
    price_basis: str = "unknown"
    basis_revision: str | None = None
    related_event_ids: tuple[str, ...] = ()
    sample_group_id: str | None = None
    relationship: str | None = None
    limitations: tuple[str, ...] = ("RELATED_EVENTS_ARE_NOT_INDEPENDENT_OUTCOMES",)


def completed_window(points, context):
    if not points:
        return False
    if context is None:  # Pure fixtures explicitly supply qualified bars.
        return True
    dates = {str(p["time"])[:10] for p in points}
    required = {d for d in context.get("sessions", ()) if min(dates) <= d <= max(dates)}
    return bool(context.get("basis_ready") and context.get("calendar_known")) and not (
        dates - set(context.get("eligible_dates", ())) or required - dates
        or any(min(dates) <= d <= max(dates) for d in context.get("unknown_dates", ())))


def market_structure(symbol, start, end, upper, lower, *, method, context=None):
    # Dates and method identify structure through price-basis rebasing. Evidence
    # still retains the exact basis revision and reconstructed price bounds.
    identity = hashlib.sha256(f"TW|{symbol}|structure|{start}|{end}|{method}".encode()).hexdigest()
    return MarketStructure(structure_id=identity, start=start, end=end, upper=upper, lower=lower,
        method=method, price_basis=(context or {}).get("price_basis", "unknown"),
        basis_revision=(context or {}).get("basis_revision"))


def relate_structures(symbol, signals, context=None):
    """Keep strategy identities while marking overlapping market episodes.

    Conservative overlap is a correlation warning, never a second success.
    Snapshot outcomes must be grouped by sample_group_id before aggregation.
    """
    result = []
    for signal in signals:
        if signal.right_trend is not None:
            ev = signal.right_trend
            signal = signal.model_copy(update={"market_structure": market_structure(symbol,
                ev.range_start, ev.range_end, ev.upper, ev.lower, method=ev.range_method, context=context)})
        result.append(signal)
    ranges = [s for s in result if s.family == "range" and s.market_structure]
    for consolidation in ranges:
        anchor = consolidation.market_structure
        linked = [s for s in result if s.family == "trend" and s.market_structure
            and max(anchor.start, s.market_structure.start) <= min(anchor.end, s.market_structure.end)
            and max(anchor.lower, s.market_structure.lower) <= min(anchor.upper, s.market_structure.upper)
            and consolidation.direction in (0, s.direction)]
        group = anchor.structure_id
        identities = tuple(sorted({consolidation.event_id, *(s.event_id for s in linked)}))
        result = [s.model_copy(update={"market_structure": s.market_structure.model_copy(update={
            "related_event_ids": tuple(i for i in identities if i != s.event_id), "sample_group_id": group,
            "relationship": "overlapping_time_and_price_structure" if linked else "single_structure"})})
            if s.event_id in identities and s.market_structure else s for s in result]
    return result
