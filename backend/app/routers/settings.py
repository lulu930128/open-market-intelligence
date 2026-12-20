from datetime import date
import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.crypto_market.auto_refresh import reload_crypto_auto_refresh
from app.crypto_market.ws_runtime import reload_crypto_realtime_collectors
from app.db.session import get_db
from app.db.write_coordination import SqliteWriteBusyError
from app.settings.refresh_execution import (
    get_refresh_execution_settings,
    update_refresh_execution_settings,
)
from app.settings.market_data_subscription import (
    get_market_data_subscription_settings,
    update_market_data_subscription_settings,
)
from app.settings.schemas import (
    MarketDataSubscriptionSettingsRead,
    MarketDataSubscriptionSettingsWrite,
    RefreshExecutionSettingsRead,
    RefreshExecutionSettingsWrite,
    TechnicalAnalysisSettingsRead,
    TechnicalAnalysisSettingsWrite,
)
from app.settings.futures_research import Limits, read_limits, save_limits
from app.settings.service import (
    get_technical_analysis_settings,
    update_technical_analysis_settings,
)


router = APIRouter()
logger = logging.getLogger(__name__)

from app.research.observation_screening import TaiwanObservationSettings, read_settings as read_observation_settings, update_settings as update_observation_settings


from app.us_market.observation_scoring import USObservationSettings
from app.research import fixed_roster


@router.get("/futures-research", response_model=Limits)
def futures_settings(db: Session = Depends(get_db)):
    return read_limits(db)


@router.put("/futures-research", response_model=Limits)
def update_futures_settings(value: Limits, db: Session = Depends(get_db)):
    return save_limits(db, value)


@router.get("/observation-screening/fixed-stocks")
def get_fixed_stocks(db: Session = Depends(get_db), market: Literal["TW", "US"] = "TW", basis: date | None = None):
    if market == "US":
        _require_us_fixed_roster(db)
    return fixed_roster.read_roster(db, market, basis)


def _require_us_fixed_roster(db):
    from app.research.us_fixed_postclose import adoption
    if adoption(db) is None:
        raise HTTPException(503, detail="US_FIXED_RESEARCH_MIGRATION_0111_REQUIRED")


@router.put("/observation-screening/fixed-stocks")
def put_fixed_stocks(payload: fixed_roster.RosterUpdate | fixed_roster.USRosterUpdate, db: Session = Depends(get_db),
                     market: Literal["TW", "US"] = "TW"):
    if market == "US":
        _require_us_fixed_roster(db)
    try:
        model = fixed_roster.USRosterUpdate if market == "US" else fixed_roster.RosterUpdate
        return fixed_roster.save_roster(db, model.model_validate(payload.model_dump()))
    except ValueError as exc:
        raise HTTPException(409 if str(exc) == "FIXED_ROSTER_REVISION_CONFLICT" else 422, detail=str(exc)) from exc
    except SqliteWriteBusyError as exc:
        logger.warning("Fixed roster write busy: %s", exc)
        raise HTTPException(503, detail="FIXED_ROSTER_WRITE_BUSY") from exc


@router.get("/observation-screening")
def get_observation_screening(market: Literal["TW", "US"] = "TW", db: Session = Depends(get_db)):
    policy = read_observation_settings(db, market=market)
    from app.research.screening_contract import ScreeningQualitySettings, ResearchDirectionSettings, AccumulationSettings, LeftReversalSettings, ConsolidationSettings
    return {"revision": policy.revision, "settings": policy.model_dump(mode="json"),
        **({"quality_defaults": ScreeningQualitySettings().model_dump(mode="json"),
            "direction_defaults": ResearchDirectionSettings().model_dump(mode="json"),
            "accumulation_defaults": AccumulationSettings().model_dump(mode="json"),
            "left_reversal_defaults": LeftReversalSettings().model_dump(mode="json"),
            "consolidation_defaults": ConsolidationSettings().model_dump(mode="json")} if market == "TW" else {})}


