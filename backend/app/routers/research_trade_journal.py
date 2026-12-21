"""Independent F05 router; G6 registers it in app.main, without market.py edits.

    from app.routers import research_trade_journal
    app.include_router(research_trade_journal.router,
                       prefix="/api/research/trade-proposals", tags=["research"])
"""
from datetime import date
import re
import time
from typing import Callable, TypeVar, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import AwareDatetime
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.research import trade_journal_http_service as service
from app.research import futures_study
from app.market.tw_stock_futures import refresh_contracts
from app.market.providers.taifex_index_margin import fetch_margins
from app.research.stock_nomination import StockNomination, create_nominations, ProposalDiscovery, discover_proposals_command
from app.research.proposal_monitor import read_proposal_monitor
from app.research.screening_contract import ResearchCategory, ScreeningFamily, ScreeningSubtype
from app.jobs.us_watchlist_research import ScanRequest, enqueue_scan, read_latest
from app.research.trade_journal_http_schemas import (
    PaperEvaluationRead, PaperEvaluationRequest, ProposalCreate, ProposalRead,
    ProposalListRead, ProposalSummaryListRead, StockProposalGroupListRead, ProposalPromote, ProposalRevise, RevisionListRead, ProposalDelete, ProposalDeleteRead, ProposalMove, ProposalStage,
)


router = APIRouter()
T = TypeVar("T")


def _call(operation: Callable[..., T], *args, **kwargs) -> T:
    try:
        return operation(*args, **kwargs)
    except service.JournalHttpError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc
    except service.trade_journal.ScreenExpiredError as exc:
        raise HTTPException(410, detail={"code": "RESEARCH_SCREEN_EXPIRED",
                            "message": "Expired Taiwan screen evidence was reclaimed."}) from exc
    except OperationalError as exc:
        if "no such table: research_proposal_expired" in str(exc.orig):
            raise HTTPException(503, detail={"code":"RESEARCH_JOURNAL_SCHEMA_UNAVAILABLE",
                "message":"Research Journal migration 0112 is required."}) from exc
        if any(missing in str(exc.orig) for missing in ("no such table: research_proposal_list_revision",
                "no such table: research_proposal_active_retirement", "no such column: research_trade_proposal_version.writer_format")):
            raise HTTPException(503, detail={"code":"RESEARCH_JOURNAL_SCHEMA_UNAVAILABLE",
                "message":"Research Journal projection migration 0107 is required."}) from exc
        if "no such table: research_candidate_revision" in str(exc.orig):
            raise HTTPException(503, detail={"code": "RESEARCH_CANDIDATE_SCHEMA_UNAVAILABLE",
                                            "message": "Candidate schema 0095 has not been applied."}) from exc
        if "no such table: research_trade_proposal_version" not in str(exc.orig):
            raise
        raise HTTPException(503, detail={"code": "RESEARCH_JOURNAL_SCHEMA_UNAVAILABLE",
                                        "message": "Research journal schema 0094 has not been applied."}) from exc


@router.post("", response_model=ProposalRead, status_code=201)
def post_proposal(request: ProposalCreate, db: Session = Depends(get_db)):
    return _call(service.create, db, request)


@router.get("", response_model=ProposalListRead | ProposalSummaryListRead | StockProposalGroupListRead)
def get_proposals(request: Request, response: Response,
                  limit: int = Query(default=20, ge=1, le=100), offset: int = Query(default=0, ge=0),
                  market: Literal["TW", "US"] | None = None,
                  origin: Literal["USER_NOMINATION", "AI_NOMINATION", "PROGRAM_NOMINATION", "OMI_SCREEN"] | None = None,
                  direction: Literal["long", "short", "neutral"] | None = None,
                  screening_family: ScreeningFamily | None = None,
                  research_category: ResearchCategory | None = None,
                  event_subtype: ScreeningSubtype | None = None,
                  latest_events: bool = False,
                  view: Literal["full", "summary", "stock_grouped_summary"] = "full",
                  watchlist: Literal["fixed"] | None = None,
                  as_of: AwareDatetime | None = None,
                  db: Session = Depends(get_db)):
    if view == "stock_grouped_summary":
        # pre includes admission, dependency creation and worker dispatch. CPU is
        # local to this synchronous worker, excluding other concurrent requests.
        wall, cpu = time.perf_counter(), time.thread_time()
        start = getattr(request.state, "request_started_at", wall)
        timings = [f"pre;dur={(wall - start) * 1000:.2f}"]

        def mark(name):
            nonlocal wall, cpu
            end, used = time.perf_counter(), time.thread_time()
            timings.extend((f"{name};dur={(end - wall) * 1000:.2f}",
                            f"{name}_cpu;dur={(used - cpu) * 1000:.2f}"))
            wall, cpu = end, used

        result = _call(service.read_stock_grouped_list, db, limit, offset, market=market, origin=origin,
                     direction=direction, screening_family=screening_family, research_category=research_category,
                     event_subtype=event_subtype, latest_events=latest_events, as_of=as_of, watchlist=watchlist,
                     mark=mark)
        mark("projection")
        response.headers["Server-Timing"] = ", ".join(timings)
        return result
    if watchlist is not None:
        raise HTTPException(422, detail="watchlist requires view=stock_grouped_summary")
    return _call(service.read_list, db, limit, offset, market=market, origin=origin, direction=direction, view=view,
                 screening_family=screening_family, research_category=research_category, event_subtype=event_subtype, latest_events=latest_events, as_of=as_of)


