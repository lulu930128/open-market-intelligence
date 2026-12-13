from __future__ import annotations

from datetime import date, datetime, timezone
import hashlib
import json
from xml.etree.ElementTree import ParseError

from sqlalchemy import Boolean, Text, and_, cast, column, func, literal, or_, select
from sqlalchemy.orm import Session

from app.db.models import FetchLog, RawFetchResult, SourceRegistry, USStockMaster, utc_now
from app.db.postgres_coordination import reserve_market_writes
from app.db.query_expressions import json_boolean
from app.us_market.errors import USStockNotFoundError
from app.us_market.sources import USSymbolRecord, normalize_us_symbol, parse_symbol_directories
from app.us_market.providers import nasdaq, sec


def us_common_stock_universe_filters(table=USStockMaster) -> tuple:
    """One active ordinary-stock scope for coverage and classification reads.

    Older master rows have an unknown ETF flag; asset_type=stock remains their
    positive identity evidence. An explicit ETF flag always excludes the row.
    """
    name = func.lower(func.coalesce(table.security_name, ""))
    excluded_name_patterns = (
        "% preferred%", "% preference share%", "% pfd %", "% warrant%", "% rights%", "% units%", "% right",
        "% unit", "% - unit.", "% unit certificates%", "% note unit %",
        "% notes due %", "% subordinated notes%", "% exchange-traded notes%",
        "% obligation notes %", "% debentures%", "% mortgage bonds%",
        "% etn", "% etn %", "% etns %",
    )
    return (
        table.is_active.is_(True),
        func.lower(table.asset_type) == "stock",
        table.is_etf.is_not(True),
        table.is_test_issue.is_(False),
        # Nasdaq ACT uses $A...$Z for preferred classes and its integrated
        # symbol uses -A...-Z for the same instrument. Common .A/.B survive.
        ~((func.coalesce(table.listing_source, "") == "nasdaq_trader")
          & table.symbol.like("%$%")
          & (func.coalesce(table.nasdaq_symbol, "") == func.replace(table.symbol, "$", "-"))),
        # Nasdaq's non-ETF list includes debt and derivatives. Match explicit
        # instrument terms, preserving ordinary names such as Manchester United.
        *(~name.like(pattern) for pattern in excluded_name_patterns),
    )

_DIRECTORY_SOURCE = "nasdaq_trader.symbol_directory"
DIRECTORY_WRITE_KEY = "source:" + _DIRECTORY_SOURCE
_DIRECTORY_VERSION = "nasdaq_symbol_directory.v1"


def _directory_log_name(day: date) -> str:
    # The source's File Creation Time determines this date, even after midnight.
    return f"us_market.nasdaq_listing_directory.{day.isoformat()}"


def directory_receipts(db: Session, day: date, available_at: datetime | None = None):
    logs = db.query(FetchLog.id).filter(FetchLog.job_name == _directory_log_name(day), FetchLog.status == "success")
    if available_at is not None:
        logs = logs.filter(FetchLog.ended_at <= available_at)
    fetch_id = logs.order_by(FetchLog.ended_at.desc(), FetchLog.id.desc()).limit(1).scalar()
    if fetch_id is None:
        return []
    return (db.query(RawFetchResult.id, RawFetchResult.url, RawFetchResult.content_hash)
            .join(SourceRegistry, SourceRegistry.id == RawFetchResult.source_id)
            .filter(SourceRegistry.source_name == _DIRECTORY_SOURCE, RawFetchResult.fetch_log_id == fetch_id,
                    RawFetchResult.status_code == 200, RawFetchResult.parser_version == _DIRECTORY_VERSION)
            .order_by(RawFetchResult.url).all())


def _persist_directory(db: Session, evidence: dict) -> dict:
    day = evidence["source_date"]
    fetched_at = evidence["fetched_at"]
    files = sorted(evidence["files"])
    hashes = {url: hashlib.sha256(body.encode("utf-8")).hexdigest() for url, body, _ in files}
    prior = directory_receipts(db, day)
    if {row.url: row.content_hash for row in prior} == hashes:
        return {"source_date": day.isoformat(), "raw_result_ids": [row.id for row in prior]}
    ids = _save_catalog_files(db, source_name=_DIRECTORY_SOURCE, endpoint=nasdaq.NASDAQ_LISTED_URL,
                             job_name=_directory_log_name(day), fetched_at=fetched_at,
                             files=[(url, body, hashes[url]) for url, body, _ in files],
                             version=_DIRECTORY_VERSION, content_type="text/plain")
    return {"source_date": day.isoformat(), "raw_result_ids": ids}


