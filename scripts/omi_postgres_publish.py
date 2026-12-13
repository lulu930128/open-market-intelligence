"""Materialize verified backup ranges in the private application schema before final synchronization."""
import json
from hashlib import sha256
from time import monotonic

import sqlalchemy as sa

from omi_postgres_import import LOCK, ident, pg_type


# Regional history writers store their own market wall clock. US canonical
# transactions explicitly store UTC, including rows whose venue is not "US".
def bar_zone(alias):
    return f"""CASE
        WHEN {alias}.market IN ('TWSE','TPEX') THEN 'Asia/Taipei'
        WHEN ({alias}.market,{alias}.provider) = ('JP','yahoo_finance_chart') THEN 'Asia/Tokyo'
        WHEN {alias}.market='KR' AND {alias}.provider IN ('yahoo_finance_chart','naver_index_time')
            THEN 'Asia/Seoul'
        WHEN ({alias}.market,{alias}.provider) = ('US','yahoo_finance_chart') THEN 'America/New_York'
        WHEN ({alias}.provider,{alias}.source) IN (('alpaca','alpaca.sip.stock_bars.1m'),
            ('twelve_data','twelve_data.time_series.1min'),('yahoo_chart','yahoo.chart.1m')) THEN 'UTC'
        ELSE 'OMI/Unclassified_Clock'
        END"""