@router.post("/nominations", status_code=201)
def post_nominations(request: StockNomination, db: Session = Depends(get_db)):
    return _call(create_nominations, db, request)


@router.post("/discovery", status_code=201)
def post_discovery(request: ProposalDiscovery, db: Session = Depends(get_db)):
    return _call(discover_proposals_command, db, request)


@router.post("/us-watchlist-scan", status_code=202)
def post_us_scan(request: ScanRequest, db: Session = Depends(get_db)):
    return _call(enqueue_scan, db, request)


@router.get("/us-watchlist-scan")
def get_us_scan(db: Session = Depends(get_db)):
    return _call(read_latest, db)


@router.get("/retention-status")
def get_retention_status():
    from app.jobs.research_retention import retention_status
    return retention_status()


@router.get("/vegas/history")
def get_vegas_history_screen(market: Literal["TW", "US"], signal: Literal["pullback", "breakout"]):
    from app.research.vegas_history import screen_history
    result = screen_history(market, signal)
    if result is None:
        raise HTTPException(404, detail="VEGAS_STUDY_UNAVAILABLE")
    return result


@router.get("/vegas/history/{symbol}")
def get_vegas_history_chart(symbol: str, market: Literal["TW", "US"], basis: date):
    from app.research.vegas_history import history_chart
    result = history_chart(market, symbol, basis)
    if result is None:
        raise HTTPException(404, detail="VEGAS_HISTORY_UNAVAILABLE")
    return result


@router.get("/futures-study")
def futures_instruments(symbol: str = Query(pattern=r"^(TMF|TXF|MXF|[0-9]{4,6})$"),
                        db: Session = Depends(get_db)):
    return futures_study.instruments(db, symbol)


@router.post("/futures-study")
def futures_preview(payload: futures_study.Scenario, db: Session = Depends(get_db)):
    try:
        return futures_study.evaluate(db, payload)
    except ValueError as error:
        raise HTTPException(422, detail=str(error)) from error


@router.post("/futures-study/stock-refresh")
def refresh_stock_contracts():
    result = refresh_contracts()
    return {k: result[k] for k in ("status", "as_of", "refresh_error")}


@router.post("/futures-study/index-margin")
def index_margin_reference():
    return fetch_margins()


@router.get("/swing-board")
def swing_board(market: Literal["TW", "US"], limit: int = Query(30, ge=1, le=500),
                offset: int = Query(0, ge=0, le=100000),
                stage: Literal["all", "early", "review"] = "all", db: Session = Depends(get_db)):
    from app.jobs.scheduler import read_swing_board
    return read_swing_board(db, market, limit, stage, offset)


@router.get("/swing-board/{symbol}")
def swing_detail(symbol: str, market: Literal["TW", "US"], wait: int = Query(5, ge=1, le=20),
                 db: Session = Depends(get_db)):
    from app.db.models import utc_now
    from app.market.price_map_horizons import read_horizon_map
    from app.us_market.structure_map import read_map
    if not re.fullmatch(r"[0-9]{4,6}" if market == "TW" else r"[A-Z0-9][A-Z0-9.-]{0,15}", symbol):
        raise HTTPException(422, detail="INVALID_MARKET_SYMBOL")
    data = read_horizon_map(db=db, stock_id=symbol, wait=wait) if market == "TW" else read_map(
        db, symbol, utc_now(), wait=wait)
    return {key: data.get(key) for key in ("market", "stock_id", "status", "reference", "missing",
                                         "warnings", "limitations", "horizon_comparison")}


@router.get("/vegas")
def get_vegas_screen(signal: Literal["pullback", "breakout"]):
    from app.jobs.scheduler import read_vegas_screen
    return read_vegas_screen(signal)