@router.put("/observation-screening")
def put_observation_screening(payload: USObservationSettings | TaiwanObservationSettings, market: Literal["TW", "US"] = "TW", db: Session = Depends(get_db)):
    model = USObservationSettings if market == "US" else TaiwanObservationSettings
    try:
        values = payload.model_dump()
        parsed = model.model_validate(values)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid observation policy for this market.") from exc
    return update_observation_settings(db, parsed, market=market)


@router.get("/technical-analysis", response_model=TechnicalAnalysisSettingsRead)
def get_technical_analysis_settings_endpoint(db: Session = Depends(get_db)):
    try:
        return get_technical_analysis_settings(db=db)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Technical analysis settings are invalid: {exc}",
        ) from exc


@router.put("/technical-analysis", response_model=TechnicalAnalysisSettingsRead)
def update_technical_analysis_settings_endpoint(
    payload: TechnicalAnalysisSettingsWrite,
    db: Session = Depends(get_db),
):
    try:
        return update_technical_analysis_settings(db=db, payload=payload)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Technical analysis settings are invalid: {exc}",
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Technical analysis settings could not be saved.",
        ) from exc


@router.get("/refresh-execution", response_model=RefreshExecutionSettingsRead)
def get_refresh_execution_settings_endpoint(db: Session = Depends(get_db)):
    try:
        return get_refresh_execution_settings(db=db)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Refresh execution settings are invalid: {exc}",
        ) from exc


@router.put("/refresh-execution", response_model=RefreshExecutionSettingsRead)
def update_refresh_execution_settings_endpoint(
    payload: RefreshExecutionSettingsWrite,
    db: Session = Depends(get_db),
):
    try:
        return update_refresh_execution_settings(db=db, payload=payload)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Refresh execution settings are invalid: {exc}",
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Refresh execution settings could not be saved.",
        ) from exc


@router.get(
    "/market-data-subscriptions",
    response_model=MarketDataSubscriptionSettingsRead,
)
def get_market_data_subscription_settings_endpoint(db: Session = Depends(get_db)):
    try:
        return get_market_data_subscription_settings(db=db)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Market data subscription settings are invalid: {exc}",
        ) from exc


@router.put(
    "/market-data-subscriptions",
    response_model=MarketDataSubscriptionSettingsRead,
)
async def update_market_data_subscription_settings_endpoint(
    payload: MarketDataSubscriptionSettingsWrite,
    db: Session = Depends(get_db),
):
    try:
        response = update_market_data_subscription_settings(db=db, payload=payload)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Market data subscription settings are invalid: {exc}",
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Market data subscription settings could not be saved.",
        ) from exc

    runtime: dict[str, object] = {}
    try:
        reload_status = await reload_crypto_realtime_collectors(
            reason="market_data_subscription_settings_updated"
        )
        runtime["crypto_realtime_reload"] = {
            "status": "success",
            "enabled": reload_status.get("enabled"),
            "running": reload_status.get("running"),
            "enabled_stream_count": len(reload_status.get("enabled_streams") or []),
            "reload_count": reload_status.get("reload_count"),
            "last_reload_at": reload_status.get("last_reload_at"),
        }
    except Exception as exc:
        logger.exception("Failed to reload crypto realtime collectors after subscription settings update.")
        runtime["crypto_realtime_reload"] = {
            "status": "error",
            "message": str(exc),
        }

    try:
        auto_refresh_status = await reload_crypto_auto_refresh(
            reason="market_data_subscription_settings_updated"
        )
        runtime["crypto_auto_refresh_reload"] = {
            "status": "success",
            "enabled": auto_refresh_status.get("enabled"),
            "running": auto_refresh_status.get("running"),
            "active_resource_count": auto_refresh_status.get("active_resource_count"),
            "reload_count": auto_refresh_status.get("reload_count"),
            "last_reload_at": auto_refresh_status.get("last_reload_at"),
        }
    except Exception as exc:
        logger.exception("Failed to reload crypto auto-refresh after subscription settings update.")
        runtime["crypto_auto_refresh_reload"] = {
            "status": "error",
            "message": str(exc),
        }

    return response.model_copy(update={"runtime": runtime})
