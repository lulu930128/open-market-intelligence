"""Append-only journal. Caller owns Session.begin()/commit()/rollback().

No engine, schema bootstrap, provider read, or implicit transaction is created.
The additive migration owns the table and SQLite immutability triggers.
"""
from __future__ import annotations

from datetime import datetime, timezone
from dataclasses import dataclass
import json
from uuid import uuid4

from sqlalchemy import Column, Integer, MetaData, String, Table, Text, UniqueConstraint, asc, case, desc, func, insert, literal_column, or_, select, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.db.query_expressions import json_integer, json_number
from app.research.journal_projection import projection, projection_row, read_summary
from app.research import journal_storage
from app.research.market_policy import ResearchMarket, frozen_sessions
from app.research.trade_proposal import (
    MidSwingWindow, ObservationStrategy, PaperCosts, PaperStrategy, ProposalEvidence, ProposalVersion, content_hash, utc_text,
)


metadata = MetaData()


class ProposalDeletedError(LookupError):
    """The proposal has been removed at the requested knowledge time."""


class ScreenExpiredError(Exception):
    """Frozen TW screen evidence has been physically reclaimed."""


def failed_direction_projection(reason: str | None) -> bool:
    """Recognize the pre-fix, truncated PG proposal-head SELECT receipt only."""
    message = (reason or "").removeprefix("ProgrammingError:")
    return (message.startswith("(psycopg.errors.UndefinedFunction) operator does not exist: text = integer\n")
            and "earch_proposal_list_revision.fields" in message)


def write_contention(error: BaseException) -> bool:
    """Recognize admission contention. Never retry an arbitrary write."""
    from app.db.postgres_coordination import ResearchWriteBusy
    if isinstance(error, ResearchWriteBusy):
        return True
    if not isinstance(error, OperationalError):
        return False
    if getattr(error.orig, "sqlstate", None) in {"55P03", "40P01", "40001"}:
        return True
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
    elif db.get_bind().dialect.name == "postgresql":
        from app.db.postgres_coordination import reserve_research
        reserve_research(db.connection())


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
    Column("writer_format", Integer),
    UniqueConstraint("creation_id", "revision", name="uq_research_proposal_revision"),
)


def _decode(row, previous=None) -> ProposalVersion:
    data = json.loads(row.payload_json)
    if data.get("_storage") == journal_storage.FORMAT:
        data = journal_storage.unpack(data)
    if data.get("_storage") == "research.tombstone.v1":
        if previous is None or previous.revision_id != row.supersedes or previous.creation_id != row.creation_id:
            raise ValueError("Missing tombstone predecessor")
        del data["_storage"]
        data = {**previous.model_dump(mode="json"), **data}
    version = ProposalVersion.model_validate(data)
    if content_hash(version.model_dump(mode="json")) != row.payload_hash:
        raise ValueError("Journal payload integrity check failed.")
    if version.evidence_hash != content_hash(version.evidence.model_dump(mode="json")):
        raise ValueError("Journal evidence integrity check failed.")
    return version


def _tombstone_json(version):
    marker = version.model_dump(mode="json", include={"market", "symbol", "creation_id", "revision_id",
        "revision", "supersedes", "recorded_at", "deleted_at", "change_reason"})
    return json.dumps({"_storage": "research.tombstone.v1", **marker})


def _insert(db: Session, version: ProposalVersion) -> ProposalVersion:
    predecessors = []
    projected = projection_row(version, predecessors=predecessors)
    payload = _tombstone_json(version) if version.deleted_at is not None else version.model_dump_json()
    if version.market == "TW" and json.loads(projected["fields"])[17] and version.deleted_at is None:
        payload = journal_storage.pack(payload, version.market, version.symbol)
    db.execute(insert(proposal_versions).values(
        revision_id=version.revision_id, creation_id=version.creation_id,
        revision=version.revision, supersedes=version.supersedes,
        recorded_at=utc_text(version.recorded_at), effective_at=utc_text(version.effective_at),
        writer_format=2, payload_json=payload, payload_hash=content_hash(version.model_dump(mode="json")),
    ))
    db.execute(insert(projection).values(**projected))
    if projected["source_id"] and expired(db, projected["source_id"]):
        raise ScreenExpiredError("RESEARCH_SCREEN_EXPIRED")
    for parent in predecessors:
        if expired(db, parent):
            raise ProposalDeletedError("RESEARCH_SCREEN_EXPIRED")
        from .retention_schema import predecessor
        db.execute(insert(predecessor).values(revision_id=version.revision_id, source_id=parent))
    return version


