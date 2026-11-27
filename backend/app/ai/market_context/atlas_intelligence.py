"""Read official releases, event windows and the change cursor from the canonical Atlas service."""
from datetime import datetime, timedelta, timezone
import re
from urllib.parse import quote

import requests

from app.ai.market_context.atlas_context import shadow_enabled
from app.integrations import atlas_endpoint

from app.ai.atlas_read_contract import PARAM_KEYS, READS, SCOPES


def plan(selection, question, scope_type, market, now=None):
    if scope_type not in SCOPES or not shadow_enabled() or (
        any(key in selection for key in ("required", "include", "optional")) and not selection.get("auto_planning")
    ):
        return selection
    question_lower = question.lower()
    requested = {}
    country = "TW" if re.search(r"台灣|臺灣|主計總處|央行理監事|taiwan", question_lower) else (
        "US" if re.search(r"美國|fed\b|fomc|pce\b|\bus\b", question_lower) else market)
    for pattern, us, tw in [
        (r"pce\b", "pce", None), (r"fomc|聯準會", "fomc", None), (r"央行理監事|重貼現率", None, "tw_cbc"),
        (r"cpi\b|消費者物價", "cpi", "tw_prices"), (r"ppi\b|生產者物價", "ppi", "tw_prices"),
        (r"gdp\b|經濟成長率", "gdp", "tw_gdp"),
    ]:
        if re.search(pattern, question_lower, re.ASCII):
            group = (tw if country == "TW" else us) or us or tw
            requested["macro.official_releases"] = {"group": group, "country": "TW" if group.startswith("tw_") else "US"}
            break
    if re.search(r"發布日曆|總經日曆|經濟日曆|官方發布|即將[公發][布佈]|macro calendar|official release|upcoming releases?", question_lower):
        requested.setdefault("macro.official_releases", {"country": country} if country in ("TW", "US") else {})
    if "macro.official_releases" in requested and re.search(r"即將|接下來|未來|upcoming|next release", question_lower):
        start = now or datetime.now(timezone.utc)
        requested["macro.official_releases"]["from"] = start.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    if re.search(r"異常波動|波動附近|事件時間窗|event window|price spike", question_lower):
        end = now or datetime.now(timezone.utc)
        minutes = re.search(r"(?:近|過去|last\s+)(\d+)\s*(?:分鐘|minutes?)", question_lower)
        duration = int(minutes[1]) if minutes else 10 if "十分鐘" in question else None
        start = end - timedelta(minutes=duration) if duration is not None and 0 < duration <= 1440 else end - timedelta(days=1)
        def stamp(value):
            return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        window = {"from": stamp(start), "to": stamp(end)}
        requested["events.window"] = window
        requested.setdefault("macro.official_releases", {}).update(window)
    if "變更流" in question or "change feed" in question_lower:
        requested["news.changes"] = {"domain": "finance"} if re.search(r"財經|金融|finance", question_lower) else {}
    for key in selection.get("exclude") or []:
        requested.pop(key, None)
    if not requested:
        return selection
    return {**selection, "required": list(dict.fromkeys([*(selection.get("required") or []), *requested])),
            "optional": [cap for cap in selection.get("optional", []) if cap not in requested],
            "parameters": {**requested, **(selection.get("parameters") or {})}, "auto_planning": True}


def read(capability, params, limit):
    _, path, profile = READS[capability]
    query = {key: params[key] for key in PARAM_KEYS[capability] if key in params}
    result = {"provider": "Open Intel Atlas", "schema_version": "omi.atlas.intelligence.v1", "profile": profile,
              "query": dict(query), "items": [], "returned_count": 0, "missing": [], "warnings": [],
              "decision_usable": False, "source_refs": [], "status": "unavailable"}
    if not shadow_enabled():
        return {**result, "status": "disabled", "missing": ["atlas_shadow_disabled"]}
    release_id = query.pop("release_id", None)
    if release_id:
        if not isinstance(release_id, str) or not re.fullmatch(r"[A-Z]{2}_[A-Za-z0-9_.-]{1,177}", release_id) or query:
            return {**result, "missing": ["invalid_release_locator"]}
        path = "/api/v1/macro/releases/" + quote(release_id, safe="")
    else:
        query["limit"] = limit
        if capability == "events.window":
            query["profile"] = profile
    try:
        code, body = atlas_endpoint.request_json(path, query)
    except atlas_endpoint.AtlasEndpointError as exc:
        return {**result, "missing": [exc.reason]}
    except requests.Timeout:
        return {**result, "missing": ["atlas_timeout"]}
    except (ValueError, UnicodeError, requests.RequestException) as exc:
        return {**result, "missing": [str(exc) if str(exc) == "atlas_response_too_large" else "atlas_request_failed"]}
    if code != 200:
        return {**result, "missing": [f"atlas_http_{code}"]}
    if not isinstance(body, dict) or body.get("contract_version") != "1.2" or body.get("profile") != profile:
        return {**result, "status": "incompatible", "missing": ["atlas_contract_mismatch"]}
    data = body.get("data")
    if release_id and isinstance(data, dict) and data.get("id") == release_id:
        data = [data]
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        return {**result, "status": "incompatible", "missing": ["atlas_payload_mismatch"]}
    refs = [item.get("release_url") for item in data if item.get("release_url")]
    return {**result, **{k: body.get(k) for k in ("freshness", "coverage", "pagination", "generated_at", "warnings")},
            "time_basis": {"macro.official_releases": "official_calendar_or_publication_precision",
                           "events.window": "event_last_updated_at_no_causal_attribution",
                           "news.changes": "durable_change_sequence"}[capability],
            "status": "available" if data else "ready_empty", "source_refs": list(dict.fromkeys(refs)),
            "returned_count": len(data), "items": data}


def attach(result, selection):
    wanted = set(selection.get("required") or selection.get("include") or []) | set(selection.get("optional") or [])
    for capability, (slot, _, _) in READS.items():
        if capability not in wanted:
            continue
        payload = read(capability, (selection.get("parameters") or {}).get(capability, {}),
                       (selection.get("limits") or {}).get(capability, 10))
        data = result.setdefault("data", {})
        compact = data.setdefault("compact", {})
        compact[slot] = data[slot] = payload
        status = payload["status"]
        if status == "available":
            status = (payload.get("freshness") or {}).get("status") or "unknown"
        compact.setdefault("slots", {})[slot] = {"capability": capability, "status": status,
            "payload_ref": "data." + slot, "payload_level": "compact", "as_of": payload.get("generated_at"),
            "missing": payload["missing"], "warnings": payload.get("warnings") or []}
