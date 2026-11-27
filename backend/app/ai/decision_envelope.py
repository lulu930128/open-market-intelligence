from __future__ import annotations

from copy import deepcopy
from typing import Any


LEGACY_CONTRACT_VERSION = "omi.ai.ask.v2"
CONTRACT_VERSION = "omi.decision.v3"
KIND = "omi_decision"

DECISION_INTENTS = {
    "entry_decision",
    "exit_decision",
    "position_risk_decision",
    "risk_check",
}

READY_DOMAIN_STATUSES = {
    "available",
    "current",
    "daily_close",
    "fresh",
    "healthy",
    "latest_completed_session",
    "latest_session_close",
    "live",
    "ok",
    "ready",
}
LIMITED_DOMAIN_STATUSES = {
    "cached",
    "delayed",
    "partial",
    "waiting",
}
NEUTRAL_DOMAIN_STATUSES = {
    "not_applicable",
    "not_requested",
}
BLOCKING_DOMAIN_STATUSES = {
    "blocked",
    "credential_required",
    "disabled",
    "error",
    "failed",
    "failure",
    "missing",
    "not_available",
    "not_connected",
    "provider_error",
    "provider_failure",
    "provider_not_connected",
    "rate_limited",
    "stale",
    "timeout",
    "unavailable",
    "unknown",
}

DOMAIN_STATUS_ALIASES = {
    "closed": "latest_session_close",
    "closed_session": "latest_session_close",
    "degraded": "partial",
    "empty": "missing",
    "expired": "stale",
    "latest_close": "latest_completed_session",
}

SLOT_DOMAIN_MAP = {
    "quote": "quote",
    "intraday": "intraday",
    "index_intraday": "intraday",
    "technical": "technical",
    "chips_flows": "chips",
    "fundamentals": "fundamentals",
    "cross_market": "cross_market",
    "market_breadth": "breadth",
    "market_volume": "volume",
}


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _unique_strings(values: Any) -> list[str]:
    output: list[str] = []
    for value in _list(values):
        text = _text(value)
        if text and text not in output:
            output.append(text)
    return output


