"""Global research preferences only. Never grant execution permission."""
from pydantic import BaseModel, ConfigDict, Field

from app.settings.store import get_setting_payload, save_setting_payload

KEY = "tw_futures_research_limits"


class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    margin_twd: int | None = Field(gt=0, le=10**12)
    loss_twd: int | None = Field(gt=0, le=10**12)
    max_contracts: int = Field(ge=1, le=99999)


def read_limits(db):
    payload = get_setting_payload(KEY, db=db, fallback_on_error=False)
    if payload is None:
        return Limits(margin_twd=None, loss_twd=None, max_contracts=1)
    return Limits.model_validate(payload)


def save_limits(db, value):
    save_setting_payload(db, KEY, value.model_dump(), description="TW futures research only")
    return read_limits(db)
