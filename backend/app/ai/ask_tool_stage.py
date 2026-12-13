from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app.ai import capability_contract, pipeline_progress
from app.ai.ask_stage_models import ToolStageState
from app.ai.market_date_request import requested_us_trade_date
from app.ai.market_payload_contract import daily_history_bars, external_intraday_requested, requested_intraday_interval
from app.ai.schemas import AiAskRequest


def apply_freshness_guard(
    *,
    policy: dict[str, Any],
    freshness_result: dict[str, Any],
) -> None:
    if not freshness_result:
        return
    policy["freshness_guard"] = {
        "is_current": freshness_result.get("is_current"),
        "stale_stock_count": freshness_result.get("stale_stock_count"),
        "missing": freshness_result.get("missing", []),
        "expected_dates": freshness_result.get("expected_dates", {}),
    }


def execute_tool_stages(
    *,
    scope_type: str,
    payload: AiAskRequest,
    resolution: Any,
    policy: dict[str, Any],
    query_plan: dict[str, Any] | None = None,
    freshness_result: dict[str, Any],
    progress: pipeline_progress.OmiPipelineProgress,
    progress_callback: pipeline_progress.ProgressCallback | None,
    resolution_target: Callable[[Any], dict[str, Any]],
    require_scope_id: Callable[[AiAskRequest, str], str],
    require_group_id: Callable[[AiAskRequest], int],
    refresh_before_answer_enabled: Callable[[AiAskRequest], bool],
    run_us_stock_tool_session: Callable[..., dict[str, Any]],
    run_tw_stock_tool_session: Callable[..., dict[str, Any]],
    run_tw_watchlist_tool_session: Callable[..., dict[str, Any]],
    run_crypto_asset_tool_session: Callable[..., dict[str, Any]] | None = None,
    run_regional_market_tool_session: Callable[..., dict[str, Any]] | None = None,
    run_resource_asset_tool_session: Callable[..., dict[str, Any]] | None = None,
    execute_registered_fill: Callable[..., tuple[list[dict[str, Any]], list[str]]] | None = None,
    futures_daily_pages: Callable[..., list[dict]] | None = None,
    read_macro_for_fill: Callable[[str], dict] | None = None,
) -> ToolStageState:
    query_plan = query_plan or {}
    tool_plan: dict[str, Any] = {}
    tool_runs: list[dict[str, Any]] = []
    current_freshness = freshness_result
    warnings: list[Any] = []
    selected_v4_capabilities = (
        tuple(
            dict.fromkeys(
                [
                    *(
                        str(value)
                        for value in query_plan.get("selected_capabilities") or []
                    ),
                    *(
                        str(value)
                        for value in query_plan.get(
                            "optional_selected_capabilities"
                        )
                        or []
                    ),
                ]
            )
        )
        if payload.contract_version == "omi.decision.v4"
        else None
    )
    if (
        selected_v4_capabilities is not None
        and payload.continuation.get("selected_action_ids")
    ):
        selected_v4_capabilities = capability_contract.selected_fill_capabilities(
            continuation=payload.continuation,
            selection=(
                query_plan.get("selection")
                if isinstance(query_plan.get("selection"), dict)
                else {}
            ),
            target=resolution_target(resolution),
            scope_type=scope_type,
            market_data_params=payload.market_data_params,
        )
    continuation_selected = bool(
        payload.continuation.get("selected_action_ids")
    )
    refresh_latest = (continuation_selected or query_plan.get("realtime_policy") == "require_live"
                      or str((payload.refresh_policy or {}).get("mode") or "").strip().lower() in {"always", "force"})

    if (
        scope_type == "resource_asset"
        and run_resource_asset_tool_session is not None
        and query_plan.get("realtime_policy") in {"prefer_live", "require_live"}
        and payload.allow_external_fetch
        and policy.get("can_external_fetch") is True
        and refresh_before_answer_enabled(payload)
        and query_plan.get("external_refresh_allowed", True)
    ):
        tool_session = progress.run_tool_session(
            scope_type=scope_type,
            operation=lambda: run_resource_asset_tool_session(
                symbol=require_scope_id(payload, scope_type), policy=policy,
                raw_budget=payload.tool_budget,
                requested_capabilities=selected_v4_capabilities or (),
                required_bars=daily_history_bars(
                    payload.market_data_params, query_plan.get("selection") or payload.selection, default=120,
                ),
                refresh_latest=refresh_latest,
                realtime_policy=query_plan["realtime_policy"], before_answer=True,
            ),
        )
        tool_plan = tool_session["tool_plan"]
        tool_runs = tool_session["tool_runs"]
        warnings.extend(tool_session.get("warnings") or [])

    us_market_params = (
        payload.market_data_params
        if isinstance(payload.market_data_params, dict)
        else {}
    )
    us_requested_trade_date = (
        requested_us_trade_date(
            payload.question,
            explicit_value=us_market_params.get("trade_date"),
        )
        if scope_type == "us_stock"
        else None
    )
    us_session_scope = str(
        us_market_params.get("session_scope") or "regular"
    ).strip().lower()
    if us_session_scope not in {"regular", "extended", "all"}:
        us_session_scope = "regular"
    us_intraday_interval = (
        requested_intraday_interval(us_market_params, default="1m") or "1m"
    )

    if (
        scope_type == "us_stock"
        and query_plan.get("realtime_policy") != "cache_only"
        and (payload.allow_external_fetch or policy.get("can_plan_tools"))
    ):
        tool_session = progress.run_tool_session(
            scope_type=scope_type,
            operation=lambda: run_us_stock_tool_session(
                question=payload.question,
                symbol=require_scope_id(payload, "us_stock"),
                target=resolution_target(resolution),
                policy=policy,
                raw_budget=payload.tool_budget,
                requested_capabilities=selected_v4_capabilities,
                requested_trade_date=(
                    us_requested_trade_date.isoformat()
                    if us_requested_trade_date is not None
                    else None
                ),
                session_scope=us_session_scope,
                intraday_interval=us_intraday_interval,
                corporate_action_params={**(((query_plan.get("selection") or {}).get("parameters") or {}).get("corporate.actions") or {}),
                                         "bars": us_market_params.get("bars", 90)},
                force_selected_capabilities=continuation_selected,
                progress_callback=progress_callback,
            ),
        )
        tool_plan = tool_session["tool_plan"]
        tool_runs = tool_session["tool_runs"]
        warnings.extend(tool_session.get("warnings") or [])
        current_freshness = tool_session.get("freshness") or current_freshness

    if (
        scope_type == "crypto_asset"
        and run_crypto_asset_tool_session is not None
        and selected_v4_capabilities is not None
        and query_plan.get("realtime_policy") in {"prefer_live", "require_live"}
        and payload.allow_external_fetch
        and policy.get("can_external_fetch") is True
        and refresh_before_answer_enabled(payload)
        and query_plan.get("external_refresh_allowed", True)
    ):
        tool_session = progress.run_tool_session(
            scope_type=scope_type,
            operation=lambda: run_crypto_asset_tool_session(
                asset=require_scope_id(payload, "crypto_asset"),
                target=resolution_target(resolution),
                policy=policy,
                raw_budget=payload.tool_budget,
                requested_capabilities=selected_v4_capabilities,
                selection={
                    **(query_plan.get("selection") or {}),
                    "limits": {
                        **((query_plan.get("selection") or {}).get("limits") or {}),
                        "daily.ohlcv": daily_history_bars(
                            payload.market_data_params, query_plan.get("selection") or payload.selection, default=30,
                        ),
                    },
                },
                progress_callback=progress_callback,
            ),
        )
        tool_plan = tool_session["tool_plan"]
        tool_runs = tool_session["tool_runs"]
        warnings.extend(tool_session.get("warnings") or [])
        current_freshness = tool_session.get("freshness") or current_freshness

    regional_params = (
        payload.market_data_params
        if isinstance(payload.market_data_params, dict)
        else {}
    )
    regional_intraday_requested = external_intraday_requested(
        regional_params, selected_v4_capabilities, payload.analysis_horizon
    )
    if (
        scope_type in {"jp_stock", "jp_index", "kr_stock", "kr_index"}
        and run_regional_market_tool_session is not None
        and refresh_before_answer_enabled(payload)
        and payload.allow_external_fetch
        and query_plan.get("realtime_policy") != "cache_only"
        and query_plan.get("external_refresh_allowed", True)
        and current_freshness
        and (
            current_freshness.get("refresh_recommended")
            or regional_intraday_requested
            or refresh_latest
        )
    ):
        market = "JP" if scope_type.startswith("jp_") else "KR"
        is_index = scope_type.endswith("_index")
        tool_session = progress.run_tool_session(
            scope_type=scope_type,
            operation=lambda: run_regional_market_tool_session(
                market=market,
                target_id=require_scope_id(payload, scope_type),
                is_index=is_index,
                target=resolution_target(resolution),
                policy=policy,
                raw_budget=payload.tool_budget,
                existing_freshness=current_freshness,
                requested_capabilities=selected_v4_capabilities,
                include_intraday=regional_intraday_requested,
                required_bars=daily_history_bars(regional_params, query_plan.get("selection") or payload.selection),
                timeframe=regional_params.get("timeframe", "daily"),
                refresh_latest=refresh_latest,
                force_selected_capabilities=continuation_selected,
                progress_callback=progress_callback,
            ),
        )
        tool_plan = tool_session["tool_plan"]
        tool_runs = tool_session["tool_runs"]
        warnings.extend(tool_session.get("warnings") or [])
        current_freshness = tool_session.get("freshness") or current_freshness

    # Reader profiles restrict acquisition inside the read graph. Selected
    # Daily and Base-1m fills run here under the explicit command policy.
    tw_refresh_capabilities = selected_v4_capabilities
    if not query_plan.get("external_refresh_allowed", True):
        supported = {"intraday.bars"} if query_plan.get("reader_profile") == "quote_only" else set()
        if query_plan.get("reader_profile") == "capability_graph":
            supported = {"intraday.bars"}
            if continuation_selected or current_freshness.get("refresh_recommended"):
                supported.add("daily.ohlcv")
        tw_refresh_capabilities = tuple(
            cap for cap in (selected_v4_capabilities or ()) if cap in supported
        )
    if (scope_type == "stock" and "technical.indicators" in (selected_v4_capabilities or ())
            and not continuation_selected and "intraday.bars" in
            ((current_freshness or {}).get("repair_dependencies") or {}).get("technical.indicators", ())):
        tw_refresh_capabilities = tuple(dict.fromkeys((*tw_refresh_capabilities, "intraday.bars")))
    if (scope_type == "stock" and "technical.indicators" in (selected_v4_capabilities or ())
            and (current_freshness or {}).get("daily_quantity_gap")):
        tw_refresh_capabilities = tuple(dict.fromkeys((*tw_refresh_capabilities, "technical.indicators")))
    if (
        scope_type == "stock"
        and not (
            query_plan.get("reader_profile") == "capability_graph"
            and selected_v4_capabilities
            and all(cap.startswith("quote.") or cap in {"target.identity", "data.freshness"}
                    for cap in selected_v4_capabilities)
        )
        and refresh_before_answer_enabled(payload)
        and payload.allow_external_fetch
        and policy.get("can_external_fetch") is True
        and payload.tool_budget.get("max_calls", 1) > 0
        and payload.tool_budget.get("max_external_fetches", 1) > 0
        and payload.tool_budget.get("max_total_seconds", 1) > 0
        and query_plan.get("realtime_policy") != "cache_only"
        and current_freshness
        and (
            current_freshness.get("refresh_recommended")
            or continuation_selected
            or "intraday.bars" in (selected_v4_capabilities or ())
        )
        and (query_plan.get("external_refresh_allowed", True) or tw_refresh_capabilities)
    ):
        tool_session = progress.run_tool_session(
            scope_type=scope_type,
            operation=lambda: run_tw_stock_tool_session(
                question=payload.question,
                stock_id=require_scope_id(payload, "stock"),
                target=resolution_target(resolution),
                policy=policy,
                raw_budget=payload.tool_budget,
                existing_freshness=current_freshness,
                requested_capabilities=tw_refresh_capabilities,
                force_selected_capabilities=continuation_selected,
                progress_callback=progress_callback,
                **({"trade_date": str(regional_params["trade_date"])} if regional_params.get("trade_date") else {}),
                intraday_interval=requested_intraday_interval(regional_params, default="1m") or "1m",
            ),
        )
        tool_plan = tool_session["tool_plan"]
        tool_runs = tool_session["tool_runs"]
        warnings.extend(tool_session.get("warnings") or [])
        current_freshness = tool_session.get("freshness") or current_freshness

    index_fill = scope_type == "tw_index" and continuation_selected and "intraday.bars" in (selected_v4_capabilities or ())
    market_target = resolution_target(resolution) if scope_type == "market" else {}
    volume_fill = (scope_type == "market" and "market.volume_state" in (selected_v4_capabilities or ())
                   and str(market_target.get("market") or market_target.get("id") or "TW").upper() == "TW"
                   and policy.get("can_market_cache_refresh") is True)
    macro_caps = {"macro.observations", "macro.series"}.intersection(selected_v4_capabilities or ())
    macro_fill = scope_type == "us_macro" and bool(macro_caps) and read_macro_for_fill is not None
    futures_fill = (scope_type == "tw_futures" and futures_daily_pages is not None
                    and "daily.ohlcv" in (selected_v4_capabilities or ())
                    and query_plan.get("external_refresh_allowed", True))
    if (
        (index_fill or volume_fill or macro_fill or futures_fill) and execute_registered_fill is not None
        and refresh_before_answer_enabled(payload)
        and payload.allow_external_fetch and policy.get("can_external_fetch") is True
        and query_plan.get("realtime_policy") != "cache_only"
    ):
        from app.ai.agentic_policy import normalize_tool_budget
        from time import monotonic

        budget = normalize_tool_budget(payload.tool_budget)
        deadline = policy.get("request_deadline_monotonic")
        if deadline is not None:
            budget["max_total_seconds"] = min(budget["max_total_seconds"], max(0.0, deadline - monotonic()))
        if futures_fill:
            from app.ai.market_context.taiwan_futures import daily_research_bars
            pages = futures_daily_pages(
                symbol=require_scope_id(payload, scope_type),
                bars=daily_research_bars(payload.market_data_params), refresh_latest=refresh_latest)
            steps = [{"tool": "tw.refresh_futures_daily", "args": {
                **page, "requested_capabilities": ["daily.ohlcv"], "provider": "taifex",
            }, "reason": "Reconcile released TAIFEX daily bars and reread the active contract."} for page in pages]
        elif macro_fill:
            from app.ai.scope_resolution import request_macro_series
            from app.ai.market_payload_contract import bounded_int_param

            series_id = resolution_target(resolution).get("id")
            steps = []
            selected_series = (series_id,) if series_id else request_macro_series(payload)
            pending = payload.market_data_params.get("macro_pending_series") if continuation_selected else None
            for sid in selected_series:
                if pending is not None and sid not in pending:
                    continue
                context = read_macro_for_fill(sid)["data"]
                if context["freshness"].get("latest_period_verified") and context["series"]["metadata_status"] == "ready":
                    continue
                steps.append({"tool": "us.refresh_macro_series", "args": {
                    "series_id": sid, "provider": "fred", "requested_capabilities": sorted(macro_caps),
                    "observations": bounded_int_param(payload.market_data_params, ("limit", "observations", "bars"),
                                                      default=120, minimum=1, maximum=240),
                }, "reason": "Refresh the selected FRED series and reread its local evidence."})
        elif volume_fill:
            step = {"tool": "market.index_summary_refresh", "args": {
                "requested_capabilities": ["market.volume_state"],
                "volume_baseline_replay": regional_params.get("volume_baseline_replay"),
                "volume_current_trade_date": regional_params.get("volume_current_trade_date"),
                "volume_history_acquisition": regional_params.get("volume_history_acquisition"),
            }, "reason": "Replay qualified Taiwan same-minute historical receipts."}
        else:
            step = {"tool": "tw.refresh_index_intraday_bars", "args": {
                "index_id": require_scope_id(payload, "tw_index"),
                "trade_date": regional_params.get("trade_date"),
                "requested_interval": requested_intraday_interval(regional_params, default="1m") or "1m",
                "requested_capabilities": ["intraday.bars"],
                "policy": query_plan.get("realtime_policy") or "prefer_live",
            },
            "reason": "Explicit selected index intraday fill."}
        tool_plan = {"provider": "capability_registry", "tool_plan": steps if macro_fill or futures_fill else [step]}
        tool_runs, fill_warnings = execute_registered_fill(
            plan=tool_plan, budget=budget,
            can_external_fetch=True, progress_callback=progress_callback,
            **({"tw_volume_replay_selected": True} if volume_fill else {}),
        )
        warnings.extend(fill_warnings)

    if (
        scope_type == "watchlist"
        and refresh_before_answer_enabled(payload)
        and payload.allow_external_fetch
        and current_freshness
        and (
            current_freshness.get("refresh_recommended")
            or continuation_selected
        )
        and query_plan.get("realtime_policy") != "cache_only"
        and query_plan.get("external_refresh_allowed", True)
    ):
        tool_session = progress.run_tool_session(
            scope_type=scope_type,
            operation=lambda: run_tw_watchlist_tool_session(
                group_id=require_group_id(payload),
                target=resolution_target(resolution),
                policy=policy,
                raw_budget=payload.tool_budget,
                existing_freshness=current_freshness,
                include_children=payload.include_children,
                enabled_only=payload.enabled_only,
                requested_capabilities=selected_v4_capabilities,
                force_selected_capabilities=continuation_selected,
                progress_callback=progress_callback,
            ),
        )
        tool_plan = tool_session["tool_plan"]
        tool_runs = tool_session["tool_runs"]
        warnings.extend(tool_session.get("warnings") or [])
        current_freshness = tool_session.get("freshness") or current_freshness

    return ToolStageState(
        tool_plan=tool_plan,
        tool_runs=tool_runs,
        freshness_result=current_freshness,
        warnings=warnings,
    )
