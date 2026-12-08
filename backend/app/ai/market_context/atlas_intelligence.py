"""Read official releases, event windows and the change cursor from the canonical Atlas service."""
from datetime import datetime, timedelta, timezone
import re
from urllib.parse import quote

import requests

from app.ai.market_context.atlas_context import shadow_enabled
from app.integrations import atlas_endpoint

from app.ai.atlas_read_contract import PARAM_KEYS, READS, SCOPES


def plan(selection, question, scope_type, market, now=None, *, target_id=None):
    if scope_type not in SCOPES or not shadow_enabled():
        return selection
    explicit = not selection.get("auto_planning") and any(key in selection for key in ("required", "include", "optional"))
    selected = {cap for key in ("required", "include", "optional") for cap in selection.get(key, [])}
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
    if scope_type == "us_macro" and "macro.official_releases" in selected:
        release = requested.setdefault("macro.official_releases", {"country": "US"})
        group = {"CPIAUCSL": "cpi", "UNRATE": "employment", "PCEPI": "pce"}.get(str(target_id or "").upper())
        if group:
            release["group"] = group
        elif not target_id:
            from app.ai.scope_resolution import requested_us_macro_series
            release_groups = {"CPIAUCSL": "cpi", "UNRATE": "employment", "PCEPI": "pce", "FEDFUNDS": "fomc"}
            groups = [release_groups[sid] for sid in requested_us_macro_series(question) if sid in release_groups]
            if len(groups) > 1:
                release.pop("group", None)
                release["groups"] = groups
    parameters = dict(selection.get("parameters") or {})
    release = requested.get("macro.official_releases")
    if (release and release.get("group") and "from" not in release
            and re.search(r"最近|最新|已發[布佈]|剛[公發][布佈]|latest|most recent|last published", question_lower)
            and not re.search(r"即將|下次|接下來|未來|upcoming|next", question_lower)):
        release["release_view"] = "latest_published"
    if explicit:
        for cap in selected.intersection(requested):
            supplied = parameters.get(cap, {})
            if "release_id" not in supplied and "cursor" not in supplied:
                inferred = requested[cap].copy()
                if any(key in supplied for key in ("from", "to", "groups")):
                    inferred.pop("release_view", None)
                if "group" in supplied or "groups" in supplied:
                    inferred.pop("group", None)
                    inferred.pop("groups", None)
                parameters[cap] = {**inferred, **supplied}
        return {**selection, "parameters": parameters} if parameters else selection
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
    release_view = query.pop("release_view", None)
    if capability == "macro.official_releases" and release_view == "latest_published":
        if not query.get("group") or any(key in query for key in ("groups", "cursor", "release_id")):
            return {**result, "missing": ["latest_published_requires_one_release_group"]}
        calendar = read(capability, query, limit)
        if calendar["status"] not in {"available", "ready_empty"}:
            return {**calendar, "query": result["query"]}
        coverage = calendar.get("coverage") or {}
        due = next((item.get("expected_release_id") for item in coverage.get("groups", [])
                    if item.get("group") == query["group"]), None)
        if due and not any(key in query for key in ("from", "to")):
            observed = read(capability, {"release_id": due}, 1)
            matches = [item for item in observed["items"] if item.get("status") == "released"
                       and item.get("release_group") == query["group"]
                       and (not query.get("country") or item.get("country_code") == query["country"])]
            if matches:
                return {**observed, "query": result["query"], "items": matches, "returned_count": len(matches),
                        "coverage": coverage, "pagination": {"release_id": due, "returned": len(matches)}}
        # Atlas calendar supports at most 366 days per query. Use its reported clock and
        # pagination when the expected issue is overdue or has no observed publication.
        if not calendar.get("generated_at"):
            return {**result, "missing": ["atlas_calendar_clock_missing"], "coverage": coverage}
        end = datetime.fromisoformat(calendar["generated_at"].replace("Z", "+00:00"))
        window = {**query, "to": query.get("to", end.isoformat(timespec="milliseconds").replace("+00:00", "Z"))}
        before = datetime.fromisoformat(window["to"].replace("Z", "+00:00"))
        window.setdefault("from", (before - timedelta(days=366)).isoformat(timespec="milliseconds").replace("+00:00", "Z"))
        published = []
        while True:
            page = read(capability, window, 100)
            if page["status"] not in {"available", "ready_empty"}:
                return {**page, "query": result["query"]}
            published.extend(item for item in page["items"] if item.get("status") == "released")
            cursor = (page.get("pagination") or {}).get("next_cursor")
            if not cursor:
                break
            if cursor == window.get("cursor"):
                return {**result, "missing": ["atlas_calendar_cursor_not_advanced"]}
            window["cursor"] = cursor
        latest = sorted(published, key=lambda item: item.get("source_published_at") or item.get("first_observed_at") or "", reverse=True)[:1]
        return {**calendar, "query": result["query"], "items": latest, "returned_count": len(latest),
                "source_refs": list(dict.fromkeys(item["release_url"] for item in latest if item.get("release_url"))),
                "status": "available" if latest else "partial", "missing": [] if latest else ["observed_publication_missing_in_window"],
                "pagination": {"from": window["from"], "to": window["to"], "returned": len(latest)}}
    if capability == "macro.official_releases" and "groups" in query:
        groups = query.get("groups")
        if not isinstance(groups, list) or not groups or any(key in query for key in ("cursor", "release_id", "group")):
            return {**result, "missing": ["invalid_release_group_selection"]}
        base = {key: value for key, value in query.items() if key != "groups"}
        pages = [read(capability, {**base, "group": group}, limit) for group in groups]
        coverage = {group: page.get("coverage") or {"status": page["status"]} for group, page in zip(groups, pages)}
        rows = sorted((item for page in pages for item in page["items"]),
                      key=lambda row: (row.get("scheduled_at") or row.get("source_published_at") or "", row.get("id") or ""))
        status = "current" if all(c.get("status") in {"current", "complete"} for c in coverage.values()) else "partial"
        return {**result, "status": "available" if rows else "ready_empty" if all(p["status"] == "ready_empty" for p in pages) else "partial",
                "items": rows[:limit], "returned_count": len(rows[:limit]), "coverage": {"status": status, "by_group": coverage},
                "freshness": {"status": status, "semantics": "expected_release_and_collection_health"},
                "generated_at": max((page["generated_at"] for page in pages if page.get("generated_at")), default=None),
                "missing": [f"{g}:{reason}" for g, page in zip(groups, pages) for reason in page.get("missing", [])],
                "warnings": list(dict.fromkeys(w for page in pages for w in page.get("warnings") or [])),
                "source_refs": list(dict.fromkeys(ref for page in pages for ref in page.get("source_refs", []))),
                "pagination": {"returned": len(rows[:limit]), "truncated": len(rows)>limit or any((p.get("pagination") or {}).get("next_cursor") for p in pages),
                               "group_queries": [{**base, "group": g} for g in groups]},
                "time_basis": "official_calendar_or_publication_precision"}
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
    if capability == "news.changes" and ("exchange" in query or "symbol" in query):
        stock = body.get("stock") or {}
        if (stock.get("exchange") != query.get("exchange") or stock.get("symbol") != query.get("symbol")
                or body.get("order") not in {"forward", "recent"}
                or ("order" in query and body["order"] != query["order"])):
            return {**result, "status": "incompatible", "missing": ["atlas_change_scope_mismatch"]}
    if release_id and isinstance(data, dict) and data.get("id") == release_id:
        data = [data]
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        return {**result, "status": "incompatible", "missing": ["atlas_payload_mismatch"]}
    refs = [item.get("release_url") for item in data if item.get("release_url")]
    pagination = dict(body.get("pagination") or {})
    if capability == "news.changes":
        scope = {k: v for k, v in query.items() if k in PARAM_KEYS[capability] and k != "cursor"}
        for name, order in (("next", body.get("order", "forward")), ("head", "forward")):
            if pagination.get(f"{name}_cursor"):
                pagination[f"{name}_query"] = {**scope, "order": order, "cursor": pagination[f"{name}_cursor"]}
    coverage = body.get("coverage")
    if capability == "news.changes" and body.get("stock"):
        coverage = {**(coverage or {}), "stock": body["stock"], "entity_match": body.get("entity_match"),
                    "legacy_coverage": body.get("legacy_coverage")}
    return {**result, **{k: body.get(k) for k in ("freshness", "generated_at", "warnings")}, "coverage": coverage,
            "pagination": pagination,
            "time_basis": {"macro.official_releases": "official_calendar_or_publication_precision",
                           "events.window": "event_last_updated_at_no_causal_attribution",
                           "news.changes": "durable_change_sequence"}[capability],
            "status": "available" if data else "ready_empty", "source_refs": list(dict.fromkeys(refs)),
            "returned_count": len(data), "items": data}


def attach(result, selection, *, target=None):
    wanted = set(selection.get("required") or selection.get("include") or []) | set(selection.get("optional") or [])
    for capability, (slot, _, _) in READS.items():
        if capability not in wanted:
            continue
        params = dict((selection.get("parameters") or {}).get(capability, {}))
        if capability == "news.changes" and (target or {}).get("type") == "us_stock":
            listing = result.get("data", {}).get("stock") or {}
            params.setdefault("symbol", target["id"])
            params.setdefault("exchange", str(listing.get("exchange") or "").upper())
            if "cursor" not in params:
                params.setdefault("order", "recent")
        payload = read(capability, params, (selection.get("limits") or {}).get(capability, 10))
        data = result.setdefault("data", {})
        compact = data.setdefault("compact", {})
        compact[slot] = data[slot] = payload
        status = payload["status"]
        if status == "available":
            status = (payload.get("freshness") or {}).get("status") or "unknown"
        compact.setdefault("slots", {})[slot] = {"capability": capability, "status": status,
            "payload_ref": "data." + slot, "payload_level": "compact", "as_of": payload.get("generated_at"),
            "missing": payload["missing"], "warnings": payload.get("warnings") or []}
