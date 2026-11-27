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
    "exchange": {"type": "string", "enum": ["TWSE", "TPEX", "NASDAQ", "NYSE"]},
    "symbol": {"type": "string", "maxLength": 12},
    "release_id": {"type": "string", "maxLength": 180},
    "cursor": {"type": "string", "maxLength": 2048}, "change_type": {"type": "string", "maxLength": 64},
    "domain": {"type": "string", "enum": ["finance", "politics", "technology", "hazards"]},
}
PARAM_KEYS = {"macro.official_releases": ("from", "to", "country", "group", "release_id", "cursor"),
    "events.window": ("from", "to", "country", "domain", "exchange", "symbol", "cursor"),
              "news.changes": ("domain", "change_type", "cursor")}