# Explicit storage contracts. A new timestamp column requires classification.
UTC_COLUMNS = {
    "app_setting": {"created_at", "updated_at"},
    "chart_drawing_snapshot": {"created_at", "updated_at"},
    "source_registry": {"last_success_at", "last_error_at", "created_at", "updated_at"},
    "provider_event": {"event_time", "observed_at", "created_at"},
    "fetch_log": {"started_at", "ended_at"},
    "raw_fetch_result": {"fetched_at"},
    "job_run": {"created_at", "started_at", "ended_at", "updated_at"},
    "market_intraday_bar": {"created_at", "updated_at"},
    "market_daily_price": {"created_at", "updated_at"},
    "market_daily_price_revision": {"created_at", "updated_at"},
    "market_daily_price_lineage": {"created_at", "updated_at"},
    "market_daily_price_reconciliation": {"created_at", "checked_at"},
    "monthly_revenue": {"created_at", "updated_at"},
    "financial_metric_quarterly": {"created_at", "updated_at"},
    "market_index_daily_stat": {"created_at", "updated_at"},
    "market_chip_daily": {"created_at", "updated_at"},
    "resource_market_instrument": {"created_at", "updated_at"},
    "kr_market_index": {"created_at", "updated_at"},
    "ai_report": {"created_at", "updated_at"},
    "ai_tool_call": {"started_at", "ended_at", "created_at"},
    "macro_series_observation": {"fetched_at", "created_at", "updated_at"},
    "us_company_profile": {"fetched_at", "created_at", "updated_at"},
    "us_corporate_event": {"first_seen_at", "last_seen_at", "fetched_at", "created_at", "updated_at"},
    "us_sec_reporting_owner": {"first_seen_at", "last_seen_at", "created_at", "updated_at"},
    "us_sec_ownership_sync_state": {"last_checked_at", "last_success_at", "created_at", "updated_at"},
    "taiwan_etf_pcf_snapshot": {"source_updated_at", "fetched_at", "created_at", "updated_at"},
    "taiwan_etf_pcf_component": {"created_at", "updated_at"},
    "radar_feature_snapshot": {"effective_at","available_at","source_available_at","observed_at","created_at"},
    "radar_rule_evaluation": {"decision_at","evaluated_at","created_at"},
    "radar_signal_event": {"created_at","updated_at"},
    "radar_outcome_path": {"evaluated_at","created_at","updated_at"},
    "radar_outcome_event_link": {"created_at"},
    "radar_rule_config": {"created_at","updated_at"},
    "radar_evaluation_event_link": {"created_at"},
    "radar_watchlist_projection": {"created_at"},
    "radar_universe_observation": {"observed_at","created_at","updated_at"},
    "watchlist_radar_snapshot_run": {"created_at","updated_at"},
    "watchlist_radar_snapshot_item": {"created_at","updated_at"},
    "watchlist_radar_outcome": {"evaluated_at","created_at","updated_at"},
    "taiwan_market_minute_state": {"created_at","updated_at"},
    "taiwan_index_minute_snapshot": {"created_at","updated_at"},
    "taiwan_intraday_stock_state": {"created_at","updated_at"},
    "taiwan_price_map_snapshot": {"claimed_at","published_at","retry_after"},
    "broker_branch_behavior_feature_snapshot": {"computed_at","created_at","updated_at"},
    "tw_financial_filing": {"filed_at","fetched_at","known_at","created_at","updated_at"},
    "tw_financial_parse_run": {"parsed_at","reviewed_at","created_at","updated_at"},
    "tw_financial_parse_run_review": {"decided_at","created_at"},
    "tw_financial_statement_fact": {"created_at","updated_at"},
    "tw_financial_normalized_fact": {"derived_at","created_at","updated_at"},
    "tw_financial_basis_assessment": {"reviewed_at","known_at","created_at","updated_at"},
    "tw_financial_corporate_action": {"announced_at","created_at","updated_at"},
    "market_dataset_coverage_checkpoint": {"last_attempt_at","last_success_at","next_retry_at","checked_at","created_at","updated_at"},
    "market_refresh_priority": {"requested_at","expires_at"},
    "cross_market_signal_snapshot": {"decision_at","source_cutoff_at","materialized_at","created_at"},
    "dispatch_recipient_group": {"created_at","updated_at"},
    "dispatch_delivery": {"sent_at","created_at","updated_at"},
    "dispatch_schedule_run": {"scheduled_for","next_action_at","claimed_at","queued_at","sending_at","sent_at",
                              "skipped_at","created_at","updated_at"},
    "dispatch_schedule": {"next_run_at","last_queued_at","last_sent_at","last_skipped_at","archived_at",
                          "last_run_at","last_success_at","last_error_at","created_at","updated_at"},
    "us_sec_ownership_filing": {"accepted_at","fetched_at","created_at","updated_at"},
    "crypto_market_cap_snapshot": {"fetched_at","created_at","updated_at"},
    "source_health_snapshot": {"checked_at","created_at","updated_at"},
    "resource_ohlcv_bar": {"bar_time", "fetched_at", "created_at", "updated_at"},
    "resource_quote_snapshot": {"event_time", "fetched_at", "created_at", "updated_at"},
    "us_daily_price": {"fetched_at", "created_at", "updated_at"},
    "us_quote_snapshot": {"event_at", "received_at", "fetched_at", "created_at", "updated_at"},
    "market_intraday_bar_lineage": {"created_at", "updated_at", "received_at", "fetched_at"},
    "us_intraday_observation_state": {"observed_fetched_at"},
    "portfolio_receipt": {"recorded_at"},
    "portfolio_holding": {"observed_at", "confirmed_at", "source_updated_at", "created_at", "updated_at"},
    "taiwan_index_contract_snapshot": {"created_at", "updated_at"},
    "taiwan_futures_quote_snapshot": {"created_at", "updated_at"},
    "taiwan_futures_intraday_bar": {"created_at", "updated_at"},
    "taiwan_futures_daily_bar": {"created_at", "updated_at"},
    "taiwan_option_chain_daily": {"fetched_at", "created_at", "updated_at"},
    "taiwan_derivatives_large_trader_daily": {"fetched_at", "created_at", "updated_at"},
    "taiwan_futures_term_structure_daily": {"fetched_at", "created_at", "updated_at"},
    "taiwan_market_index_directory_snapshot": {"fetched_at", "created_at", "updated_at"},
    "taiwan_market_index_directory_item": {"created_at"},
    "data_quality_check": {"created_at"},
    "jp_bar_evidence": {"start_at", "end_at", "available_at"},
    "jp_stock_master": {"first_seen_at", "last_seen_at", "created_at", "updated_at"},
    "kr_stock_master": {"first_seen_at", "last_seen_at", "created_at", "updated_at"},
    "jp_company_fundamental": {"fetched_at", "created_at", "updated_at"},
    "jp_daily_price": {"fetched_at", "created_at", "updated_at"},
    "kr_daily_price": {"fetched_at", "created_at", "updated_at"},
    "kr_index_daily_price": {"fetched_at", "created_at", "updated_at"},
    "us_sec_company_fact": {"fetched_at", "created_at", "updated_at"},
    "us_short_volume_daily": {"fetched_at", "created_at", "updated_at"},
    "institutional_trade_daily": {"created_at", "updated_at"},
    "shareholding_distribution_weekly": {"created_at", "updated_at"},
    "broker_branch_trade_daily": {"created_at", "updated_at"},
    "broker_branch_snapshot_quality": {"fetched_at", "created_at", "updated_at"},
    "us_stock_master": {"first_seen_at", "last_seen_at", "created_at", "updated_at"},
    "stock_master": {"first_seen_at", "last_seen_at", "created_at", "updated_at"},
    "taiwan_etf_profile": {"fetched_at", "created_at", "updated_at"},
    "taiwan_etf_nav_daily": {"fetched_at", "created_at", "updated_at"},
    "taiwan_etf_inav_snapshot": {"observed_at", "fetched_at", "created_at", "updated_at"},
    "taiwan_issued_shares_daily": {"created_at", "updated_at"},
    "stock_profile": {"created_at", "updated_at"},
    "margin_trading_daily": {"created_at", "updated_at"},
    "us_sec_ingestion_checkpoint": {"started_at", "completed_at", "created_at", "updated_at"},
    "us_sec_dataset_release": {"checked_at", "downloaded_at", "created_at", "updated_at"},
    "us_sec_13f_warehouse_partition": {"created_at", "updated_at"},
    "us_sec_13f_manager": {"created_at", "updated_at"},
    "us_sec_13f_filing": {"created_at", "updated_at"},
    "us_sec_13f_other_manager": {"created_at"},
    "us_sec_13f_symbol_quarter": {"computed_at"},
    "us_security_identifier_map": {"checked_at", "created_at", "updated_at"},
    "us_sec_filing_reporting_owner": {"created_at", "updated_at"},
    "us_sec_ownership_transaction": {"created_at"},
    "us_sec_ownership_position": {"created_at"},
    "us_sec_ownership_footnote": {"created_at"},
}