def _save_catalog_files(db, *, source_name, endpoint, job_name, fetched_at, files, version, content_type):
    source = db.query(SourceRegistry).filter_by(source_name=source_name).one_or_none()
    if source is None:
        source = SourceRegistry(source_name=source_name, source_type="api", category="market_data",
                                endpoint_url=endpoint, auth_type="none", reliability_level="official")
        db.add(source)
        db.flush()
    log = FetchLog(source_id=source.id, job_name=job_name, status="success",
                   started_at=fetched_at, ended_at=fetched_at)
    db.add(log)
    db.flush()
    receipts = [RawFetchResult(source_id=source.id, fetch_log_id=log.id, fetched_at=fetched_at, url=url,
                   method="GET", status_code=200, content_type=content_type, content_hash=digest,
                   raw_text=body, parser_version=version) for url, body, digest in files]
    db.add_all(receipts)
    db.flush()
    return [raw.id for raw in receipts]


_HALT_SOURCE = "nasdaq_trader.trade_halts"
HALT_WRITE_KEY = "source:" + _HALT_SOURCE
_HALT_VERSION = "nasdaq_trade_halts.v1"


def _halt_evidence(body, day, fetched_at):
    from app.us_market.trading_calendar import US_MARKET_TIMEZONE, US_SESSION_OPEN_TIME, us_session_close_time

    published, records = nasdaq.parse_trade_halts(body)
    opening = datetime.combine(day, US_SESSION_OPEN_TIME, US_MARKET_TIMEZONE)
    closing = datetime.combine(day, us_session_close_time(day), US_MARKET_TIMEZONE)
    if not closing <= published <= fetched_at:
        raise ValueError("NASDAQ_HALT_PUBLICATION_OUTSIDE_KNOWLEDGE_WINDOW")
    halted = {r["symbol"]: {"venue": r["venue"], "reason_code": r["reason_code"],
              "halt_at": r["halt_at"].isoformat(),
              "resumption_trade_at": r["resumption_trade_at"].isoformat() if r["resumption_trade_at"] else None}
              for r in records if r["resumption_confirmed"] and r["halt_at"] <= opening and (
                  r["resumption_trade_at"] is None or r["resumption_trade_at"] >= closing)}
    return {"published_at": published.isoformat(), "full_session_halts": halted,
            "incomplete_resumption_count": sum(not r["resumption_confirmed"] for r in records)}


def read_eod_halts(db, day, available_at):
    return read_eod_trading_evidence(db, day, available_at)[0]


def _project_halt_receipt(row, day):
    if row is None:
        return {"status": "unverified"}
    if not row.raw_text or hashlib.sha256(row.raw_text.encode()).hexdigest() != row.content_hash:
        return {"status": "unverified", "reason": "NASDAQ_HALT_RAW_HASH_MISMATCH"}
    try:
        evidence = _halt_evidence(row.raw_text, day, row.fetched_at.replace(tzinfo=timezone.utc))
    except (ValueError, ParseError) as exc:
        return {"status": "unverified", "raw_result_id": row.id, "reason": str(exc)}
    return {"status": "observed", "raw_result_id": row.id, **evidence}


def refresh_eod_halts(db, day, *, now, timeout_seconds):
    from app.db.write_coordination import run_with_sqlite_write_retry

    if db.new or db.dirty or db.deleted:
        raise ValueError("NASDAQ_HALT_REFRESH_REQUIRES_CLEAN_SESSION")
    existing = read_eod_halts(db, day, now)
    db.rollback()
    if existing["status"] == "observed":
        return {**existing, "external_call_count": 0}
    body = nasdaq.fetch_trade_halts(timeout_seconds=timeout_seconds)
    fetched_at = utc_now()
    evidence = _halt_evidence(body, day, fetched_at)

    def persist():
        reserve_market_writes(db, [HALT_WRITE_KEY])
        prior = read_eod_halts(db, day, fetched_at)
        if prior["status"] == "observed":
            db.commit()
            return prior
        ids = _save_catalog_files(db, source_name=_HALT_SOURCE, endpoint=nasdaq.NASDAQ_TRADE_HALTS_URL,
            job_name=f"us_market.nasdaq_halts.{day}", fetched_at=fetched_at, version=_HALT_VERSION,
            content_type="application/rss+xml", files=[(nasdaq.NASDAQ_TRADE_HALTS_URL, body, hashlib.sha256(body.encode()).hexdigest())])
        db.commit()
        return {"status": "observed", "raw_result_id": ids[0], **evidence}
    return {**run_with_sqlite_write_retry(db, persist, reset_session_before_attempt=True,
                                         reserve_writer=db.get_bind().dialect.name == "sqlite"),
            "external_call_count": 1}