def expired(db, creation_id):
    from .retention_schema import expired as expired_proposals
    return db.scalar(select(expired_proposals.c.creation_id).where(
        expired_proposals.c.creation_id == creation_id)) is not None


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
    # History reads the same immutable fields on both sides of migration 0107.
    columns = proposal_versions.c
    from app.db.cold_read import journal_page
    query = select(columns.creation_id, columns.revision_id, columns.supersedes,
                             columns.payload_hash, columns.payload_json).where(
        proposal_versions.c.creation_id == creation_id,
        proposal_versions.c.recorded_at <= utc_text(as_of),
    ).order_by(proposal_versions.c.revision)
    rows = journal_page(db, query, proposal_versions, list(query.selected_columns.keys()))
    versions = []
    if not rows and expired(db, creation_id):
        raise ScreenExpiredError("RESEARCH_SCREEN_EXPIRED")
    for row in rows:
        versions.append(_decode(row, versions[-1] if versions else None))
    return tuple(versions)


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
_HEAD_INDEX = {path: i for i, path in enumerate(_HEAD_FIELDS)}


def _compact_head_field(columns, path):
    index = _HEAD_INDEX[path]
    if isinstance(columns.fields.type, JSONB):
        # Filters and the event key need text and a strictly typed direction.
        # Keep JSON strings, booleans, fractions and null out of the integer key.
        value = columns.fields[index]
        if path == "$.strategy.direction":
            return case((value.cast(String).in_(("-1", "0", "1")), value.astext.cast(Integer)))
        return value.astext
    position = f"$[{index}]"
    if path == "$.strategy.direction":
        return case((func.json_type(columns.fields, position) == "integer",
                     json_integer(columns.fields, position)))
    if path == "$.strategy.screening.right_trend.proximity_fraction":
        return json_number(columns.fields, position)
    return func.json_extract(columns.fields, position)


@dataclass(frozen=True)
class JournalHead:
    creation_id: str
    revision_id: str
    payload_hash: str
    market: str
    symbol: str
    contract_version: str
    deleted_at: str | None
    basis: str
    cutoff: str
    evidence_hash: str


def read_journal_head(db: Session, *, creation_id: str, as_of: datetime) -> JournalHead | None:
    """Exact latest recorded revision, including tombstones and inactive historical heads."""
    v, p = proposal_versions.c, projection.c
    row = db.execute(select(v.creation_id, v.revision_id, v.payload_hash, p.market, p.symbol,
        _compact_head_field(p, "$.contract_version"), _compact_head_field(p, "$.deleted_at"),
        _compact_head_field(p, "$.evidence.as_of_trade_date"), func.json_extract(p.summary_json, "$.cutoff"),
        func.json_extract(p.summary_json, "$.evidence_hash")).select_from(
            proposal_versions.outerjoin(projection, v.revision_id == p.revision_id))
        .where(v.creation_id == creation_id, v.recorded_at <= utc_text(as_of)).order_by(v.revision.desc()).limit(1)).first()
    if row is None:
        return None
    if row.market is None:
        raise ValueError("Journal head is missing its revision-local projection.")
    return JournalHead(*row)


def materialize_journal_head(db: Session, head: JournalHead) -> ProposalVersion:
    """Decode the exact immutable live revision through the original integrity checks."""
    if head.deleted_at is not None:
        raise ProposalDeletedError("The research proposal was deleted.")
    v = proposal_versions.c
    row = db.execute(select(v.creation_id, v.revision_id, v.supersedes, v.payload_hash, v.payload_json).where(
        v.creation_id == head.creation_id, v.revision_id == head.revision_id, v.payload_hash == head.payload_hash)).one()
    return _decode(row)