# Watchlist catalog owners use the model's UTC creation/update defaults.
for _market in ("", "us_", "jp_", "kr_"):
    for _relation in ("watchlist_group", "watchlist_item"):
        UTC_COLUMNS[_market + _relation] = {"created_at", "updated_at"}

# crypto_market.sources decodes epochs into aware UTC datetimes. The persistence
# owner also uses UTC for bucket boundaries and its ingestion timestamps.
for _name, _clocks in {
    "crypto_derivatives_metric": {"next_funding_time", "event_time", "fetched_at"},
    "crypto_derivatives_metric_history": {"next_funding_time", "event_time", "sampled_at", "fetched_at"},
    "crypto_liquidity_history": {"event_time", "sampled_at", "fetched_at"},
    "crypto_long_short_ratio_history": {"event_time", "sampled_at", "fetched_at"},
    "crypto_ohlcv_bar": {"bar_time", "fetched_at"},
    "crypto_order_book_snapshot": {"event_time", "fetched_at"},
    "crypto_spread_history": {"observed_at", "sampled_at"},
    "crypto_spread_snapshot": {"observed_at"},
    "crypto_ticker_history": {"event_time", "sampled_at", "fetched_at"},
    "crypto_ticker_snapshot": {"event_time", "fetched_at"},
}.items():
    UTC_COLUMNS[_name] = _clocks | {"created_at", "updated_at"}

TAIPEI_COLUMNS = {
    "taiwan_index_minute_snapshot": {"event_time","minute_at"},
    "taiwan_intraday_stock_state": {"event_time","snapshot_as_of","price_as_of"},
    "taiwan_market_minute_state": {"minute_at","breadth_snapshot_as_of","breadth_oldest_price_as_of","breadth_newest_price_as_of"},
    "taiwan_index_contract_snapshot": {"scheduled_at", "captured_at"},
    "taiwan_futures_quote_snapshot": {"quote_time", "fetched_at"},
    "taiwan_futures_intraday_bar": {"bar_time"},
    "taiwan_futures_daily_bar": {"fetched_at"},
    "tw_intraday_repair_item": {"scanned_at", "normal_attempted_at"},
}

# These transaction owners persist provider event clocks separately from UTC
# receipt clocks. Their normal readers attach Taipei only to the event field.
TW_SNAPSHOT_EVENTS = {
    "taiwan_current_index_snapshot": ("event_at", ("twse_mis","fugle_marketdata","yahoo_finance_chart")),
    "taiwan_current_breadth_snapshot": ("event_at", ("twse_mis",)),
    "taiwan_stock_auction_snapshot": ("event_at", ("kgi_superpy","twse_mis")),
    "taiwan_stock_depth_snapshot": ("event_at", ("kgi_superpy","twse_mis")),
    "taiwan_stock_quote_snapshot": ("quote_time", ("kgi_superpy","twse_mis","fugle_marketdata")),
}
for _relation in TW_SNAPSHOT_EVENTS:
    UTC_COLUMNS[_relation] = {"received_at","fetched_at","created_at","updated_at"}


