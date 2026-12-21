from __future__ import annotations

from typing import Any
from time import monotonic
from functools import partial

from sqlalchemy.orm import Session

from app.ai import (
    answer_composer,
    agentic_tools,
    ask_execution,
    ask_finalizer,
    ask_policy,
    ask_response_support,
    ask_stages,
    capability_contract,
    decision_core,
    decision_envelope,
    decision_engine,
    freshness,
    llm,
    orchestrator,
    pipeline_progress,
    query_plan,
    reports,
    scope_resolution,
    tools,
)
from app.ai.schemas import AiAskRequest
from app.ai.market_context import atlas_context, atlas_company_news, atlas_intelligence
from app.market_data.policies import RealtimePolicy
from app.portfolio import service as portfolio_service


CONTRACT_VERSION = ask_response_support.CONTRACT_VERSION
VALID_TARGET_TYPES = scope_resolution.VALID_TARGET_TYPES
TAIWAN_INDEX_TARGET_IDS = scope_resolution.TAIWAN_INDEX_TARGET_IDS
TAIWAN_FUTURES_TARGET_IDS = scope_resolution.TAIWAN_FUTURES_TARGET_IDS
INTERNAL_SCOPE_TO_TARGET_TYPE = scope_resolution.INTERNAL_SCOPE_TO_TARGET_TYPE
TARGET_TYPE_TO_INTERNAL_SCOPE = scope_resolution.TARGET_TYPE_TO_INTERNAL_SCOPE
ScopeResolution = scope_resolution.ScopeResolution
VALID_MODES = ask_policy.VALID_MODES
VALID_RANK_BY = ask_policy.VALID_RANK_BY
VALID_SORT_ORDER = ask_policy.VALID_SORT_ORDER
VALID_ANALYSIS_HORIZONS = ask_policy.VALID_ANALYSIS_HORIZONS
AiAskServerPolicy = ask_policy.AiAskServerPolicy
ANALYSIS_HORIZON_LABELS = ask_response_support.ANALYSIS_HORIZON_LABELS
STANCE_LABELS = {
    "bullish": "偏多",
    "bearish": "偏空",
    "neutral": "中性",
    "mixed": "多空分歧",
    "insufficient_data": "資料不足",
}
CONFIDENCE_LABELS = ask_response_support.CONFIDENCE_LABELS
CONSUMER_SUMMARY_LIMIT = ask_response_support.CONSUMER_SUMMARY_LIMIT


# Runtime aliases keep question understanding centralized in decision_core while
# preserving this module's existing public helper names during the migration.
REPORT_HINTS = decision_core.REPORT_HINTS
ANALYSIS_HINTS = decision_core.ANALYSIS_HINTS
ENTRY_DECISION_HINTS = decision_core.ENTRY_DECISION_HINTS
EXIT_DECISION_HINTS = decision_core.EXIT_DECISION_HINTS
RISK_DECISION_HINTS = decision_core.RISK_DECISION_HINTS
TREND_VIEW_HINTS = decision_core.TREND_VIEW_HINTS
POSITION_CONTEXT_HINTS = decision_core.POSITION_CONTEXT_HINTS
STOP_LOSS_HINTS = decision_core.STOP_LOSS_HINTS
TAKE_PROFIT_HINTS = decision_core.TAKE_PROFIT_HINTS
HOLD_DECISION_HINTS = decision_core.HOLD_DECISION_HINTS
POSITION_ENTRY_PRICE_PATTERNS = decision_core.POSITION_ENTRY_PRICE_PATTERNS
FRESHNESS_HINTS = decision_core.FRESHNESS_HINTS
INTRADAY_HINTS = decision_core.INTRADAY_HINTS
SHORT_HORIZON_HINTS = decision_core.SHORT_HORIZON_HINTS
SWING_HORIZON_HINTS = decision_core.SWING_HORIZON_HINTS
LONG_HORIZON_HINTS = decision_core.LONG_HORIZON_HINTS
WATCHLIST_HINTS = decision_core.WATCHLIST_HINTS
MARKET_HINTS = decision_core.MARKET_HINTS
ADR_HINTS = decision_core.ADR_HINTS
US_SYMBOL_CONTEXT_HINTS = decision_core.US_SYMBOL_CONTEXT_HINTS
STOCK_REFERENCE_HINTS = decision_core.STOCK_REFERENCE_HINTS
TAIWAN_TSMC_ALIASES = decision_core.TAIWAN_TSMC_ALIASES
US_SYMBOL_STOPWORDS = decision_core.US_SYMBOL_STOPWORDS
US_EXCHANGE_SYMBOL_PATTERN = decision_core.US_EXCHANGE_SYMBOL_PATTERN
US_DOLLAR_SYMBOL_PATTERN = decision_core.US_DOLLAR_SYMBOL_PATTERN
US_PLAIN_SYMBOL_PATTERN = decision_core.US_PLAIN_SYMBOL_PATTERN