_CESSATION_SOURCE = "sec_edgar.preopen_trading_cessation"
CESSATION_WRITE_KEY = "source:" + _CESSATION_SOURCE
_CESSATION_VERSION = "sec_preopen_trading_cessation.v1"


def read_eod_cessations(db: Session, day: date, available_at: datetime) -> dict[str, dict]:
    """Replay issuer filings at the requested cutoff, independently of the current listing flag."""
    return read_eod_trading_evidence(db, day, available_at)[1]


def read_eod_trading_evidence(db: Session, day: date, available_at: datetime) -> tuple[dict, dict]:
    """One receipt lookup for the session. A cessation and an exchange halt have separate meanings."""
    candidates = (db.query(RawFetchResult.id, RawFetchResult.parser_version, RawFetchResult.fetched_at,
                           RawFetchResult.url, RawFetchResult.raw_text, RawFetchResult.content_hash)
                  .join(FetchLog, FetchLog.id == RawFetchResult.fetch_log_id)
                  .join(SourceRegistry, SourceRegistry.id == RawFetchResult.source_id)
                  .filter(FetchLog.source_id == RawFetchResult.source_id, FetchLog.status == "success",
                          FetchLog.ended_at <= available_at, RawFetchResult.fetched_at <= available_at,
                          RawFetchResult.status_code == 200, or_(
                              and_(FetchLog.job_name == f"us_market.nasdaq_halts.{day}",
                                   SourceRegistry.source_name == _HALT_SOURCE,
                                   RawFetchResult.parser_version == _HALT_VERSION,
                                   RawFetchResult.url == nasdaq.NASDAQ_TRADE_HALTS_URL),
                              and_(FetchLog.job_name == f"us_market.sec_cessation.{day}",
                                   SourceRegistry.source_name == _CESSATION_SOURCE,
                                   RawFetchResult.parser_version == _CESSATION_VERSION)))
                  .order_by(RawFetchResult.fetched_at, RawFetchResult.id).all())
    evidence, halt = {}, None
    for row in candidates:
        if row.parser_version == _HALT_VERSION:
            halt = row
            continue
        if not row.raw_text or hashlib.sha256(row.raw_text.encode()).hexdigest() != row.content_hash:
            continue
        parsed = sec.parse_preopen_cessation(row.raw_text, day, url=row.url or "")
        if parsed:
            evidence[parsed["symbol"]] = {**parsed, "raw_result_id": row.id}
    return _project_halt_receipt(halt, day), evidence


def matching_eod_halts(halt_source: dict, venues: dict[str, str]) -> dict[str, dict]:
    # Different names for the same venue on the halt feed and listing directory.
    def venue(value):
        value = (value or "").strip().upper()
        return "NYSE AMERICAN" if value in {"AMEX", "XASE"} else value

    return {s: record for s, record in halt_source.get("full_session_halts", {}).items()
            if s in venues and venue(record["venue"]) == venue(venues[s])}


def eod_collection_dispositions(members, unpriced, halts: dict, cessations: dict) -> dict[str, dict]:
    venues = {m.symbol: m.venue for m in members if m.symbol in unpriced}
    result = {s: {"reason": "OFFICIAL_SUSPENSION", "raw_result_id": halts["raw_result_id"], **record}
              for s, record in matching_eod_halts(halts, venues).items()}
    for symbol, proof in cessations.items():
        if proof["venue"] == venues.get(symbol):
            result[symbol] = proof
    return result


