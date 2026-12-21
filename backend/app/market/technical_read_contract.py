"""Typed read intent and stateless, revision-pinned technical pagination.

No storage, acquisition or calculation owner lives here. The existing Technical
and Bar owners supply the full calculation before response slicing.
"""
from __future__ import annotations

import base64
from datetime import date, datetime
import hashlib
import json
from itertools import islice
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.market.tw_bar_contracts import TAIWAN_DAILY_INTERVALS, normalize_taiwan_bar_interval


PROJECTION_VERSION = "tw.technical.read.v2"


class TechnicalReadError(ValueError):
    def __init__(self, code: str, **detail: Any):
        super().__init__(code)
        self.code = code
        self.detail = detail

    def as_dict(self) -> dict[str, Any]:
        if self.code == "RESPONSE_BUDGET_TOO_SMALL":
            minimum = self.detail.get("minimum_required_bytes", self.detail.get("minimum_page_bytes"))
            return {"code": self.code, "stage": "technical_read", "retryable": False,
                    "message": "The selected technical evidence exceeds the response budget.",
                    "suggestion": f"Request at least {minimum} bytes within the endpoint limit, or narrow the selection.",
                    **self.detail}
        return {"code": self.code, "stage": "technical_read", "retryable": False,
                "suggestion": "Restart the bounded read from snapshot with the same selection.", **self.detail}


class TechnicalReadScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    intervals: tuple[str, ...] = Field(default=("1d", "1w", "1mo"), min_length=1, max_length=11)
    indicators: tuple[str, ...] | None = Field(default=None, min_length=1, max_length=32)
    view: Literal["snapshot", "series", "detail"] = "snapshot"
    sections: tuple[Literal["methods", "input_quality", "corporate_action", "lineage", "limitations"], ...] = Field(
        default=("methods", "input_quality", "corporate_action", "lineage", "limitations"), min_length=1, max_length=5,
    )
    calculation_limit: int = Field(default=1800, ge=1, le=1800)
    calculation_from: datetime | None = None
    calculation_to: datetime | None = None
    analysis_anchor: date | None = None
    include_partial: bool = True
    price_view: Literal["analysis", "raw"] = "analysis"
    page_size: int = Field(default=100, ge=1, le=500)
    cursor: str | None = Field(default=None, min_length=1, max_length=16384)
    expected_read_revision: str | None = Field(default=None, min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")

    @model_validator(mode="before")
    @classmethod
    def interval_price_view(cls, value):
        if isinstance(value, dict) and isinstance(value.get("intervals"), (list, tuple)):
            if any(normalize_taiwan_bar_interval(item) not in TAIWAN_DAILY_INTERVALS for item in value["intervals"]):
                value = {"price_view": "raw", **value}
                if value["price_view"] == "analysis":
                    raise ValueError("Analysis price view requires daily-based bars")
        return value

    @field_validator("intervals")
    @classmethod
    def normalize_intervals(cls, value):
        intervals = tuple(normalize_taiwan_bar_interval(item) for item in value)
        if len(set(intervals)) != len(intervals):
            raise ValueError("Technical intervals must be unique")
        return intervals

    @field_validator("indicators")
    @classmethod
    def validate_indicators(cls, value):
        if value is not None:
            from app.market.technical_evidence import indicator_method_catalog
            from app.market.technical_parameters import get_technical_analysis_parameters
            catalog = indicator_method_catalog(get_technical_analysis_parameters(persisted_settings={}))
            if len(set(value)) != len(value) or set(value) - catalog.keys():
                raise ValueError("Indicators must be unique method catalog keys")
        return value

    @field_validator("sections")
    @classmethod
    def unique_sections(cls, value):
        if len(value) != len(set(value)):
            raise ValueError("Technical detail sections must be unique")
        return value

    @field_validator("calculation_from", "calculation_to")
    @classmethod
    def aware_time(cls, value):
        if value is not None and value.utcoffset() is None:
            raise ValueError("Technical calculation bounds require a timezone")
        return value


def technical_read_parameter_schema() -> dict[str, Any]:
    from app.market.technical_evidence import indicator_method_catalog
    from app.market.technical_parameters import get_technical_analysis_parameters
    from app.market.tw_bar_contracts import TAIWAN_DAILY_INTERVALS, TAIWAN_INTRADAY_INTERVALS
    schema = TechnicalReadScope.model_json_schema()
    schema["properties"]["price_view"].pop("default", None)
    schema["properties"]["price_view"]["description"] = (
        "Defaults to analysis for daily-based intervals, raw if any intraday interval is selected. "
        "Explicit analysis requires daily-based intervals."
    )
    # Backend's executable catalogs own the selectable inventory.
    schema["properties"]["intervals"]["items"] = {
        "type": "string", "enum": sorted(TAIWAN_DAILY_INTERVALS | TAIWAN_INTRADAY_INTERVALS),
    }
    schema["properties"]["indicators"] = {"type": "array", "minItems": 1,
        "maxItems": 32, "uniqueItems": True, "items": {"type": "string", "enum": list(
            indicator_method_catalog(get_technical_analysis_parameters(persisted_settings={})))}}
    # The public capability validator accepts JSON-schema scalar/array/object
    # constraints. Nullable omitted defaults are represented by absent keys.
    for key in ("calculation_from", "calculation_to", "cursor", "expected_read_revision"):
        schema["properties"][key] = {"type": "string", "maxLength": 16384 if key == "cursor" else 80}
    schema["properties"]["analysis_anchor"] = {"type": "string", "format": "date"}
    return schema


def json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False, default=lambda v: v.isoformat()).encode("utf-8")