def _contains_hint(question: str, hints: tuple[str, ...]) -> bool:
    return decision_core.contains_hint(question, hints)


def _parse_number_token(value: str | None) -> float | None:
    return decision_core.parse_number_token(value)


def _extract_position_entry_price(question: str) -> tuple[float | None, str | None]:
    return decision_core.extract_position_entry_price(question)


def _infer_position_context(question: str) -> dict[str, Any]:
    return decision_core.infer_position_context(question).as_dict()


def _infer_question_intent(question: str) -> str:
    return decision_core.infer_question_intent(question)


def _normalize_analysis_horizon(value: str | None) -> str:
    return decision_core.normalize_analysis_horizon(value)


def _infer_analysis_horizon(payload: AiAskRequest) -> str:
    horizon, _ = decision_core.infer_analysis_horizon(
        question=payload.question,
        requested_horizon=payload.analysis_horizon,
        strategy_profile=payload.strategy_profile,
    )
    return horizon


def _include_tw_intraday(
    payload: AiAskRequest,
    *,
    policy: dict[str, Any] | None = None,
) -> bool:
    return ask_execution._include_tw_intraday(
        payload,
        policy=policy,
    )


_normalize_text = scope_resolution._normalize_text
_string_from_dict = scope_resolution._string_from_dict
_request_target = scope_resolution._request_target
_request_target_type = scope_resolution._request_target_type
_request_target_id = scope_resolution._request_target_id
_target_dict = scope_resolution._target_dict
_resolution_target = scope_resolution._resolution_target
_looks_like_stock_id = scope_resolution._looks_like_stock_id
_looks_like_us_symbol = scope_resolution._looks_like_us_symbol
_looks_like_jp_symbol = scope_resolution._looks_like_jp_symbol
_resolution_candidate = scope_resolution._resolution_candidate
_scope_resolution_dict = scope_resolution._scope_resolution_dict
_clarification_dict = scope_resolution._clarification_dict
_first_stock_id_in_text = scope_resolution._first_stock_id_in_text
_first_watchlist_group_id_in_text = scope_resolution._first_watchlist_group_id_in_text
_stock_display_name = scope_resolution._stock_display_name
_us_stock_display_name = scope_resolution._us_stock_display_name
_get_us_stock = scope_resolution._get_us_stock
_us_stock_label = scope_resolution._us_stock_label
_resolve_us_stock_symbol = scope_resolution._resolve_us_stock_symbol
_question_has_us_symbol_context = scope_resolution._question_has_us_symbol_context
_iter_us_symbol_mentions = scope_resolution._iter_us_symbol_mentions
_resolve_us_stock_symbol_from_question = scope_resolution._resolve_us_stock_symbol_from_question
_jp_stock_display_name = scope_resolution._jp_stock_display_name
_get_jp_stock = scope_resolution._get_jp_stock
_jp_stock_label = scope_resolution._jp_stock_label
_resolve_jp_stock_symbol = scope_resolution._resolve_jp_stock_symbol
_question_has_jp_context = scope_resolution._question_has_jp_context
_resolve_jp_stock_symbol_from_question = scope_resolution._resolve_jp_stock_symbol_from_question
_target_from_candidate = scope_resolution._target_from_candidate
_last_omi_resolution = scope_resolution._last_omi_resolution
_last_resolution_us_candidate = scope_resolution._last_resolution_us_candidate
_resolve_stock_name_from_db = scope_resolution._resolve_stock_name_from_db
_resolve_tsmc_alias = scope_resolution._resolve_tsmc_alias
_resolve_watchlist_group_name_from_db = scope_resolution._resolve_watchlist_group_name_from_db
_clarify_scope = scope_resolution._clarify_scope
_resolve_scope = scope_resolution._resolve_scope


_validate_request = ask_policy._validate_request
_infer_scope_type = ask_policy._infer_scope_type
_policy = ask_policy._policy
_refresh_before_answer_enabled = ask_policy._refresh_before_answer_enabled
_infer_mode = ask_policy._infer_mode
_effective_mode = ask_policy._effective_mode
_require_scope_id = ask_policy._require_scope_id
_require_group_id = ask_policy._require_group_id