def _proposal_heads_query(*, as_of: datetime,
                        market: ResearchMarket | None = None, origin: str | None = None,
                        direction: str | None = None, ai_scope: bool = False,
                        origins: tuple[str, ...] | None = None,
                        after_creation_id: str | None = None, creation_ids: tuple[str, ...] | None = None,
                        symbol: str | None = None,
                        screening_family: str | None = None, research_category: str | None = None, before_basis=None,
                        event_subtype: str | None = None,
                        screening_settings_revision: str | None = None,
                        observations_only: bool = False, latest_events: bool = False,
                        stock_page: tuple[str, ...] | None = None, postgres: bool = False):
    """Latest-known eligible revisions and their existing proposal priority."""
    source = projection
    filters = [source.c.recorded_at <= utc_text(as_of)]
    if market:
        filters.append(source.c.market == market)
    if symbol:
        filters.append(source.c.symbol == symbol)
    if stock_page is not None:
        filters.append(source.c.symbol.in_(stock_page))
    if creation_ids is not None:
        filters.append(source.c.creation_id.in_(creation_ids))
    if after_creation_id is not None:
        filters.append(source.c.creation_id > after_creation_id)
    if latest_events or postgres:
        # Carry only ranking and visibility fields until the page is known.
        compact = select(source.c.creation_id, source.c.revision_id, source.c.recorded_at,
            source.c.origin, source.c.fields, func.row_number().over(partition_by=source.c.creation_id,
                order_by=source.c.revision.desc()).label("head_rank")).where(*filters).subquery()
        source = compact
        query = select(source).where(source.c.head_rank == 1)
    else:
        heads = select(source.c.creation_id, func.max(source.c.revision).label("revision")).where(
            *filters).group_by(source.c.creation_id).subquery()
        query = select(source).join(heads, (source.c.creation_id == heads.c.creation_id)
            & (source.c.revision == heads.c.revision))

    fields = source.c
    if postgres:
        # Parse a head once for filtering and ranking. OFFSET 0 stops the
        # planner from inlining the cast into every event key and CASE.
        decoded = (select(source.c.fields.cast(JSONB).label("fields"))
                   .correlate(source).offset(0).lateral())
        query = query.join_from(source, decoded, true())
        fields = decoded.c

    def field(path):
        return _compact_head_field(fields, path)

    def screen_right():
        return field("$.strategy.screening.right_trend.version").is_not(None) & (field("$.workflow_origin") == "OMI_SCREEN")

    unadopted_right = screen_right()
    # Filter after choosing the head, before pagination. An older visible
    # revision must never replace its terminal deletion event.
    if latest_events:
        # Collapse an event before direction filters and pagination: a newer
        # neutral/failed state must not expose an older directional trigger.
        # Non-screening rows remain separate. Observation and plan are distinct.
        event = func.coalesce(field("$.strategy.screening.event_id"), source.c.creation_id)
        keys = [field(path) for path in (
            "$.market", "$.symbol", "$.contract_version", "$.workflow_origin",
            "$.strategy.screening.policy", "$.strategy.screening.family")]
        if stock_page is None:
            event = case((unadopted_right, field("$.strategy.screening.metrics.entry_mode")), else_=event)
            keys.extend([case((unadopted_right, field("$.strategy.direction")), else_=None),
                case((unadopted_right, None), else_=field("$.strategy.screening.settings_revision"))])
        else:
            keys.append(field("$.strategy.screening.settings_revision"))
        ranked = query.with_only_columns(source.c.revision_id,
            func.row_number().over(partition_by=[*keys, event], order_by=[
                field("$.evidence.as_of_trade_date").desc(),
                source.c.recorded_at.desc(), source.c.creation_id]).label("event_rank")).subquery()
        source = projection
        fields = source.c
        unadopted_right = screen_right()
        query = select(source).where(source.c.revision_id.in_(
            select(ranked.c.revision_id).where(ranked.c.event_rank == 1)))
        from app.market.trading_calendar import has_taiwan_calendar_year, latest_completed_taiwan_session_date, TAIWAN_TZ
        # Expected completed session is a view boundary, not an assertion that
        # today's official data arrived. No replacement means an empty active
        # view for this stock; old frozen evidence remains in the history API.
        current_basis = latest_completed_taiwan_session_date(as_of)
        if stock_page is None and has_taiwan_calendar_year(current_basis.year) and has_taiwan_calendar_year(as_of.astimezone(TAIWAN_TZ).year):
            query = query.where(or_(~unadopted_right,
                field("$.evidence.as_of_trade_date") == str(current_basis)))
    query = query.where(field("$.deleted_at").is_(None))
    if market:
        query = query.where(field("$.market") == market)
    if not before_basis:
        from .proposal_retention import retirement_visible
        query = query.where(~retirement_visible(source, as_of))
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
        category = source.c.origin
        if origin:
            query = query.where(category == origin)
        if origins:
            query = query.where(category.in_(origins))
        if ai_scope:
            query = query.where(category.in_(("AI_NOMINATION", "PROGRAM_NOMINATION", "OMI_SCREEN")))
    if after_creation_id is not None:
        # Maintenance uses a stable key, so deletion cannot shift an offset
        # past unseen heads.
        query = query.where(source.c.creation_id > after_creation_id)
        priority = [(source.c.creation_id, asc)]
    else:
        # A historical reconstruction can be recorded after today's scan.
        # Rank by evidence session before paging, including grouped stock pages.
        priority = [(field("$.evidence.as_of_trade_date"), desc)]
        if latest_events and not before_basis and stock_page is None:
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
                        observations_only: bool = False, latest_events: bool = False, summaries: bool = False):
    """Bounded latest-known revisions; scheduled heads remain visible."""
    query, priority = _proposal_heads_query(
        as_of=as_of, market=market, origin=origin, direction=direction, ai_scope=ai_scope,
        origins=origins, after_creation_id=after_creation_id, symbol=symbol, screening_family=screening_family,
        research_category=research_category, before_basis=before_basis, event_subtype=event_subtype,
        screening_settings_revision=screening_settings_revision, observations_only=observations_only,
        latest_events=latest_events, postgres=db.get_bind().dialect.name == "postgresql",
    )
    heads = query.selected_columns
    page = query.with_only_columns(heads.revision_id).order_by(
        *(order(column) for column, order in priority)).limit(limit).offset(offset)
    if summaries and not db.info.get("archive_read") and "summary_json" in heads:
        query = page.with_only_columns(heads.summary_json)
        return tuple(read_summary(raw, as_of) for raw in db.scalars(query))
    # Load payloads only for selected revisions and preserve page ordering.
    ids = db.scalars(page).all()
    if not ids:
        return ()
    if summaries:
        # Resolve the visible page only once. An archive miss must fetch
        # these exact immutable revisions, not rank the whole Journal again.
        from app.db.cold_read import journal_page
        query = select(projection.c.summary_json).where(projection.c.revision_id.in_(ids))
        items = (read_summary(row.summary_json, as_of)
                 for row in journal_page(db, query, projection, ["summary_json"]))
        by_id = {item.revision_id: item for item in items}
        return tuple(by_id[identity] for identity in ids)
    rows = db.execute(select(proposal_versions).where(proposal_versions.c.revision_id.in_(ids)))
    by_id = {row.revision_id: _decode(row) for row in rows}
    return tuple(by_id[identity] for identity in ids)


