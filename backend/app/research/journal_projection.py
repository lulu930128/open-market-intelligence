"""Revision-local list projection. The Journal appends both rows in one transaction."""

from datetime import datetime
from typing import Literal
from pydantic import AwareDatetime
import json

from sqlalchemy import Column, Index, Integer, MetaData, String, Table, Text

from .market_policy import ResearchMarket
from .screening_contract import ScreeningSignal
from .trade_proposal import FrozenInput, ProposalVersion, utc_text


class ProposalSummaryRead(FrozenInput):
    research_summary: dict | None = None
    stage_supported: bool = False
    revise_supported: bool = False
    creation_id: str
    revision_id: str
    revision: int
    market: ResearchMarket
    symbol: str
    stock_name: str | None
    direction: Literal["long", "short", "neutral"]
    screening: ScreeningSignal | None = None
    status: Literal["proposed", "scheduled"]
    workflow_origin: Literal["USER_NOMINATION", "AI_NOMINATION", "PROGRAM_NOMINATION", "OMI_SCREEN"] | None
    as_of_trade_date: str
    cutoff: AwareDatetime
    recorded_at: AwareDatetime
    effective_at: AwareDatetime
    assessment_status: str | None
    reason_codes: tuple[str, ...]
    evidence_hash: str


metadata = MetaData()
projection = Table(
    "research_proposal_list_revision",
    metadata,
    Column("revision_id", String, primary_key=True),
    Column("creation_id", String, nullable=False),
    Column("revision", Integer, nullable=False),
    Column("recorded_at", String, nullable=False),
    Column("market", String, nullable=False),
    Column("symbol", String, nullable=False),
    Column("origin", String),
    Column("fields", Text, nullable=False),
    Column("summary_json", Text, nullable=False),
    Column("source_id", String),
    Column("source_hash", String),
    Column("managed_until", String),
    Column("mid_swing", Integer, nullable=False),
)
Index("ix_research_list_creation_revision", projection.c.creation_id, projection.c.revision, unique=True)
Index("ix_research_list_market_symbol", projection.c.market, projection.c.symbol, projection.c.creation_id)
Index("ix_research_list_observation_source", projection.c.source_id, projection.c.source_hash)
retirements = Table(
    "research_proposal_active_retirement",
    metadata,
    Column("revision_id", String, primary_key=True),
    Column("retired_at", String, nullable=False),
    Column("expires_at", String, nullable=False),
    Column("policy", String, nullable=False),
)
checkpoint = Table(
    "research_proposal_retention_cursor",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("after_id", String, nullable=False),
)


def projection_row(version: ProposalVersion, *, predecessors=None):
    from .trade_journal import workflow_origin

    signal = getattr(version.strategy, "screening", None)
    sight = signal.right_trend if signal else None
    snapshot = next(
        (
            json.loads(item.snapshot_json)
            for item in version.evidence.items
            if item.source_ref in {"research.stock_nomination.v1", "research.us_watchlist_nomination.v1"}
        ),
        {},
    )
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    if predecessors is not None:
        context = (snapshot.get("observation") or {}).get("research_evaluation_context") or {}
        parent = context.get("supersedes_observation")
        if parent and parent["creation_id"] != version.creation_id:
            predecessors.append(parent["creation_id"])
    price_map = snapshot.get("price_map")
    identity = price_map.get("payload") if isinstance(price_map, dict) else snapshot.get("identity")
    identity = identity if isinstance(identity, dict) else {}
    name = identity.get("stock_name") if identity.get("stock_id") == version.symbol else None
    assessment = snapshot.get("assessment")
    assessment = assessment if isinstance(assessment, dict) else {}
    reasons = assessment.get("reason_codes")
    source = snapshot.get("observation_source") or {}
    source = source if isinstance(source, dict) else {}
    request = snapshot.get("request")
    origin = workflow_origin(version)
    basis = version.evidence.as_of_trade_date.isoformat()
    fields = [
        version.market,
        version.symbol,
        version.contract_version,
        version.workflow_origin,
        version.deleted_at.isoformat() if version.deleted_at else None,
        basis,
        version.strategy.direction,
        sight.version if sight else None,
        sight.proximity_fraction if sight else None,
        sight.proximity_status if sight else None,
        signal.metrics.get("entry_mode") if signal else None,
        signal.event_id if signal else None,
        signal.policy if signal else None,
        signal.family if signal else None,
        signal.research_category if signal else None,
        signal.event_subtype if signal else None,
        signal.settings_revision if signal else None,
        isinstance(request, dict) and request.get("nomination_origin") == "OMI_SCREEN",
        str(version.planned_trade_dates[-1]) if version.planned_trade_dates else None,
        version.calendar_verified,
    ]
    if signal and signal.event_history:
        signal = signal.model_copy(
            update={
                "event_history": signal.event_history.model_copy(update={"events": (), "events_included": False})
            }
        )
    observation = version.contract_version == "research.observation.v1"
    summary = ProposalSummaryRead(
        stage_supported=not observation and origin == "AI_NOMINATION",
        revise_supported=not observation and version.mid_swing is None,
        creation_id=version.creation_id,
        revision_id=version.revision_id,
        revision=version.revision,
        market=version.market,
        symbol=version.symbol,
        stock_name=name.strip() if isinstance(name, str) and name.strip() else None,
        direction={1: "long", -1: "short", 0: "neutral"}[version.strategy.direction],
        screening=signal,
        status="proposed",
        workflow_origin=origin,
        as_of_trade_date=basis,
        cutoff=version.evidence.cutoff,
        recorded_at=version.recorded_at,
        effective_at=version.effective_at,
        assessment_status=assessment.get("status") if isinstance(assessment.get("status"), str) else None,
        reason_codes=reasons if isinstance(reasons, list) and all(isinstance(r, str) for r in reasons) else (),
        evidence_hash=version.evidence_hash,
    )
    return dict(
        revision_id=version.revision_id,
        creation_id=version.creation_id,
        revision=version.revision,
        recorded_at=utc_text(version.recorded_at),
        market=version.market,
        symbol=version.symbol,
        origin=origin,
        fields=json.dumps(fields),
        summary_json=summary.model_dump_json(exclude={"research_summary"}),
        source_id=source.get("creation_id"),
        source_hash=source.get("evidence_hash"),
        managed_until=str(version.planned_trade_dates[-1])
        if getattr(version.strategy, "management", None)
        else None,
        mid_swing=int(version.mid_swing is not None),
    )


def read_summary(raw: str, as_of: datetime):
    summary = ProposalSummaryRead.model_validate_json(raw)
    if summary.effective_at > as_of:
        return summary.model_copy(update={"status": "scheduled"})
    return summary
