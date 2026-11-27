from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class AiToolRead(BaseModel):
    name: str
    title: str
    description: str
    input_schema: dict[str, Any] = Field(default_factory=dict)


class AiToolListRead(BaseModel):
    tools: list[AiToolRead]


class AiRefreshStatusRead(BaseModel):
    kind: Literal["ai_refresh_status"] = "ai_refresh_status"
    version: Literal["omi.ai.refresh.status.v1"] = "omi.ai.refresh.status.v1"
    job_id: int
    job_type: Literal[
        "ai.tool_refresh", "tw.bootstrap_intraday_base_1m",
        "market.twse_daily_price_backfill", "market.tpex_daily_price_backfill",
    ] = "ai.tool_refresh"
    status: str
    operation_status: str
    evidence_status: str
    operation: str | None = None
    target: dict[str, Any] = Field(default_factory=dict)
    requested_capabilities: list[str] = Field(default_factory=list)
    produced_capabilities: list[str] = Field(default_factory=list)
    provider_set: list[str] = Field(default_factory=list)
    date_range: dict[str, Any] = Field(default_factory=dict)
    include_today: bool | None = None
    progress: dict[str, int] = Field(default_factory=dict)
    result_summary: dict[str, Any] = Field(default_factory=dict)
    evidence_rebuild_required: bool = False
    retryable: bool = False
    error: dict[str, Any] | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    updated_at: datetime
    poll_url: str
    resume: dict[str, Any] | None = None
    resume_requirements: dict[str, Any] | None = None
    requested_trade_date: str | None = None
    reason_code: str | None = None
    next_retry_at: datetime | None = None
    expires_at: datetime | None = None
    materialization: dict[str, Any] | None = None
    retry_not_before_at: datetime | None = None


class StrategyProfileRead(BaseModel):
    key: str
    label: str
    description: str
    focus_points: list[str] = Field(default_factory=list)
    risk_notes: list[str] = Field(default_factory=list)


class AiDataEnvelope(BaseModel):
    kind: str
    generated_at: datetime
    as_of: str | None = None
    scope: dict[str, Any] = Field(default_factory=dict)
    data: dict[str, Any] = Field(default_factory=dict)
    missing: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    source_refs: list[dict[str, Any]] = Field(default_factory=list)
    freshness: dict[str, Any] = Field(default_factory=dict)
    evidence_passport: dict[str, Any] = Field(default_factory=dict)


class AiReportEnvelope(AiDataEnvelope):
    strategy_profile: str
    prompt: dict[str, Any] = Field(default_factory=dict)
    summary: dict[str, Any] = Field(default_factory=dict)


class AiAskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(..., min_length=1, max_length=4000)
    contract_version: str = Field(default="omi.ai.ask.v2", min_length=1, max_length=80)
    target: dict[str, Any] = Field(default_factory=lambda: {"type": "auto"})
    mode: str = Field(default="auto", min_length=1, max_length=50)
    intents: list[str] = Field(
        default_factory=list,
        description=(
            "Optional multi-intent request for omi.decision.v4. Target identity remains "
            "independent from analysis, freshness, quote, or risk intents."
        ),
    )
    output: str | None = Field(
        default=None,
        min_length=1,
        max_length=40,
        description="evidence_only, decision, or decision_with_evidence.",
    )
    realtime_policy: str | None = Field(
        default=None,
        min_length=1,
        max_length=40,
        description="cache_only, prefer_live, or require_live.",
    )
    selection: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Bounded capability selection for omi.decision.v4: include/required, "
            "optional, exclude, fields, limits, and max_response_bytes."
        ),
    )
    continuation: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Optional v4 continuation input such as a prior fill plan id and selected "
            "fill action ids. Backend revalidates every action."
        ),
        json_schema_extra={
            "type": "object",
            "properties": {
                "plan_id": {"type": "string"},
                "plan_action_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 32,
                    "uniqueItems": True,
                },
                "selected_action_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 8,
                    "uniqueItems": True,
                },
            },
            "additionalProperties": False,
        },
    )
    payload_level: str | None = Field(
        default=None,
        min_length=1,
        max_length=20,
        description="summary, compact, standard, or full. Kept separate from answer mode.",
    )
    diagnostics_level: str = Field(
        default="none",
        min_length=1,
        max_length=20,
        description="none, basic, or debug. Diagnostics do not change answer semantics.",
    )
    caller_profile: str = Field(
        default="external_readonly",
        min_length=1,
        max_length=80,
        description="Caller label only. Server-side policy decides trust.",
    )
    allow_llm: bool = False
    allow_write: bool = False
    allow_external_fetch: bool = False
    tool_budget: dict[str, Any] = Field(default_factory=dict)
    refresh_policy: dict[str, Any] = Field(
        default_factory=lambda: {
            "mode": "stale_first",
            "before_answer": True,
            "fallback_to_cached": True,
        }
    )
    strategy_profile: str = Field(default="short_term_momentum", min_length=1, max_length=80)
    analysis_horizon: str = Field(
        default="auto",
        min_length=1,
        max_length=50,
        description="auto, intraday, short, swing, or long. auto defaults to swing for Taiwan stock analysis.",
    )
    branch_days: int = Field(default=5, ge=1, le=120)
    rank_by: str = Field(default="score", min_length=1, max_length=50)
    sort_order: str = Field(default="desc", min_length=1, max_length=10)
    market_limit: int = Field(default=10, ge=1, le=50)
    context_limit: int = Field(default=100, ge=20, le=500)
    include_children: bool = True
    enabled_only: bool = True
    market_data_params: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Optional bounded data-shape parameters for market-specific readers, "
            "for example provider, providers, symbols, intraday_interval, interval, "
            "timeframe, bars, limit, "
            "include_intraday, payload_level, intraday_limit, session_scope, or trade_date. "
            "trade_date is the target-market exchange date (US: America/New_York). "
            "payload_level supports summary, compact, standard, and full."
        ),
    )
    position_context: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Optional caller-supplied position context. The backend may also attach "
            "saved portfolio context for the resolved stock target."
        ),
    )
    conversation_context: dict[str, Any] = Field(default_factory=dict)


class AiAskV4Request(AiAskRequest):
    """Public OMI ask request.

    The broader AiAskRequest remains an internal compatibility seam for the
    backend pipeline and regression tests. Public transports only accept v4.
    """

    contract_version: Literal["omi.decision.v4"] = Field(
        default="omi.decision.v4",
        description="The only public OMI decision contract.",
    )


class AiAskResponse(BaseModel):
    kind: str = "ai_ask"
    contract_version: str = "omi.ai.ask.v2"
    ok: bool = True
    question: str
    target: dict[str, Any] = Field(default_factory=dict)
    mode: dict[str, Any] = Field(default_factory=dict)
    action: str
    strategy_profile: str
    caller_profile: str
    resolution: dict[str, Any] = Field(default_factory=dict)
    next_context: dict[str, Any] = Field(default_factory=dict)
    clarification: dict[str, Any] = Field(default_factory=dict)
    next_actions: list[dict[str, Any]] = Field(default_factory=list)
    answer_ready: bool = True
    facts_ready: bool = True
    analysis_ready: bool = False
    decision_ready: bool = False
    blocked_sections: list[str] = Field(default_factory=list)
    available_sections: list[str] = Field(default_factory=list)
    request_status: str = "completed"
    fallback_used: bool = False
    cached_data_returned: bool = False
    job: dict[str, Any] = Field(default_factory=dict)
    cancellation: dict[str, Any] = Field(default_factory=dict)
    report_level: str = "data_only"
    analysis: dict[str, Any] = Field(default_factory=dict)
    policy: dict[str, Any] = Field(default_factory=dict)
    tool_plan: dict[str, Any] = Field(default_factory=dict)
    tool_runs: list[dict[str, Any]] = Field(default_factory=list)
    query_plan: dict[str, Any] = Field(default_factory=dict)
    diagnostics: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] = Field(default_factory=dict)
    freshness: dict[str, Any] = Field(default_factory=dict)
    missing: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    source_refs: list[dict[str, Any]] = Field(default_factory=list)
    evidence_passport: dict[str, Any] = Field(default_factory=dict)
    error: dict[str, Any] = Field(default_factory=dict)