@router.get("/fixed-postclose")
def get_fixed_postclose(basis: date | None = None, stock_id: str | None = None,
                        market: Literal["TW", "US"] = "TW",
                        offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=100),
                        db: Session = Depends(get_db)):
    from app.research.fixed_history import history
    from app.research.fixed_roster import US_SYMBOL_PATTERN
    if stock_id is not None and not re.fullmatch(US_SYMBOL_PATTERN if market == "US" else r"[0-9]{4}", stock_id):
        raise HTTPException(422, detail="INVALID_FIXED_RESEARCH_SYMBOL")
    try:
        return history(db, market=market, basis=basis, stock_id=stock_id, offset=offset, limit=limit)
    except OperationalError as exc:
        if "no such table: us_fixed_research_" in str(exc.orig):
            raise HTTPException(503, detail="US_FIXED_RESEARCH_MIGRATION_0111_REQUIRED") from exc
        if "no such table: tw_fixed_research_" in str(exc.orig):
            raise HTTPException(503, detail="FIXED_RESEARCH_MIGRATION_0109_REQUIRED") from exc
        raise


class AiNomination(StockNomination):
    nomination_origin: Literal["AI_NOMINATION", "OMI_SCREEN"] = "AI_NOMINATION"


class ResearchStageChange(ProposalDelete):
    stage_id: str
    expected_stage_revision: int
    raw: dict | None = None


@router.get("/ai/schema")
def ai_schema():
    return {name: model.model_json_schema() for name, model in {
        "create": ProposalCreate, "revise": ProposalRevise, "nominate": AiNomination,
        "move": ProposalMove, "stage": ProposalStage, "stage_revision": ResearchStageChange,
    }.items()}


@router.post("/ai/{creation_id}/stage-revision")
def ai_stage_revision(creation_id: str, request: ResearchStageChange, db: Session = Depends(get_db)):
    from app.research.candidate_service import CandidateService
    with db.begin():
        proposal = _call(service.read_at, db, creation_id, ai_scope=True)
        if proposal.proposal.revision_id != request.expected_revision_id:
            raise HTTPException(409, detail={"code": "REVISION_CONFLICT"})
    try:
        return CandidateService(db).change(request.stage_id, expected_revision=request.expected_stage_revision,
            operation="revise" if request.raw is not None else "cancel", raw=request.raw, research_id=creation_id)
    except ValueError as exc:
        raise HTTPException(409, detail={"code": "RESEARCH_STAGE_CONFLICT", "message": str(exc)}) from exc


@router.get("/ai", response_model=ProposalListRead | ProposalSummaryListRead | service.LeftShortlistRead)
def ai_list(limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
            market: Literal["TW", "US"] | None = None,
            origin: Literal["AI_NOMINATION", "PROGRAM_NOMINATION", "OMI_SCREEN"] | None = None,
            direction: Literal["long", "short", "neutral"] | None = None,
            screening_family: ScreeningFamily | None = None,
            research_category: ResearchCategory | None = None,
            event_subtype: ScreeningSubtype | None = None,
            latest_events: bool = False,
            view: Literal["full", "summary", "left_shortlist"] = "summary", db: Session = Depends(get_db)):
    return _call(service.read_list, db, limit, offset, market=market, origin=origin, direction=direction,
                 screening_family=screening_family, research_category=research_category, event_subtype=event_subtype, latest_events=latest_events, ai_scope=True, view=view)


@router.post("/ai", response_model=ProposalRead, status_code=201)
def ai_create(request: ProposalCreate, db: Session = Depends(get_db)):
    if request.workflow_origin not in {None, "AI_NOMINATION", "OMI_SCREEN"}:
        raise HTTPException(403, detail={"code": "RESEARCH_OUTSIDE_AI_SCOPE"})
    return _call(service.create, db, request.model_copy(update={"workflow_origin": request.workflow_origin or "AI_NOMINATION"}))


@router.post("/ai/nominations", status_code=201)
def ai_nominate(request: AiNomination, db: Session = Depends(get_db)):
    return _call(create_nominations, db, request)


@router.get("/ai/{creation_id}", response_model=ProposalRead)
def ai_read(creation_id: str, db: Session = Depends(get_db)):
    return _call(service.read_at, db, creation_id, ai_scope=True)


@router.get("/ai/{creation_id}/revisions", response_model=RevisionListRead)
def ai_history(creation_id: str, db: Session = Depends(get_db)):
    _call(service.read_at, db, creation_id, ai_scope=True)
    return _call(service.read_revisions, db, creation_id)


@router.post("/ai/{creation_id}/revisions", response_model=ProposalRead)
def ai_revise(creation_id: str, request: ProposalRevise, db: Session = Depends(get_db)):
    return _call(service.revise, db, creation_id, request, ai_scope=True)


