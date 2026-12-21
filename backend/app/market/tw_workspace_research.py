"""Bounded transport projection of the existing Taiwan report; no IO or policy."""

from collections import Counter
from datetime import date, datetime
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.market.schemas import TechnicalReportRead


WORKSPACE_RESEARCH_MAX_BYTES = 128 * 1024


class TaiwanResearchProjectionTooLarge(ValueError):
    """Semantic fields cannot be silently discarded to satisfy transport limits."""


class WorkspaceRsiRead(BaseModel):
    model_config = ConfigDict(extra="allow")
    rsi14: float | None = None


class WorkspaceMacdRead(BaseModel):
    model_config = ConfigDict(extra="allow")
    macd: float | None = None
    signal: float | None = None
    histogram: float | None = None


class WorkspaceKdRead(BaseModel):
    model_config = ConfigDict(extra="allow")
    k9: float | None = None
    d9: float | None = None


class WorkspaceIndicatorSummary(BaseModel):
    model_config = ConfigDict(extra="allow")
    basis: Literal["daily_indicator", "indicator", "daily_background"] | None = None
    time: date | datetime | str | None = None
    close: float | None = None
    rsi: WorkspaceRsiRead | None = None
    macd: WorkspaceMacdRead | None = None
    kd: WorkspaceKdRead | None = None
    change_pct: float | None = None


class WorkspaceTechnicalReportRead(TechnicalReportRead):
    model_config = ConfigDict(extra="allow")
    algorithm_version: str | None = None
    indicator_engine: dict[str, Any] | None = None
    evidence_passport: dict[str, Any] | None = None
    limitations: list[str] = Field(default_factory=list)


class TaiwanWorkspaceResearchRead(BaseModel):
    kind: Literal["omi.tw_stock_research"] = "omi.tw_stock_research"
    version: Literal["omi.tw_stock_research.workspace.v1"] = "omi.tw_stock_research.workspace.v1"
    projection: Literal["workspace"] = "workspace"
    stock_id: str
    timeframe: Literal["today", "daily", "weekly", "monthly"]
    cache_only: Literal[True] = True
    max_bytes: Literal[131072] = WORKSPACE_RESEARCH_MAX_BYTES
    technical: WorkspaceTechnicalReportRead
    technical_summary: WorkspaceIndicatorSummary
    warnings: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class TaiwanTechnicalResearchRead(BaseModel):
    """Opt-in numerical read; the existing full/workspace report stays intact."""
    kind: Literal["omi.tw_stock_research"] = "omi.tw_stock_research"
    version: Literal["omi.tw_stock_research.technical.v2"] = "omi.tw_stock_research.technical.v2"
    projection: Literal["technical"] = "technical"
    stock_id: str
    timeframe: Literal["today", "daily", "weekly", "monthly"]
    cache_only: Literal[True] = True
    max_bytes: int
    technical: dict[str, Any]
    technical_summary: WorkspaceIndicatorSummary
    warnings: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


def _json_default(value: Any) -> str:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    raise TypeError(f"Unsupported research value: {type(value).__name__}")


def _compact_canonical_limitations(
    quality: dict[str, Any], *, details_projection: str = "full",
) -> dict[str, Any]:
    """Summarize the Bar owner's dated blocker tokens, never arbitrary prose.

    Unknown/malformed tokens remain verbatim. Group counts are occurrences,
    not continuous coverage, and retain the exact state/reason pair.
    """
    limitations = quality.get("canonical_limitations")
    if not isinstance(limitations, list):
        return quality
    retained: list[Any] = []
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in limitations:
        parts = entry.split(":", 3) if isinstance(entry, str) else []
        if len(parts) != 4 or parts[0] != "TW_DAILY_DAY_STATE" or not parts[2] or not parts[3]:
            retained.append(entry)
            continue
        _, day, state, reason = parts
        try:
            valid_day = date.fromisoformat(day).isoformat() == day
        except ValueError:
            valid_day = False
        if not valid_day:
            retained.append(entry)
            continue
        group = groups.setdefault((state, reason), {
            "state": state, "reason": reason, "count": 0,
            "first_trade_date": day, "last_trade_date": day,
        })
        group["count"] += 1
        group["first_trade_date"] = min(group["first_trade_date"], day)
        group["last_trade_date"] = max(group["last_trade_date"], day)
    if not groups:
        return quality
    return {
        **quality,
        "canonical_limitations": retained,
        "canonical_limitations_summary": {
            "scope": "TW_DAILY_DAY_STATE occurrences grouped by exact state/reason; other limitations retained verbatim",
            "total_count": len(limitations), "grouped_count": len(limitations) - len(retained),
            "retained_count": len(retained), "groups": list(groups.values()),
            "date_bounds_are_continuous": False,
            "details_projection": details_projection, "details_field": "canonical_limitations",
        },
    }


