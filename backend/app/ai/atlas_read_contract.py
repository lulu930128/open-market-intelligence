"""Shared outward selection and projection for Atlas intelligence reads."""
SCOPES = ("stock", "us_stock", "market", "tw_index", "tw_futures", "us_macro")
READS = {
    "macro.official_releases": ("atlas_releases", "/api/v1/macro/calendar", "macro_v1"),
    "events.window": ("atlas_window", "/api/v1/events", "latest_events_v1"),
    "news.changes": ("atlas_changes", "/api/v1/changes", "change_feed_v1"),
}
FIELDS = ("schema_version", "provider", "status", "profile", "items", "generated_at", "coverage", "freshness",
          "pagination", "query", "warnings", "missing", "source_refs", "returned_count", "decision_usable", "time_basis")
PARAMS = {
    "from": {"type": "string", "maxLength": 32}, "to": {"type": "string", "maxLength": 32},
    "country": {"type": "string", "enum": ["US", "TW"]}, "group": {"type": "string", "maxLength": 40},
    "groups": {"type": "array", "uniqueItems": True, "minItems": 1,
               "items": {"type": "string", "enum": ["cpi", "employment", "fomc", "pce", "ppi", "gdp"]}},
    "exchange": {"type": "string", "enum": ["TWSE", "TPEX", "NASDAQ", "NYSE"]},
    "symbol": {"type": "string", "maxLength": 12},
    "order": {"type": "string", "enum": ["forward", "recent"]},
    "release_id": {"type": "string", "maxLength": 180},
    "release_view": {"type": "string", "enum": ["calendar", "latest_published"]},
    "cursor": {"type": "string", "maxLength": 2048}, "change_type": {"type": "string", "maxLength": 64},
    "domain": {"type": "string", "enum": ["finance", "politics", "technology", "hazards"]},
}
PARAM_KEYS = {"macro.official_releases": ("from", "to", "country", "group", "groups", "release_id", "release_view", "cursor"),
    "events.window": ("from", "to", "country", "domain", "exchange", "symbol", "cursor"),
              "news.changes": ("domain", "change_type", "cursor", "exchange", "symbol", "order")}