def normalize_domain_status(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("status")
    normalized = str(value or "unknown").strip().lower().replace("-", "_").replace(" ", "_")
    return DOMAIN_STATUS_ALIASES.get(normalized, normalized)


def domain_status_class(value: Any) -> str:
    status = normalize_domain_status(value)
    if status in READY_DOMAIN_STATUSES:
        return "ready"
    if status in LIMITED_DOMAIN_STATUSES:
        return "limited"
    if status in NEUTRAL_DOMAIN_STATUSES:
        return "neutral"
    if status in BLOCKING_DOMAIN_STATUSES:
        return "blocked"
    return "blocked"


def build_domain_passport(
    *,
    compact: dict[str, Any],
    query_plan: dict[str, Any],
) -> dict[str, Any]:
    raw_domains = _dict(compact.get("freshness_by_domain"))
    requested_domains = [
        str(value)
        for value in query_plan.get("requested_domains") or []
        if str(value).strip()
    ]
    required_domains = [
        str(value)
        for value in query_plan.get("required_domains") or requested_domains
        if str(value).strip()
    ]
    if not required_domains:
        required_domains = list(raw_domains)

    domains: dict[str, dict[str, Any]] = {}
    for domain, raw_status in raw_domains.items():
        status = normalize_domain_status(raw_status)
        status_class = domain_status_class(status)
        required = str(domain) in required_domains
        facts_usable = status_class in {"ready", "limited"} or (
            status_class == "neutral" and not required
        )
        decision_usable = status_class == "ready" or (
            status_class == "neutral" and not required
        )
        trust_level = (
            "high"
            if status_class == "ready"
            else "medium"
            if status_class in {"limited", "neutral"}
            else "low"
            if status != "unknown"
            else "unknown"
        )
        domains[str(domain)] = {
            "status": status,
            "status_class": status_class,
            "trust_level": trust_level,
            "required": required,
            "usable": facts_usable,
            "decision_usable": decision_usable,
        }

    blocked_domains = [
        domain
        for domain in required_domains
        if domain in domains and not domains[domain]["decision_usable"]
    ]
    missing_domains = [domain for domain in required_domains if domain not in domains]
    decision_status = (
        "blocked"
        if required_domains
        and len(blocked_domains) + len(missing_domains) == len(required_domains)
        else "partial"
        if blocked_domains or missing_domains
        else "ready"
    )
    explicit_trust = {
        f"{domain}_trust": domains.get(
            domain,
            {
                "status": "not_requested",
                "status_class": "neutral",
                "trust_level": "medium",
                "required": domain in required_domains,
                "usable": domain not in required_domains,
                "decision_usable": domain not in required_domains,
            },
        )
        for domain in (
            "quote",
            "intraday",
            "technical",
            "chips",
            "fundamentals",
            "cross_market",
        )
    }
    return {
        "domains": domains,
        **explicit_trust,
        "decision_readiness": {
            "status": decision_status,
            "required_domains": required_domains,
            "blocked_domains": blocked_domains,
            "missing_domains": missing_domains,
        },
    }


def _decision_intent(response: dict[str, Any]) -> str:
    analysis = _dict(response.get("analysis"))
    contract = _dict(analysis.get("decision_contract"))
    return str(
        contract.get("intent")
        or analysis.get("question_intent")
        or _dict(analysis.get("question_understanding")).get("intent")
        or "general"
    )


def evaluate_readiness(response: dict[str, Any]) -> dict[str, Any]:
    passport = _dict(response.get("evidence_passport"))
    passport_decision = _dict(passport.get("decision_readiness"))
    evidence_status = str(passport_decision.get("status") or "unknown").lower()
    trust_level = str(passport.get("trust_level") or "unknown").lower()
    request_status = str(response.get("request_status") or "completed").lower()
    response_mode = str(_dict(response.get("mode")).get("response") or "").lower()
    intent = _decision_intent(response)
    decision_required = intent in DECISION_INTENTS

    facts_ready = bool(response.get("facts_ready"))
    analysis_ready = bool(response.get("analysis_ready"))
    answer_ready = bool(response.get("answer_ready"))
    legacy_decision_candidate = bool(response.get("decision_ready"))
    evidence_decision_ready = (
        evidence_status == "ready"
        if evidence_status != "unknown"
        else trust_level in {"high", "medium"}
    )
    decision_ready = bool(
        response.get("ok") is not False
        and request_status == "completed"
        and response_mode != "data_only"
        and decision_required
        and legacy_decision_candidate
        and evidence_decision_ready
        and trust_level in {"high", "medium"}
    )

    blocked_sections = _unique_strings(response.get("blocked_sections"))
    if decision_required and not decision_ready and "decision" not in blocked_sections:
        blocked_sections.append("decision")
    available_sections = _unique_strings(response.get("available_sections"))
    if decision_ready:
        if "decision" not in available_sections:
            available_sections.append("decision")
    else:
        available_sections = [
            section
            for section in available_sections
            if section not in {"decision", "decision_contract"}
        ]

    return {
        "facts_ready": facts_ready,
        "analysis_ready": analysis_ready,
        "answer_ready": answer_ready,
        "decision_ready": decision_ready,
        "decision_required": decision_required,
        "evidence_status": evidence_status,
        "trust_level": trust_level,
        "blocked_sections": blocked_sections,
        "available_sections": available_sections,
    }


def apply_readiness_to_v2(response: dict[str, Any]) -> dict[str, Any]:
    readiness = evaluate_readiness(response)
    response["decision_ready"] = readiness["decision_ready"]
    response["blocked_sections"] = readiness["blocked_sections"]
    response["available_sections"] = readiness["available_sections"]

    analysis = _dict(response.get("analysis"))
    contract = _dict(analysis.get("decision_contract"))
    if contract:
        contract_readiness = _dict(contract.get("readiness"))
        contract_readiness["decision_ready"] = readiness["decision_ready"]
        contract_readiness["evidence_status"] = readiness["evidence_status"]
        contract_readiness["trust_level"] = readiness["trust_level"]
        contract["readiness"] = contract_readiness
        contract["blocked_sections"] = readiness["blocked_sections"]
    return response


def _result_data(response: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    result = _dict(response.get("result"))
    data = _dict(result.get("data"))
    compact = _dict(data.get("compact"))
    return data, compact


def _freshness_by_domain(response: dict[str, Any]) -> dict[str, Any]:
    data, compact = _result_data(response)
    raw = compact.get("freshness_by_domain")
    if not isinstance(raw, dict):
        raw = data.get("freshness_by_domain")
    return deepcopy(_dict(raw))


def _freshness_by_capability(response: dict[str, Any]) -> dict[str, Any]:
    data, compact = _result_data(response)
    raw = compact.get("freshness_by_capability")
    if not isinstance(raw, dict):
        raw = data.get("freshness_by_capability")
    return deepcopy(_dict(raw))


def _slots(response: dict[str, Any]) -> dict[str, Any]:
    data, compact = _result_data(response)
    raw = data.get("slots")
    if not isinstance(raw, dict):
        raw = compact.get("slots")
    return deepcopy(_dict(raw))


def canonical_slots(response: dict[str, Any]) -> dict[str, Any]:
    slots = _slots(response)
    freshness_by_domain = _freshness_by_domain(response)
    response_missing = _unique_strings(response.get("missing"))
    response_warnings = _unique_strings(response.get("warnings"))

    for slot_key, raw_slot in list(slots.items()):
        if not isinstance(raw_slot, dict):
            slots[slot_key] = {
                "status": "missing",
                "freshness": {"status": "unknown"},
                "usability": "unusable",
            }
            continue
        slot = raw_slot
        domain = SLOT_DOMAIN_MAP.get(str(slot_key))
        domain_freshness = freshness_by_domain.get(domain) if domain else None
        domain_status = normalize_domain_status(domain_freshness)
        domain_class = domain_status_class(domain_status)
        slot_status = str(slot.get("status") or "missing").lower()

        if domain is not None:
            existing_freshness = _dict(slot.get("freshness"))
            slot["freshness"] = {
                **existing_freshness,
                "status": domain_status,
                "domain": domain,
            }
            if domain_class == "blocked":
                slot["status"] = "missing" if domain_status == "missing" else "blocked"
                slot["usability"] = "unusable"
            elif domain_class == "limited":
                if slot_status not in {"missing", "blocked", "not_requested", "not_applicable"}:
                    slot["status"] = "partial"
                slot["usability"] = "limited"
            elif domain_class == "ready":
                if slot_status == "ready":
                    slot["usability"] = "usable"

        if slot_key == "data_quality":
            problem_domains = [
                domain_name
                for domain_name, domain_value in freshness_by_domain.items()
                if domain_status_class(domain_value) in {"limited", "blocked"}
            ]
            if response_missing or response_warnings or problem_domains:
                slot["status"] = "partial"
                slot["usability"] = "limited"
                slot["freshness"] = {
                    "status": "partial",
                    "problem_domains": problem_domains,
                }
                slot["missing"] = list(
                    dict.fromkeys(_unique_strings(slot.get("missing")) + response_missing)
                )[:12]
                slot["warnings"] = list(
                    dict.fromkeys(_unique_strings(slot.get("warnings")) + response_warnings)
                )[:12]

    return slots


def _answer(response: dict[str, Any]) -> dict[str, Any]:
    analysis = _dict(response.get("analysis"))
    human_answer = deepcopy(_dict(analysis.get("human_answer")))
    decision_contract = _dict(analysis.get("decision_contract"))
    result_answer = _dict(_dict(response.get("result")).get("human_answer"))
    if not human_answer:
        human_answer = deepcopy(result_answer)

    clarification = _dict(response.get("clarification"))
    error = _dict(response.get("error"))
    headline = (
        human_answer.get("headline")
        or decision_contract.get("headline")
        or clarification.get("question")
        or error.get("message")
    )
    text = human_answer.get("text") or decision_contract.get("text")
    answer = dict(human_answer)
    answer.update(
        {
            "headline": headline,
            "text": text,
            "detail": human_answer.get("detail") or text,
            "summary": _list(
                human_answer.get("summary")
                or _dict(decision_contract.get("sections")).get("summary")
            ),
            "stance": human_answer.get("stance")
            or human_answer.get("stance_label"),
            "confidence": human_answer.get("confidence")
            or human_answer.get("confidence_label"),
            "source": human_answer.get("source")
            or decision_contract.get("answer_source"),
            "style": human_answer.get("style")
            or decision_contract.get("answer_style"),
        }
    )
    return answer


def _decision(response: dict[str, Any], readiness: dict[str, Any]) -> dict[str, Any]:
    analysis = _dict(response.get("analysis"))
    contract = _dict(analysis.get("decision_contract"))
    sections = _dict(contract.get("sections"))
    decision_required = readiness.get("decision_required") is True
    return {
        "intent": _decision_intent(response),
        "context": deepcopy(_dict(contract.get("context"))),
        "action_plan": (
            _list(sections.get("action_plan")) if decision_required else []
        ),
        "scenarios": _list(sections.get("scenarios")) if decision_required else [],
        "counter_evidence": (
            _list(sections.get("counter_evidence")) if decision_required else []
        ),
        "risks": _list(sections.get("risks")) if decision_required else [],
        "data_limits": _list(sections.get("data_limits")),
        "price_levels": (
            deepcopy(
                _dict(analysis.get("technical_levels"))
                or _dict(analysis.get("price_level_validation"))
            )
            if decision_required
            else {}
        ),
        "position": (
            deepcopy(
                _dict(analysis.get("position_decision"))
                or _dict(analysis.get("position_math"))
            )
            if decision_required
            else {}
        ),
        "blocked_sections": readiness["blocked_sections"],
    }


def _evidence_result(response: dict[str, Any]) -> dict[str, Any]:
    result = deepcopy(_dict(response.get("result")))
    result.pop("human_answer", None)
    result.pop("decision_contract", None)
    return result


SOURCE_HEALTH_DOMAIN_HINTS: dict[str, tuple[str, ...]] = {
    "quote": ("quote", "stock_quote_snapshot", "twse_mis"),
    "intraday": ("intraday", "minute_state", "minute_bar"),
    "chart": ("daily_price", "daily_ohlcv", "ohlc"),
    "technical": ("daily_price", "daily_ohlcv", "ohlc", "technical"),
    "breadth": ("breadth", "market_index"),
    "market_volume": ("trade_value", "market_volume", "minute_state"),
    "chips": ("institutional", "margin", "shareholding"),
    "fundamentals": ("fundamental", "financial", "revenue", "sec_fact"),
    "broker_branch": ("broker_branch",),
    "ownership": ("shareholding", "ownership", "insider_transaction", "form4"),
    "source_health": ("source_health",),
}
SOURCE_HEALTH_CAPABILITY_HINTS: dict[str, tuple[str, ...]] = {
    "quote.snapshot": SOURCE_HEALTH_DOMAIN_HINTS["quote"],
    "intraday.bars": SOURCE_HEALTH_DOMAIN_HINTS["intraday"],
    "daily.ohlcv": SOURCE_HEALTH_DOMAIN_HINTS["chart"],
    "technical.structure": SOURCE_HEALTH_DOMAIN_HINTS["technical"],
    "market.breadth": SOURCE_HEALTH_DOMAIN_HINTS["breadth"],
    "market.volume": SOURCE_HEALTH_DOMAIN_HINTS["market_volume"],
    "market.volume_state": SOURCE_HEALTH_DOMAIN_HINTS["market_volume"],
    "market.hot_groups": (
        "taiwan_intraday_stock_state",
        "stock_master",
        "watchlist_group",
        "watchlist_item",
    ),
    "market.sectors": (
        "taiwan_intraday_stock_state",
        "market_daily_price",
        "stock_master",
    ),
    "market.sample_ranking": ("market_daily_price", "stock_master"),
    "screening.intraday": ("taiwan_intraday_stock_state",),
    "chips.institutional": ("institutional",),
    "chips.margin": ("margin",),
    "broker_branch.summary": ("broker_branch",),
    "ownership.distribution": ("shareholding", "ownership"),
    "ownership.insider_transactions": (
        "ownership",
        "insider_transaction",
        "form4",
        "sec_insider_transactions",
    ),
    "fundamentals.revenue": ("revenue",),
    "fundamentals.financials": ("fundamental", "financial", "sec_fact"),
    "diagnostics.source_health": ("source_health",),
    "source.health": ("source_health",),
}


def _selected_health_providers(response: dict[str, Any]) -> dict[str, set[str]]:
    """Read selected projections only; candidates and provider health are not selection."""
    data, compact = _result_data(response)
    resolved = _dict(data.get("resolved_market_data"))
    selected: dict[str, set[str]] = {}

    def add(hints: tuple[str, ...], projection: Any) -> None:
        value = _dict(projection)
        health = _dict(value.get("resolved_health")) or _dict(value.get("source_status"))
        provider = value.get("selected_provider") or value.get("provider") or health.get("selected_provider") or health.get("provider")
        if isinstance(provider, str) and provider.strip() and provider != "unresolved":
            for hint in hints:
                selected.setdefault(hint, set()).add(provider.strip().casefold())

    # Bind provider identity to the evidence resource, never to the whole target.
    quote = _dict(compact.get("quote"))
    quote_hints = SOURCE_HEALTH_DOMAIN_HINTS[
        "chart" if "close" in str(quote.get("quote_semantics") or "") else "quote"
    ]
    add(quote_hints, quote)
    add(SOURCE_HEALTH_DOMAIN_HINTS["quote"], resolved.get("quote_snapshot"))
    add(SOURCE_HEALTH_DOMAIN_HINTS["chart"], resolved.get("daily_ohlcv"))
    add(SOURCE_HEALTH_DOMAIN_HINTS["chart"], data.get("chart"))
    add(SOURCE_HEALTH_DOMAIN_HINTS["intraday"], resolved.get("intraday_bars"))
    for value in _dict(_dict(compact.get("intraday_bars")).get("series")).values():
        add(SOURCE_HEALTH_DOMAIN_HINTS["intraday"], value)
    return selected


def _source_health_relevance_context(
    response: dict[str, Any],
) -> dict[str, Any]:
    query_plan = _dict(response.get("query_plan"))
    selection = _dict(query_plan.get("selection"))
    selected_values = [
        *_list(query_plan.get("selected_capabilities")),
        *_list(selection.get("required")),
        *_list(selection.get("optional")),
        *_list(selection.get("include")),
    ]
    requested_domains = [
        *_list(query_plan.get("required_domains")),
        *_list(query_plan.get("requested_domains")),
    ]
    selected_hints: set[str] = set()
    select_all_source_health = False
    for value in selected_values:
        capability_id = str(value or "").strip()
        if capability_id in {"diagnostics.source_health", "source.health"}:
            select_all_source_health = True
        selected_hints.update(
            SOURCE_HEALTH_CAPABILITY_HINTS.get(capability_id, ())
        )
    for value in requested_domains:
        domain = str(value or "").strip()
        if domain == "source_health":
            select_all_source_health = True
        selected_hints.update(SOURCE_HEALTH_DOMAIN_HINTS.get(domain, ()))

    target = _dict(response.get("target"))
    resolution_target = _dict(_dict(response.get("resolution")).get("target"))
    target_ids = {
        str(value).strip().casefold()
        for value in (
            target.get("id"),
            target.get("symbol"),
            target.get("market"),
            resolution_target.get("id"),
            resolution_target.get("symbol"),
            resolution_target.get("market"),
        )
        if str(value or "").strip()
    }
    source_ref_hints: set[str] = set()
    for ref in _list(response.get("source_refs")):
        if not isinstance(ref, dict):
            continue
        for key in ("name", "kind", "provider"):
            value = str(ref.get(key) or "").strip().casefold()
            if value:
                source_ref_hints.add(value)
    return {
        "selected_hints": {
            str(value).casefold() for value in selected_hints if str(value).strip()
        },
        "target_ids": target_ids,
        "source_ref_hints": source_ref_hints,
        "select_all_source_health": select_all_source_health,
        "selected_providers": _selected_health_providers(response),
    }


def _source_health_relevance(
    entry: dict[str, Any],
    *,
    context: dict[str, Any],
) -> str:
    text = " ".join(
        str(entry.get(key) or "").casefold()
        for key in ("resource", "provider", "target", "market", "source")
    )
    explicit_entry_targets = {
        str(entry.get(key) or "").strip().casefold()
        for key in ("target", "symbol")
        if str(entry.get(key) or "").strip()
    }
    entry_markets = {
        str(entry.get("market") or "").strip().casefold()
    } - {""}
    target_matches = (
        bool(explicit_entry_targets & context["target_ids"])
        if explicit_entry_targets
        else bool(not entry_markets or entry_markets & context["target_ids"])
    )
    selected_resource = any(
        hint in text for hint in context["selected_hints"]
    )
    source_ref_resource = any(
        hint in text for hint in context["source_ref_hints"]
    )
    if target_matches and (selected_resource or context["select_all_source_health"]):
        resource = str(entry.get("resource") or "").casefold()
        providers = {
            provider
            for hint, values in context["selected_providers"].items()
            if hint in resource
            for provider in values
        }
        if str(entry.get("provider") or "").casefold() in providers:
            return "selected"
        return "supplemental"
    if target_matches and source_ref_resource:
        return "dependent"
    return "supplemental"


def _provider_failure_scopes(
    response: dict[str, Any],
) -> dict[str, list[dict[str, Any]]]:
    current_request_failures: list[dict[str, Any]] = []
    background_source_health: list[dict[str, Any]] = []
    supplemental_source_health: list[dict[str, Any]] = []
    historical_provider_events: list[dict[str, Any]] = []
    relevance_context = _source_health_relevance_context(response)
    # Cache-only reads do not create acquisition tool_runs. Their failures
    # still belong to this request, not background provider health. Use the
    # executor's safe diagnostic fields; never project SQL/driver arguments.
    query_plan = _dict(response.get("query_plan"))
    read_execution = _dict(query_plan.get("read_execution"))
    if not read_execution:
        read_execution = _dict(
            _dict(_dict(response.get("policy")).get("query_plan")).get("read_execution")
        )
    for node in _list(read_execution.get("nodes")):
        if not isinstance(node, dict) or node.get("status") not in {"timeout", "error"}:
            continue
        current_request_failures.append({
            "failure_scope": "current_request",
            "failure_kind": "read_node",
            **{
                key: deepcopy(node[key])
                for key in (
                    "node", "status", "reason_code", "error_type",
                    "duration_ms", "timeout_seconds", "sqlite_errorcode", "sqlite_errorname",
                )
                if key in node
            },
        })
    for run in _list(response.get("tool_runs")):
        if not isinstance(run, dict):
            continue
        transport_status = str(
            run.get("transport_status") or run.get("status") or ""
        ).lower()
        operation_status = str(run.get("operation_status") or "").lower()
        if not operation_status:
            operation_status = {
                "success": "succeeded",
                "success_with_fallback": "succeeded",
                "partial_success": "partial",
                "background_running": "pending",
                "queued": "pending",
                "running": "pending",
                "error": "failed",
            }.get(transport_status, transport_status)
        if operation_status not in {
            "blocked",
            "failed",
            "partial",
            "skipped",
            "timeout",
            "unavailable",
        }:
            continue
        result_summary = _dict(run.get("result_summary"))
        failed_steps = [
            step
            for step in _list(result_summary.get("failed_steps"))[:5]
            if isinstance(step, dict)
        ]
        base = {
            "failure_scope": "current_request",
            **{
                key: deepcopy(run[key])
                for key in (
                    "tool",
                    "provider",
                    "status",
                    "transport_status",
                    "operation_status",
                    "evidence_status",
                    "result_status",
                    "error",
                    "error_code",
                    "message",
                    "duration_ms",
                    "retryable",
                )
                if key in run
            },
        }
        if failed_steps:
            for step in failed_steps:
                current_request_failures.append(
                    {
                        **base,
                        **{
                            key: deepcopy(step[key])
                            for key in (
                                "dataset",
                                "label",
                                "provider",
                                "target",
                                "status",
                                "refresh_outcome",
                                "error_message",
                                "retryable",
                            )
                            if key in step
                        },
                    }
                )
        else:
            current_request_failures.append(
                {
                    **base,
                    **{
                        key: deepcopy(result_summary[key])
                        for key in (
                            "provider",
                            "stock_id",
                            "symbol",
                            "error_message",
                            "refresh_outcome",
                        )
                        if key in result_summary
                    },
                }
            )
    result = _dict(response.get("result"))

    def walk(value: Any, *, depth: int = 0) -> None:
        if (
            depth > 7
            or len(background_source_health) + len(supplemental_source_health)
            >= 200
        ):
            return
        if isinstance(value, dict):
            entries = value.get("entries")
            if isinstance(entries, list) and (
                "source_health" in str(value.get("kind") or "")
                or "expected_daily_price_date" in value
            ):
                for entry in entries[:100]:
                    if not isinstance(entry, dict):
                        continue
                    status = str(entry.get("status") or "").strip().lower()
                    if status not in {
                        "blocked",
                        "degraded",
                        "empty",
                        "error",
                        "failed",
                        "partial",
                        "rate_limited",
                        "stale",
                        "timeout",
                        "unavailable",
                    }:
                        continue
                    relevance = _source_health_relevance(
                        entry,
                        context=relevance_context,
                    )
                    scoped_entry = {
                            "failure_scope": (
                                "background_source_health"
                                if relevance in {"selected", "dependent"}
                                else "supplemental_source_health"
                            ),
                            "source_health_relevance": relevance,
                            "provider": entry.get("provider"),
                            "resource": entry.get("resource"),
                            "target": entry.get("target"),
                            "status": status,
                            "reason": entry.get("reason"),
                            "latest_data_date": entry.get("latest_data_date"),
                            "expected_data_date": entry.get(
                                "expected_data_date"
                            ),
                            "freshness_lag_days": entry.get(
                                "freshness_lag_days"
                            ),
                            "latest_event": entry.get("latest_event"),
                        }
                    if relevance in {"selected", "dependent"}:
                        background_source_health.append(scoped_entry)
                    else:
                        supplemental_source_health.append(scoped_entry)
                    latest_event = entry.get("latest_event")
                    if isinstance(latest_event, dict):
                        historical_provider_events.append(
                            {
                                "failure_scope": "historical_provider_event",
                                "source_health_relevance": relevance,
                                **deepcopy(latest_event),
                                "resource": (
                                    latest_event.get("resource")
                                    or entry.get("resource")
                                ),
                                "target": (
                                    latest_event.get("target")
                                    or entry.get("target")
                                ),
                            }
                        )
            provider_events = value.get("provider_events")
            if isinstance(provider_events, list):
                for event in provider_events[:100]:
                    if not isinstance(event, dict):
                        continue
                    historical_provider_events.append(
                        {
                            "failure_scope": "historical_provider_event",
                            **deepcopy(event),
                        }
                    )
            for item in value.values():
                if isinstance(item, (dict, list)):
                    walk(item, depth=depth + 1)
        elif isinstance(value, list):
            for item in value[:100]:
                if isinstance(item, (dict, list)):
                    walk(item, depth=depth + 1)

    walk(result)
    return {
        "current_request_failures": current_request_failures[:100],
        "background_source_health": background_source_health[:100],
        "selected_source_health": [
            item
            for item in background_source_health
            if item.get("source_health_relevance") == "selected"
        ][:100],
        "dependent_source_health": [
            item
            for item in background_source_health
            if item.get("source_health_relevance") == "dependent"
        ][:100],
        "supplemental_source_health": supplemental_source_health[:100],
        "historical_provider_events": historical_provider_events[:100],
    }


def build(response: dict[str, Any], *, include_evidence_result: bool = True) -> dict[str, Any]:
    # V4 isolates metadata and selected projections, discarding the legacy result. Its
    # readiness pass only changes root fields and analysis.decision_contract;
    # the returned branches below have their own copies. Keep the full legacy
    # isolation path when callers request that result (including its aliases).
    response = apply_readiness_to_v2(
        deepcopy(response) if include_evidence_result else {
            **response, "analysis": {
                **_dict(response.get("analysis")),
                "decision_contract": deepcopy(_dict(_dict(response.get("analysis")).get("decision_contract"))),
            },
        }
    )
    readiness = evaluate_readiness(response)
    passport = deepcopy(_dict(response.get("evidence_passport")))
    target = deepcopy(_dict(response.get("target")))
    resolution = deepcopy(_dict(response.get("resolution")))
    resolved_target = _dict(resolution.get("target"))
    for key, value in resolved_target.items():
        target.setdefault(key, value)

    status = {
        "ok": response.get("ok") is not False,
        "request_status": str(response.get("request_status") or "completed"),
        "readiness": readiness,
        "fallback_used": bool(response.get("fallback_used")),
        "cached_data_returned": bool(response.get("cached_data_returned")),
    }
    provider_failure_scopes = _provider_failure_scopes(response)
    return {
        "kind": KIND,
        "contract_version": CONTRACT_VERSION,
        "ok": status["ok"],
        "request_status": status["request_status"],
        "question": str(response.get("question") or ""),
        "target": target,
        "mode": deepcopy(_dict(response.get("mode"))),
        "action": str(response.get("action") or "omi.ask"),
        "caller_profile": str(response.get("caller_profile") or "unknown"),
        "status": status,
        "answer": _answer(response),
        "decision": _decision(response, readiness),
        "evidence": {
            "passport": passport,
            "freshness": deepcopy(_dict(response.get("freshness"))),
            "freshness_by_domain": _freshness_by_domain(response),
            "freshness_by_capability": _freshness_by_capability(response),
            "slots": canonical_slots(response),
            # V4 isolates capabilities after projecting the source response and
            # immediately discards this legacy result. Avoid copying it twice.
            "result": _evidence_result(response) if include_evidence_result else {},
            "source_refs": deepcopy(_list(response.get("source_refs"))),
        },
        "limitations": {
            "missing": _unique_strings(response.get("missing")),
            "warnings": _unique_strings(response.get("warnings")),
            "provider_failures": provider_failure_scopes[
                "current_request_failures"
            ],
            **provider_failure_scopes,
        },
        "execution": {
            "strategy_profile": response.get("strategy_profile"),
            "policy": deepcopy(_dict(response.get("policy"))),
            "query_plan": deepcopy(_dict(response.get("query_plan"))),
            "tool_plan": deepcopy(_dict(response.get("tool_plan"))),
            "tool_runs": deepcopy(_list(response.get("tool_runs"))),
            "reasoning_steps": deepcopy(_list(response.get("reasoning_steps"))),
            "diagnostics": deepcopy(_dict(response.get("diagnostics"))),
            "report_level": response.get("report_level"),
            "job": deepcopy(_dict(response.get("job"))),
            "cancellation": deepcopy(_dict(response.get("cancellation"))),
        },
        "continuation": {
            "resolution": resolution,
            "next_context": deepcopy(_dict(response.get("next_context"))),
            "clarification": deepcopy(_dict(response.get("clarification"))),
            "next_actions": deepcopy(_list(response.get("next_actions"))),
        },
        "error": deepcopy(_dict(response.get("error"))),
        "compatibility": {
            "source_contract_version": str(
                response.get("contract_version") or LEGACY_CONTRACT_VERSION
            ),
        },
    }


def for_requested_contract(
    response: dict[str, Any],
    *,
    requested_contract_version: str,
    canonical_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    response = apply_readiness_to_v2(response)
    if requested_contract_version == "omi.decision.v4":
        from app.ai import decision_envelope_v4

        return decision_envelope_v4.build(
            response,
            canonical_result=canonical_result,
        )
    if requested_contract_version == CONTRACT_VERSION:
        return build(response)
    return response