def _workspace_family_dates(item: Any, member_date: str) -> Any:
    """Use exact calendar-day offsets for the known per-member coverage request."""
    if (not isinstance(item, dict) or item.get("input") != "family_coverage"
            or "trade_date_offsets_days" in item):
        return item
    try:
        member = date.fromisoformat(member_date)
        start = date.fromisoformat(item["from_date"])
        end = date.fromisoformat(item["to_date"])
    except (ValueError, KeyError, TypeError):
        return item
    if (start.isoformat() != item["from_date"] or end.isoformat() != item["to_date"]
            or member.isoformat() != member_date or not start <= end <= member):
        return item
    return {**{k: v for k, v in item.items() if k not in {"from_date", "to_date"}},
            "trade_date_offsets_days": {"from_date": (start - member).days, "to_date": (end - member).days}}


def project_technical_input_quality(
    quality: dict[str, Any], *, details_projection: str = "full", workspace_family_dates: bool = False,
    retain_dates: bool = False,
) -> dict[str, Any]:
    """Group daily semantics without carrying repeated raw receipt lineage.

    All non-provenance fields participate in the group key, including blockers,
    limitations and price-basis axes. Detailed dated states remain in full mode.
    """
    quality = _compact_canonical_limitations(quality, details_projection=details_projection)
    if "day_states" not in quality:
        return quality
    states = quality["day_states"]
    blocker_rows = quality.get("day_state_blockers", [])
    if any(
        not isinstance(rows, list)
        or any(not isinstance(item, dict) or not item.get("trade_date") for item in rows)
        for rows in (states, blocker_rows)
    ):
        # Preserve malformed/unknown evidence verbatim; do not invent empty
        # coverage or silently discard rows during a transport optimization.
        return quality
    groups: dict[str, dict[str, Any]] = {}
    counts: Counter[str] = Counter()
    for state in states:
        day = str(state["trade_date"])
        semantic = {key: value for key, value in state.items()
                    if key not in {"trade_date", "lineage", "instrument"}}
        if isinstance(semantic.get("price_basis"), dict):
            semantic["price_basis"] = {key: value for key, value in semantic["price_basis"].items()
                                       if key != "lineage"}
            requirements = semantic["price_basis"].get("missing_inputs")
            if workspace_family_dates and isinstance(requirements, list):
                semantic["price_basis"]["missing_inputs"] = [_workspace_family_dates(item, day) for item in requirements]
        key = json.dumps(semantic, sort_keys=True, ensure_ascii=False, default=_json_default)
        if key not in groups:
            groups[key] = {"semantics": semantic, "count": 0, "first_trade_date": day, "last_trade_date": day}
        group = groups[key]
        if retain_dates:
            group.setdefault("trade_dates", []).append(day)
        group["count"] += 1
        group["first_trade_date"] = min(group["first_trade_date"], day)
        group["last_trade_date"] = max(group["last_trade_date"], day)
        counts[str(state.get("state"))] += 1
    blockers: dict[str, dict[str, Any]] = {}
    for entry in blocker_rows:
        semantic = {key: value for key, value in entry.items() if key != "trade_date"}
        key = json.dumps(semantic, sort_keys=True, ensure_ascii=False, default=_json_default)
        day = str(entry["trade_date"])
        if key not in blockers:
            blockers[key] = {"semantics": semantic, "count": 0, "first_trade_date": day, "last_trade_date": day}
        group = blockers[key]
        if retain_dates:
            group.setdefault("trade_dates", []).append(day)
        group["count"] += 1
        group["first_trade_date"] = min(group["first_trade_date"], day)
        group["last_trade_date"] = max(group["last_trade_date"], day)
    return {
        **{key: value for key, value in quality.items() if key not in {"day_states", "day_state_blockers"}},
        "day_state_summary": {"count": len(states), "state_counts": dict(counts), "groups": list(groups.values()),
                              "date_bounds_are_continuous": False, "details_projection": details_projection},
        "day_state_blocker_summary": {"count": len(quality.get("day_state_blockers", [])), "groups": list(blockers.values()),
                                      "date_bounds_are_continuous": False, "details_projection": details_projection},
    }