def digest(value: Any) -> str:
    return hashlib.sha256(json_bytes(value)).hexdigest()


class ResearchMethodRequirement(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    required_bars: int = Field(ge=1)
    required_fields: tuple[str, ...]
    seed_policy: str


class ResearchIntervalRequirement(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    read_limit: int = Field(ge=1)
    minimum_sessions: int = Field(ge=1)
    algorithm_version: str
    methods: dict[str, ResearchMethodRequirement]


class TechnicalResearchRequirement(BaseModel):
    """A resumable consumer identity. Acquisition attempts and observed inputs vary independently."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    version: Literal["tw.research.input.v1"] = "tw.research.input.v1"
    symbol: str
    venue: str
    instrument_type: str
    consumer: str
    basis: date
    analysis_anchor: date
    mode: Literal["current_basis", "historical_reconstruction", "point_in_time"]
    pit_cutoff: datetime | None = None
    settings_revision: str | None = None
    parameter_revision: str
    methods: dict[str, tuple[str, ...]]
    windows: dict[str, ResearchIntervalRequirement]

    @model_validator(mode="after")
    def fixed_knowledge(self):
        if (self.mode == "point_in_time") != (self.pit_cutoff is not None):
            raise ValueError("Only a point-in-time demand pins its knowledge cutoff")
        if self.pit_cutoff is not None and self.pit_cutoff.utcoffset() is None:
            raise ValueError("Point-in-time cutoff must include its time zone")
        return self

    @property
    def identity(self):
        return digest(self.model_dump(mode="json"))


def technical_input_fingerprint(series, technical):
    """Price/quantity, calendar, factor and qualification facts actually visible to the calculation."""
    basis = series.analysis_basis or {}
    return digest({
        "algorithm": technical.algorithm_version,
        "bars": technical.bar_series_fingerprint,
        "availability": {k: v.model_dump(mode="json") for k, v in technical.availability.methods.items()},
        "basis": basis.get("dependency_fingerprint") or basis.get("revision"),
        "expected_sessions": series.expected_sessions,
        "day_states": [(s.trade_date, s.state, s.market_open, s.expected_session, s.blockers)
                       for s in series.day_states],
        "bar_states": [(s.finalization, s.technical_eligible, s.gap_reason) for s in series.bar_states],
    })


def resolve_scope(raw: dict[str, Any] | None, *, instrument_id: str, now: datetime):
    raw = dict(raw or {})
    cursor = raw.pop("cursor", None)
    state = None
    if cursor:
        try:
            state = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
            if (state["version"] != PROJECTION_VERSION or state["instrument_id"] != instrument_id
                    or type(state["offset"]) is not int or state["offset"] < 0):
                raise ValueError("cursor identity")
            pinned = TechnicalReadScope.model_validate(state["scope"])
            explicit = TechnicalReadScope.model_validate({**state["scope"], **raw})
            if pinned != explicit:
                raise ValueError("cursor scope")
            cutoff = datetime.fromisoformat(state["cutoff"])
            if cutoff.utcoffset() is None:
                raise ValueError("cursor cutoff")
            return pinned, cutoff, state
        except (ValueError, KeyError, TypeError, UnicodeError) as exc:
            raise TechnicalReadError("TECHNICAL_CURSOR_INVALID") from exc
    scope = TechnicalReadScope.model_validate(raw)
    if scope.calculation_from and scope.calculation_to and scope.calculation_from >= scope.calculation_to:
        raise TechnicalReadError("TECHNICAL_RANGE_INVALID")
    return scope, now, state


def page_records(records, *, scope: TechnicalReadScope,
                 instrument_id: str, cutoff: datetime, revision: str,
                 state: dict[str, Any] | None, max_bytes: int) -> dict[str, Any]:
    if state and state.get("revision") != revision:
        raise TechnicalReadError("TECHNICAL_VERSION_CONFLICT", expected_revision=state.get("revision"),
                                 current_revision=revision)
    # Audit trees are replayable iterators; retain only the bounded page.
    total = sum(1 for _ in records()) if callable(records) else len(records)
    rows = records() if callable(records) else iter(records)
    offset = state["offset"] if state else 0
    if offset > total:
        raise TechnicalReadError("TECHNICAL_CURSOR_INVALID")
    result = {"version": PROJECTION_VERSION, "view": scope.view, "revision": revision,
              "ordering": "requested_interval_then_ascending_time_or_detail_preorder",
              "total_count": total, "offset": offset, "returned_count": 0,
              "has_more": False, "next_cursor": None, "items": []}
    for row in islice(rows, offset, offset + scope.page_size):
        next_offset = offset + len(result["items"]) + 1
        more = next_offset < total
        token = {"version": PROJECTION_VERSION, "instrument_id": instrument_id,
                 "scope": scope.model_dump(mode="json", exclude={"cursor"}),
                 "cutoff": cutoff.isoformat(), "revision": revision, "offset": next_offset}
        cursor = base64.urlsafe_b64encode(json_bytes(token)).decode().rstrip("=") if more else None
        candidate = {**result, "items": [*result["items"], row], "returned_count": len(result["items"]) + 1,
                     "has_more": more, "next_cursor": cursor}
        if len(json_bytes(candidate)) > max_bytes:
            if not result["items"]:
                raise TechnicalReadError("RESPONSE_BUDGET_TOO_SMALL", minimum_page_bytes=len(json_bytes(candidate)),
                                         max_page_bytes=max_bytes)
            break
        result = candidate
    return result


def detail_records(value: Any, *, path: str) -> list[dict[str, Any]]:
    return list(iter_detail_records(value, path=path))


def iter_detail_records(value: Any, *, path: str):
    """Lossless JSON-pointer preorder, including container kind and empties."""
    if isinstance(value, dict) and value:
        yield {"path": path, "container": "object", "value": {}}
        for key, item in value.items():
            yield from iter_detail_records(item, path=f"{path}/{str(key).replace('~', '~0').replace('/', '~1')}")
    elif isinstance(value, (tuple, list)) and value:
        yield {"path": path, "container": "array", "value": []}
        for index, item in enumerate(value):
            yield from iter_detail_records(item, path=f"{path}/{index}")
    else:
        yield {"path": path, "value": value}