def refresh_eod_cessations(db: Session, day: date, *, attempts: list[dict], halts: dict,
                            now: datetime, timeout_seconds: int) -> dict:
    """Resolve only dated, unpriced omissions already checked by the price owner."""
    from app.db.write_coordination import run_with_sqlite_write_retry
    from app.us_market.provider_settings import _require_sec_user_agent

    if db.new or db.dirty or db.deleted:
        raise ValueError("SEC_CESSATION_REFRESH_REQUIRES_CLEAN_SESSION")
    unresolved = {a["symbol"] for a in attempts if a.get("source_window_checked")
                  and day.isoformat() in a.get("dates", ()) and a.get("status") != "complete"}
    if not unresolved:
        return {"external_call_count": 0, "verified": []}
    known = read_eod_cessations(db, day, now)
    issuers = (db.query(USStockMaster.symbol, USStockMaster.exchange, USStockMaster.cik)
               .filter(USStockMaster.symbol.in_(unresolved), USStockMaster.cik.isnot(None)).all())
    halted = matching_eod_halts(halts, {s: v for s, v, _ in issuers})
    db.rollback()
    calls, verified, unknown = 0, [], []
    for symbol, venue, cik in issuers:
        if symbol in halted or venue not in {"NYSE", "NASDAQ"} or not sec.sec_cik_identity(cik):
            continue
        if (symbol in known and known[symbol]["venue"] == venue
                and known[symbol]["cik"] == sec.sec_cik_identity(cik)):
            verified.append(symbol)
            continue
        report, count = sec.fetch_preopen_cessation(cik=cik, symbol=symbol, venue=venue, day=day,
            sec_user_agent=_require_sec_user_agent(), timeout_seconds=timeout_seconds)
        calls += count
        if not report:
            unknown.append(symbol)
            continue
        url, document = report
        fetched_at = utc_now()

        def persist():
            reserve_market_writes(db, [CESSATION_WRITE_KEY])
            if symbol not in read_eod_cessations(db, day, utc_now()):
                _save_catalog_files(db, source_name=_CESSATION_SOURCE, endpoint=sec.SEC_ARCHIVES_DOCUMENT_URL_TEMPLATE,
                    job_name=f"us_market.sec_cessation.{day}", fetched_at=fetched_at, version=_CESSATION_VERSION,
                    content_type="application/xhtml+xml",
                    files=[(url, document, hashlib.sha256(document.encode()).hexdigest())])
            db.commit()

        run_with_sqlite_write_retry(db, persist, reset_session_before_attempt=True,
                                    reserve_writer=db.get_bind().dialect.name == "sqlite")
        verified.append(symbol)
    return {"external_call_count": calls, "verified": verified, "unverified": unknown}


def eod_listing_universe(db: Session, day: date, available_at: datetime | None = None):
    """Replay both dated exchange files using the current catalog's exact eligibility predicate."""
    refs = directory_receipts(db, day, available_at)
    by_url = {r.url: r for r in refs}
    urls = (nasdaq.NASDAQ_LISTED_URL, nasdaq.NASDAQ_OTHER_LISTED_URL)
    if set(by_url) == set(urls):
        raw = dict(db.query(RawFetchResult.id, RawFetchResult.raw_text)
                   .filter(RawFetchResult.id.in_([r.id for r in refs])).all())
        files = [raw[by_url[url].id] for url in urls]
        if all(body and hashlib.sha256(body.encode("utf-8")).hexdigest() == by_url[url].content_hash
               for url, body in zip(urls, files)):
            records = parse_symbol_directories(nasdaq_listed_text=files[0], other_listed_text=files[1])
            fields = ("symbol", "exchange", "security_name", "listing_source", "asset_type",
                      "is_etf", "is_test_issue", "nasdaq_symbol")
            payload = json.dumps([{name: getattr(record, name) for name in fields} for record in records])
            flags = {"is_etf", "is_test_issue"}
            if db.get_bind().dialect.name == "postgresql":
                # Materialize each field once. Repeated eligibility predicates
                # otherwise re-parse the JSON document for every name pattern.
                from sqlalchemy.dialects.postgresql import JSONB
                entries = func.jsonb_to_recordset(cast(literal(payload), JSONB)).table_valued(
                    *(column(name, Boolean if name in flags else Text) for name in fields)
                ).render_derived(with_types=True)
                values = [entries.c[name] for name in fields]
            else:
                entries = func.json_each(payload).table_valued("value")
                values = [(json_boolean if name in flags else func.json_extract)(
                          entries.c.value, f"$.{name}").label(name) for name in fields]
            directory = select(literal(True).label("is_active"), *values).select_from(entries).subquery().c
            rows = (db.query(directory.symbol, directory.exchange)
                    .filter(*us_common_stock_universe_filters(directory)).order_by(directory.symbol).all())
            return rows, {"status": "source_dated", "source_date": day.isoformat(),
                          "raw_result_ids": [r.id for r in refs]}
    rows = (db.query(USStockMaster.symbol, USStockMaster.exchange)
            .filter(*us_common_stock_universe_filters()).order_by(USStockMaster.symbol).all())
    return rows, {"status": "current_catalog_proxy", "source_date": None, "raw_result_ids": [],
                  "reason": "DATED_NASDAQ_LISTING_DIRECTORY_UNVERIFIED"}