def _health_observation_zone():
    # _snapshot_values copies latest_fetched_at, then latest_updated_at. The
    # older cache encodes bare UTC receipt/update fields for the listed owners.
    value = "coalesce(nullif(s.snapshot_json::jsonb->>'latest_fetched_at',''),s.snapshot_json::jsonb->>'latest_updated_at')"
    return f"""CASE WHEN ({value})::timestamp=s.latest_observed_at::timestamp THEN CASE
        WHEN ({value}) ~ '(Z|[+]00:00)$' THEN 'UTC'
        WHEN ({value}) ~ '[+]08:00$' THEN 'Asia/Taipei'
        WHEN ({value}) !~ '(Z|[+-][0-9]{{2}}:[0-9]{{2}})$' AND (
            (s.market='tw' AND s.resource IN ('broker_branch_trade_daily','financial_metric_quarterly',
             'institutional_trade_daily','margin_trading_daily','market_chip_daily','market_daily_price',
             'market_intraday_bar_1m','monthly_revenue','shareholding_distribution_weekly','stock_master',
             'taiwan_market_minute_state','taiwan_stock_quote_snapshot'))
            OR (s.market='us' AND s.resource IN ('daily_price','macro_series','profile','sec_facts',
             'sec_insider_transactions','sec_institutional_holdings','short_volume','symbol_master'))
            OR (s.market='kr' AND s.resource IN ('daily_price','index_daily_price','symbol_master'))
            OR (s.market='jp' AND s.resource IN ('daily_price','fundamentals','symbol_master')))
            THEN 'UTC' ELSE 'OMI/Unclassified_Clock' END ELSE 'OMI/Unclassified_Clock' END"""


def quote_clock(row):
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    from omi_postgres_audit import _clock_evidence

    pk, stored, created, updated, payload, trade_day, slot, scheduled, quote = row
    content = json.loads(payload) if payload else {}
    local = ZoneInfo("Asia/Taipei")
    if datetime.fromisoformat(scheduled) != datetime.fromisoformat(f"{trade_day}T{slot}"):
        raise ValueError("Quote schedule does not match its slot")
    if quote:
        value = datetime.fromisoformat(quote)
        instant = value if value.tzinfo else value.replace(tzinfo=local)
        if instant not in set(_clock_evidence(content.get("quote_time"))):
            raise ValueError("Quote time missing exchange evidence")
    wall = datetime.fromisoformat(stored)
    if wall.tzinfo:
        zone = "explicit"
    else:
        evidence = set(_clock_evidence(content))
        zones = [name for name, tz in (("UTC", timezone.utc), ("Asia/Taipei", local))
                 if wall.replace(tzinfo=tz) in evidence]
        zone = zones[0] if len(zones) == 1 else "unknown"
    return pk, stored, created, updated, sha256((payload or "").encode()).hexdigest(), zone