class AiDecisionEnvelope(BaseModel):
    kind: str = "omi_decision"
    contract_version: str = "omi.decision.v3"
    ok: bool = True
    request_status: str = "completed"
    question: str
    target: dict[str, Any] = Field(default_factory=dict)
    mode: dict[str, Any] = Field(default_factory=dict)
    action: str = "omi.ask"
    caller_profile: str = "unknown"
    status: dict[str, Any] = Field(default_factory=dict)
    answer: dict[str, Any] = Field(default_factory=dict)
    decision: dict[str, Any] = Field(default_factory=dict)
    evidence: dict[str, Any] = Field(default_factory=dict)
    limitations: dict[str, Any] = Field(default_factory=dict)
    execution: dict[str, Any] = Field(default_factory=dict)
    continuation: dict[str, Any] = Field(default_factory=dict)
    error: dict[str, Any] = Field(default_factory=dict)
    compatibility: dict[str, Any] = Field(default_factory=dict)


class AiDecisionEnvelopeV4(AiDecisionEnvelope):
    contract_version: Literal["omi.decision.v4"] = "omi.decision.v4"
    transport_ok: bool
    request_valid: bool
    execution_completed: bool
    data_available: bool
    quality_status: str
    projection: dict[str, Any] = Field(default_factory=dict)


class AiMemoryCreate(BaseModel):
    memory_type: str = Field(..., min_length=1, max_length=50)
    scope_type: str = Field(default="global", min_length=1, max_length=50)
    scope_id: str | None = Field(default=None, max_length=120)
    title: str = Field(..., min_length=1, max_length=200)
    content: str = Field(..., min_length=1)
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    importance: int = Field(default=50, ge=0, le=100)
    source: str = Field(default="user", min_length=1, max_length=80)
    created_by: str | None = Field(default=None, max_length=120)


class AiMemoryUpdate(BaseModel):
    memory_type: str | None = Field(default=None, min_length=1, max_length=50)
    scope_type: str | None = Field(default=None, min_length=1, max_length=50)
    scope_id: str | None = Field(default=None, max_length=120)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    content: str | None = Field(default=None, min_length=1)
    tags: list[str] | None = None
    metadata: dict[str, Any] | None = None
    importance: int | None = Field(default=None, ge=0, le=100)
    status: str | None = Field(default=None, min_length=1, max_length=30)
    source: str | None = Field(default=None, min_length=1, max_length=80)


class AiMemoryRead(BaseModel):
    id: int
    memory_type: str
    scope_type: str
    scope_id: str | None = None
    title: str
    content: str
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    importance: int
    status: str
    source: str
    created_by: str | None = None
    last_used_at: datetime | None = None
    archived_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AiToolCallRead(BaseModel):
    id: int
    report_id: int | None = None
    tool_name: str
    status: str
    source: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    result_summary: dict[str, Any] = Field(default_factory=dict)
    error_message: str | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    duration_ms: int | None = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AiStoredReportRead(BaseModel):
    id: int
    report_type: str
    scope_type: str
    scope_id: str | None = None
    strategy_profile: str
    title: str | None = None
    as_of: str | None = None
    status: str
    model_name: str | None = None
    job_run_id: int | None = None
    summary: dict[str, Any] = Field(default_factory=dict)
    prompt: dict[str, Any] = Field(default_factory=dict)
    payload: dict[str, Any] = Field(default_factory=dict)
    missing: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    source_refs: list[dict[str, Any]] = Field(default_factory=list)
    memory_refs: list[int] = Field(default_factory=list)
    tool_calls: list[AiToolCallRead] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)
