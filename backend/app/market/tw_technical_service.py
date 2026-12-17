"""Single Backend owner for Taiwan technical series."""

from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime, timedelta
from enum import Enum
from hashlib import sha256
import json
from bisect import bisect_left
from math import isfinite
from typing import Any, Literal

from pydantic import Field, model_validator

from app.market.exchange_calendar_cache import exchange_calendar_read_scope

from app.market.technical_evidence import (
    ADVANCED_ALGORITHM_VERSION,
    INDICATOR_ALGORITHM_VERSION,
    SWING_LOOKBACK,
    build_anchored_vwap,
    build_breakout_evidence,
    build_divergence_evidence,
    build_fibonacci_evidence,
    build_relative_strength,
    build_swing_evidence,
    build_volume_profile,
    calculate_canonical_indicator_points,
    classify_latest_period,
    indicator_method_catalog,
)
from app.market.technical_parameters import (
    TechnicalAnalysisParameters,
    build_taiwan_technical_parameter_contract,
    get_technical_analysis_parameters,
)
from app.market.tw_bar_contracts import TaiwanBarSeriesRead, TaiwanDerivedBucketCoverage
from app.market.tw_bar_service import analysis_basis_for_window, reuse_taiwan_technical_calculation
from app.market.trading_calendar import TAIWAN_TZ
from app.market.taiwan_rules import TAIWAN_DAILY_REGULAR_SCOPE
from app.market_data.contracts import (
    AuthorityClass,
    BarFinalization,
    CanonicalModel,
    InstrumentKey,
)


INPUT_QUALITY_VERSION = "tw.technical.input_quality.v8"


class TaiwanTechnicalStatus(str, Enum):
    AVAILABLE = "available"
    PARTIAL = "partial"
    WARMING_UP = "warming_up"
    MISSING = "missing"
    UNAVAILABLE = "unavailable"


class BarSeriesRevisionConflict(ValueError):
    def __init__(self, *, expected: str, current: str) -> None:
        super().__init__("BAR_SERIES_REVISION_CONFLICT")
        self.expected = expected
        self.current = current


class BarSnapshotRevisionConflict(ValueError):
    def __init__(self, *, expected: str, current: str) -> None:
        super().__init__("BAR_SNAPSHOT_REVISION_CONFLICT")
        self.expected = expected
        self.current = current


class TaiwanTechnicalCurrentPartial(CanonicalModel):
    contract_version: str = "tw.technical.current_partial.v1"
    state: Literal["current_partial"] = "current_partial"
    bar_time: datetime
    point: dict[str, Any]
    decision_usable: Literal[False] = False
    price_based_observation_usable: bool
    volume_based_observation_usable: Literal[False] = False
    indicator_applicability: dict[str, str]
    observation_revision: str = Field(min_length=64, max_length=64)
    limitations: tuple[str, ...] = ()


class TaiwanTechnicalInputScope(CanonicalModel):
    from_time: str | None = None
    to_time: str | None = None
    bar_count: int = Field(default=0, ge=0)


class TaiwanTechnicalMethodAvailability(CanonicalModel):
    result_scope: Literal["latest_completed"] = "latest_completed"
    numeric_status: Literal["available", "warming_up", "unavailable"]
    dependency: Literal["rolling_window", "full_seed"]
    requires_price_basis: bool
    input_scope: TaiwanTechnicalInputScope
    required_bars: int = Field(default=1, ge=1)
    required_fields: tuple[str, ...] = ()
    seed_policy: str | None = None
    analysis_basis_revision: str | None = None
    research_usable: bool
    reason_codes: tuple[str, ...] = ()


class TaiwanTechnicalAvailability(CanonicalModel):
    contract_version: str = "tw.technical.availability.v1"
    numeric_status: Literal["available", "partial", "warming_up", "unavailable"]
    requested_price_view: Literal["raw", "analysis"]
    effective_price_basis: str
    basis_status: Literal["ready", "unresolved", "not_requested"]
    # Scopes describe existing inputs; they never shorten the calculation seed.
    scopes: dict[str, TaiwanTechnicalInputScope]
    methods: dict[str, TaiwanTechnicalMethodAvailability]
    daily_quantity_gap: dict[str, date] | None = None
    messages: tuple[str, ...] = ()


class TaiwanTechnicalSeriesRead(CanonicalModel):
    contract_version: str = "tw.technical.series.v2"
    instrument: InstrumentKey
    interval: str
    bar_series_fingerprint: str = Field(min_length=64, max_length=64)
    bar_lineage_digest: str = Field(min_length=64, max_length=64)
    bar_state_digest: str = Field(min_length=64, max_length=64)
    bar_series_revision: str = Field(min_length=64, max_length=64)
    bar_snapshot_revision: str | None = Field(
        default=None,
        min_length=64,
        max_length=64,
    )
    calculation_bar_count: int = Field(ge=0, le=5000)
    decision_bar_count: int = Field(ge=0, le=5000)
    response_point_count: int = Field(ge=0, le=5000)
    algorithm_version: str
    parameter_contract: dict[str, Any]
    status: TaiwanTechnicalStatus
    warmup: dict[str, dict[str, Any]] = Field(default_factory=dict)
    input_quality: dict[str, Any] = Field(default_factory=dict)
    availability: TaiwanTechnicalAvailability | None = None
    decision_usable: bool = False
    points: tuple[dict[str, Any], ...] = ()
    current_partial: TaiwanTechnicalCurrentPartial | None = None
    structures: dict[str, Any] = Field(default_factory=dict)
    signals: dict[str, Any] = Field(default_factory=dict)
    relative: dict[str, Any] = Field(default_factory=dict)
    technical_revision: str = Field(min_length=64, max_length=64)
    limitations: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _require_points_for_available(self) -> TaiwanTechnicalSeriesRead:
        if self.status is TaiwanTechnicalStatus.AVAILABLE and not self.points:
            raise ValueError("available technical series requires points")
        if self.response_point_count != len(self.points):
            raise ValueError("response_point_count must match points")
        if self.response_point_count > self.calculation_bar_count:
            raise ValueError("technical response cannot exceed calculation window")
        if self.decision_bar_count > self.calculation_bar_count:
            raise ValueError("technical decision window cannot exceed calculation window")
        return self