_read_data_only = ask_execution._read_data_only
_build_brief = ask_execution._build_brief
_generate_report = ask_execution._generate_report
_generate_analysis = ask_execution._generate_analysis


_extract_list = ask_response_support._extract_list
_result_as_of = ask_response_support._result_as_of
_score_display = ask_response_support._score_display
_text_value = ask_response_support._text_value
_text_list = ask_response_support._text_list
_append_unique_texts = ask_response_support._append_unique_texts
_llm_report_from_result = ask_response_support._llm_report_from_result
_consumer_detail_from_llm_report = ask_response_support._consumer_detail_from_llm_report
_consumer_text = ask_response_support._consumer_text
_generic_data_limits = ask_response_support._generic_data_limits
_numeric_score = ask_response_support._numeric_score
_stance_from_score = ask_response_support._stance_from_score
_numeric_data_value = ask_response_support._numeric_data_value
_format_price = ask_response_support._format_price
_format_signed_price = ask_response_support._format_signed_price
_format_pct_value = ask_response_support._format_pct_value
_level_price_text = ask_response_support._level_price_text
_zone_text = ask_response_support._zone_text
_zone_bounds = ask_response_support._zone_bounds
_technical_level_fields = ask_response_support._technical_level_fields
_technical_level_numbers = ask_response_support._technical_level_numbers
_entry_price_position = ask_response_support._entry_price_position
_entry_risk_text = ask_response_support._entry_risk_text
_entry_confirmation_text = ask_response_support._entry_confirmation_text
_entry_decision_summary_lines = ask_response_support._entry_decision_summary_lines
_entry_decision_with_levels = ask_response_support._entry_decision_with_levels
_technical_level_summary_lines = ask_response_support._technical_level_summary_lines
_result_data = ask_response_support._result_data
_latest_price_snapshot = ask_response_support._latest_price_snapshot
_chart_points = ask_response_support._chart_points
_position_support_levels = ask_response_support._position_support_levels
_level_text = ask_response_support._level_text
_build_position_decision = ask_response_support._build_position_decision
_try_attach_position_decision_llm = ask_response_support._try_attach_position_decision_llm
_build_position_decision_consumer_answer = ask_response_support._build_position_decision_consumer_answer
QUESTION_INTENT_STAGE_LABELS = ask_response_support.QUESTION_INTENT_STAGE_LABELS
_build_reasoning_steps = ask_response_support._build_reasoning_steps
_digest_summary_lines = ask_response_support._digest_summary_lines
_decision_evidence_summary_lines = ask_response_support._decision_evidence_summary_lines
_decision_evidence_risk_lines = ask_response_support._decision_evidence_risk_lines
_decision_evidence_data_lines = ask_response_support._decision_evidence_data_lines
_build_question_aware_consumer_answer = ask_response_support._build_question_aware_consumer_answer
_build_llm_consumer_answer = ask_response_support._build_llm_consumer_answer
_build_watchlist_consumer_answer = ask_response_support._build_watchlist_consumer_answer
_build_digest_consumer_answer = ask_response_support._build_digest_consumer_answer
_build_consumer_human_answer = ask_response_support._build_consumer_human_answer
_extract_analysis_digest = ask_response_support._extract_analysis_digest
_check_freshness = ask_execution._check_freshness
_report_level = ask_response_support._report_level
_build_next_actions = ask_response_support._build_next_actions
_clarification_response = ask_response_support._clarification_response
_target_error_response = ask_response_support._target_error_response



