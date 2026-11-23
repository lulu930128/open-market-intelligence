"""Exit Plan transport. No DB writes, account rules, market rules or SDK calls."""

from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.jobs.exit_plan_scheduler import exit_plan_cycle_status
from app.research.candidate_control import ControlRejected, ControlUnavailable
from app.research.exit_plan_service import ExitPlanService


router = APIRouter()


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExitLeg(StrictInput):
    leg_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_:.-]+$")
    quantity: int = Field(gt=0, le=1000, strict=True)
    limit_price: str = Field(pattern=r"^\d{1,10}(\.\d{1,8})?$")


class CreateExitPlan(StrictInput):
    plan_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_:.-]+$")
    symbol: str = Field(pattern=r"^\d{4,6}$")
    venue: Literal["TWSE", "TPEX"]
    lot: Literal["Common", "Odd"]
    quantity: int = Field(gt=0, le=1000, strict=True)
    cost_basis: str = Field(pattern=r"^\d{1,10}(\.\d{1,8})?$")
    valid_from: date
    valid_until: date
    legs: list[ExitLeg] = Field(min_length=1, max_length=20)
    mode: Literal["AUTO_PLACE_LIMIT"] = "AUTO_PLACE_LIMIT"


class ExitConsent(StrictInput):
    request_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_:.-]+$")
    expected_revision: int = Field(gt=0, strict=True)
    expected_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


def invoke(db, method, *args, **kwargs):
    try:
        return getattr(ExitPlanService(db), method)(*args, **kwargs)
    except ControlRejected as exc:
        raise HTTPException(409, detail=exc.detail()) from exc
    except ControlUnavailable as exc:
        raise HTTPException(503, detail=exc.detail()) from exc


@router.get("")
def list_plans():
    return {**invoke(None, "list"), "scheduler": exit_plan_cycle_status()}


@router.post("", status_code=201)
def create_plan(value: CreateExitPlan):
    return invoke(None, "create", value.model_dump(mode="json"))


@router.get("/{plan_id}")
def plan_status(plan_id: str):
    return invoke(None, "status", plan_id)


@router.post("/{plan_id}/preview")
def preview_plan(plan_id: str, db: Session = Depends(get_db)):
    return invoke(db, "preview", plan_id)


@router.post("/{plan_id}/arm")
def arm_plan(plan_id: str, value: ExitConsent):
    return invoke(None, "state", plan_id, arm=True, **value.model_dump())


@router.post("/{plan_id}/pause")
def pause_plan(plan_id: str, value: ExitConsent):
    return invoke(None, "state", plan_id, arm=False, **value.model_dump())


@router.post("/{plan_id}/evaluate")
def evaluate_plan(plan_id: str, db: Session = Depends(get_db)):
    return invoke(db, "evaluate", plan_id)