def current_left_summaries(db, *, as_of, basis):
    """Resolve revisions and event replacements before selecting the completed basis."""
    query, _ = _proposal_heads_query(as_of=as_of, market="TW", origin="OMI_SCREEN",
        research_category="LEFT_LONG", ai_scope=True, latest_events=True,
        postgres=db.get_bind().dialect.name == "postgresql")
    heads = query.selected_columns
    query = query.where(_compact_head_field(heads, "$.evidence.as_of_trade_date") == str(basis))
    from app.db.cold_read import journal_page
    for row in journal_page(db, query.with_only_columns(heads.summary_json), projection, ["summary_json"]):
        yield read_summary(row.summary_json, as_of)


def read_frozen_proposals(db, revision_ids, as_of):
    """Verify exact selected non-deleted revisions in batches, never substitute a later head."""
    ids = list(dict.fromkeys(revision_ids))
    v = proposal_versions.c
    for start in range(0, len(ids), 100):
        query = select(proposal_versions).where(v.revision_id.in_(ids[start:start + 100]),
                                                  v.recorded_at <= utc_text(as_of))
        for row in db.execute(query):
            yield _decode(row)


def first_screening_basis(db, *, market, as_of):
    """Earliest saved basis by event and side, bounded by journal knowledge time."""
    fields = projection.c.fields
    event = func.json_extract(fields, "$[11]")
    side = json_integer(fields, "$[6]")
    basis = func.json_extract(fields, "$[5]")
    query = select(projection.c.symbol, event, side, func.min(basis)).where(
        projection.c.market == market, projection.c.recorded_at <= utc_text(as_of),
        event.is_not(None)).group_by(projection.c.symbol, event, side)
    directions = {1: "long", -1: "short", 0: "neutral"}
    return {(symbol, identity, directions[direction]): first for symbol, identity, direction, first in db.execute(query)}