def capture_evidence(pg, schema, *, record=False):
    if schema not in ("stage", "pg_temp"):
        raise ValueError("Invalid clock source")
    rows = pg.execute(f"""SELECT id,captured_at,created_at,updated_at,payload_json,trade_date,
                         capture_slot,scheduled_at,quote_time FROM {schema}.taiwan_quote_contract_snapshot
                         ORDER BY id""")
    expected = [quote_clock(row) for row in rows]
    if record:
        with pg.cursor() as cursor:
            cursor.executemany("""INSERT INTO omi_release.quote_clock_evidence
                VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                [(schema, *row) for row in expected])
    actual = pg.execute("""SELECT snapshot_id,captured_text,created_text,updated_text,payload_sha256,
                           capture_zone FROM omi_release.quote_clock_evidence
                           WHERE phase=%s ORDER BY snapshot_id""", (schema,)).fetchall()
    if actual != expected:
        raise ValueError("Quote clock evidence mismatch")


def projection(table, *, unresolved=None, source_schema="stage"):
    expressions = []
    for col in table.columns:
        ref = f"s.{ident(col.name)}"
        if isinstance(col.type, sa.DateTime) and col.type.timezone:
            if (table.name, col.name) == ("market_intraday_bar", "bar_time"):
                zone = bar_zone("s")
            elif (table.name, col.name) == ("market_intraday_bar_lineage", "event_at"):
                zone = bar_zone("b")
            elif (table.name, col.name) == ("crypto_market_cap_snapshot", "last_updated"):
                zone = """CASE WHEN (s.raw_payload_json::jsonb->>'last_updated') ~ '(Z|[+]00:00)$'
                    AND (s.raw_payload_json::jsonb->>'last_updated')::timestamp=s.last_updated::timestamp
                    THEN 'UTC' ELSE 'OMI/Unclassified_Clock' END"""
            elif table.name == "taiwan_quote_contract_snapshot":
                if col.name in {"scheduled_at", "quote_time"}:
                    zone = "'Asia/Taipei'"
                elif col.name in {"captured_at", "created_at", "updated_at"}:
                    # An earlier creation time cannot inherit a later attempt's clock.
                    # Unresolved wall times remain NULL, with original text in release custody.
                    phase = "stage" if source_schema == "stage" else "pg_temp"
                    zone = f"""(SELECT nullif(e.capture_zone,'unknown')
                              FROM omi_release.quote_clock_evidence e
                              WHERE e.phase='{phase}' AND e.snapshot_id=s.id AND {ref}=e.captured_text)"""
                else:
                    raise ValueError("Unclassified quote contract timestamp")
            elif (table.name, col.name) == ("source_health_snapshot", "latest_observed_at"):
                zone = _health_observation_zone()
            elif (table.name, col.name) == ("source_health_snapshot", "latest_event_at"):
                zone = f"""CASE WHEN s.latest_event_at=s.checked_at OR EXISTS(
                    SELECT FROM {ident(source_schema)}.provider_event e WHERE e.id=s.latest_event_id
                    AND s.latest_event_at IN (e.event_time,e.observed_at))
                    THEN 'UTC' ELSE 'OMI/Unclassified_Clock' END"""
            elif table.name in TW_SNAPSHOT_EVENTS and col.name == TW_SNAPSHOT_EVENTS[table.name][0]:
                allowed = ",".join(f"'{provider}'" for provider in TW_SNAPSHOT_EVENTS[table.name][1])
                zone = f"CASE WHEN s.provider IN ({allowed}) THEN 'Asia/Taipei' ELSE 'OMI/Unclassified_Clock' END"
            elif (table.name, col.name) == ("us_daily_price", "event_at"):
                # price_store writes the US session close in exchange time.
                # daily_price_transaction converts acquired events to UTC.
                zone = """CASE
                    WHEN s.raw_contract_version=s.provider || '.legacy_compat.v1' THEN 'America/New_York'
                    WHEN s.raw_contract_version IN ('alpaca.stock_bars.v2','alphavantage.daily.v1','yahoo.chart.v8')
                        THEN 'UTC'
                    ELSE 'OMI/Unclassified_Clock' END"""
            elif (table.name, col.name) == ("tw_intraday_scheduler_state", "updated_at"):
                zone = "CASE WHEN s.revision=0 THEN 'UTC' WHEN s.revision>0 THEN 'Asia/Taipei' ELSE 'OMI/Unclassified_Clock' END"
            elif (table.name, col.name) == ("tw_intraday_repair_item", "updated_at"):
                zone = "CASE WHEN s.updated_at=s.scanned_at THEN 'Asia/Taipei' ELSE 'OMI/Unclassified_Clock' END"
            elif (table.name, col.name) == ("tw_intraday_repair_item", "next_check_at"):
                # Historical max() could preserve the offset of an independent
                # retry. Only admit the two wall times witnessed by the scan.
                zone = """CASE WHEN s.next_check_at::timestamp-s.scanned_at::timestamp
                    IN (interval '0',interval '5 minutes') THEN 'Asia/Taipei'
                    ELSE 'OMI/Unclassified_Clock' END"""
            elif col.name in UTC_COLUMNS.get(table.name, set()):
                zone = "'UTC'"
            elif col.name in TAIPEI_COLUMNS.get(table.name, set()):
                zone = "'Asia/Taipei'"
            else:
                if unresolved is None:
                    raise ValueError(f"Unclassified clock: {table.name}.{col.name}")
                unresolved.append(ident(col.name))
                # NULLs and values carrying their own offset have no ambiguity.
                # The preflight rejects any unclassified naive value.
                zone = "'OMI/Unclassified_Clock'"
            ref = (f"CASE WHEN {ref} ~ '(Z|[+-][0-9]{{2}}:[0-9]{{2}})$' THEN {ref}::timestamptz "
                   f"ELSE {ref}::timestamp AT TIME ZONE ({zone}) END")
        elif isinstance(col.type, (sa.DateTime, sa.Date, sa.Time)):
            kind = "timestamp" if isinstance(col.type, sa.DateTime) else ("date" if isinstance(col.type, sa.Date) else "time")
            ref += "::" + kind
        expressions.append(f"{ref} AS {ident(col.name)}")
    return ",".join(expressions)


def _bar_clock_join(schema):
    if schema == "pg_temp":
        # The final view overlays changed rows on stage via UNION ALL. Keep
        # this lookup correlated: flattening it under EXISTS can rescan the
        # entire overlay for each lineage row instead of using the two PKs.
        return (" JOIN LATERAL (SELECT market,provider,source FROM pg_temp.market_intraday_bar"
                " WHERE id=s.bar_id OFFSET 0) b ON true")
    return f" JOIN {ident(schema)}.market_intraday_bar b ON b.id=s.bar_id"


def _projected_range(table, columns, part, *, source_schema="stage"):
    relation = ident(source_schema) + "." + ident(table.name) + " s"
    if table.name == "market_intraday_bar_lineage":
        relation += _bar_clock_join(source_schema)
    keys = list(table.primary_key)
    if len(keys) == 1 and pg_type(keys[0]) == "bigint":
        width = 2000 if table.name in {"raw_fetch_result", "ai_report"} else 100000
        relation += f" WHERE s.{ident(keys[0].name)} BETWEEN {int(part)} AND {min(part + width-1, 2**63-1)}"
    return f"SELECT {columns} FROM {relation}"


def _historical_only(pg):
    if (pg.execute("SELECT to_regclass('stage._applied_delta') IS NOT NULL").fetchone()[0]
            and pg.execute("SELECT EXISTS(SELECT FROM stage._applied_delta)").fetchone()[0]):
        raise RuntimeError("Final data installed; historical operation refused")


def require_private_guards(pg):
    if pg.execute("""SELECT EXISTS(SELECT FROM pg_class c, LATERAL
        aclexplode(coalesce(c.relacl,acldefault('r',c.relowner))) g
        WHERE c.relnamespace='omi'::regnamespace AND c.relkind='r' AND
        (c.relowner<>current_user::regrole OR g.grantee<>c.relowner))
        OR EXISTS(SELECT FROM pg_trigger WHERE tgrelid IN
        (SELECT oid FROM pg_class WHERE relnamespace='omi'::regnamespace) AND tgenabled<>'O')""").fetchone()[0]:
        raise RuntimeError("Private target with intact guards required")


def _has_mismatch(pg, table, projected):
    match = " AND ".join(f"t.{ident(c.name)}=p.{ident(c.name)}" for c in table.primary_key)
    differs = " OR ".join(f"t.{ident(c.name)} IS DISTINCT FROM p.{ident(c.name)}" for c in table.columns)
    first_key = ident(next(iter(table.primary_key)).name)
    return pg.execute(f"""SELECT EXISTS(SELECT FROM ({projected}) p LEFT JOIN omi.{ident(table.name)} t
                         ON {match} WHERE t.{first_key} IS NULL OR {differs})""").fetchone()[0]


def _sequence(pg, schema, table):
    seq = pg.execute("""SELECT c.relname FROM pg_class c WHERE c.oid=
        pg_get_serial_sequence(%s,%s)::regclass AND c.relnamespace=%s::regnamespace""",
        (schema + "." + ident(table.name), table.autoincrement_column.name, schema)).fetchone()
    if not seq:
        raise RuntimeError("Missing identity")
    return schema + "." + ident(seq[0])


def _materialize(pg, table, parts, columns, expected, check):
    name = ident(table.name)
    fields = ",".join(ident(c.name) for c in table.columns)
    done = dict(pg.execute("SELECT part,digest FROM stage._typed_range WHERE relation=%s", (table.name,)))
    if not done and pg.execute(f"SELECT 1 FROM omi.{name} LIMIT 1").fetchone():
        raise RuntimeError(f"Unreceipted target: {table.name}")
    if not set(done) <= {r[0] for r in parts}:
        raise RuntimeError(f"Unknown typed range: {table.name}")
    for part, rows, digest in parts:
        check()
        if part in done:
            if done[part] != digest:
                raise RuntimeError("Source range changed")
            continue
        projected = _projected_range(table, columns, part)
        with pg.transaction():
            # The SQLite backup already contains every trigger-maintained row.
            # Keep FK, unique and check constraints active. Restore user guards
            # before committing and releasing this table's exclusive lock.
            pg.execute(f"ALTER TABLE omi.{name} DISABLE TRIGGER USER")
            actual = pg.execute(f"INSERT INTO omi.{name} ({fields}) {projected}").rowcount
            pg.execute(f"ALTER TABLE omi.{name} ENABLE TRIGGER USER")
            if actual != rows or _has_mismatch(pg, table, projected):
                raise ValueError(f"Typed content mismatch: {table.name} part {part}")
            pg.execute("INSERT INTO stage._typed_range VALUES (%s,%s,%s)", (table.name,part,digest))
    with pg.transaction():
        if pg.execute(f"SELECT count(*) FROM omi.{name}").fetchone()[0] != expected:
            raise ValueError(f"Typed count mismatch: {table.name}")
        if table.autoincrement_column is not None:
            value, called = pg.execute("SELECT last_value,is_called FROM " + _sequence(pg, "stage", table)).fetchone()
            if called:
                raise RuntimeError("Stage identity was used after verification")
            pg.execute(f"ALTER SEQUENCE {_sequence(pg, 'omi', table)} RESTART WITH {int(value)}")
        pg.execute("INSERT INTO stage._typed_complete VALUES (%s,%s)", (table.name,expected))


def verify_typed(pg, tables, identity, receipt, check, *, relation=None):
    """Read back historical rows in a stable target and compare every projected column."""
    if not pg.execute("SELECT pg_try_advisory_lock_shared(%s)", (LOCK,)).fetchone()[0]:
        raise RuntimeError("Wait for the current materialization receipt")
    _historical_only(pg)
    expected = {r["table"]:(r["rows"],r["digest"]) for r in receipt["verified"]}
    if (pg.execute("SELECT contract,snapshot,ddl FROM stage._origin").fetchall() != [identity]
            or set(expected) != set(tables) or receipt["source"] != identity[1]):
        raise ValueError("Backup origin or table inventory mismatch")
    if pg.execute("SELECT EXISTS(SELECT FROM omi_release.main_publication)").fetchone()[0]:
        raise RuntimeError("Snapshot verification requires an unpublished target")
    completed = dict(pg.execute("SELECT relation,rows FROM stage._typed_complete"))
    if not completed.keys() <= tables.keys():
        raise ValueError("Unknown completed table")
    if relation is not None and relation not in completed:
        raise ValueError("Requested historical table is incomplete")
    counts = {}
    for name, table in tables.items():
        if name not in completed or (relation is not None and name != relation):
            continue
        columns = projection(table, unresolved=[])
        chain = sha256()
        total = 0
        with pg.transaction():
            pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            if name == "taiwan_quote_contract_snapshot":
                capture_evidence(pg, "stage")
            parts = pg.execute("""SELECT r.part,r.rows,r.digest,t.digest FROM stage._range r
                LEFT JOIN stage._typed_range t USING (relation,part) WHERE r.relation=%s ORDER BY r.part""",
                               (name,)).fetchall()
            for part, rows, digest, copied in parts:
                check()
                if copied != digest or _has_mismatch(pg, table, _projected_range(table,columns,part)):
                    raise ValueError(f"Historical range verification failed: {name}, part {part}")
                chain.update(f"{part}:{rows}:{digest}\n".encode())
                total += rows
            if ((total,chain.hexdigest()) != expected[name] or total != completed[name]
                    or total != pg.execute(f"SELECT count(*) FROM omi.{ident(name)}").fetchone()[0]):
                raise ValueError(f"Historical table verification failed: {name}")
            if table.autoincrement_column is not None:
                states = [pg.execute("SELECT last_value,is_called FROM " + _sequence(pg,schema,table)).fetchone()
                          for schema in ("stage","omi")]
                if states[0] != states[1] or states[0][1]:
                    raise ValueError(f"Historical identity verification failed: {name}")
        counts[name] = total
        print(json.dumps(dict(verified_table=name, rows=total)), flush=True)
    return dict(tables=len(counts), rows=sum(counts.values()), pending=sorted(set(tables)-set(counts)),
                scope="completed_historical_tables" if relation is None else "selected_historical_table",
                selected=relation, final_sync=False, runtime_authorized=False)


def materialize(pg, tables, identity, check, snapshot_receipt):
    from postgres.catalog import head_revision
    if not pg.execute("SELECT pg_try_advisory_lock(%s)", (LOCK,)).fetchone()[0]:
        raise RuntimeError("Another migration owns this target")
    _historical_only(pg)
    if pg.execute("SELECT contract,snapshot,ddl FROM stage._origin").fetchall() != [identity]:
        raise ValueError("Stage origin mismatch")
    metadata = {n:(rows,d) for n, rows, d in pg.execute("SELECT relation,rows,digest FROM stage._verified")}
    expected = {r["table"]:(r["rows"],r["digest"]) for r in snapshot_receipt["verified"]}
    if set(tables) != set(metadata) or expected != metadata or snapshot_receipt["source"] != identity[1]:
        raise ValueError("Verified backup receipt mismatch")
    if pg.execute("SELECT version_num FROM omi.omi_pg_revision").fetchall() != [(head_revision(),)]:
        raise ValueError("Unexpected target revision")
    if pg.execute("SELECT EXISTS(SELECT FROM omi_release.main_publication)").fetchone()[0]:
        raise RuntimeError("Historical materialization requires an unpublished target")
    require_private_guards(pg)
    with pg.transaction():
        pg.execute("""CREATE TABLE IF NOT EXISTS stage._typed_range
            (relation text,part bigint,digest text NOT NULL,PRIMARY KEY(relation,part))""")
        pg.execute("""CREATE TABLE IF NOT EXISTS stage._typed_complete
            (relation text PRIMARY KEY, rows bigint NOT NULL)""")
    done = {r[0] for r in pg.execute("SELECT relation FROM stage._typed_complete")}
    deps = {n:set() for n in tables}
    for child,parent in pg.execute("""SELECT c.relname,p.relname FROM pg_constraint k
        JOIN pg_class c ON c.oid=k.conrelid JOIN pg_class p ON p.oid=k.confrelid
        WHERE k.connamespace='omi'::regnamespace AND k.contype='f' AND c.oid<>p.oid"""):
        deps[child].add(parent)
    pending = set(tables) - done
    started_tables = {r[0] for r in pg.execute("SELECT DISTINCT relation FROM stage._typed_range")}
    while pending:
        progressed = False
        for name in sorted(pending, key=lambda n:(n not in started_tables,metadata[n][0],n)):
            if not deps[name] <= done:
                continue
            unresolved = []
            columns = projection(tables[name], unresolved=unresolved)
            if unresolved and metadata[name][0]:
                condition = " OR ".join(f"{c} !~ '(Z|[+-][0-9]{{2}}:[0-9]{{2}})$'" for c in unresolved)
                if pg.execute(f"SELECT EXISTS(SELECT FROM stage.{ident(name)} WHERE {condition})").fetchone()[0]:
                    continue
            started = monotonic()
            parts = pg.execute("SELECT part,rows,digest FROM stage._range WHERE relation=%s ORDER BY part",
                               (name,)).fetchall()
            chain = sha256()
            for part, rows, digest in parts:
                chain.update(f"{part}:{rows}:{digest}\n".encode())
            if (sum(p[1] for p in parts),chain.hexdigest()) != metadata[name]:
                raise ValueError(f"Source range chain mismatch: {name}")
            try:
                if name == "taiwan_quote_contract_snapshot":
                    with pg.transaction():
                        capture_evidence(pg, "stage", record=True)
                _materialize(pg,tables[name],parts,columns,metadata[name][0],check)
            except Exception as exc:
                # psycopg DETAIL may contain private evidence. Keep only
                # object/constraint names and the machine-readable class.
                constraint = getattr(getattr(exc, "diag", None), "constraint_name", None)
                raise RuntimeError(f"Typed load {name}: {type(exc).__name__}, "
                                   f"sqlstate={getattr(exc, 'sqlstate', None)}, constraint={constraint}") from None
            pending.remove(name)
            done.add(name)
            progressed = True
            print(json.dumps(dict(typed=name,rows=metadata[name][0],seconds=round(monotonic()-started,3))),flush=True)
        if not progressed:
            break
    print(json.dumps(dict(typed_tables=len(done), pending_tables=sorted(pending),
                          status="partial" if pending else "snapshot_materialized",
                          final_sync=False, runtime_authorized=False)),flush=True)
    if pending:
        raise RuntimeError("Snapshot materialization incomplete; see pending table receipt above")