def _apply_symbol_record(stock: USStockMaster, record: USSymbolRecord) -> None:
    stock.security_name = record.security_name or stock.security_name
    stock.exchange = record.exchange or stock.exchange
    stock.asset_type = record.asset_type
    stock.listing_source = record.listing_source
    stock.market_category = record.market_category
    stock.financial_status = record.financial_status
    stock.cqs_symbol = record.cqs_symbol
    stock.nasdaq_symbol = record.nasdaq_symbol
    stock.cik = record.cik or stock.cik
    stock.sec_company_name = record.sec_company_name or stock.sec_company_name
    stock.is_etf = record.is_etf
    stock.is_test_issue = record.is_test_issue
    stock.round_lot_size = record.round_lot_size
    stock.is_active = True
    stock.last_seen_at = utc_now()
    stock.updated_at = utc_now()


def upsert_us_symbol_records(
    db: Session,
    records: list[USSymbolRecord],
    *,
    deactivate_missing: bool = False,
    directory_evidence: dict | None = None,
) -> dict:
    scanned_count = len(records)
    created_count = 0
    updated_count = 0
    now = utc_now()
    seen_symbols = {record.symbol for record in records}

    reserve_market_writes(db, [DIRECTORY_WRITE_KEY])
    existing_by_symbol = {
        stock.symbol: stock
        for stock in db.query(USStockMaster).populate_existing().filter(USStockMaster.symbol.in_(seen_symbols)).all()
    } if seen_symbols else {}

    for record in records:
        existing = existing_by_symbol.get(record.symbol)

        if existing is None:
            stock = USStockMaster(
                symbol=record.symbol,
                security_name=record.security_name,
                exchange=record.exchange,
                asset_type=record.asset_type,
                listing_source=record.listing_source,
                market_category=record.market_category,
                financial_status=record.financial_status,
                cqs_symbol=record.cqs_symbol,
                nasdaq_symbol=record.nasdaq_symbol,
                cik=record.cik,
                sec_company_name=record.sec_company_name,
                is_etf=record.is_etf,
                is_test_issue=record.is_test_issue,
                round_lot_size=record.round_lot_size,
                is_active=True,
                first_seen_at=now,
                last_seen_at=now,
            )
            db.add(stock)
            created_count += 1
            continue

        _apply_symbol_record(existing, record)
        updated_count += 1

    deactivated_count = 0
    if deactivate_missing and seen_symbols:
        missing_rows = (
            db.query(USStockMaster)
            .filter(USStockMaster.is_active.is_(True))
            .filter(USStockMaster.listing_source == "nasdaq_trader")
            .filter(~USStockMaster.symbol.in_(seen_symbols))
            .all()
        )
        for stock in missing_rows:
            stock.is_active = False
            stock.updated_at = utc_now()
            deactivated_count += 1

    directory = _persist_directory(db, directory_evidence) if directory_evidence else None
    db.commit()

    return {
        "status": "success",
        "scanned_count": scanned_count,
        "created_count": created_count,
        "updated_count": updated_count,
        "deactivated_count": deactivated_count,
        **({"directory": directory} if directory else {}),
        "message": "US stock master synced from Nasdaq Trader symbol directories.",
    }


def _apply_sec_company_data(stock: USStockMaster, item: dict[str, str | None]) -> bool:
    changed = False
    cik = item.get("cik")
    sec_company_name = item.get("sec_company_name")
    sec_exchange = item.get("sec_exchange")

    if cik and stock.cik != cik:
        stock.cik = cik
        changed = True
    if sec_company_name and stock.sec_company_name != sec_company_name:
        stock.sec_company_name = sec_company_name
        changed = True
    if sec_exchange and not stock.exchange:
        stock.exchange = sec_exchange
        changed = True

    if changed:
        stock.updated_at = utc_now()

    return changed


def list_us_stocks(
    db: Session,
    *,
    exchange: str | None = None,
    asset_type: str | None = None,
    is_active: bool | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[USStockMaster]:
    query = db.query(USStockMaster)

    if exchange is not None:
        query = query.filter(USStockMaster.exchange == exchange)

    if asset_type is not None:
        query = query.filter(USStockMaster.asset_type == asset_type)

    if is_active is not None:
        query = query.filter(USStockMaster.is_active.is_(is_active))

    return (
        query.order_by(USStockMaster.symbol.asc())
        .offset(offset)
        .limit(limit)
        .all()
    )


def get_us_stock(db: Session, *, symbol: str) -> USStockMaster:
    normalized_symbol = normalize_us_symbol(symbol)
    stock = (
        db.query(USStockMaster)
        .filter(USStockMaster.symbol == normalized_symbol)
        .first()
    )

    if stock is None:
        raise USStockNotFoundError(f"US symbol='{normalized_symbol}' not found.")

    return stock
