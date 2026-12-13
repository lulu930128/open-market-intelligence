from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.ai.evidence_passport import build_evidence_passport
from app.ai.market_payload_contract import bounded_int_param, payload_level, slot_envelope
from app.us_market.symbols import normalize_fred_series_id


@dataclass(frozen=True)
class MacroContextDependencies:
    list_macro_series_observations: Callable[..., Any]
    latest_fred_series_receipt: Callable[..., Any]
    now: Any


def _json_value(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def _freshness_threshold_days(frequency: str | None) -> int:
    normalized = (frequency or "").strip().lower()
    if "daily" in normalized:
        return 10
    if "week" in normalized:
        return 21
    if "quarter" in normalized:
        return 150
    return 50


def _capability_freshness(series_rows: list[dict]) -> dict:
    # A release calendar has independent coverage. Only the requested FRED
    # series participate in observation and series-metadata qualification.
    result = {}
    for cap in ("macro.observations", "macro.series"):
        statuses = [("partial" if cap == "macro.series" and row["metadata_status"] != "ready"
                     and row["freshness"]["status"] != "missing" else row["freshness"]["status"])
                    for row in series_rows]
        status = statuses[0] if len(set(statuses)) == 1 else "partial"
        result[cap] = {"status": status, "is_current": status == "ready", "dataset": cap,
                       "latest": series_rows[0]["latest_observation_date"] if len(series_rows) == 1 else None,
                       "missing": [row["series_id"] for row, state in zip(series_rows, statuses) if state == "missing"]}
    return result


def combine_us_macro_contexts(contexts: list[dict]) -> dict:
    """Keep independently dated series and their own release/freshness axes."""
    if not contexts:
        raise ValueError("US macro read requires a series target or identifiable series in the question.")
    data = [context["data"] for context in contexts]
    info = [{**item["series"], "latest": item["observations"][-1] if item["observations"] else None,
             "freshness": item["freshness"]} for item in data]
    missing = [issue for context in contexts for issue in context["missing"]]
    warnings = list(dict.fromkeys(issue for context in contexts for issue in context["warnings"]))
    target = {"type": "us_macro", "market": "US", "label": ", ".join(item["series_id"] for item in info)}
    slots = {}
    for key in ("identity", "series_metadata", "observations", "data_quality"):
        inputs = [item["slots"][key] for item in data]
        statuses = {slot["status"] for slot in inputs}
        slots[key] = {**inputs[0], "as_of": None, "status": statuses.pop() if len(statuses) == 1 else "partial",
                      "missing": list(dict.fromkeys(reason for slot in inputs for reason in slot.get("missing", [])))}
    rows = sorted((row for item in data for row in item["observations"]), key=lambda row: (row["observation_date"], row["series_id"]))
    freshness = {"status": slots["data_quality"]["status"], "is_current": all(item["freshness"]["is_current"] for item in data)}
    refs = []
    for context in contexts:
        for ref in context["source_refs"]:
            if ref not in refs:
                refs.append(ref)
    combined = {**contexts[0], "scope": {"target": target}, "as_of": None, "missing": missing, "warnings": warnings,
                "source_refs": refs,
                "data": {"series": {"by_series": {item["series_id"]: item for item in info}}, "observations": rows, "slots": slots, "freshness": freshness,
                         "freshness_by_capability": _capability_freshness(info),
                         "requested_observations": data[0]["requested_observations"],
                         "compact": {"kind": "us_macro_compact_evidence", "target": target, "slots": slots,
                                     "resources": {"series_count": len(info), "observation_rows": len(rows)}}}}
    combined["evidence_passport"] = build_evidence_passport(kind=combined["kind"], as_of=None, source_refs=combined["source_refs"],
        missing=missing, warnings=warnings, freshness=freshness)
    return combined


def read_us_macro_context(
    db: Session,
    *,
    series_id: str,
    market_data_params: dict[str, Any] | None,
    dependencies: MacroContextDependencies,
) -> dict[str, Any]:
    normalized_series_id = normalize_fred_series_id(series_id)
    row_limit = bounded_int_param(
        market_data_params,
        ("limit", "observations", "bars"),
        default=120,
        minimum=1,
        maximum=240,
    )
    level = payload_level(market_data_params)
    rows = dependencies.list_macro_series_observations(
        db,
        series_id=normalized_series_id,
        limit=row_limit,
    )
    observations = [
        {
            "provider": row.provider,
            "series_id": row.series_id,
            "series_name": row.series_name,
            "observation_date": _json_value(row.observation_date),
            "value": row.value,
            "unit": row.unit,
            "frequency": row.frequency,
            "source_url": row.source_url,
            "fetched_at": _json_value(row.fetched_at),
        }
        for row in reversed(rows)
    ]
    latest = rows[0] if rows else None
    now_value = dependencies.now()
    now_date = now_value.date() if isinstance(now_value, datetime) else datetime.now(timezone.utc).date()
    age_days = (now_date - latest.observation_date).days if latest else None
    threshold_days = _freshness_threshold_days(latest.frequency if latest else None)
    receipt = dependencies.latest_fred_series_receipt(db, normalized_series_id) if latest else {}
    checked_at = receipt.get("checked_at")
    if checked_at and checked_at.tzinfo is None:
        checked_at = checked_at.replace(tzinfo=timezone.utc)
    clock = now_value if isinstance(now_value, datetime) else datetime.now(timezone.utc)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=timezone.utc)
    checked_today = bool(checked_at and checked_at <= clock and
                         checked_at.date() == clock.astimezone(timezone.utc).date())
    known_newer = bool(checked_at and checked_at <= clock and receipt.get("latest_period", "") > latest.observation_date.isoformat())
    verified_latest = bool(checked_today and receipt.get("latest_period") == latest.observation_date.isoformat()
                           and receipt.get("latest_value_hash") and receipt["latest_value_hash"] == latest.raw_payload_hash)
    is_current = bool(latest and latest.value is not None and age_days is not None and age_days >= 0
                      and not known_newer and (verified_latest or age_days <= threshold_days))
    missing = [] if latest else [f"macro_series.{normalized_series_id}"]
    warnings = [
        "FRED macro observations have their own release cadence and must not be treated as realtime market signals.",
        "External FRED refresh requires FRED_API_KEY and remains behind the bounded refresh/tool policy.",
    ]
    if latest and not is_current:
        warnings.append(
            f"Macro cache may be stale for its reported frequency: age_days={age_days}, threshold_days={threshold_days}."
        )

    target = {
        "type": "us_macro",
        "id": normalized_series_id,
        "label": latest.series_name if latest and latest.series_name else normalized_series_id,
        "market": "US",
    }
    observation_status = "ready" if latest and is_current else "stale" if latest else "missing"
    metadata_missing = [name for name in ("series_name", "unit", "frequency") if not getattr(latest, name, None)]
    slots = {
        "identity": slot_envelope(
            status="ready",
            capability="macro_series_identity",
            payload_ref="data.series",
            payload_level=level,
            priority="core",
        ),
        "observations": slot_envelope(
            status=observation_status,
            capability="macro_series_observations",
            payload_ref="data.observations",
            payload_level=level,
            priority="core",
            as_of=_json_value(latest.observation_date) if latest else None,
            missing=missing,
        ),
        "series_metadata": slot_envelope(
            status="partial" if metadata_missing else "ready", capability="macro_series_metadata",
            payload_ref="data.series", payload_level=level, missing=metadata_missing,
        ),
        "release_calendar": slot_envelope(
            status="partial" if latest else "planned",
            capability="macro_release_calendar",
            payload_ref="data.series.frequency",
            payload_level=level,
            next_fill="Read macro.official_releases for the official calendar and its publication coverage.",
        ),
        "data_quality": slot_envelope(
            status=observation_status,
            capability="macro_freshness",
            payload_ref="data.freshness",
            payload_level=level,
            priority="core",
            missing=missing,
            warnings=warnings,
        ),
    }
    envelope = {
        "kind": "us_macro_context",
        "generated_at": now_value,
        "as_of": _json_value(latest.observation_date) if latest else None,
        "scope": {"target": target},
        "data": {
            "requested_observations": row_limit,
            "series": {
                "series_id": normalized_series_id,
                "series_name": latest.series_name if latest else None,
                "unit": latest.unit if latest else None,
                "frequency": latest.frequency if latest else None,
                "provider": latest.provider if latest else "fred",
                "metadata_status": "partial" if metadata_missing else "ready",
                "missing_fields": metadata_missing,
                "latest_observation_date": _json_value(latest.observation_date) if latest else None,
                "series_updated_at": receipt.get("series_updated_at"),
                "provider_checked_at": _json_value(checked_at),
            },
            "observations": observations,
            "freshness": {
                "status": observation_status,
                "is_current": is_current,
                "age_days": age_days,
                "threshold_days": threshold_days,
                "latest_period_verified": verified_latest,
                "latest_observation_date": _json_value(latest.observation_date) if latest else None,
                "latest_fetched_at": _json_value(latest.fetched_at) if latest else None,
                "basis": ("provider_confirmed_latest_period" if verified_latest else
                          "provider_reports_newer_period" if known_newer else "observation_period_age"),
                "series_updated_at": receipt.get("series_updated_at"),
                "provider_latest_period": receipt.get("latest_period"),
                "provider_checked_at": _json_value(checked_at),
                "receipt_id": receipt.get("receipt_id"),
            },
            "compact": {
                "kind": "us_macro_compact_evidence",
                "version": "market_compact_evidence.v1",
                "payload_level": level,
                "target": target,
                "resources": {
                    "observation_rows": len(observations),
                    "latest_value": latest.value if latest else None,
                    "unit": latest.unit if latest else None,
                    "frequency": latest.frequency if latest else None,
                },
                "freshness_by_domain": {"observations": observation_status},
                "slots": slots,
            },
            "slots": slots,
        },
        "missing": missing,
        "warnings": warnings,
        "source_refs": [
            {"type": "table", "name": "macro_series_observation"},
            {"type": "official", "name": "fred", "provider": "fred", "series_id": normalized_series_id,
             "url": f"https://fred.stlouisfed.org/series/{normalized_series_id}",
             "resource": "series_observations", "semantic_scope": "economic_observation",
             "series_updated_at": receipt.get("series_updated_at"), "checked_at": _json_value(checked_at),
             "observation_date": _json_value(latest.observation_date) if latest else None,
             "fetched_at": _json_value(latest.fetched_at) if latest else None},
        ],
    }
    envelope["data"]["freshness_by_capability"] = _capability_freshness([
        {**envelope["data"]["series"], "freshness": envelope["data"]["freshness"]},
    ])
    envelope["evidence_passport"] = build_evidence_passport(
        kind=envelope["kind"],
        as_of=envelope["as_of"],
        source_refs=envelope["source_refs"],
        missing=missing,
        warnings=warnings,
        freshness={"is_current": is_current, "missing": missing},
    )
    return envelope