def ask(
    db: Session,
    payload: AiAskRequest,
    *,
    server_policy: AiAskServerPolicy | None = None,
    progress_callback: pipeline_progress.ProgressCallback | None = None,
) -> dict[str, Any]:
    request_started = monotonic()
    progress = pipeline_progress.OmiPipelineProgress(progress_callback)
    _validate_request(payload)

    resolution = _resolve_scope(db=db, payload=payload)
    scope_type = resolution.selected_scope_type
    payload = ask_stages.normalize_payload_for_resolution(
        payload=payload,
        resolution=resolution,
        request_target_id=_request_target_id,
        request_target_type=_request_target_type,
        resolution_target=_resolution_target,
    )
    if resolution.error_code:
        policy = _policy(payload, server_policy or AiAskServerPolicy())
        progress.clarification_required()
        response = _target_error_response(
            payload=payload,
            resolution=resolution,
            requested_mode=payload.mode,
            policy=policy,
        )
        progress.evidence_passport(response["evidence_passport"])
        progress.answer_ready(answer_ready=False, report_level="blocked")
        return decision_envelope.for_requested_contract(
            response,
            requested_contract_version=payload.contract_version,
        )
    warnings: list[str] = []
    # Account context is opt-in. A resolved public-market symbol does not
    # authorize reading its saved holding (including evidence-only requests).
    account_context_requested = (
        decision_core.requests_saved_position_context(payload.question)
        or "position_risk_decision" in payload.intents
    )
    if (
        not payload.position_context
        and account_context_requested
        and not resolution.clarification_required
        and scope_type in {"stock", "us_stock", "jp_stock", "kr_stock"}
        and decision_core.extract_position_entry_price(payload.question)[0] is None
    ):
        saved_position_context = {}
        lookup_status = "access_blocked"
        if server_policy is None or server_policy.trust_source not in {"", "untrusted"}:
            try:
                saved_position_context = portfolio_service.get_position_context_for_scope(
                    db,
                    scope_type=scope_type,
                    scope_id=resolution.selected_scope_id,
                    **{key: payload.market_data_params[key] for key in ("account_ref", "position_type")
                       if payload.market_data_params.get(key)},
                )
                lookup_status = "no_match"
            except portfolio_service.PortfolioError as exc:
                lookup_status = "read_failed"
                warnings.append(f"Portfolio position context skipped: {exc}")
        payload = payload.model_copy(update={"position_context": saved_position_context or {
            "lookup_status": lookup_status, "source": "portfolio_holding",
        }})
    question_stage = ask_stages.build_question_stage(
        payload=payload,
        scope_type=scope_type,
        server_policy=server_policy or AiAskServerPolicy(),
        progress=progress,
        build_policy=_policy,
        infer_mode=_infer_mode,
        normalize_analysis_horizon=_normalize_analysis_horizon,
    )
    payload = question_stage.payload
    policy = question_stage.policy
    position_context = question_stage.position_context
    question_intent = question_stage.question_intent
    auto_mode_requested = question_stage.auto_mode_requested
    requested_mode = question_stage.requested_mode
    question_understanding = question_stage.question_understanding
    if resolution.clarification_required:
        progress.clarification_required()
        response = _clarification_response(
            payload=payload,
            resolution=resolution,
            requested_mode=requested_mode,
            policy=policy,
        )
        return decision_envelope.for_requested_contract(
            response,
            requested_contract_version=payload.contract_version,
        )

    user_selection = dict(payload.selection)
    news_selection = atlas_company_news.selection_for_question(
        user_selection, question=payload.question, scope_type=scope_type,
    ) if payload.contract_version == "omi.decision.v4" else user_selection
    atlas_selection = (
        atlas_context.selection_with_atlas_shadow(
            news_selection,
            scope_type=scope_type,
        )
        if payload.contract_version == "omi.decision.v4"
        else news_selection
    )
    if payload.contract_version == "omi.decision.v4":
        atlas_selection = atlas_intelligence.plan(atlas_selection, payload.question, scope_type,
                                                 resolution.selected_market, target_id=resolution.selected_scope_id)
    if atlas_selection != user_selection:
        payload = payload.model_copy(update={"selection": atlas_selection})

    effective_mode = _effective_mode(requested_mode, scope_type, policy, warnings)
    execution_plan = query_plan.build_query_plan(
        payload=payload,
        scope_type=scope_type,
        target_market=resolution.selected_market,
        question_intent=question_intent,
        effective_mode=effective_mode,
    )
    default_command_seconds = policy["tool_budget"]["max_total_seconds"]
    technical_read_seconds = None
    if (execution_plan.target_type == "tw_stock"
            and ((effective_mode == "data_only" and not execution_plan.external_refresh_allowed)
                 or (effective_mode == "full" and not policy["can_external_fetch"]))
            and "max_total_seconds" not in (payload.tool_budget or {})):
        from app.ai.capability_resolution_registry import TW_STOCK_READ_NODES
        from app.market.technical_read_contract import TechnicalReadScope
        parameters = execution_plan.selection.get("parameters") or {}
        for capability in ("technical.indicators", "technical.structure"):
            if capability in execution_plan.selected_capabilities:
                scope_parameters = parameters.get(capability) or {}
                intervals = scope_parameters.get("intervals", TechnicalReadScope.model_fields["intervals"].default)
                if isinstance(intervals, (list, tuple)) and len(intervals) > 1:
                    technical_read_seconds = int(TW_STOCK_READ_NODES["technical_evidence"].timeout_seconds)
                    break
        # Selected maps now compare three completed periods within the existing
        # technical graph budget. Explicit caller deadlines still win.
        if (execution_plan.realtime_policy == "cache_only"
                and "technical.price_map" in execution_plan.selected_capabilities):
            technical_read_seconds = int(TW_STOCK_READ_NODES["price_map"].timeout_seconds)
        if technical_read_seconds is not None:
            policy["tool_budget"] = {**policy["tool_budget"], "max_total_seconds": technical_read_seconds}
    original_market_data_params = (
        payload.market_data_params
        if isinstance(payload.market_data_params, dict)
        else {}
    )
    explicit_domain_selection = bool(
        user_selection
        or execution_plan.matched_positive_terms
        or execution_plan.matched_negative_terms
        or any(
            key in original_market_data_params
            for key in ("refresh_domains", "requested_domains", "excluded_domains")
        )
    )
    close_day = execution_plan.selection.get("close_trade_date") or execution_plan.selection.get("session_close_trade_date")
    payload = payload.model_copy(
        update={
            "market_data_params": {
                **payload.market_data_params,
                "payload_level": execution_plan.payload_level,
                "reader_profile": execution_plan.reader_profile,
                **({"requested_session_date": execution_plan.selection["requested_session_date"]}
                   if "requested_session_date" in execution_plan.selection else {}),
                **({"trade_date": close_day} if close_day else {}),
                "explicit_domain_selection": explicit_domain_selection,
                "requested_domains": list(execution_plan.requested_domains),
                "excluded_domains": list(execution_plan.excluded_domains),
                "requested_capabilities": [
                    *execution_plan.selected_capabilities,
                    *execution_plan.optional_selected_capabilities,
                ],
                "capability_limits": dict(execution_plan.selection.get("limits") or {}),
                "capability_parameters": dict(
                    execution_plan.selection.get("parameters") or {}
                ),
                "technical_response_bytes": (
                    execution_plan.selection.get("max_response_ceiling_bytes")
                    if execution_plan.selection.get("requested_max_response_bytes") is None
                    else execution_plan.selection.get("max_response_bytes")
                ),
                "external_fetch_allowed": bool(policy.get("can_external_fetch")),
                "tool_budget": dict(policy.get("tool_budget") or {}),
            }
        }
    )
    query_plan_payload = execution_plan.as_dict()
    policy["query_plan"] = query_plan_payload
    policy["request_deadline_monotonic"] = request_started + policy["tool_budget"]["max_total_seconds"]
    validated_fill_capabilities = None
    if payload.continuation:
        # Revalidate the existing canonical action binding before any quote IO.
        # A continuation only authorizes its selected actions, never siblings.
        if not payload.continuation.get("selected_action_ids"):
            raise ValueError("Continuation requires selected_action_ids.")
        validated_fill_capabilities = capability_contract.selected_fill_capabilities(
            continuation=payload.continuation,
            selection=query_plan_payload.get("selection") or {},
            target=_resolution_target(resolution),
            scope_type=scope_type,
            market_data_params=payload.market_data_params,
        )
    stock_read_context = None
    deferred_indicator_read = False
    quote_acquisition_receipts = {}
    tool_stage_payload = payload
    if execution_plan.reader_profile == "capability_graph":
        # Preserve the registry's reader_fetch quote command outside the pure
        # read graph. The existing market owner retains acquisition bounds and
        # persistence; the graph then rereads its canonical evidence once.
        market_params = ask_execution._market_data_params(payload, policy=policy)
        # A strict live stock context can require a snapshot through the
        # default plan. Authorize only that required capability, never optional
        # siblings, dated reads, or extra work on a continuation.
        strict_snapshot = (
            not market_params.get("quote_acquisition_requested")
            and payload.realtime_policy == "require_live"
            and execution_plan.realtime_policy == "require_live"
            and "quote.snapshot" in execution_plan.selected_capabilities
            and validated_fill_capabilities is None
            and not market_params.get("requested_session_date")
            and not market_params.get("trade_date")
        )
        quote_capabilities = tuple(
            capability for capability in (
                *execution_plan.selected_capabilities,
                *execution_plan.optional_selected_capabilities,
            )
            if capability.startswith("quote.")
            and (not strict_snapshot or capability == "quote.snapshot")
            and not (execution_plan.selection.get("close_trade_date") and validated_fill_capabilities is None)
            and (validated_fill_capabilities is None or capability in validated_fill_capabilities)
            and (quote_resolution := capability_contract.capability_resolution_for(
                scope_type="stock", capability_id=capability,
            )) is not None
            and quote_resolution.resolution_mode == "reader_fetch"
        )
        if (
            quote_capabilities
            and (market_params.get("quote_acquisition_requested") or strict_snapshot)
            and market_params.get("external_fetch_allowed")
            and _refresh_before_answer_enabled(payload)
            and policy["tool_budget"]["max_calls"] > 0
            and policy["tool_budget"]["max_external_fetches"] > 0
            and policy["tool_budget"]["max_total_seconds"] - (monotonic() - request_started) >= 1
        ):
            try:
                acquired_quote = tools.acquire_taiwan_quote_evidence_projection(
                    db=db, stock_id=_require_scope_id(payload, "stock"),
                    policy=RealtimePolicy(execution_plan.realtime_policy),
                    requested_capabilities=quote_capabilities,
                    timeout_seconds=int(policy["tool_budget"]["max_total_seconds"] - (monotonic() - request_started)),
                    max_external_calls=1,
                )
                quote_acquisition_receipts = dict(
                    acquired_quote.get("provider_attempts_by_capability") or {}
                )
                for capability in quote_capabilities:
                    quote_acquisition_receipts.setdefault(capability, {
                        "requested": True, "attempted": False, "status": "unverified",
                        "resource_attempts": [],
                        "limitations": ["ACQUISITION_RECEIPT_UNAVAILABLE"],
                    })
            except Exception as exc:
                warnings.append(f"Taiwan quote acquisition unavailable: {type(exc).__name__}")
                # Entering the command proves a request, not a provider call.
                # Without a receipt the provider outcome remains unverified.
                quote_acquisition_receipts = {
                    capability: {"requested": True, "attempted": False,
                        "status": "unverified", "resource_attempts": [],
                        "limitations": [f"ACQUISITION_RECEIPT_UNAVAILABLE:{type(exc).__name__}"]}
                    for capability in quote_capabilities
                }
            tool_stage_payload = payload.model_copy(update={"tool_budget": {
                **policy["tool_budget"],
                "max_calls": policy["tool_budget"]["max_calls"] - 1,
                "max_external_fetches": policy["tool_budget"]["max_external_fetches"] - 1,
            }})
        # A caller-authorized minute fill only needs the canonical minute
        # coverage to plan the command. The full indicator seed is read once
        # after that decision, including when the command was unnecessary.
        selected = set(market_params.get("requested_capabilities") or ())
        technical = (market_params.get("capability_parameters") or {}).get("technical.indicators") or {}
        wants_minutes = any(interval not in {"1d", "1w", "1mo"} for interval in technical.get("intervals", ()))
        deferred_indicator_read = bool(
            wants_minutes and "technical.indicators" in selected and "intraday.bars" in selected
            and _refresh_before_answer_enabled(payload) and market_params.get("external_fetch_allowed")
            and validated_fill_capabilities is None and not execution_plan.selection.get("close_trade_date")
            and not technical.get("calculation_to") and not technical.get("analysis_anchor")
            and tool_stage_payload.tool_budget.get("max_calls", 1) > 0
            and tool_stage_payload.tool_budget.get("max_external_fetches", 1) > 0)
        initial_policy = policy
        if deferred_indicator_read:
            initial_policy = {**policy, "query_plan": {**query_plan_payload,
                "selected_capabilities": list(dict.fromkeys(
                    cap for cap in market_params["requested_capabilities"] if cap != "technical.indicators")),
                "optional_selected_capabilities": []}}
        _, stock_read_context = _read_data_only(
            db, payload, scope_type, question_intent=question_intent, policy=initial_policy,
        )
    freshness_result = progress.run_freshness_check(
        scope_type=scope_type,
        operation=lambda: (stock_read_context or {}).get("freshness") or _check_freshness(
            db,
            payload,
            scope_type,
            question_intent=question_intent,
        ),
    )
    remaining_seconds = max(0, int(policy["tool_budget"]["max_total_seconds"] - (monotonic() - request_started)))
    remaining_budget = {**policy["tool_budget"], **tool_stage_payload.tool_budget,
        "max_total_seconds": remaining_seconds}
    if remaining_seconds == 0:
        remaining_budget.update(max_calls=0, max_external_fetches=0)
        warnings.append("OMI request deadline exhausted before market-cache commands.")
    tool_stage_payload = tool_stage_payload.model_copy(update={"tool_budget": remaining_budget})
    tool_stage = ask_stages.execute_tool_stages(
        scope_type=scope_type,
        payload=tool_stage_payload,
        resolution=resolution,
        policy=policy,
        query_plan=query_plan_payload,
        freshness_result=freshness_result,
        progress=progress,
        progress_callback=progress_callback,
        resolution_target=_resolution_target,
        require_scope_id=_require_scope_id,
        require_group_id=_require_group_id,
        refresh_before_answer_enabled=_refresh_before_answer_enabled,
        run_us_stock_tool_session=lambda **kwargs: agentic_tools.run_us_stock_tool_session(
            db=db,
            **kwargs,
        ),
        run_tw_stock_tool_session=lambda **kwargs: agentic_tools.run_tw_stock_tool_session(
            db=db,
            **kwargs,
        ),
        execute_registered_fill=lambda **kwargs: agentic_tools.execute_tool_plan(db=db, **kwargs),
        futures_daily_pages=lambda **kwargs: agentic_tools.taiwan_futures_daily_pages(db, **kwargs),
        read_macro_for_fill=lambda sid: agentic_tools.read_us_macro_context(db=db, series_id=sid, market_data_params={"limit": 1}),
        run_tw_watchlist_tool_session=lambda **kwargs: agentic_tools.run_tw_watchlist_tool_session(
            db=db,
            **kwargs,
        ),
        run_crypto_asset_tool_session=lambda **kwargs: agentic_tools.run_crypto_asset_tool_session(
            db=db,
            **kwargs,
        ),
        run_regional_market_tool_session=lambda **kwargs: agentic_tools.run_regional_market_tool_session(
            db=db,
            **kwargs,
        ),
        run_resource_asset_tool_session=lambda **kwargs: agentic_tools.run_resource_asset_tool_session(
            db=db,
            **kwargs,
        ),
    )
    tool_plan = tool_stage.tool_plan
    tool_runs = tool_stage.tool_runs
    freshness_result = tool_stage.freshness_result
    warnings.extend(tool_stage.warnings)
    if stock_read_context is not None and (deferred_indicator_read or any(
        run.get("status") in {"ok", "success", "completed"} for run in tool_runs
    )):
        # A successful, separately authorized fill invalidates the pre-fill
        # request snapshot. Cache-only requests execute exactly one read graph.
        before_fill = stock_read_context.get("read_execution")
        final_policy = policy
        if deferred_indicator_read and technical_read_seconds is not None:
            # The command and the one post-command numeric read are separate
            # stages. Bound both by existing policy, including time already spent.
            final_policy = {**policy, "request_deadline_monotonic": min(
                request_started + default_command_seconds + technical_read_seconds,
                monotonic() + technical_read_seconds,
            )}
        _, stock_read_context = _read_data_only(
            db, payload, scope_type, question_intent=question_intent, policy=final_policy,
        )
        stock_read_context.setdefault("read_execution", {})["before_fill"] = before_fill
        freshness_result = stock_read_context.get("freshness") or freshness_result
        if deferred_indicator_read and freshness_result.get("daily_quantity_gap") and policy.get("can_external_fetch"):
            # The deferred graph is the first authority for this method's volume window.
            # Continue the original request budget without repeating its minute command.
            used = (tool_plan or {}).get("budget_used") or {}
            late_budget = {
                **remaining_budget,
                "max_calls": remaining_budget["max_calls"] - used.get("calls", len(tool_runs)),
                "max_external_fetches": remaining_budget["max_external_fetches"] - used.get("external_fetches", len(tool_runs)),
                "max_total_seconds": int(min(
                    remaining_budget["max_total_seconds"],
                    final_policy.get("request_deadline_monotonic", request_started + default_command_seconds) - monotonic(),
                )),
            }
            if min(late_budget[key] for key in ("max_calls", "max_external_fetches", "max_total_seconds")) > 0:
                late = agentic_tools.run_tw_stock_tool_session(
                    db=db, question=payload.question, stock_id=_require_scope_id(payload, "stock"),
                    target=_resolution_target(resolution), policy=final_policy,
                    raw_budget=late_budget, existing_freshness=freshness_result,
                    requested_capabilities=("technical.indicators",), progress_callback=progress_callback,
                )
                tool_runs.extend(late["tool_runs"])
                late_usage = late["tool_plan"].get("budget_used") or {}
                tool_plan = {**(tool_plan or {}), "tool_plan": [
                    *((tool_plan or {}).get("tool_plan") or []), *late["tool_plan"]["tool_plan"]],
                    "budget_used": {key: used.get(key, 0) + late_usage.get(key, 0)
                                    for key in ("calls", "external_fetches")}}
                warnings.extend(late["warnings"])
            else:
                warnings.append("TW_QUANTITY_COMMAND_BUDGET_EXHAUSTED")
    ask_stages.apply_freshness_guard(policy=policy, freshness_result=freshness_result)

    effective_mode = ask_stages.effective_mode_after_freshness(
        effective_mode=effective_mode,
        freshness_result=freshness_result,
        scope_type=scope_type,
        warnings=warnings,
    )
    mode_result = ask_stages.execute_mode_stage(
        db=db,
        payload=payload,
        scope_type=scope_type,
        effective_mode=effective_mode,
        auto_mode_requested=auto_mode_requested,
        question_intent=question_intent,
        tool_runs=tool_runs,
        warnings=warnings,
        policy=policy,
        progress=progress,
        read_data_only=partial(_read_data_only, read_context=stock_read_context) if stock_read_context is not None else _read_data_only,
        build_brief=partial(_build_brief, read_context=stock_read_context) if stock_read_context is not None else _build_brief,
        generate_analysis=partial(_generate_analysis, read_context=stock_read_context) if stock_read_context is not None else _generate_analysis,
        generate_report=partial(_generate_report, read_context=stock_read_context) if stock_read_context is not None else _generate_report,
    )
    effective_mode = mode_result.effective_mode
    action = mode_result.action
    result = mode_result.result
    if quote_acquisition_receipts:
        # Preserve operation-local receipts across mandatory canonical rereads.
        # Never replace reread quote values, event times, or resolved health.
        provider_contract = result.setdefault("data", {}).setdefault("provider_contract", {})
        provider_contract["provider_attempts_by_capability"] = {
            **dict(provider_contract.get("provider_attempts_by_capability") or {}),
            **quote_acquisition_receipts,
        }
    warnings = mode_result.warnings
    if execution_plan.reader_profile == "capability_graph":
        freshness_result = result.get("freshness") or freshness_result
        query_plan_payload["read_execution"] = result.get("read_execution") or {}
        ask_stages.apply_freshness_guard(policy=policy, freshness_result=freshness_result)

    response_target = _resolution_target(resolution)
    if (
        payload.contract_version == "omi.decision.v4"
        and atlas_context.atlas_selected(execution_plan.selection)
    ):
        atlas_context.attach_to_result(
            result,
            atlas_context.read_shadow_context(target=response_target),
        )
    if (payload.contract_version == "omi.decision.v4" and scope_type in {"stock", "us_stock"}
            and atlas_company_news.selected(execution_plan.selection)):
        atlas_company_news.attach_to_result(
            result, db=db, stock_id=response_target["id"], selection=execution_plan.selection, scope_type=scope_type,
        )
    if payload.contract_version == "omi.decision.v4" and scope_type in atlas_intelligence.SCOPES:
        atlas_intelligence.attach(result, execution_plan.selection, target=response_target, db=db, scope_type=scope_type)
    assembled = ask_stages.assemble_response_analysis(
        result=result,
        freshness_result=freshness_result,
        warnings=warnings,
        resolution=resolution,
        effective_mode=effective_mode,
        policy=policy,
        requested_mode=requested_mode,
        question_understanding=question_understanding,
        question_intent=question_intent,
        position_context=position_context,
        scope_type=scope_type,
        response_target=response_target,
        progress=progress,
        extract_list=_extract_list,
        extract_analysis_digest=_extract_analysis_digest,
        clarification_dict=_clarification_dict,
        build_next_actions=_build_next_actions,
        build_position_decision=_build_position_decision,
        try_attach_position_decision_llm=_try_attach_position_decision_llm,
        build_consumer_human_answer=_build_consumer_human_answer,
        build_reasoning_steps=_build_reasoning_steps,
        payload=payload,
        query_plan=query_plan_payload,
    )

    if execution_plan.reader_profile == "capability_graph":
        query_plan_payload["read_execution"]["request_to_projection_ms"] = round(
            (monotonic() - request_started) * 1000, 3,
        )
    response = ask_finalizer.finalize_ask_response(
        payload=payload,
        resolution=resolution,
        requested_mode=requested_mode,
        effective_mode=effective_mode,
        action=action,
        result=result,
        response_target=response_target,
        assembled=assembled,
        policy=policy,
        tool_plan=tool_plan,
        tool_runs=tool_runs,
        freshness_result=freshness_result,
        progress=progress,
        query_plan=query_plan_payload,
    )
    return decision_envelope.for_requested_contract(
        response,
        requested_contract_version=payload.contract_version,
        canonical_result=result,
    )
