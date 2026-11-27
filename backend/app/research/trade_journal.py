"""Append-only journal. Caller owns Session.begin()/commit()/rollback().

No engine, schema bootstrap, provider read, or implicit transaction is created.
The additive migration owns the table and SQLite immutability triggers.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from uuid import uuid4

from sqlalchemy import Column, Integer, MetaData, String, Table, Text, UniqueConstraint, asc, case, desc, func, insert, literal_column, or_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.research.market_policy import ResearchMarket, frozen_sessions
from app.research.trade_proposal import (
    MidSwingWindow, ObservationStrategy, PaperCosts, PaperStrategy, ProposalEvidence, ProposalVersion, content_hash, utc_text,
)


metadata = MetaData()


class ProposalDeletedError(LookupError):
    """The proposal has been removed at the requested knowledge time."""


def write_contention(error: BaseException) -> bool:
    """Only SQLite BUSY/LOCKED is recoverable; never retry an arbitrary write."""
    if not isinstance(error, OperationalError):
        return False
    code = getattr(error.orig, "sqlite_errorcode", None)
    return (code & 255) in {5, 6} if isinstance(code, int) else str(error.orig).lower() in {
        "database is locked", "database table is locked", "database is busy"}


def reserve_write(db: Session) -> None:
    """Caller owns a fresh transaction; reserve before validating and appending.

    SQLite's busy timeout can wait at this boundary. It cannot repair a stale
    read snapshot upgraded at INSERT. No computation/provider IO belongs here.
    """
    if db.get_bind().dialect.name == "sqlite":
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")


proposal_versions = Table(
    "research_trade_proposal_version", metadata,
    Column("revision_id", String(36), primary_key=True),
    Column("creation_id", String(36), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("supersedes", String(36), unique=True),
    Column("recorded_at", String(32), nullable=False),
    Column("effective_at", String(32), nullable=False),
    Column("payload_json", Text, nullable=False),
    Column("payload_hash", String(64), nullable=False),
    UniqueConstraint("creation_id", "revision", name="uq_research_proposal_revision"),
)


def _decode(row) -> ProposalVersion:
    version = ProposalVersion.model_validate_json(row.payload_json)
    if content_hash(version.model_dump(mode="json")) != row.payload_hash:
        raise ValueError("Journal payload integrity check failed.")
    if version.evidence_hash != content_hash(version.evidence.model_dump(mode="json")):
        raise ValueError("Journal evidence integrity check failed.")
    return version


def _insert(db: Session, version: ProposalVersion) -> ProposalVersion:
    db.execute(insert(proposal_versions).values(
        revision_id=version.revision_id, creation_id=version.creation_id,
        revision=version.revision, supersedes=version.supersedes,
        recorded_at=utc_text(version.recorded_at), effective_at=utc_text(version.effective_at),
        payload_json=version.model_dump_json(), payload_hash=content_hash(version.model_dump(mode="json")),
    ))
    return version


def create_proposal(
    db: Session, *, symbol: str, evidence: ProposalEvidence, strategy: PaperStrategy,
    costs: PaperCosts, effective_at: datetime, change_reason: str,
    now: datetime | None = None, creation_id: str | None = None, horizon_sessions: int | None = None,
    market: ResearchMarket = "TW", workflow_origin: str | None = None,
    mid_swing: MidSwingWindow | None = None,
) -> ProposalVersion:
    """Explicit write entry; ``now`` is injectable only for historical fixtures."""
    recorded = now or datetime.now(timezone.utc)
    utc_text(recorded)
    utc_text(effective_at)
    if effective_at < recorded or evidence.cutoff > recorded:
        raise ValueError("Creation cannot backdate effectiveness or use future evidence.")
    if horizon_sessions is not None and (type(horizon_sessions) is not int or not (
        7 <= horizon_sessions <= 20 or (mid_swing is not None and horizon_sessions == 40))):
        raise ValueError("Outcome horizon must be 7 to 20 trading sessions.")
    distance = abs(strategy.entry_price - strategy.stop_price)
    count = mid_swing.entry_validity_sessions + mid_swing.holding_sessions - 1 if mid_swing else max(15, horizon_sessions or 15)
    dates, verified = frozen_sessions(market, effective_at, count)
    return _insert(db, ProposalVersion(
        creation_id=creation_id or str(uuid4()), revision_id=str(uuid4()), revision=1, supersedes=None,
        symbol=symbol, market=market, evidence=evidence, evidence_hash=content_hash(evidence.model_dump(mode="json")),
        strategy=strategy, costs=costs, recorded_at=recorded, effective_at=effective_at,
        change_reason=change_reason, initial_stop_distance=distance,
        initial_risk_amount=distance * strategy.shares,
        planned_trade_dates=dates,
        outcome_horizon_sessions=horizon_sessions,
        mid_swing=mid_swing,
        calendar_verified=verified,
        workflow_origin=workflow_origin,
    ))


def list_versions(db: Session, *, creation_id: str, as_of: datetime) -> tuple[ProposalVersion, ...]:
    """Only versions already recorded by the requested knowledge time are visible."""
    rows = db.execute(select(proposal_versions).where(
        proposal_versions.c.creation_id == creation_id,
        proposal_versions.c.recorded_at <= utc_text(as_of),
    ).order_by(proposal_versions.c.revision)).all()
    return tuple(_decode(row) for row in rows)


def create_observation(db: Session, *, symbol: str, evidence: ProposalEvidence,
                       strategy: ObservationStrategy, creation_id: str, now: datetime,
                       market: ResearchMarket = "TW") -> ProposalVersion:
    """Persist qualified research without inventing entry, risk, targets or shares."""
    if evidence.cutoff > now:
        raise ValueError("Observation cannot use future evidence.")
    return _insert(db, ProposalVersion(
        contract_version="research.observation.v1", creation_id=creation_id,
        revision_id=str(uuid4()), revision=1, supersedes=None, symbol=symbol, market=market,
        evidence=evidence, evidence_hash=content_hash(evidence.model_dump(mode="json")),
        strategy=strategy, costs=PaperCosts(version="research.observation.no_execution.v1"),
        recorded_at=now, effective_at=now, change_reason="Technical observation qualified.",
        initial_stop_distance=None, initial_risk_amount=None, planned_trade_dates=(),
        calendar_verified=False, workflow_origin="OMI_SCREEN"))


def workflow_origin(version: ProposalVersion) -> str | None:
    if version.workflow_origin is not None:
        return version.workflow_origin
    for item in version.evidence.items:
        if item.source_ref in {"research.stock_nomination.v1", "research.us_watchlist_nomination.v1"}:
            snapshot = json.loads(item.snapshot_json)
            request = snapshot.get("request") if isinstance(snapshot, dict) else None
            origin = request.get("nomination_origin") if isinstance(request, dict) else None
            return origin if isinstance(origin, str) and origin in {"USER_NOMINATION", "AI_NOMINATION", "PROGRAM_NOMINATION", "OMI_SCREEN"} else None
    return None


_HEAD_FIELDS = (
    "$.market", "$.symbol", "$.contract_version", "$.workflow_origin", "$.deleted_at",
    "$.evidence.as_of_trade_date", "$.strategy.direction", "$.strategy.screening.right_trend.version",
    "$.strategy.screening.right_trend.proximity_fraction", "$.strategy.screening.right_trend.proximity_status",
    "$.strategy.screening.metrics.entry_mode", "$.strategy.screening.event_id", "$.strategy.screening.policy",
    "$.strategy.screening.family", "$.strategy.screening.research_category", "$.strategy.screening.event_subtype",
    "$.strategy.screening.settings_revision",
)
_HEAD_FIELD_PATHS = {path: f"$[{i}]" for i, path in enumerate(_HEAD_FIELDS)}


def _compact_head_field(columns, path):
    return func.json_extract(columns.fields, _HEAD_FIELD_PATHS[path])


def _original_origin(payload):
    evidence_items = func.json_each(payload, "$.evidence.items").table_valued("key", "value")
    snapshot = func.json_extract(evidence_items.c.value, "$.snapshot_json")
    return select(func.json_extract(snapshot, "$.request.nomination_origin")).select_from(evidence_items).where(
        func.json_extract(evidence_items.c.value, "$.source_ref").in_(
            ("research.stock_nomination.v1", "research.us_watchlist_nomination.v1"))).limit(1).scalar_subquery()


def _proposal_heads_query(*, as_of: datetime,
                        market: ResearchMarket | None = None, origin: str | None = None,
                        direction: str | None = None, ai_scope: bool = False,
                        origins: tuple[str, ...] | None = None,
                        after_creation_id: str | None = None, symbol: str | None = None,
                        screening_family: str | None = None, research_category: str | None = None, before_basis=None,
                        event_subtype: str | None = None,
                        screening_settings_revision: str | None = None,
                        observations_only: bool = False, latest_events: bool = False, compact: bool = False):
    """Latest-known eligible revisions and their existing proposal priority."""
    payload = proposal_versions.c.payload_json
    # Identity fields never change in a revision. Restrict the head search by
    # those fields, not mutable workflow/deletion, so historical heads cannot
    # reappear after moves or tombstones. Literal paths match migration 0104.
    identity = []
    if market:
        identity.append(func.json_extract(payload, literal_column("'$.market'")) == market)
    if symbol:
        identity.append(func.json_extract(payload, literal_column("'$.symbol'")) == symbol)
    heads = select(proposal_versions.c.creation_id,
                   func.max(proposal_versions.c.revision).label("revision")).where(
        proposal_versions.c.recorded_at <= utc_text(as_of), *identity).group_by(proposal_versions.c.creation_id).subquery()
    query = select(proposal_versions).join(heads,
        (proposal_versions.c.creation_id == heads.c.creation_id)
        & (proposal_versions.c.revision == heads.c.revision))
    source = proposal_versions
    if compact:
        # Both the event window and the eligibility filters read the same heads.
        # Extract only scalar query keys in one pass over each frozen payload.
        source = query.with_only_columns(
            proposal_versions.c.revision_id, proposal_versions.c.creation_id, proposal_versions.c.recorded_at,
            func.json_extract(payload, *_HEAD_FIELDS).label("fields"),
        ).cte("proposal_heads").prefix_with("MATERIALIZED", dialect="sqlite")
        query = select(source)

    def field(path):
        if compact:
            return _compact_head_field(source.c, path)
        return func.json_extract(payload, path)

    right = field("$.strategy.screening.right_trend.version").is_not(None)
    unadopted_right = right & (field("$.workflow_origin") == "OMI_SCREEN")
    # Filter after choosing the head, before pagination. An older visible
    # revision must never replace its terminal deletion event.
    if latest_events:
        # Collapse an event before direction filters and pagination: a newer
        # neutral/failed state must not expose an older directional trigger.
        # Non-screening rows remain separate. Observation and plan are distinct.
        event = case((unadopted_right, field("$.strategy.screening.metrics.entry_mode")),
            else_=func.coalesce(field("$.strategy.screening.event_id"), source.c.creation_id))
        keys = [field(path) for path in (
            "$.market", "$.symbol", "$.contract_version", "$.workflow_origin",
            "$.strategy.screening.policy", "$.strategy.screening.family")]
        keys.extend([case((unadopted_right, field("$.strategy.direction")), else_=None),
            case((unadopted_right, None), else_=field("$.strategy.screening.settings_revision"))])
        ranked = query.with_only_columns(source.c.revision_id,
            func.row_number().over(partition_by=[*keys, event], order_by=[
                field("$.evidence.as_of_trade_date").desc(),
                source.c.recorded_at.desc(), source.c.creation_id]).label("event_rank")).subquery()
        query = query.where(source.c.revision_id.in_(
            select(ranked.c.revision_id).where(ranked.c.event_rank == 1)))
        from app.market.trading_calendar import has_taiwan_calendar_year, latest_completed_taiwan_session_date, TAIWAN_TZ
        # Expected completed session is a view boundary, not an assertion that
        # today's official data arrived. No replacement means an empty active
        # view for this stock; old frozen evidence remains in the history API.
        current_basis = latest_completed_taiwan_session_date(as_of)
        if has_taiwan_calendar_year(current_basis.year) and has_taiwan_calendar_year(as_of.astimezone(TAIWAN_TZ).year):
            query = query.where(or_(~unadopted_right,
                field("$.evidence.as_of_trade_date") == str(current_basis)))
    query = query.where(field("$.deleted_at").is_(None))
    if market:
        query = query.where(field("$.market") == market)
    if direction:
        query = query.where(field("$.strategy.direction") == {"long": 1, "short": -1, "neutral": 0}[direction])
    if symbol:
        query = query.where(field("$.symbol") == symbol)
    if screening_family:
        query = query.where(field("$.strategy.screening.family") == screening_family)
    if research_category:
        query = query.where(field("$.strategy.screening.research_category") == research_category)
    if event_subtype:
        subtype = field("$.strategy.screening.event_subtype")
        query = query.where(field("$.strategy.screening.family") == "volume")
        query = query.where(subtype.is_(None) if event_subtype == "volume_anomaly" else subtype == event_subtype)
    if before_basis:
        query = query.where(field("$.evidence.as_of_trade_date") < str(before_basis))
    if screening_settings_revision:
        query = query.where(field("$.strategy.screening.settings_revision") == screening_settings_revision)
    if observations_only:
        query = query.where(field("$.contract_version") == "research.observation.v1")
    if origin or origins or ai_scope:
        original = _original_origin(payload)
        if compact:
            # Only look up the original snapshot if the compact head has no
            # explicit workflow origin. Never carry evidence through a sort.
            original = select(original.correlate(proposal_versions)).select_from(proposal_versions).where(
                proposal_versions.c.revision_id == source.c.revision_id).scalar_subquery()
        category = func.coalesce(field("$.workflow_origin"), original)
        if origin:
            query = query.where(category == origin)
        if origins:
            query = query.where(category.in_(origins))
        if ai_scope:
            query = query.where(category.in_(("AI_NOMINATION", "PROGRAM_NOMINATION", "OMI_SCREEN")))
    if after_creation_id is not None:
        # Maintenance uses a stable key, so deletion cannot shift an offset
        # past unseen heads. Public list ordering remains unchanged.
        query = query.where(source.c.creation_id > after_creation_id)
        priority = [(source.c.creation_id, asc)]
    elif before_basis:
        priority = [(field("$.evidence.as_of_trade_date"), desc), (source.c.recorded_at, desc), (source.c.creation_id, asc)]
    else:
        priority = []
        if latest_events:
            proximity = field("$.strategy.screening.right_trend.proximity_fraction")
            valid = unadopted_right & (field("$.strategy.screening.right_trend.proximity_status") == "valid") & proximity.is_not(None)
            priority.extend([(case((valid, 0), (unadopted_right, 2), else_=1), asc),
                             (case((valid, proximity), else_=None), asc)])
        priority.extend([(source.c.recorded_at, desc), (source.c.creation_id, asc)])
    return query, priority


def list_proposal_heads(db: Session, *, as_of: datetime, limit: int, offset: int,
                        market: ResearchMarket | None = None, origin: str | None = None,
                        direction: str | None = None, ai_scope: bool = False,
                        origins: tuple[str, ...] | None = None,
                        after_creation_id: str | None = None, symbol: str | None = None,
                        screening_family: str | None = None, research_category: str | None = None, before_basis=None,
                        event_subtype: str | None = None,
                        screening_settings_revision: str | None = None,
                        observations_only: bool = False, latest_events: bool = False) -> tuple[ProposalVersion, ...]:
    """Bounded latest-known revisions; scheduled heads remain visible."""
    query, priority = _proposal_heads_query(
        as_of=as_of, market=market, origin=origin, direction=direction, ai_scope=ai_scope,
        origins=origins, after_creation_id=after_creation_id, symbol=symbol, screening_family=screening_family,
        research_category=research_category, before_basis=before_basis, event_subtype=event_subtype,
        screening_settings_revision=screening_settings_revision, observations_only=observations_only,
        latest_events=latest_events,
    )
    rows = db.execute(query.order_by(*(order(column) for column, order in priority)).limit(limit).offset(offset)).all()
    return tuple(_decode(row) for row in rows)


def list_stock_proposal_heads(
    db: Session, *, as_of: datetime, limit: int, offset: int,
    market: ResearchMarket | None = None, origin: str | None = None, direction: str | None = None,
    screening_family: str | None = None, research_category: str | None = None,
    event_subtype: str | None = None, latest_events: bool = False,
) -> tuple[tuple[tuple[ProposalVersion, ...], ...], bool]:
    query, priority = _proposal_heads_query(
        as_of=as_of, market=market, origin=origin, direction=direction, screening_family=screening_family,
        research_category=research_category, event_subtype=event_subtype, latest_events=latest_events, compact=True,
    )
    heads = query.selected_columns
    priorities = [(column.label(f"priority_{i}"), order) for i, (column, order) in enumerate(priority)]

    def ordering(columns):
        return [order(columns[column.name]) for column, order in priorities]

    eligible = query.with_only_columns(
        heads.revision_id,
        func.coalesce(_compact_head_field(heads, "$.market"), "TW").label("market"),
        _compact_head_field(heads, "$.symbol").label("symbol"),
        *(column for column, _ in priorities),
    ).cte("eligible_heads").prefix_with("MATERIALIZED", dialect="sqlite")
    # Each stock is sorted by the highest-priority eligible scenario.
    ranked = select(eligible, func.row_number().over(
        partition_by=(eligible.c.market, eligible.c.symbol), order_by=ordering(eligible.c),
    ).label("stock_candidate")).subquery()
    stock_order = [*ordering(ranked.c), ranked.c.market, ranked.c.symbol]
    stock_page = select(ranked).where(ranked.c.stock_candidate == 1).order_by(
        *stock_order,
    ).limit(limit + 1).offset(offset).cte("stock_page")
    # Apply the lookahead to stock keys before retrieving any frozen payload.
    page = select(stock_page, func.count().over().label("page_count")).order_by(
        *ordering(stock_page.c), stock_page.c.market, stock_page.c.symbol,
    ).limit(limit).cte("returned_stocks")
    rows = db.execute(
        select(proposal_versions, page.c.market, page.c.symbol, page.c.page_count)
        .select_from(page.join(eligible, (eligible.c.market == page.c.market) & (eligible.c.symbol == page.c.symbol))
                     .join(proposal_versions, proposal_versions.c.revision_id == eligible.c.revision_id))
        .order_by(*ordering(page.c), page.c.market, page.c.symbol, *ordering(eligible.c))
    )
    groups: dict[tuple[str, str], list[ProposalVersion]] = {}
    has_more = False
    for row in rows:
        groups.setdefault((row.market, row.symbol), []).append(_decode(row))
        has_more = row.page_count > limit
    return tuple(tuple(group) for group in groups.values()), has_more


def proposal_at(db: Session, *, creation_id: str, decision_at: datetime) -> ProposalVersion:
    versions = list_versions(db, creation_id=creation_id, as_of=decision_at)
    if versions and versions[-1].deleted_at is not None:
        raise ProposalDeletedError("The research proposal was deleted.")
    active = [version for version in versions if version.effective_at <= decision_at]
    if not active:
        raise LookupError("No proposal version was effective and known at decision_at.")
    return active[-1]


def revise_proposal(
    db: Session, *, creation_id: str, expected_revision_id: str,
    strategy: PaperStrategy, costs: PaperCosts, effective_at: datetime,
    change_reason: str, now: datetime | None = None,
) -> ProposalVersion:
    recorded = now or datetime.now(timezone.utc)
    versions = list_versions(db, creation_id=creation_id, as_of=recorded)
    if not versions:
        raise LookupError("Unknown proposal.")
    previous = versions[-1]
    if previous.deleted_at is not None:
        raise ProposalDeletedError("The research proposal was deleted.")
    if previous.mid_swing is not None:
        raise ValueError("MID_SWING_RENOMINATION_REQUIRED: frozen cross-timeframe setup cannot be manually revised.")
    if previous.contract_version == "research.observation.v1":
        raise ValueError("OBSERVATION_REQUIRES_SEPARATE_TRADE_PLAN")
    utc_text(effective_at)
    if previous.revision_id != expected_revision_id:
        raise ValueError("Revision conflict: expected_revision_id is no longer the journal head.")
    if effective_at < recorded or effective_at <= previous.effective_at:
        raise ValueError("A revision must take effect prospectively after the previous version.")
    if strategy.direction != previous.strategy.direction:
        raise ValueError("Changing direction requires a separate proposal.")
    # Frozen evidence and original 1R are inherited, never recalculated on revision.
    values = previous.model_dump()
    dates, verified = frozen_sessions(previous.market, effective_at, max(15, previous.outcome_horizon_sessions or 15))
    values.update(revision_id=str(uuid4()), revision=previous.revision + 1,
                  supersedes=previous.revision_id, strategy=strategy, costs=costs,
                  recorded_at=recorded, effective_at=effective_at, change_reason=change_reason,
                  planned_trade_dates=dates,
                  calendar_verified=verified)
    return _insert(db, ProposalVersion.model_validate(values))


def move_proposal(db: Session, *, creation_id: str, expected_revision_id: str,
                  origin: str, now: datetime, ai_scope: bool = False) -> ProposalVersion:
    versions = list_versions(db, creation_id=creation_id, as_of=now)
    if not versions:
        raise LookupError("Unknown proposal.")
    previous = versions[-1]
    if ai_scope and workflow_origin(previous) not in {"AI_NOMINATION", "PROGRAM_NOMINATION", "OMI_SCREEN"}:
        raise PermissionError("RESEARCH_OUTSIDE_AI_SCOPE")
    if previous.deleted_at is not None:
        raise ProposalDeletedError("The research proposal was deleted.")
    if previous.revision_id != expected_revision_id:
        raise ValueError("Revision conflict: expected_revision_id is no longer the journal head.")
    if workflow_origin(previous) == origin:
        return previous
    values = previous.model_dump()
    values.update(revision_id=str(uuid4()), revision=previous.revision + 1,
                  supersedes=previous.revision_id, recorded_at=now, workflow_origin=origin,
                  change_reason=f"Moved research to {origin}")
    return _insert(db, ProposalVersion.model_validate(values))


def delete_proposal(db: Session, *, creation_id: str, expected_revision_id: str,
                    now: datetime, change_reason: str = "User deleted research proposal") -> ProposalVersion:
    """Append a terminal deletion marker; no historical row is changed.

    The existing unique supersedes/revision constraints arbitrate revise/delete
    races. Repeating the same deletion intent returns its original marker.
    Strategy effectiveness stays frozen; deleted_at governs visibility.
    """
    versions = list_versions(db, creation_id=creation_id, as_of=now)
    if not versions:
        raise LookupError("Unknown proposal.")
    previous = versions[-1]
    if previous.deleted_at is not None and previous.supersedes == expected_revision_id:
        return previous
    if previous.revision_id != expected_revision_id or previous.deleted_at is not None:
        raise ValueError("Revision conflict: expected_revision_id is no longer the journal head.")
    values = previous.model_dump()
    values.update(revision_id=str(uuid4()), revision=previous.revision + 1,
                  supersedes=previous.revision_id, recorded_at=now, deleted_at=now,
                  change_reason=change_reason)
    return _insert(db, ProposalVersion.model_validate(values))