def list_stock_proposal_heads(
    db: Session, *, as_of: datetime, limit: int | None, offset: int,
    market: ResearchMarket | None = None, origin: str | None = None, direction: str | None = None,
    screening_family: str | None = None, research_category: str | None = None,
    event_subtype: str | None = None, latest_events: bool = False, summaries: bool = False,
):
    query, priority = _proposal_heads_query(
        as_of=as_of, market=market, origin=origin, direction=direction, screening_family=screening_family,
        research_category=research_category, event_subtype=event_subtype, latest_events=latest_events,
        postgres=db.get_bind().dialect.name == "postgresql",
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
    ).limit(limit + 1 if limit is not None else None).offset(offset).cte("stock_page")
    # Apply the lookahead to stock keys before retrieving any frozen payload.
    page = select(stock_page, func.count().over().label("page_count")).order_by(
        *ordering(stock_page.c), stock_page.c.market, stock_page.c.symbol,
    ).limit(limit).cte("returned_stocks")
    payload_source = projection if summaries else proposal_versions
    columns = [projection.c.summary_json] if summaries else [proposal_versions]
    rows = db.execute(
        select(*columns, page.c.market, page.c.symbol, page.c.page_count)
        .select_from(page.join(eligible, (eligible.c.market == page.c.market) & (eligible.c.symbol == page.c.symbol))
                     .join(payload_source, payload_source.c.revision_id == eligible.c.revision_id))
        .order_by(*ordering(page.c), page.c.market, page.c.symbol, *ordering(eligible.c))
    )
    groups: dict[tuple[str, str], list[ProposalVersion]] = {}
    has_more = False
    for row in rows:
        groups.setdefault((row.market, row.symbol), []).append(read_summary(row.summary_json, as_of) if summaries else _decode(row))
        has_more = limit is not None and row.page_count > limit
    return tuple(tuple(group) for group in groups.values()), has_more


def read_stock_page_summaries(db: Session, *, stock_page: tuple[str, ...], as_of: datetime, **filters):
    """Return every matching head for stocks on the already-paged fixed Taiwan roster."""
    query, priority = _proposal_heads_query(as_of=as_of, stock_page=stock_page, market="TW", **filters)
    rows = db.scalars(query.with_only_columns(projection.c.summary_json).order_by(
        *(order(column) for column, order in priority)))
    groups = {}
    for raw in rows:
        summary = read_summary(raw, as_of)
        groups.setdefault(summary.symbol, []).append(summary)
    missing = tuple(symbol for symbol in stock_page if symbol not in groups)
    saved = set()
    if missing and any(filters.values()):
        unfiltered, _ = _proposal_heads_query(as_of=as_of, stock_page=missing, market="TW")
        saved.update(db.scalars(unfiltered.with_only_columns(projection.c.symbol).distinct()))
    return groups, saved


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
