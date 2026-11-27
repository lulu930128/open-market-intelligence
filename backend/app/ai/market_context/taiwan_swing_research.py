"""Typed read-side wiring to F01/F03/F04; market owners retain all calculations."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import Field, StrictInt
from sqlalchemy.orm import Session

from app.market.tw_trade_eligibility import (
    EligibilityRequest, TradeEligibilityResult, evaluate_tw_trade_eligibility, read_tw_trade_eligibility_evidence,
)
from app.market.tw_trade_setup import TradeCosts, TradeSetup, TradeSetupEvaluation, evaluate_tw_trade_setup
from app.market_data.contracts import CanonicalModel


Price = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]
Cost = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]


class SetupInput(CanonicalModel):
    symbol: str = Field(min_length=1, max_length=20)
    as_of_trade_date: date
    direction: Literal["long", "short"]
    entry: Price
    stop: Price
    targets: tuple[Price, ...] = Field(min_length=1, max_length=2)
    quantity: int = Field(gt=0, strict=True)
    target_quantities: tuple[StrictInt, ...] | None = Field(default=None, min_length=1, max_length=2)
    price_rounding: Literal["reject", "nearest", "up", "down"] = "reject"


class CostInput(CanonicalModel):
    commission_rate: Cost | None = None
    minimum_commission: Cost | None = None
    sell_tax_rate: Cost | None = None
    entry_slippage_bps: Cost | None = None
    exit_slippage_bps: Cost | None = None
    short_borrow_cost: Cost | None = None
    commission_quantum: Cost | None = None
    tax_quantum: Cost | None = None
    charge_rounding: Literal["nearest", "up", "down"] = "nearest"


class TradeSetupParameters(CanonicalModel):
    setup: SetupInput
    costs: CostInput
    horizon_sessions: Literal[10, 15]












_QUALITY_FIELDS = ("as_of", "freshness_status", "facts_usable", "decision_usable", "limitations", "missing")
SETUP_FIELDS = tuple(dict.fromkeys((*TradeSetupEvaluation.__dataclass_fields__, *_QUALITY_FIELDS, "horizon_sessions", "trigger_ready")))
ELIGIBILITY_FIELDS = tuple(dict.fromkeys((*TradeEligibilityResult.model_fields, *_QUALITY_FIELDS, "execution_ready", "trigger_ready")))


def parameter_schema(model: type[CanonicalModel]) -> dict[str, Any]:
    """Inline model refs because the catalog embeds schemas below the MCP root."""
    schema = model.model_json_schema()
    definitions = schema.pop("$defs", {})

    def inline(value: Any) -> Any:
        if isinstance(value, list):
            return [inline(item) for item in value]
        if not isinstance(value, dict):
            return value
        if "$ref" in value:
            return inline({**definitions[value["$ref"].rsplit("/", 1)[-1]],
                           **{key: item for key, item in value.items() if key != "$ref"}})
        return {key: inline(item) for key, item in value.items()}

    schema = inline(schema)
    if model is EligibilityRequest:
        for key in ("reference_price", "current_quote"):
            schema["properties"].pop(key, None)
    return schema


def validate_parameters(capability: str, value: dict[str, Any]) -> dict[str, Any]:
    if capability == "research.trade_setup":
        request = TradeSetupParameters.model_validate(value)
    elif capability == "research.trade_eligibility":
        # Public callers provide scenario inputs, never broker/quote evidence.
        request = EligibilityRequest.model_validate(value)
        if request.reference_price is not None or request.current_quote is not None:
            raise ValueError("Eligibility quote evidence must come from its backend owner.")
    else:
        raise ValueError(f"Unsupported Taiwan research capability: {capability}")
    return request.model_dump(mode="json", exclude_none=True)


def read_research_capability(db: Session, capability: str, parameters: dict[str, Any]) -> dict[str, Any]:
    if capability == "research.trade_setup":
        request = TradeSetupParameters.model_validate(parameters)
        result = evaluate_tw_trade_setup(TradeSetup(**request.setup.model_dump()), TradeCosts(**request.costs.model_dump()))
        # JSON conversion preserves Decimal precision; unknown costs remain null.
        from fastapi.encoders import jsonable_encoder

        payload = jsonable_encoder(asdict(result), custom_encoder={Decimal: str})
        payload.update(
            horizon_sessions=request.horizon_sessions, as_of=request.setup.as_of_trade_date.isoformat(),
            freshness_status="partial", facts_usable=True, decision_usable=False,
            trigger_ready=False, missing=list(result.missing_costs),
        )
        return payload
    if capability != "research.trade_eligibility":
        raise ValueError(f"Unsupported Taiwan research capability: {capability}")
    request = EligibilityRequest.model_validate(parameters)
    result = evaluate_tw_trade_eligibility(request, read_tw_trade_eligibility_evidence(request, db=db))
    payload = result.model_dump(mode="json")
    reasons = [item.code for item in result.ineligibility_reason]
    payload.update(as_of=request.as_of_trade_date.isoformat(), freshness_status="partial",
                   facts_usable=True, decision_usable=False, execution_ready=False,
                   trigger_ready=False, limitations=reasons, missing=reasons)
    return payload


def project_research_payload(capability: str, payload: dict[str, Any], *, fields: tuple[str, ...], limit: int) -> dict[str, Any]:
    """Project shared calculation fields without dropping qualification evidence."""
    value = deepcopy(payload)
    protected = {"version", "schema_version", "status", "as_of", "request", "setup", "cost_assumptions",
        "horizon_sessions", "coverage", "freshness_status", "facts_usable", "decision_usable",
        "execution_ready", "execution_eligibility", "trigger_ready", "limitations", "missing", "missing_costs",
        "cache_policy", "ineligibility_reason", "borrow_available", "funding_sufficient",
        "broker_execution_eligible", "regulation_eligible", "research_eligible", "current_price_eligible",
        "event_coverage_complete", "calendar_coverage_known"}
    return {key: item for key, item in value.items() if key in fields or key in protected}