def project_technical_audit_summary(value: Any, *, details_view: str = "detail") -> Any:
    """Versioned summary of known large audit lists, preserving all other axes.

    Only source receipts/hashes and successful factor audits move to detail.
    Unresolved events, reasons, statuses and unknown fields remain inline.
    """
    from app.market.technical_read_contract import digest

    if isinstance(value, list):
        return [project_technical_audit_summary(item, details_view=details_view) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if key in {"event_factors", "raw_input_hashes"} and isinstance(item, list):
            if details_view == "full" and (f"{key}_summary" in value or key == "event_factors" and not all(
                    isinstance(row, dict) and row.get("event_id") and row.get("factor") is not None
                    and not ({"status", "error", "missing", "reason", "reason_codes", "limitations"} & row.keys())
                    for row in item)):
                result[key] = item
                continue
            result[f"{key}_summary"] = {
                "count": len(item), "revision": digest(item), "details_view": details_view,
                "semantics": "audit_records_not_coverage_or_decision_qualification",
            }
        else:
            result[key] = project_technical_audit_summary(item, details_view=details_view)
    return result


def summarize_technical_snapshot(value: dict[str, Any], *, values_only: bool = False) -> dict[str, Any]:
    """Keep selected numeric points and their qualifications; audit detail is revision-pinned."""
    scope = value.get("read_scope") or {}
    if value.get("projection_level") == "snapshot_values":
        return value
    if ((scope.get("requested") or {}).get("view") != "snapshot" or not scope.get("revision")
            or not value.get("timeframes") or value.get("read_page")):
        return value
    shared = value.get("shared_evidence") or {}

    def resolve(item):
        if isinstance(item, dict):
            source = shared.get(item.get("shared_ref"), item)
            return {key: resolve(child) for key, child in source.items() if key != "shared_ref"}
        if isinstance(item, list):
            return [resolve(child) for child in item]
        return item

    def fields(item, keys):
        return {key: resolve(item[key]) for key in keys if key in item}

    result = fields(value, ("schema_version", "status", "stock_id", "decision_usable", "as_of",
        "price_basis", "currency", "price_unit", "freshness", "warnings", "missing", "source_refs",
        "bar_series_revision", "technical_revision", "algorithm_version", "parameter_contract",
        "coverage_status", "read_scope", "detail_read"))
    result["projection_level"] = "snapshot_summary"
    result["timeframes"] = {}
    for name, period in value["timeframes"].items():
        frame = fields(period, ("timeframe", "period", "freshness", "decision_snapshot", "available_bars",
            "completed_bars", "interval", "reason_codes", "research_usable", "decision_usable", "completed", "current_partial"))
        quality = resolve(period.get("input_quality") or {})
        frame["input_quality"] = fields(quality, ("status", "research_usable", "decision_usable",
            "available_bars", "required_bars", "missing_trading_day_count", "warnings", "reason_codes",
            "availability", "history_coverage", "decision_window"))
        availability = frame["input_quality"].get("availability") or {}
        methods = availability.get("methods")
        if isinstance(methods, dict):
            columns = list(dict.fromkeys(key for row in methods.values() for key in row))
            scopes = []
            rows = []
            for method, data in methods.items():
                values = []
                for key in columns:
                    item = data.get(key)
                    if key == "input_scope" and item is not None:
                        if item not in scopes:
                            scopes.append(item)
                        item = scopes.index(item)
                    values.append(item)
                rows.append([method, *values])
            availability.pop("methods")
            availability["method_table"] = {"columns": ["method", *columns], "rows": rows,
                                            "input_scopes": scopes}
        frame["corporate_action"] = fields(resolve(period.get("corporate_action") or {}),
            ("coverage_status", "status", "reason_codes", "warnings"))
        if values_only:
            quality = frame["input_quality"]
            availability = quality.pop("availability", {})
            quality["numeric_status"] = availability.get("numeric_status")
            quality["basis_status"] = availability.get("basis_status")
            if (scope.get("requested") or {}).get("indicators"):
                table = availability.get("method_table") or {}
                columns = table.get("columns", [])
                keys = ("method", "numeric_status", "research_usable", "reason_codes")
                positions = [columns.index(key) for key in keys if key in columns]
                quality["methods"] = {"columns": [columns[i] for i in positions],
                                      "rows": [[row[i] for i in positions] for row in table.get("rows", [])]}
            quality.pop("history_coverage", None)
            # The current period has not closed. Return its observed price and
            # clock; provisional method values remain in the revision-pinned
            # snapshot. All completed method values remain available here.
            partial = frame.get("current_partial")
            if isinstance(partial, dict) and not (scope.get("requested") or {}).get("indicators"):
                frame["current_partial"] = fields(partial, ("time", "close", "volume", "volume_unit",
                    "bar_status", "price_basis", "currency", "change", "change_pct", "release_status",
                    "source", "raw_receipt_id", "trading_scope", "volume_semantics", "official_daily_confirmed"))
                frame["current_partial_projection"] = "observation_only"
            for kind in ("completed", "current_partial"):
                point = frame.get(kind)
                if isinstance(point, dict) and point.get("parameter_contract") == result.get("parameter_contract"):
                    point.pop("parameter_contract", None)
        result["timeframes"][name] = frame
    if values_only:
        result["projection_level"] = "snapshot_values"
        result["read_scope"] = fields(scope, ("version", "revision", "receipt_cutoff", "effective_methods",
                                              "effective_intervals", "requested"))
        # Point units and price basis stay on each observation. The window
        # qualification separately identifies any shared defaults.
        windows = [window for frame in result["timeframes"].values()
                   if isinstance(window := frame["input_quality"].get("decision_window"), dict)]
        if len(windows) >= 2:
            keys = ("missing_intraday_bucket_count", "calendar_unknown_day_count", "missing_trading_day_count", "required_bars")
            defaults = {key: windows[0][key] for key in keys if windows[0].get(key) is not None
                        and all(row.get(key) == windows[0][key] for row in windows)}
            if defaults:
                result["decision_window_defaults"] = defaults
                for row in windows:
                    for key in defaults:
                        del row[key]
    return result


def project_technical_snapshot(value: dict[str, Any]) -> dict[str, Any]:
    """Market-owned bounded snapshot; exact audit detail remains pageable."""
    if value.get("projection_version") == "tw.technical.read.v2":
        return dict(value)
    def node(item):
        if isinstance(item, list):
            return [node(row) for row in item]
        if not isinstance(item, dict):
            return item
        result = dict(item)
        quality = result.get("input_quality")
        if isinstance(quality, dict):
            result["input_quality"] = project_technical_input_quality(
                quality, details_projection="technical.indicators.view=detail",
            )
        lineage = result.get("lineage")
        if isinstance(lineage, dict) and isinstance(lineage.get("limitations"), list):
            grouped = project_technical_input_quality({"canonical_limitations": lineage["limitations"]},
                details_projection="technical.indicators.view=detail")
            if "canonical_limitations_summary" in grouped:
                result["lineage"] = {**lineage, "limitations": grouped["canonical_limitations"],
                    "limitations_summary": {**grouped["canonical_limitations_summary"],
                                            "details_field": "lineage.limitations"}}
        for key in result.keys() - {"input_quality", "read_page"}:
            if isinstance(result[key], (dict, list)):
                result[key] = node(result[key])
        return project_technical_audit_summary(result)

    result = node(value)
    from app.market.technical_read_contract import digest, json_bytes
    shared = {}
    shareable = {"analysis_basis", "day_state_summary", "day_state_blocker_summary", "canonical_limitations_summary"}
    occurrences: Counter[str] = Counter()

    def count_shareable(item):
        if isinstance(item, dict):
            for key, content in item.items():
                if key in shareable and isinstance(content, dict):
                    occurrences[digest(content)] += 1
                else:
                    count_shareable(content)
        elif isinstance(item, list):
            for row in item:
                count_shareable(row)

    count_shareable({key: item for key, item in result.items() if key != "read_page"})

    def intern(item):
        if isinstance(item, list):
            return [intern(row) for row in item]
        if not isinstance(item, dict):
            return item
        output = {}
        for key, content in item.items():
            if key in shareable and isinstance(content, dict):
                reference = digest(content)
                # Period-specific eligibility/counts remain inline. The exact
                # semantic groups and audits are shared only by content hash.
                stub = {**{name: row for name, row in content.items()
                                  if not isinstance(row, (list, dict))
                                  and (key != "analysis_basis" or name in {"status", "coverage_status", "price_view"})
                                  # These descriptions/routes are already in
                                  # the exact shared object. Keep counts and
                                  # admission axes inline, not repeated prose.
                                  and name not in {"scope", "details_projection", "details_field"}},
                               "shared_ref": reference}
                count = occurrences[reference]
                if count * len(json_bytes(content)) > count * len(json_bytes(stub)) + len(json_bytes({reference: content})):
                    shared.setdefault(reference, content)
                    output[key] = stub
                else:
                    output[key] = content
            else:
                output[key] = intern(content)
        return output

    page = result.pop("read_page", None)
    result = intern(result)
    result["shared_evidence"] = shared
    if page is not None:
        result["read_page"] = page  # Page records are exact, never summarized.
    result["projection_version"] = "tw.technical.read.v2"
    return _share_technical_quality(result)


def _share_technical_quality(value: dict[str, Any]) -> dict[str, Any]:
    """Losslessly intern repeated quality metadata, including v5 method scopes.

    Numerical points, calculation identity and page records stay inline. Only
    exact equal objects share storage in this response; no persistent cache.
    Readers resolve shared_ref recursively from the same shared_evidence map.
    """
    from app.market.technical_read_contract import digest, json_bytes

    protected = {"completed", "current_partial", "read_page", "read_scope", "detail_read", "methods", "parameter_contract"}
    counts: Counter[str] = Counter()

    def count(item, key="", in_quality=False):
        if key in protected and not in_quality or key == "shared_evidence":
            return
        in_quality = in_quality or key in {"input_quality", "corporate_action", "corporate_action_coverage_by_timeframe", "warmup", "lineage"}
        if isinstance(item, dict):
            if in_quality:
                counts[digest(item)] += 1
            for name, row in item.items():
                count(row, name, in_quality)
        elif isinstance(item, list):
            for row in item:
                count(row, in_quality=in_quality)

    count(value)
    shared = dict(value["shared_evidence"])

    def intern(item, key="", in_quality=False):
        if key in protected and not in_quality or key == "shared_evidence":
            return item
        in_quality = in_quality or key in {"input_quality", "corporate_action", "corporate_action_coverage_by_timeframe", "warmup", "lineage"}
        if isinstance(item, list):
            return [intern(row, in_quality=in_quality) for row in item]
        if not isinstance(item, dict):
            return item
        result = {name: intern(row, name, in_quality) for name, row in item.items()}
        occurrences = counts[digest(item)] if in_quality else 0
        if in_quality and "shared_ref" not in item and occurrences > 1:
            reference = digest(result)
            # Keep admission axes readable even for a consumer that has not
            # expanded the exact metadata yet. Absence never implies healthy.
            stub = {**{name: row for name, row in result.items() if name in {
                "status", "decision_usable", "research_usable", "coverage_status", "numeric_status", "analysis_basis",
            }}, "shared_ref": reference}
            # Child objects may already be shared. Comparing the original
            # object against a fixed threshold can make small parents larger.
            # Account for the table entry and every retained admission stub.
            inline_bytes = occurrences * len(json_bytes(result))
            shared_bytes = occurrences * len(json_bytes(stub)) + len(json_bytes({reference: result}))
            if shared_bytes < inline_bytes:
                shared.setdefault(reference, result)
                result = stub
        return result

    result = intern(value)
    result["shared_evidence"] = shared
    result["shared_evidence_version"] = "tw.technical.shared.v1"
    return _inline_single_use_quality(result)


def _inline_single_use_quality(value: dict[str, Any]) -> dict[str, Any]:
    """Collapse refs made single-use by parent sharing; keep content hashes valid.

    The producer creates an acyclic graph. This operates only on its response
    table, never on another snapshot/cache. Unknown references stay verbatim.
    """
    from app.market.technical_read_contract import digest

    result = value
    while True:
        shared = result["shared_evidence"]
        references: Counter[str] = Counter()

        def count(item):
            if isinstance(item, dict):
                reference = item.get("shared_ref")
                if isinstance(reference, str) and reference in shared:
                    references[reference] += 1
                for row in item.values():
                    count(row)
            elif isinstance(item, list):
                for row in item:
                    count(row)

        count(result)
        if not any(references[key] <= 1 for key in shared):
            return result
        rewritten = {}
        memo = {}

        def rewrite(item):
            if isinstance(item, list):
                return [rewrite(row) for row in item]
            if not isinstance(item, dict):
                return item
            reference = item.get("shared_ref")
            if isinstance(reference, str) and reference in shared:
                if reference not in memo:
                    memo[reference] = rewrite(shared[reference])
                target = memo[reference]
                if references[reference] == 1:
                    return target
                new_reference = digest(target)
                rewritten.setdefault(new_reference, target)
                return {**{key: rewrite(row) for key, row in item.items() if key != "shared_ref"},
                        "shared_ref": new_reference}
            return {key: rewrite(row) for key, row in item.items()}

        result = rewrite({key: row for key, row in result.items() if key != "shared_evidence"})
        result["shared_evidence"] = rewritten


def project_dashboard_technical_report(report: dict[str, Any]) -> dict[str, Any]:
    """Group repeated receipts only after the full technical calculation."""
    data = dict(report.get("data") or {})
    # The producer intentionally shares quality objects across report views.
    # Memoize only within this projection; no persistent cache or new owner.
    qualities: dict[int, dict[str, Any]] = {}
    def compact(quality: dict[str, Any]) -> dict[str, Any]:
        identity = id(quality)
        if identity not in qualities:
            grouped = project_technical_input_quality(quality, workspace_family_dates=True)
            if isinstance(grouped.get("analysis_basis"), dict):
                grouped = {**grouped, "analysis_basis": project_technical_audit_summary(
                    grouped["analysis_basis"], details_view="full")}
            qualities[identity] = grouped
        return qualities[identity]

    if isinstance(data.get("input_quality"), dict):
        data["input_quality"] = compact(data["input_quality"])
    for key in ("daily_indicator", "indicator", "daily_background", "current_partial_indicator"):
        indicator = data.get(key)
        if isinstance(indicator, dict) and isinstance(indicator.get("input_quality"), dict):
            data[key] = {**indicator, "input_quality": compact(indicator["input_quality"])}
    return {**report, "data": data}


def project_tw_workspace_research(full: dict[str, Any]) -> dict[str, Any]:
    report = project_dashboard_technical_report(full["technical"])
    data = report["data"]
    basis = next((key for key in ("daily_indicator", "indicator", "daily_background")
                  if isinstance(data.get(key), dict)), None)
    indicator = data[basis] if basis else {}
    result = TaiwanWorkspaceResearchRead.model_validate({
        **full, "version": "omi.tw_stock_research.workspace.v1", "projection": "workspace",
        "technical": report,
        "technical_summary": {
            "basis": basis, **{key: indicator.get(key) for key in ("time", "close", "rsi", "macd", "kd")},
            "change_pct": indicator.get("change_pct"),
        },
        "limitations": [
            *(full.get("limitations") or []),
            "Daily state semantics are grouped; per-date state and raw receipt lineage remain available with projection=full.",
            "Dated canonical day-state limitations are grouped by exact state/reason with occurrence counts and date bounds; other limitations remain verbatim. Full details are in the same input_quality.canonical_limitations field with projection=full.",
            "Group first/last dates are bounds, not a claim of continuous daily membership.",
            "In grouped family_coverage requests, trade_date_offsets_days gives the exact from/to calendar-day offsets from each member's trade_date. Dated members and adjustment-factor audits are available with projection=full.",
            "The indicator summary retains its own time and close; it is not the current intraday price.",
            "Indicator change_pct shares that indicator's basis; contextual change_pct remains in technical.data.",
            "Projection reduces transport size, not report computation or provider latency.",
        ],
    })
    # Match FastAPI's compact, UTF-8 JSON response encoding, including nulls.
    payload = result.model_dump(mode="json")
    size = len(json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"))
    if size > WORKSPACE_RESEARCH_MAX_BYTES:
        raise TaiwanResearchProjectionTooLarge(
            f"Workspace research exceeds {WORKSPACE_RESEARCH_MAX_BYTES} UTF-8 JSON bytes; read projection=technical and revision-pinned detail pages."
        )
    return payload