def _technical_revision(
    *,
    bar_revision: str,
    parameter_contract: dict[str, Any],
    allow_early_regular: bool = False,
) -> str:
    payload = json.dumps(
        {
            "contract_version": "tw.technical.revision.v1",
            "bar_series_revision": bar_revision,
            "algorithm_version": INDICATOR_ALGORITHM_VERSION,
            "input_quality_version": INPUT_QUALITY_VERSION,
            "parameter_contract": parameter_contract,
            "allow_early_regular": allow_early_regular,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256(payload).hexdigest()


def _bar_subset_revision(
    series: TaiwanBarSeriesRead,
    *,
    stop: int,
) -> str:
    payload = json.dumps(
        {
            "contract_version": "tw.technical.bar_subset_revision.v1",
            "instrument": series.instrument.model_dump(mode="json"),
            "interval": series.requested_interval,
            **({"analysis_basis_revision": series.analysis_basis["revision"]} if series.analysis_basis else {}),
            "expected_sessions": [day.isoformat() for day in series.expected_sessions],
            "day_states": [item.model_dump(mode="json") for item in series.day_states],
            "bars": [
                bar.model_dump(mode="json") for bar in series.bars[:stop]
            ],
            "bar_states": [
                state.model_dump(mode="json") for state in series.bar_states[:stop]
            ],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256(payload).hexdigest()


def _calculation_eligible(state, *, allow_early_regular: bool = False) -> bool:
    return state.technical_eligible or (allow_early_regular and state.research_eligible)


def _terminal_current_partial_index(series: TaiwanBarSeriesRead, *, allow_early_regular: bool = False) -> int | None:
    ineligible = [
        index
        for index, state in enumerate(series.bar_states)
        if not _calculation_eligible(state, allow_early_regular=allow_early_regular)
    ]
    if not ineligible:
        return None
    if ineligible != [len(series.bar_states) - 1]:
        if series.base_interval != "1d":
            return -1
        if ineligible[-1] != len(series.bar_states) - 1:
            return None
        # Classify the last observation independently of any earlier ineligible
        # bar. Earlier breaks are handled by the method's rolling/seed policy.
        last = _terminal_current_partial_index(series.model_copy(update={
            "bars": series.bars[-1:], "bar_states": series.bar_states[-1:]}),
            allow_early_regular=allow_early_regular)
        return len(series.bar_states) - 1 if last == 0 else -1
    state = series.bar_states[-1]
    bar = series.bars[-1]
    if series.requested_interval == "1m" and state.persisted and state.source_interval == "1m":
        at = series.history.requested_to
        if (bar.finalization is BarFinalization.PROVISIONAL and bar.start_at <= at < bar.end_at
                and state.gap_reason is None and any(item.market_semantics_usable and item.current_session
                    and item.trade_date == bar.start_at.astimezone(TAIWAN_TZ).date() for item in series.session_resolution)):
            return len(series.bars) - 1
    if series.derived and series.base_interval == "1m" and series.requested_interval.endswith(("m", "h")):
        coverage = next((item for item in series.bucket_coverage if item.bucket_start == bar.start_at), None)
        manifest = next((item for item in series.session_resolution
                         if item.trade_date == bar.start_at.astimezone(TAIWAN_TZ).date()), None)
        if (bar.finalization is BarFinalization.PROVISIONAL
            and bar.start_at <= series.history.requested_to < bar.end_at
            and state.finalization is BarFinalization.PROVISIONAL
            and state.authority is AuthorityClass.DERIVED and not state.persisted and not state.official
            and state.source_interval == "1m" and state.missing_evidence_count == 0
            and state.gap_reason is None and isinstance(coverage, TaiwanDerivedBucketCoverage)
            and coverage.missing_evidence_count == 0 and coverage.component_count > 0
            and manifest is not None and manifest.market_semantics_usable):
            return len(series.bars) - 1
        return -1
    if series.requested_interval != "1d":
        return -1
    # The released regular-session RWD row supersedes the minute-derived
    # observation while the full-session daily release is still outstanding.
    if (state.research_eligible and state.official and state.persisted and state.source_interval == "1d"
            and state.release_status.value == "pending_release" and state.authority is AuthorityClass.EXCHANGE
            and state.finalization is bar.finalization is BarFinalization.FINAL
            and bar.derivation_kind == TAIWAN_DAILY_REGULAR_SCOPE and "OFFICIAL_FINAL_PENDING" in bar.limitations
            and bar.lineage.raw_receipt_id and bar.end_at <= series.history.requested_to):
        return len(series.bars) - 1
    # A complete regular session can close before the official daily release.
    # The derived close remains an observation, outside the completed seed.
    closed_session = (
        bar.finalization is BarFinalization.FINAL and bar.end_at <= series.history.requested_to
        and bar.lineage.source == "tw.current_session.daily_projection"
        and state.missing_evidence_count == 0 and state.gap_reason is None
    )
    if not (
        (bar.finalization is BarFinalization.PROVISIONAL or closed_session)
        and state.finalization is bar.finalization
        and state.authority is AuthorityClass.DERIVED
        and not state.official
        and not state.persisted
        and state.release_status.value == "pending_release"
        and state.source_interval == "1m"
    ):
        return -1
    return len(series.bars) - 1


_VOLUME_BASED_INDICATORS = frozenset(
    {"volume_ma", "pvo", "mfi", "cmf", "vwap", "obv"}
)


def _current_partial_observation(
    *,
    point: dict[str, Any],
    bar_time: Any,
    observation_revision: str,
    parameters: TechnicalAnalysisParameters,
    method_ids: frozenset[str] | None = None,
    incomplete_range: bool = False,
) -> TaiwanTechnicalCurrentPartial:
    sanitized = dict(point)
    for key in _VOLUME_BASED_INDICATORS:
        if key in sanitized:
            sanitized[key] = None
    for key in ("breakout", "divergence"):
        if key in sanitized:
            sanitized[key] = None
    sanitized.update(
        {
            "decision_usable": False,
            "price_based_observation_usable": True,
            "volume_based_observation_usable": False,
            "technical_state": "current_partial",
        }
    )
    applicability = {
        name: (
            "not_applicable_missing_final_volume"
            if name in _VOLUME_BASED_INDICATORS
            else "provisional_observation"
        )
        for name in indicator_method_catalog(parameters).keys()
        if method_ids is None or name in method_ids
    }
    if incomplete_range:
        for name, method in indicator_method_catalog(parameters).items():
            if name in applicability and name not in {"ma", "rsi", "ema_macd", "roc"}:
                for key in method["output_fields"]:
                    if key in sanitized:
                        sanitized[key] = None
                if name not in _VOLUME_BASED_INDICATORS:
                    applicability[name] = "not_applicable_missing_session_range"
    return TaiwanTechnicalCurrentPartial(
        bar_time=bar_time,
        point=sanitized,
        price_based_observation_usable=True,
        indicator_applicability=applicability,
        observation_revision=observation_revision,
        limitations=(
            "TW_CURRENT_PARTIAL_NOT_DECISION_USABLE",
            "TW_CURRENT_PARTIAL_VOLUME_INDICATORS_NOT_APPLICABLE",
            *(("TW_CURRENT_PARTIAL_RANGE_INCOMPLETE",) if incomplete_range else ()),
        ),
    )


def _bar_points(series: TaiwanBarSeriesRead) -> list[dict[str, Any]]:
    return [
        {
            "time": bar.start_at,
            "open": float(bar.open_price),
            "high": float(bar.high_price),
            "low": float(bar.low_price),
            "close": float(bar.close_price),
            "price_basis": (series.analysis_basis or {}).get("price_basis", "raw_unadjusted"),
            "volume": (
                float(bar.volume.value) if bar.volume is not None else None
            ),
            "volume_unit": bar.volume.unit.value if bar.volume is not None else None,
            "trade_value": (
                float(bar.turnover_value)
                if bar.turnover_value is not None
                else None
            ),
            "transaction_count": bar.trade_count,
            "finalization": bar.finalization.value,
        }
        for bar in series.bars
    ]


def _warmup(
    parameters: TechnicalAnalysisParameters,
    *,
    available_bars: int,
    interval: str,
    method_ids: frozenset[str] | None = None,
) -> dict[str, dict[str, Any]]:
    output = {
        key: {
            "required_bars": int(item.get("warmup_bars") or 1),
            "available_bars": available_bars,
            "status": (
                "ready"
                if available_bars >= int(item.get("warmup_bars") or 1)
                else "warming_up"
            ),
        }
        for key, item in indicator_method_catalog(parameters).items()
        if method_ids is None or key in method_ids
    }
    if interval in {"1d", "1w", "1mo"} and "vwap" in output:
        output["vwap"] = {
            **output["vwap"],
            "status": "unavailable",
            "reason": "session_vwap_not_applicable_to_completed_period_bars",
        }
    return output


def _qualified_indicator_points(points, states, *, parameters, interval, method_ids,
                                allow_early_regular, include_forming=False):
    """A non-final daily input breaks a seed. Rolling methods can warm up again."""
    from itertools import groupby

    options = {"parameters": parameters, "interval": interval}
    eligible = [_calculation_eligible(s, allow_early_regular=allow_early_regular) for s in states]
    if include_forming and eligible:
        eligible[-1] = True
    if all(eligible):
        return calculate_canonical_indicator_points(points, method_ids=method_ids, **options)
    catalog = indicator_method_catalog(parameters)
    rolling = frozenset(name for name, method in catalog.items()
                        if method["input_dependency"] == "rolling_window"
                        and (method_ids is None or name in method_ids))
    calculated = []
    for valid, indices in groupby(range(len(points)), key=eligible.__getitem__):
        start = len(calculated)
        stop = start + sum(1 for _ in indices)
        if valid:
            calculated.extend(calculate_canonical_indicator_points(points[start:stop],
                method_ids=method_ids if start == 0 else rolling, **options))
        else:
            calculated.extend({"time": row["time"], "close": None, "volume": None}
                              for row in points[start:stop])
    return calculated


def _input_quality(
    bars: TaiwanBarSeriesRead,
    *,
    decision_bar_count: int,
    warmup: dict[str, dict[str, Any]],
    eligible: bool,
    allow_early_regular: bool = False,
    include_details: bool = True,
    intraday_gaps: tuple = (),
) -> dict[str, Any]:
    """Qualify recent completed inputs; report wider history separately."""
    required = max(
        (item["required_bars"] for item in warmup.values()
         if item["status"] != "unavailable"),
        default=1,
    )
    reasons: list[str] = []
    if decision_bar_count < required:
        reasons.append("TW_TECHNICAL_INSUFFICIENT_BARS")
    if not eligible:
        reasons.append("TW_TECHNICAL_BAR_STATE_NOT_ELIGIBLE")
    completed = bars.bars[:decision_bar_count]
    window_start = max(0, decision_bar_count - required)
    window = completed[window_start:]
    window_states = bars.bar_states[window_start:decision_bar_count]
    interval = bars.requested_interval
    expected_session_dates = frozenset(bars.expected_sessions)
    unknown_dates = frozenset(item.trade_date for item in bars.day_states if item.market_open is None)

    def unknown_count(items):
        if not items:
            return 0
        first = items[0].start_at.astimezone(TAIWAN_TZ).date()
        last = items[-1].end_at.astimezone(TAIWAN_TZ).date()
        # Midnight is an exclusive bound; daily bars may also end at 13:30.
        if items[-1].end_at.astimezone(TAIWAN_TZ).time() == datetime.min.time():
            last -= timedelta(days=1)
        return sum(first <= day <= last for day in unknown_dates)

    history_unknown = unknown_count(completed) if completed else len(unknown_dates)
    window_unknown = unknown_count(window)
    if window_unknown:
        reasons.append("TW_TECHNICAL_CALENDAR_COVERAGE_UNKNOWN")

    def continuity(items):
        missing = 0
        ordered = True
        for previous, current in zip(items, items[1:]):
            if current.start_at <= previous.start_at:
                ordered = False
                continue
            if interval not in {"1d", "1w", "1mo"}:
                continue
            cursor = previous.start_at.astimezone(TAIWAN_TZ).date()
            end = current.start_at.astimezone(TAIWAN_TZ).date()
            if interval == "1w":
                cursor += timedelta(days=7 - cursor.weekday())
                end -= timedelta(days=end.weekday())
            elif interval == "1mo":
                cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
                end = end.replace(day=1)
            else:
                cursor += timedelta(days=1)
            while cursor < end:
                missing += int(cursor in expected_session_dates)
                cursor += timedelta(days=1)
        return missing, ordered

    if interval in {"1d", "1w", "1mo"} and not bars.expected_sessions:
        reasons.append("TW_TECHNICAL_EXPECTED_SESSIONS_UNKNOWN")
    history_missing, history_ordered = continuity(completed)
    if (not completed or interval == "1d") and bars.history.confirmed_missing_session_count is not None:
        # A full-seed method also depends on the confirmed sessions preceding
        # the first selectable bar in the requested history.
        history_missing = max(history_missing, bars.history.confirmed_missing_session_count)
    if interval == "1d" and bars.history.calendar_unknown_day_count is not None:
        history_unknown = max(history_unknown, bars.history.calendar_unknown_day_count)
    window_missing, window_ordered = continuity(window)
    component_known = True
    if interval in {"1w", "1mo"}:
        history_missing += sum(
            state.component_missing_trading_day_count or 0
            for state in bars.bar_states[:decision_bar_count]
        )
        component_known = all(
            state.component_missing_trading_day_count is not None
            for state in window_states
        )
        window_missing += sum(
            state.component_missing_trading_day_count or 0 for state in window_states
        )
        if not component_known:
            reasons.append("TW_TECHNICAL_COMPONENT_COVERAGE_UNKNOWN")
    if window_missing:
        reasons.append("TW_TECHNICAL_DECISION_WINDOW_GAP")
    if not window_ordered:
        reasons.append("TW_TECHNICAL_BAR_ORDER_INVALID")
    window_eligible = len(window_states) == len(window) and all(
        _calculation_eligible(state, allow_early_regular=allow_early_regular) for state in window_states
    )
    window_gap_count = (bisect_left(intraday_gaps, window[-1].end_at) -
                        bisect_left(intraday_gaps, window[0].start_at)) if window else 0
    if window_gap_count:
        reasons.append("TW_TECHNICAL_DECISION_WINDOW_GAP")
    if not window_eligible:
        reasons.append("TW_TECHNICAL_BAR_STATE_NOT_ELIGIBLE")
    # Retain series-wide coverage separately from each method's dependency window.
    history_warnings = []
    if history_unknown:
        history_warnings.append("TW_TECHNICAL_HISTORY_CALENDAR_COVERAGE_UNKNOWN")
    if not bars.history.requested_coverage_satisfied:
        history_warnings.append("TW_TECHNICAL_HISTORY_INCOMPLETE")
    if history_missing > window_missing:
        history_warnings.append("TW_TECHNICAL_HISTORY_GAP_OUTSIDE_DECISION_WINDOW")
    if not history_ordered:
        history_warnings.append("TW_TECHNICAL_HISTORY_ORDER_INVALID")
    if interval in {"1w", "1mo"} and any(
        state.component_missing_trading_day_count is None
        for state in bars.bar_states[:decision_bar_count]
    ):
        history_warnings.append("TW_TECHNICAL_HISTORY_COMPONENT_COVERAGE_UNKNOWN")
    research_usable = not reasons
    if any(not state.technical_eligible for state in window_states) and research_usable:
        reasons.append("OFFICIAL_FINAL_PENDING")
    return {
        "contract_version": INPUT_QUALITY_VERSION,
        "research_usable": research_usable,
        "canonical_limitations": list(bars.limitations),
        "day_states": [item.model_dump(mode="json") for item in bars.day_states] if include_details else [],
        "day_state_blockers": [{"trade_date": item.trade_date.isoformat(), "state": item.state.value,
                                "reasons": list(item.blockers)} for item in bars.day_states if item.blockers] if include_details else [],
        "status": "partial" if reasons else "ready",
        "decision_usable": not reasons,
        "required_bars": required,
        "available_bars": decision_bar_count,
        "missing_trading_day_count": history_missing,
        "decision_window": {
            "required_bars": required,
            "available_bars": len(window),
            "from_time": window[0].start_at.isoformat() if window else None,
            "to_time": window[-1].end_at.isoformat() if window else None,
            "continuous": window_ordered and not window_missing and not window_gap_count and component_known and not window_unknown,
            "missing_intraday_bucket_count": window_gap_count,
            "calendar_unknown_day_count": window_unknown,
            "missing_trading_day_count": window_missing,
            "eligible": window_eligible and eligible,
        },
        "history_coverage": {
            "missing_intraday_bucket_count": len(intraday_gaps),
            "calendar_unknown_day_count": history_unknown,
            "calendar_unknown_years": sorted({day.year for day in unknown_dates}),
            "calendar_unknown_from": min(unknown_dates).isoformat() if unknown_dates else None,
            "calendar_unknown_to": max(unknown_dates).isoformat() if unknown_dates else None,
            "requested_complete": bars.history.requested_coverage_satisfied,
            "missing_trading_day_count": history_missing,
            "status": "partial" if history_warnings or history_missing else "ready",
            "reason_codes": history_warnings,
        },
        "warnings": history_warnings,
        "reason_codes": list(dict.fromkeys(reasons)),
    }


def qualify_technical_window(bars: TaiwanBarSeriesRead, *, fields: tuple[str, ...],
                             first: date | None, allow_early_regular: bool = False) -> dict[str, Any]:
    """Apply the canonical calendar/state checks to an advanced method's declared input."""
    inputs = [bar for bar in bars.bars if first and bar.start_at.astimezone(TAIWAN_TZ).date() >= first]
    quality = _input_quality(bars, decision_bar_count=len(bars.bars),
        warmup={"structure": {"required_bars": max(1, len(inputs)), "status": "ready"}},
        eligible=bool(inputs), allow_early_regular=allow_early_regular, include_details=False)
    reasons = [reason for reason in quality["reason_codes"] if reason != "OFFICIAL_FINAL_PENDING"]
    if "volume" in fields and any(bar.volume is None for bar in inputs):
        reasons.append("TW_TECHNICAL_WINDOW_VOLUME_MISSING")
    return {"required_fields": list(fields),
            "input_scope": {"from_time": inputs[0].start_at.isoformat() if inputs else None,
                            "to_time": inputs[-1].end_at.isoformat() if inputs else None, "bar_count": len(inputs)},
            "reason_codes": reasons}


def _availability(
    bars: TaiwanBarSeriesRead, *, points, response_points, decision_bar_count: int,
    parameters: TechnicalAnalysisParameters, warmup, allow_early_regular: bool, intraday_gaps: tuple = (),
) -> TaiwanTechnicalAvailability:
    """Describe exact numeric inputs without recomputing or changing their seed."""
    completed = bars.bars[:decision_bar_count]
    latest = points[decision_bar_count - 1] if points and decision_bar_count else {}
    basis = bars.analysis_basis

    def scope(items):
        return TaiwanTechnicalInputScope(
            from_time=items[0].start_at.isoformat() if items else None,
            to_time=items[-1].end_at.isoformat() if items else None, bar_count=len(items))

    def numeric(value):
        if isinstance(value, dict):
            return bool(value) and all(numeric(item) for item in value.values())
        return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)

    methods = {}
    quantity_gaps = {}
    catalog = indicator_method_catalog(parameters)
    for name, warm in warmup.items():
        method = catalog[name]
        requirement = {"required_bars": warm["required_bars"], "required_fields": tuple(method["required_fields"]),
            "seed_policy": method["input_dependency"], "analysis_basis_revision": None}
        if name == "vwap" and warm["status"] == "unavailable":
            methods[name] = TaiwanTechnicalMethodAvailability(
                numeric_status="unavailable", dependency=method["input_dependency"],
                requires_price_basis=method["requires_price_basis"], input_scope=scope(()),
                research_usable=False, reason_codes=("TW_VWAP_NOT_APPLICABLE_FOR_INTERVAL",), **requirement)
            continue
        available = all(numeric(latest.get(field)) for field in method["output_fields"])
        if name == "squeeze":
            value = latest.get("squeeze") or {}
            available = (value.get("state") in {"on", "off", "neutral"}
                         and isinstance(value.get("released"), bool)
                         and all(numeric(value.get(key)) for key in (
                             "momentum", "momentum_change", "bb_upper", "bb_lower", "kc_upper", "kc_lower")))
        numeric_status = ("unavailable" if warm["status"] == "unavailable" else
                          "available" if available else
                          "warming_up" if warm["status"] == "warming_up" else "unavailable")
        quality = _input_quality(bars, decision_bar_count=decision_bar_count,
            warmup={name: warm}, eligible=bool(points), allow_early_regular=allow_early_regular,
            include_details=False, intraday_gaps=intraday_gaps)
        reasons = list(quality["reason_codes"])
        if name == "cmf" and len(completed) >= parameters.cmf_period:
            volumes = [bar.volume.value if bar.volume is not None else None
                       for bar in completed[-parameters.cmf_period:]]
            if any(value is None for value in volumes):
                reasons.append("TW_CMF_VOLUME_MISSING")
            elif all(value == 0 for value in volumes):
                reasons.append("TW_CMF_ZERO_TOTAL_VOLUME")
        full_seed = method["input_dependency"] == "full_seed"
        inputs = completed if full_seed else completed[-warm["required_bars"]:]
        if name in {"pvo", "obv", "volume_ma", "mfi"} and any(bar.volume is None for bar in inputs):
            reasons.append("TW_TECHNICAL_SEED_VOLUME_MISSING" if full_seed else "TW_TECHNICAL_WINDOW_VOLUME_MISSING")
        if bars.requested_interval in {"1d", "1w", "1mo"} and any(reason in reasons for reason in (
                "TW_TECHNICAL_SEED_VOLUME_MISSING", "TW_TECHNICAL_WINDOW_VOLUME_MISSING", "TW_CMF_VOLUME_MISSING")):
            for bar in inputs:
                if bar.volume is None:
                    quantity_gaps[bar.start_at.astimezone(TAIWAN_TZ).date()] = bar.end_at.astimezone(TAIWAN_TZ).date()
        if (name == "williams_r" and not available and len(inputs) >= warm["required_bars"]
                and max(bar.high_price for bar in inputs) == min(bar.low_price for bar in inputs)):
            reasons.append("TW_WILLIAMS_R_ZERO_PRICE_RANGE")
        gap_count = len(intraday_gaps)
        if name == "vwap" and completed and bars.base_interval == "1m":
            session_day = completed[-1].start_at.astimezone(TAIWAN_TZ).date()
            inputs = tuple(bar for bar in completed if bar.start_at.astimezone(TAIWAN_TZ).date() == session_day)
            gap_count = sum(stamp.astimezone(TAIWAN_TZ).date() == session_day for stamp in intraday_gaps)
            if any(bar.volume is None for bar in inputs):
                reasons.append("TW_VWAP_SESSION_VOLUME_MISSING")
        if full_seed:
            historical = quality["history_coverage"]
            if historical["calendar_unknown_day_count"] or "TW_TECHNICAL_HISTORY_COMPONENT_COVERAGE_UNKNOWN" in historical["reason_codes"]:
                reasons.append("TW_TECHNICAL_SEED_COVERAGE_UNKNOWN")
            if historical["missing_trading_day_count"] or gap_count:
                reasons.append("TW_TECHNICAL_SEED_GAP")
            if "TW_TECHNICAL_HISTORY_ORDER_INVALID" in historical["reason_codes"]:
                reasons.append("TW_TECHNICAL_BAR_ORDER_INVALID")
            if any(not _calculation_eligible(state, allow_early_regular=allow_early_regular)
                   for state in bars.bar_states[:decision_bar_count]):
                reasons.append("TW_TECHNICAL_BAR_STATE_NOT_ELIGIBLE")
        if numeric_status != "available":
            reasons.append("TW_TECHNICAL_SELECTED_VALUE_UNAVAILABLE")
        if method["requires_price_basis"] and basis is not None:
            first = inputs[0].start_at.astimezone(TAIWAN_TZ).date() if inputs else None
            method_basis = analysis_basis_for_window(basis, first)
            requirement["analysis_basis_revision"] = method_basis.get("revision")
            if method_basis.get("status") != "ready":
                reasons.append("TW_ANALYSIS_PRICE_BASIS_UNRESOLVED")
        methods[name] = TaiwanTechnicalMethodAvailability(
            numeric_status=numeric_status, dependency=method["input_dependency"],
            requires_price_basis=method["requires_price_basis"],
            input_scope=scope(inputs),
            research_usable=not [reason for reason in reasons if reason != "OFFICIAL_FINAL_PENDING"],
            reason_codes=tuple(dict.fromkeys(reasons)), **requirement)
    applicable = [method for name, method in methods.items() if warmup[name]["status"] != "unavailable"]
    statuses = {method.numeric_status for method in applicable}
    numeric_status = ("available" if statuses == {"available"} else "partial" if "available" in statuses
                      else "warming_up" if "warming_up" in statuses else "unavailable")
    display = TaiwanTechnicalInputScope(
        from_time=str(response_points[0]["time"]) if response_points else None,
        to_time=str(response_points[-1]["time"]) if response_points else None,
        bar_count=len(response_points))
    required = max((warm["required_bars"] for warm in warmup.values() if warm["status"] != "unavailable"), default=1)
    return TaiwanTechnicalAvailability(
        daily_quantity_gap=({"from_date": min(quantity_gaps), "to_date": max(quantity_gaps.values()),
                             "latest_period_from": max(quantity_gaps)} if quantity_gaps else None),
        numeric_status=numeric_status, requested_price_view="analysis" if basis is not None else "raw",
        effective_price_basis=str(basis.get("price_basis", "unknown")) if basis is not None else "raw_unadjusted",
        basis_status="not_requested" if basis is None else "ready" if basis.get("status") == "ready" else "unresolved",
        scopes={"display": display, "calculation": scope(bars.bars), "decision": scope(completed[-required:]),
                "corporate_action": TaiwanTechnicalInputScope(
                    from_time=basis.get("required_from") or (completed[0].start_at.date().isoformat() if completed else None),
                    to_time=basis.get("required_to") or basis.get("anchor_trade_date"),
                    bar_count=len(completed)) if basis is not None else TaiwanTechnicalInputScope()},
        methods=methods)


def build_taiwan_technical_capability_contract() -> dict[str, Any]:
    parameters = get_technical_analysis_parameters()
    available = (
        "ma",
        "volume_ma",
        "ema",
        "macd",
        "rsi",
        "kd",
        "pvo",
        "atr",
        "adx",
        "dmi",
        "roc",
        "mfi",
        "cmf",
        "cci",
        "keltner",
        "supertrend",
        "williams_r",
        "squeeze",
        "vwap",
        "obv",
        "donchian",
        "bollinger",
        "support_resistance",
        "change",
    )
    available_advanced = (
        "swings",
        "fibonacci",
        "breakout",
        "volume_profile",
        "anchored_vwap",
        "divergence",
        "relative_strength",
    )
    pending = (
        "wma",
        "hma",
        "vwma",
        "psar",
        "ichimoku",
        "ad",
        "pvt",
        "pivot_points",
        "gap",
        "candlestick_patterns",
        "beta",
        "correlation",
    )
    return {
        "contract_version": "tw.technical.capabilities.v1",
        "algorithm_version": INDICATOR_ALGORITHM_VERSION,
        "calculation_owner": "TaiwanTechnicalService",
        "parameter_contract": build_taiwan_technical_parameter_contract(
            parameters=parameters
        ),
        "indicators": {
            **{name: {"status": "available"} for name in available},
            "vwap": {
                "status": "available",
                "applicable_intervals": ["1m", "5m", "15m", "30m", "1h", "4h"],
                "non_applicable_intervals": ["1d", "1w", "1mo"],
            },
            **{name: {"status": "available"} for name in available_advanced},
            **{name: {"status": "pending"} for name in pending},
        },
        "frontend_fallback_allowed": False,
    }


class TaiwanTechnicalService:
    """Calculate from one exact resolved Bar object; never read DB/provider."""

    def daily_overlay_observation(
        self, seed: TaiwanBarSeriesRead, overlay: TaiwanBarSeriesRead, *,
        session_date: date, parameters: TechnicalAnalysisParameters, method_ids: frozenset[str] | None,
    ) -> TaiwanTechnicalCurrentPartial | None:
        """Apply a resolved, provisional session bar to the already qualified daily seed."""
        if (seed.instrument != overlay.instrument or seed.requested_interval != "1d"
                or overlay.requested_interval != "1d" or len(overlay.bars) != 1
                or _terminal_current_partial_index(overlay) != 0
                or any(not state.technical_eligible for state in seed.bar_states)):
            return None
        bar = overlay.bars[0]
        if (bar.start_at.astimezone(TAIWAN_TZ).date() != session_date
                or (seed.bars and seed.bars[-1].start_at >= bar.start_at)):
            return None
        points = calculate_canonical_indicator_points(
            [*_bar_points(seed), *_bar_points(overlay)], parameters=parameters,
            interval="1d", method_ids=method_ids,
        )
        revision = sha256(f"{seed.identity.series_revision}:{overlay.identity.series_revision}".encode()).hexdigest()
        return _current_partial_observation(
            point=points[-1], bar_time=bar.start_at, observation_revision=revision,
            parameters=parameters, method_ids=method_ids, incomplete_range=bool(overlay.bar_states[0].gap_reason),
        )

    def session_average(self, bars: TaiwanBarSeriesRead) -> dict[str, Any]:
        """Fixed-basis session estimate, reusing canonical indicator math.

        Explicit zero-volume bars have no weight. Missing volume or an
        ineligible bar cannot silently restart a session-wide average.
        """
        if bars.requested_interval != "1m" or not bars.bars:
            return {"vwap": None}
        if any(not state.technical_eligible for state in bars.bar_states):
            return {"vwap": None}
        raw = _bar_points(bars)
        if any(point["volume"] is None or point["volume"] < 0 for point in raw):
            return {"vwap": None}
        weighted = [point for point in raw if point["volume"] > 0]
        if not weighted:
            return {"vwap": None}
        points = calculate_canonical_indicator_points(
            weighted, parameters=get_technical_analysis_parameters(), interval="1m",
        )
        return {"vwap": points[-1].get("vwap"), "time": bars.bars[-1].end_at.isoformat()}

    @exchange_calendar_read_scope()
    def calculate(
        self, bars: TaiwanBarSeriesRead, *, parameters: TechnicalAnalysisParameters | None = None,
        expected_series_revision: str | None = None, expected_snapshot_revision: str | None = None,
        response_limit: int | None = None, allow_early_regular: bool = False,
        method_ids: frozenset[str] | None = None,
        strict_method_selection: bool = True,
        include_day_state_details: bool = True,
    ) -> TaiwanTechnicalSeriesRead:
        if expected_series_revision is not None and expected_snapshot_revision is not None:
            raise ValueError("expected_series_revision and expected_snapshot_revision are mutually exclusive")
        if expected_series_revision is not None and expected_series_revision != bars.identity.series_revision:
            raise BarSeriesRevisionConflict(expected=expected_series_revision, current=bars.identity.series_revision)
        snapshot_revision = bars.current_session_coverage.snapshot_revision if bars.current_session_coverage is not None else None
        if expected_snapshot_revision is not None:
            if snapshot_revision is None:
                raise ValueError("expected_snapshot_revision requires current-session coverage")
            if expected_snapshot_revision != snapshot_revision:
                raise BarSnapshotRevisionConflict(expected=expected_snapshot_revision, current=snapshot_revision)
        return self._calculate(bars, parameters=parameters or get_technical_analysis_parameters(),
            expected_series_revision=None, expected_snapshot_revision=None,
            response_limit=response_limit, allow_early_regular=allow_early_regular, method_ids=method_ids,
            strict_method_selection=strict_method_selection, include_day_state_details=include_day_state_details)

    @reuse_taiwan_technical_calculation
    def _calculate(
        self,
        bars: TaiwanBarSeriesRead,
        *,
        parameters: TechnicalAnalysisParameters | None = None,
        expected_series_revision: str | None = None,
        expected_snapshot_revision: str | None = None,
        response_limit: int | None = None,
        allow_early_regular: bool = False,
        method_ids: frozenset[str] | None = None,
        strict_method_selection: bool = True,
        include_day_state_details: bool = True,
    ) -> TaiwanTechnicalSeriesRead:
        if expected_series_revision is not None and expected_snapshot_revision is not None:
            raise ValueError(
                "expected_series_revision and expected_snapshot_revision are mutually exclusive"
            )
        if (
            expected_series_revision is not None
            and expected_series_revision != bars.identity.series_revision
        ):
            raise BarSeriesRevisionConflict(
                expected=expected_series_revision,
                current=bars.identity.series_revision,
            )
        snapshot_revision = (
            bars.current_session_coverage.snapshot_revision
            if bars.current_session_coverage is not None
            else None
        )
        if expected_snapshot_revision is not None:
            if snapshot_revision is None:
                raise ValueError(
                    "expected_snapshot_revision requires current-session coverage"
                )
            if expected_snapshot_revision != snapshot_revision:
                raise BarSnapshotRevisionConflict(
                    expected=expected_snapshot_revision,
                    current=snapshot_revision,
                )
        if response_limit is not None and response_limit < 1:
            raise ValueError("response_limit must be positive")
        resolved = parameters or get_technical_analysis_parameters()
        parameter_contract = {
            "schema_version": "tw.technical.parameters.v1",
            "parameter_revision": resolved.revision,
            **asdict(resolved),
            **({"method_ids": sorted(method_ids)} if method_ids is not None else {}),
            **({"selection_mode": "implicit"} if method_ids is not None and not strict_method_selection else {}),
        }
        intraday_gaps = ()
        original_bar_count = len(bars.bars)
        if bars.base_interval == "1m" and bars.requested_interval not in {"1d", "1w", "1mo"}:
            # Missing minutes and incomplete aggregates are evidence about a
            # gap, never indicator inputs. Earlier gaps cannot erase later prices.
            gaps = {item.bucket_start for item in bars.bucket_coverage if
                    (getattr(item, "missing_evidence_count", 0) or item.status.value == "missing_evidence")}
            for before, after in zip(bars.bucket_coverage, bars.bucket_coverage[1:]):
                if (before.bucket_end < after.bucket_start
                        and before.bucket_end.astimezone(TAIWAN_TZ).date() == after.bucket_start.astimezone(TAIWAN_TZ).date()):
                    gaps.add(before.bucket_end)
            qualified = []
            for i, (bar, state) in enumerate(zip(bars.bars, bars.bar_states, strict=True)):
                if state.technical_eligible:
                    qualified.append(i)
                elif (i == original_bar_count - 1 and
                      _terminal_current_partial_index(bars.model_copy(update={
                          "bars": (bar,), "bar_states": (state,)})) == 0):
                    qualified.append(i)
                else:
                    gaps.add(bar.start_at)
            # A missing opening minute has no price row. Its coverage still
            # belongs to the requested seed, including the session VWAP.
            start = bars.history.requested_from
            last_completed_end = next((bars.bars[i].end_at for i in reversed(qualified)
                                       if bars.bar_states[i].technical_eligible), None)
            intraday_gaps = tuple(sorted(t for t in gaps if last_completed_end and start <= t < last_completed_end))
            bars = bars.model_copy(update={"bars": tuple(bars.bars[i] for i in qualified),
                                           "bar_states": tuple(bars.bar_states[i] for i in qualified)})
        partial_index = _terminal_current_partial_index(bars, allow_early_regular=allow_early_regular)
        period_partial = bool(
            bars.bars and bars.requested_interval in {"1w", "1mo"}
            and classify_latest_period(
                [],
                timeframe={"1w": "weekly", "1mo": "monthly"}[bars.requested_interval],
                latest_observation_date=bars.bars[-1].end_at.astimezone(TAIWAN_TZ).date(),
                forming_component=bars.bars[-1].finalization is BarFinalization.PROVISIONAL,
            )["status"] == "current_partial"
        )
        if period_partial and all(state.technical_eligible for state in bars.bar_states[:-1]):
            partial_index = None
        decision_bar_count = (
            len(bars.bars) - 1 if period_partial else
            partial_index
            if partial_index is not None and partial_index >= 0
            else len(bars.bars)
        )
        warmup = _warmup(
            resolved,
            available_bars=decision_bar_count,
            interval=bars.requested_interval,
            method_ids=method_ids,
        )
        current_partial: TaiwanTechnicalCurrentPartial | None = None
        if not bars.bars:
            status = TaiwanTechnicalStatus.MISSING
            points: tuple[dict[str, Any], ...] = ()
            limitations = ("TW_TECHNICAL_BAR_SERIES_MISSING",)
        elif partial_index == -1:
            status = TaiwanTechnicalStatus.UNAVAILABLE
            points = ()
            limitations = (
                "TW_TECHNICAL_BAR_STATE_NOT_ELIGIBLE",
                *bars.limitations,
            )
        else:
            raw_points = _bar_points(bars)
            decision_points = raw_points if period_partial else raw_points[:decision_bar_count]
            # A forming period can carry a separate observation. It must not
            # invalidate or reseed the completed indicators before it.
            calculated = _qualified_indicator_points(
                decision_points, bars.bar_states[:len(decision_points)],
                parameters=resolved, interval=bars.requested_interval, method_ids=method_ids,
                allow_early_regular=allow_early_regular, include_forming=period_partial)
            points = tuple(
                {**point, "volume_unit": decision_points[index]["volume_unit"]}
                for index, point in enumerate(calculated)
            )
            if partial_index is not None:
                observation_calculated = _qualified_indicator_points(
                    raw_points, bars.bar_states, parameters=resolved, interval=bars.requested_interval,
                    method_ids=method_ids, allow_early_regular=allow_early_regular, include_forming=True)
                if observation_calculated:
                    current_partial = _current_partial_observation(
                        point=observation_calculated[-1],
                        bar_time=bars.bars[-1].start_at,
                        observation_revision=(
                            snapshot_revision or bars.identity.series_revision
                        ),
                        parameters=resolved,
                        method_ids=method_ids,
                        incomplete_range=bool(bars.bar_states[-1].gap_reason),
                    )
            warming = any(item["status"] == "warming_up" for item in warmup.values())
            if not points and current_partial is not None:
                status = TaiwanTechnicalStatus.PARTIAL
            elif warming:
                status = TaiwanTechnicalStatus.WARMING_UP
            elif current_partial is not None or period_partial or not bars.history.requested_coverage_satisfied:
                status = TaiwanTechnicalStatus.PARTIAL
            else:
                status = TaiwanTechnicalStatus.AVAILABLE
            limitations = (
                *bars.limitations,
                *(
                    ("TW_VWAP_NOT_APPLICABLE_FOR_INTERVAL",)
                    if bars.requested_interval in {"1d", "1w", "1mo"}
                    else ()
                ),
            )
        calculation_bar_count = len(bars.bars)
        input_quality = _input_quality(
            bars,
            decision_bar_count=decision_bar_count,
            warmup=warmup,
            eligible=bool(points) and partial_index != -1,
            allow_early_regular=allow_early_regular,
            include_details=include_day_state_details,
            intraday_gaps=intraday_gaps,
        )
        if bars.analysis_basis is not None:
            input_quality["analysis_basis"] = bars.analysis_basis
        latest = points[decision_bar_count - 1] if points and decision_bar_count else {}
        structures = {
            key: latest.get(key)
            for key in ("support_resistance", "donchian", "bollinger")
            if latest.get(key) is not None
        }
        signals = {
            key: latest.get(key)
            for key in ("signals", "crossover", "breakout", "divergence", "patterns")
            if latest.get(key) is not None
        }
        response_points = (
            points[-response_limit:]
            if response_limit is not None
            else points
        )
        availability = _availability(bars, points=points, response_points=response_points,
            decision_bar_count=decision_bar_count, parameters=resolved, warmup=warmup,
            allow_early_regular=allow_early_regular, intraday_gaps=intraday_gaps)
        selected_methods = {name: item for name, item in availability.methods.items()
                            if (method_ids is not None and strict_method_selection)
                            or warmup[name]["status"] != "unavailable"}
        method_reasons = [reason for item in selected_methods.values() for reason in item.reason_codes]
        reasons = list(dict.fromkeys((*input_quality["reason_codes"], *method_reasons)))
        research_usable = any(item.research_usable for item in selected_methods.values())
        input_quality.update(status="partial" if reasons else "ready", decision_usable=not reasons,
            research_usable=research_usable, reason_codes=reasons,
            availability=availability.model_dump(mode="json"))
        messages = []
        if availability.numeric_status in {"available", "partial"}:
            messages.append("原始價指標數值可讀。" if availability.effective_price_basis == "raw_unadjusted"
                            else "指定價格基準的指標數值可讀。")
        missing_count = input_quality["missing_trading_day_count"]
        if missing_count:
            messages.append(f"計算歷史中有 {missing_count} 個已確認交易日缺少行情。")
        unknown_count = input_quality["history_coverage"]["calendar_unknown_day_count"]
        if unknown_count:
            messages.append(f"計算歷史中有 {unknown_count} 個日期的交易日曆尚未確認；未計入已確認缺價。")
        if availability.basis_status == "unresolved":
            factor_scope = availability.scopes["corporate_action"]
            messages.append(f"{factor_scope.from_time or '指定起日'} 至 {factor_scope.to_time or '基準日'} 的還原價基準尚未確認。")
        if reasons:
            messages.append("研究訊號仍受資料資格限制。")
        availability = availability.model_copy(update={"messages": tuple(messages)})
        input_quality["availability"] = availability.model_dump(mode="json")
        unavailable_methods = sorted(name for name, item in selected_methods.items() if item.numeric_status == "unavailable")
        if unavailable_methods:
            input_quality["unavailable_methods"] = unavailable_methods
        if status is TaiwanTechnicalStatus.AVAILABLE and not input_quality["decision_usable"]:
            status = TaiwanTechnicalStatus.PARTIAL
        technical_input_revision = (
            _bar_subset_revision(bars, stop=decision_bar_count)
            if (current_partial is not None or period_partial) and not intraday_gaps
            else snapshot_revision or bars.identity.series_revision
        )
        if bars.base_interval == "1m":
            # Intraday seeds span more than today's snapshot, including
            # evidence which excludes missing or incomplete historical buckets.
            technical_input_revision = bars.identity.series_revision
        return TaiwanTechnicalSeriesRead(
            instrument=bars.instrument,
            interval=bars.requested_interval,
            bar_series_fingerprint=bars.identity.series_fingerprint,
            bar_lineage_digest=bars.identity.lineage_digest,
            bar_state_digest=bars.identity.state_digest,
            bar_series_revision=bars.identity.series_revision,
            bar_snapshot_revision=snapshot_revision,
            calculation_bar_count=calculation_bar_count,
            decision_bar_count=decision_bar_count,
            response_point_count=len(response_points),
            algorithm_version=INDICATOR_ALGORITHM_VERSION,
            parameter_contract=parameter_contract,
            status=status,
            warmup=warmup,
            input_quality=input_quality,
            availability=availability,
            decision_usable=input_quality["decision_usable"],
            points=response_points,
            current_partial=current_partial,
            structures=structures,
            signals=signals,
            relative={},
            technical_revision=_technical_revision(
                bar_revision=technical_input_revision,
                parameter_contract=parameter_contract,
                allow_early_regular=allow_early_regular,
            ),
            limitations=tuple(dict.fromkeys(limitations)),
            warnings=tuple(dict.fromkeys((*bars.warnings, *input_quality["warnings"]))),
        )

    def calculate_advanced(
        self,
        *,
        points: list[dict[str, Any]],
        canonical_points: list[dict[str, Any]],
        benchmark_points: list[dict[str, Any]],
        sector_benchmark: dict[str, Any] | None = None,
        parameters: TechnicalAnalysisParameters,
        affected_swing_dates: tuple[str, ...] = (),
        breakout_corporate_action_contract: dict[str, Any] | None = None,
        requested_capabilities: set[str] | None = None,
    ) -> dict[str, Any]:
        """Compose all Taiwan advanced technical semantics in one owner.

        The imported builders are pure research primitives.  Consumer evidence
        code supplies exact Bar-derived inputs but no longer chooses the
        algorithm sequence or constructs a parallel outward capability set.
        """

        # The evidence caller supplies the closed capability selection.
        selected = requested_capabilities or set()
        def needs(capability: str) -> bool:
            return requested_capabilities is None or "technical.structure" in selected or capability in selected

        swing_points = points[-SWING_LOOKBACK:]
        canonical_swing = canonical_points[-len(swing_points):]
        swings = build_swing_evidence(
            swing_points,
            affected_dates=affected_swing_dates,
        ) if needs("technical.swings") else {}
        fibonacci = build_fibonacci_evidence(swings) if needs("technical.fibonacci") else {}
        divergence = build_divergence_evidence(
            swings,
            canonical_swing,
            parameters=parameters,
        ) if needs("technical.divergence") else {}
        breakout = build_breakout_evidence(
            points,
            canonical_points,
            corporate_action_contract=(
                breakout_corporate_action_contract
                or {"coverage_status": "missing", "affected_dates": []}
            ),
            parameters=parameters,
        ) if needs("technical.breakout") else {}
        return {
            "algorithm_version": ADVANCED_ALGORITHM_VERSION,
            "swings": swings,
            "fibonacci": fibonacci,
            "divergence": divergence,
            "breakout": breakout,
            "volume_profile": build_volume_profile(points) if needs("technical.volume_profile") else {},
            "anchored_vwap": build_anchored_vwap(swing_points, swings) if needs("technical.anchored_vwap") else {},
            "relative_strength": build_relative_strength(
                points,
                benchmark_points,
                sector_points=list(
                    (sector_benchmark or {}).get("points") or []
                ),
                sector_identity=(sector_benchmark or {}).get("identity"),
                sector_metadata=sector_benchmark,
            ) if needs("technical.relative_strength") else {},
        }

    def calculate_price_map_capabilities(
        self,
        *,
        points: list[dict[str, Any]],
        canonical_points: list[dict[str, Any]],
        parameters: TechnicalAnalysisParameters,
        affected_swing_dates: tuple[str, ...] = (),
        breakout_corporate_action_contract: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Compose only the advanced capabilities consumed by Price Map.

        Price Map does not consume divergence or benchmark-relative strength.
        Keeping this focused projection in the canonical technical owner avoids
        loading weekly/monthly series and benchmark history on its read path.
        """

        swing_points = points[-SWING_LOOKBACK:]
        swings = build_swing_evidence(
            swing_points,
            affected_dates=affected_swing_dates,
        )
        return {
            "algorithm_version": ADVANCED_ALGORITHM_VERSION,
            "swings": swings,
            "fibonacci": build_fibonacci_evidence(swings),
            "breakout": build_breakout_evidence(
                points,
                canonical_points,
                corporate_action_contract=(
                    breakout_corporate_action_contract
                    or {"coverage_status": "missing", "affected_dates": []}
                ),
                parameters=parameters,
            ),
            "volume_profile": build_volume_profile(points),
            "anchored_vwap": build_anchored_vwap(swing_points, swings),
        }


__all__ = [
    "BarSeriesRevisionConflict",
    "TaiwanTechnicalSeriesRead",
    "TaiwanTechnicalCurrentPartial",
    "TaiwanTechnicalService",
    "TaiwanTechnicalStatus",
    "build_taiwan_technical_capability_contract",
]
