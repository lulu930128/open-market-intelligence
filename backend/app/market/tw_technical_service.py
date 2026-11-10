"""Single Backend owner for Taiwan technical series."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta
from enum import Enum
from hashlib import sha256
import json
from typing import Any, Literal

from pydantic import Field, model_validator

from app.market.exchange_calendar_cache import exchange_calendar_read_scope

from app.market.technical_evidence import (
    ADVANCED_ALGORITHM_VERSION,
    INDICATOR_ALGORITHM_VERSION,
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
from app.market.trading_calendar import TAIWAN_TZ
from app.market_data.contracts import (
    AuthorityClass,
    BarFinalization,
    CanonicalModel,
    InstrumentKey,
)


INPUT_QUALITY_VERSION = "tw.technical.input_quality.v4"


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
        return -1
    state = series.bar_states[-1]
    bar = series.bars[-1]
    if series.derived and series.base_interval == "1m" and series.requested_interval.endswith(("m", "h")):
        coverage = next((item for item in series.bucket_coverage if item.bucket_start == bar.start_at), None)
        manifest = next((item for item in series.session_resolution
                         if item.trade_date == bar.start_at.astimezone(TAIWAN_TZ).date()), None)
        if (bar.finalization is BarFinalization.PROVISIONAL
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
    if not (
        bar.finalization is BarFinalization.PROVISIONAL
        and state.finalization is BarFinalization.PROVISIONAL
        and state.authority is AuthorityClass.DERIVED
        and not state.official
        and not state.persisted
        and state.release_status.value == "pending_release"
        and state.source_interval == "1m"
    ):
        return -1
    return len(series.bars) - 1


_VOLUME_BASED_INDICATORS = frozenset(
    {"volume_ma", "pvo", "mfi", "vwap", "obv"}
)


def _current_partial_observation(
    *,
    point: dict[str, Any],
    bar_time: Any,
    observation_revision: str,
    parameters: TechnicalAnalysisParameters,
) -> TaiwanTechnicalCurrentPartial:
    sanitized = dict(point)
    for key in _VOLUME_BASED_INDICATORS:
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
    }
    return TaiwanTechnicalCurrentPartial(
        bar_time=bar_time,
        point=sanitized,
        price_based_observation_usable=True,
        indicator_applicability=applicability,
        observation_revision=observation_revision,
        limitations=(
            "TW_CURRENT_PARTIAL_NOT_DECISION_USABLE",
            "TW_CURRENT_PARTIAL_VOLUME_INDICATORS_NOT_APPLICABLE",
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
    }
    if interval in {"1d", "1w", "1mo"} and "vwap" in output:
        output["vwap"] = {
            **output["vwap"],
            "status": "unavailable",
            "reason": "session_vwap_not_applicable_to_completed_period_bars",
        }
    return output


def _input_quality(
    bars: TaiwanBarSeriesRead,
    *,
    decision_bar_count: int,
    warmup: dict[str, dict[str, Any]],
    eligible: bool,
    allow_early_regular: bool = False,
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
    if not window_eligible:
        reasons.append("TW_TECHNICAL_BAR_STATE_NOT_ELIGIBLE")
    # Intraday coverage remains a separate gate; this policy only relaxes
    # completed daily/weekly/monthly requested-history completeness.
    if interval not in {"1d", "1w", "1mo"} and not bars.history.requested_coverage_satisfied:
        reasons.append("TW_TECHNICAL_HISTORY_INCOMPLETE")
    history_warnings = []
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
        "day_states": [item.model_dump(mode="json") for item in bars.day_states],
        "day_state_blockers": [{"trade_date": item.trade_date.isoformat(), "state": item.state.value,
                                "reasons": list(item.blockers)} for item in bars.day_states if item.blockers],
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
            "continuous": window_ordered and not window_missing and component_known,
            "missing_trading_day_count": window_missing,
            "eligible": window_eligible and eligible,
        },
        "history_coverage": {
            "requested_complete": bars.history.requested_coverage_satisfied,
            "missing_trading_day_count": history_missing,
            "status": "partial" if history_warnings or history_missing else "ready",
            "reason_codes": history_warnings,
        },
        "warnings": history_warnings,
        "reason_codes": list(dict.fromkeys(reasons)),
    }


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
        "supertrend",
        "ichimoku",
        "keltner",
        "cmf",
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
        self,
        bars: TaiwanBarSeriesRead,
        *,
        parameters: TechnicalAnalysisParameters | None = None,
        expected_series_revision: str | None = None,
        expected_snapshot_revision: str | None = None,
        response_limit: int | None = None,
        allow_early_regular: bool = False,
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
        }
        partial_index = _terminal_current_partial_index(bars, allow_early_regular=allow_early_regular)
        period_partial = bool(
            bars.bars and bars.requested_interval in {"1w", "1mo"}
            and classify_latest_period(
                [],
                timeframe={"1w": "weekly", "1mo": "monthly"}[bars.requested_interval],
                latest_observation_date=bars.bars[-1].end_at.astimezone(TAIWAN_TZ).date(),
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
            calculated = calculate_canonical_indicator_points(
                decision_points,
                parameters=resolved,
                interval=bars.requested_interval,
            )
            points = tuple(
                {**point, "volume_unit": decision_points[index]["volume_unit"]}
                for index, point in enumerate(calculated)
            )
            if partial_index is not None:
                observation_calculated = calculate_canonical_indicator_points(
                    raw_points,
                    parameters=resolved,
                    interval=bars.requested_interval,
                )
                if observation_calculated:
                    current_partial = _current_partial_observation(
                        point=observation_calculated[-1],
                        bar_time=bars.bars[-1].start_at,
                        observation_revision=(
                            snapshot_revision or bars.identity.series_revision
                        ),
                        parameters=resolved,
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
        )
        if bars.analysis_basis is not None:
            input_quality["analysis_basis"] = bars.analysis_basis
            if bars.analysis_basis.get("status") != "ready":
                input_quality["decision_usable"] = False
                input_quality["research_usable"] = False
                input_quality["reason_codes"].append("TW_ANALYSIS_PRICE_BASIS_UNRESOLVED")
        if status is TaiwanTechnicalStatus.AVAILABLE and not input_quality["decision_usable"]:
            status = TaiwanTechnicalStatus.PARTIAL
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
        technical_input_revision = (
            _bar_subset_revision(bars, stop=decision_bar_count)
            if current_partial is not None or period_partial
            else snapshot_revision or bars.identity.series_revision
        )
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

        swing_points = points[-260:]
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

        swing_points = points[-260:]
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