@router.post("/ai/{creation_id}/move", response_model=ProposalRead)
def ai_move(creation_id: str, request: ProposalMove, db: Session = Depends(get_db)):
    return _call(service.move, db, creation_id, request, ai_scope=True)


@router.delete("/ai/{creation_id}", response_model=ProposalDeleteRead)
def ai_delete(creation_id: str, request: ProposalDelete, db: Session = Depends(get_db)):
    return _call(service.delete, db, creation_id, request, ai_scope=True)


@router.post("/{creation_id}/move", response_model=ProposalRead)
def move_proposal(creation_id: str, request: ProposalMove, db: Session = Depends(get_db)):
    return _call(service.move, db, creation_id, request)


@router.get("/{creation_id}/program-analysis")
def get_program_analysis(creation_id: str, db: Session = Depends(get_db)):
    from app.jobs import tw_program_nomination, us_program_nomination
    market = _call(service.read_at, db, creation_id).proposal.market
    owner = us_program_nomination if market == "US" else tw_program_nomination
    return _call(owner.read_analysis, db, creation_id)


@router.post("/{creation_id}/program-analysis", status_code=202)
def post_program_analysis(creation_id: str, request: ProposalDelete, db: Session = Depends(get_db)):
    from app.jobs import tw_program_nomination, us_program_nomination
    market = _call(service.read_at, db, creation_id).proposal.market
    owner = us_program_nomination if market == "US" else tw_program_nomination
    return _call(owner.enqueue_analysis, db, creation_id, request.expected_revision_id)


@router.post("/ai/{creation_id}/stage", status_code=201)
def ai_stage(creation_id: str, request: ProposalStage, db: Session = Depends(get_db)):
    from app.research.research_order_service import stage
    return _call(stage, db, creation_id, request, ai_scope=True)


@router.post("/{creation_id}/stage", status_code=201)
def stage_order(creation_id: str, request: ProposalStage, db: Session = Depends(get_db)):
    from app.research.research_order_service import stage
    return _call(stage, db, creation_id, request)


@router.delete("/{creation_id}", response_model=ProposalDeleteRead)
def delete_proposal(creation_id: str, request: ProposalDelete, db: Session = Depends(get_db)):
    return _call(service.delete, db, creation_id, request)


@router.post("/{creation_id}/revisions", response_model=ProposalRead, status_code=201)
def post_revision(creation_id: str, request: ProposalRevise, db: Session = Depends(get_db)):
    return _call(service.revise, db, creation_id, request)


@router.post("/{creation_id}/promote")
def post_promote(creation_id: str, request: ProposalPromote, db: Session = Depends(get_db)):
    return _call(service.promote, db, creation_id, request)


@router.get("/{creation_id}", response_model=ProposalRead)
def get_proposal(creation_id: str, decision_at: AwareDatetime | None = Query(default=None),
                 db: Session = Depends(get_db)):
    return _call(service.read_at, db, creation_id, decision_at)


@router.get("/{creation_id}/revisions", response_model=RevisionListRead)
def get_revisions(creation_id: str, as_of: AwareDatetime | None = Query(default=None),
                  db: Session = Depends(get_db)):
    return _call(service.read_revisions, db, creation_id, as_of)


@router.get("/{creation_id}/monitor")
def get_monitor(creation_id: str, db: Session = Depends(get_db)):
    return _call(read_proposal_monitor, db, creation_id)


@router.post("/{creation_id}/paper-outcome", response_model=PaperEvaluationRead)
def post_paper_outcome(creation_id: str, request: PaperEvaluationRequest, db: Session = Depends(get_db)):
    return _call(service.evaluate, db, creation_id, request)


@router.get("/{creation_id}/paper-outcome", response_model=PaperEvaluationRead)
def get_paper_outcome(creation_id: str, decision_at: AwareDatetime, outcome_as_of: AwareDatetime,
                      expected_revision_id: str | None = Query(default=None, min_length=1, max_length=36),
                      horizon_sessions: int | None = Query(default=None, ge=7, le=40),
                      db: Session = Depends(get_db)):
    if horizon_sessions is not None and horizon_sessions not in {*range(7, 21), 40}:
        raise HTTPException(422, detail={"code": "INVALID_HORIZON", "message": "Supported horizons are 7..20 or explicit mid_swing 40."})
    request = PaperEvaluationRequest(decision_at=decision_at, outcome_as_of=outcome_as_of,
                                     expected_revision_id=expected_revision_id, horizon_sessions=horizon_sessions)
    return _call(service.evaluate, db, creation_id, request)
