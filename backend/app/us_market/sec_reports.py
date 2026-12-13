"""Acquire SEC filing evidence and project financial and ownership reports."""
from __future__ import annotations

import logging
from collections import OrderedDict
from datetime import date, datetime

import requests
from app.config import settings
from app.db.models import USSecCompanyFact
from app.db.write_coordination import run_with_sqlite_write_retry
from app.us_market import (
    financials_service,
    fundamentals_store,
    ownership_13f_analytics,
    ownership_service,
)
from app.us_market.catalog_store import get_us_stock
from app.us_market.catalog_sync import _ensure_us_stock_cik
from app.us_market.errors import USMarketConfigurationError, USMarketDataFetchError
from app.us_market.fundamentals_store import (
    _latest_us_sec_fact_for_tags,
    _us_sec_metric_to_dict,
    upsert_us_sec_fact_records,
)
from app.us_market.provider_settings import (
    _clean_setting,
    _require_sec_user_agent,
    _translate_us_provider_errors,
)
from app.us_market.providers.sec import (
    fetch_sec_companyfacts_payload,
    fetch_sec_filing_instance,
    fetch_sec_submissions_payload,
)
from app.us_market.sec_fundamentals.filing_instance import parse_filing_instance
from app.us_market.sec_fundamentals.freshness import evaluate_sec_filing_freshness
from app.us_market.sec_fundamentals.submissions import (
    RELEVANT_SEC_FORMS,
    SEC_SUBMISSIONS_CACHE,
    parse_sec_submissions,
    submissions_cache_path_for_session,
)
from app.us_market.sources import normalize_us_symbol, parse_sec_companyfacts
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)


SEC_FUNDAMENTAL_METRIC_TAGS = OrderedDict(
    [
        (
            "revenue",
            ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet"),
        ),
        ("gross_profit", ("GrossProfit",)),
        ("operating_income", ("OperatingIncomeLoss",)),
        ("net_income", ("NetIncomeLoss", "ProfitLoss")),
        ("eps_diluted", ("EarningsPerShareDiluted",)),
        ("eps_basic", ("EarningsPerShareBasic",)),
        ("assets", ("Assets",)),
        ("liabilities", ("Liabilities",)),
        (
            "equity",
            (
                "StockholdersEquity",
                "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
            ),
        ),
        (
            "cash",
            (
                "CashAndCashEquivalentsAtCarryingValue",
                "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
            ),
        ),
        (
            "debt_current",
            ("DebtCurrent", "ShortTermDebt", "ShortTermBorrowings", "CurrentPortionOfLongTermDebt"),
        ),
        (
            "debt_long_term",
            ("LongTermDebtAndCapitalLeaseObligations", "LongTermDebtNoncurrent", "LongTermDebt"),
        ),
        ("debt_total", ("DebtAndCapitalLeaseObligations",)),
        ("operating_cash_flow", ("NetCashProvidedByUsedInOperatingActivities",)),
        ("capex", ("PaymentsToAcquirePropertyPlantAndEquipment",)),
        ("shares_outstanding", ("EntityCommonStockSharesOutstanding",)),
    ]
)


def _resolve_cik_for_symbol(db: Session, symbol: str) -> str:
    stock = _ensure_us_stock_cik(db, symbol=symbol)
    cik = _clean_setting(stock.cik)
    if not cik:
        raise USMarketConfigurationError(
            f"US symbol='{stock.symbol}' has no SEC CIK in SEC company ticker data."
        )

    return cik


@_translate_us_provider_errors
def refresh_us_sec_companyfacts(
    db: Session,
    *,
    symbol: str,
) -> dict:
    caller_transaction = db.in_transaction() and (
        bool(db.new or db.dirty or db.deleted) or db.get_bind().dialect.name != "sqlite"
        or db.connection().connection.driver_connection.in_transaction
    )
    normalized_symbol = normalize_us_symbol(symbol)
    cik = _resolve_cik_for_symbol(db, normalized_symbol)
    submissions_payload, submissions_source_url = fetch_sec_submissions_payload(
        cik=cik,
        sec_user_agent=_require_sec_user_agent(),
        timeout_seconds=settings.us_market_http_timeout_seconds,
    )
    submissions_snapshot = parse_sec_submissions(
        submissions_payload,
        source_url=submissions_source_url,
    )
    from app.us_market.classification_sync import (
        USSicSyncRequest,
        sync_us_sic_classification,
    )

    classification = {"status": "skipped", "reason": "SUBMISSIONS_SIC_UNAVAILABLE"}
    if submissions_payload.get("sic"):
        try:
            sic_result = sync_us_sic_classification(
                db, request=USSicSyncRequest(symbols=[normalized_symbol]),
                submissions_by_symbol={normalized_symbol: (submissions_payload, submissions_source_url)},
            )
            classification = sic_result.model_dump(mode="json")
        except (SQLAlchemyError, ValueError) as exc:
            db.rollback()
            logger.warning("SEC SIC side result unavailable for %s (%s)", normalized_symbol, type(exc).__name__)
            classification = {"status": "unavailable", "reason": type(exc).__name__}
    submissions_cache_persisted = SEC_SUBMISSIONS_CACHE.put(
        submissions_snapshot,
        cache_path=submissions_cache_path_for_session(
            db,
            configured_path=settings.us_sec_submissions_cache_path,
        ),
    )
    latest_remote_filing = submissions_snapshot.latest_relevant_filing
    relevant = [filing for filing in submissions_snapshot.filings
                if filing.form in RELEVANT_SEC_FORMS and filing.is_xbrl is not False
                and filing.report_date and filing.filing_date]
    periods = sorted({filing.report_date for filing in relevant}, reverse=True)
    requested_periods = set(periods[:financials_service.MAX_FINANCIAL_PERIODS])
    required = {f.accession_number: f for f in relevant if f.report_date in requested_periods}
    existing = {accession for (accession,) in db.query(USSecCompanyFact.accession_number).filter(
        USSecCompanyFact.cik == cik, USSecCompanyFact.accession_number.in_(required)
    ).distinct()} if required else set()
    prior_local_filing = fundamentals_store.latest_us_sec_filing_fact(
        db,
        symbol=normalized_symbol,
    )
    if (
        prior_local_filing is not None
        and latest_remote_filing is not None
        and prior_local_filing.accession_number == latest_remote_filing.accession_number
        and existing == required.keys()
    ):
        freshness = evaluate_sec_filing_freshness(
            local_accession_number=prior_local_filing.accession_number,
            local_filing_date=prior_local_filing.filed_date,
            local_fetched_at=prior_local_filing.fetched_at,
            expected_accession_number=latest_remote_filing.accession_number,
            expected_filing_date=latest_remote_filing.filing_date,
            last_checked_at=submissions_snapshot.fetched_at,
        )
        return {
            "status": "success",
            "symbol": normalized_symbol,
            "cik": cik,
            "fetched_count": 0,
            "inserted_count": 0,
            "updated_count": 0,
            "submissions_fetched_count": len(submissions_snapshot.filings),
            "submissions_cache_persisted": submissions_cache_persisted,
            "sic_classification": classification,
            "prior_local_accession_number": prior_local_filing.accession_number,
            "latest_local_accession_number": prior_local_filing.accession_number,
            "latest_remote_accession_number": latest_remote_filing.accession_number,
            "freshness": freshness.to_dict(),
            "message": "US SEC company facts already match the latest EDGAR filing.",
        }
    options = dict(sec_user_agent=_require_sec_user_agent(), timeout_seconds=settings.us_market_http_timeout_seconds)
    result = {"inserted_count": 0, "updated_count": 0}
    fetched_count = 0
    archives = []
    def persist(records):
        nonlocal fetched_count
        if not records:
            return
        if caller_transaction:
            counts = upsert_us_sec_fact_records(db, records)
        else:
            counts = run_with_sqlite_write_retry(db, lambda: upsert_us_sec_fact_records(db, records),
                reset_session_before_attempt=True, reserve_writer=True)
        for key in result:
            result[key] += counts[key]
        fetched_count += len(records)

    if not prior_local_filing or not latest_remote_filing or latest_remote_filing.accession_number not in existing:
        try:
            payload, source_url = fetch_sec_companyfacts_payload(cik=cik, **options)
        except requests.HTTPError as exc:
            if exc.response is None or exc.response.status_code != 404 or not required:
                raise
        else:
            records = parse_sec_companyfacts(payload, symbol=normalized_symbol, source_url=source_url)
            persist(records)
            existing.update(record.accession_number for record in records)
    for accession, filing in required.items():
        if accession in existing:
            continue
        try:
            body, url = fetch_sec_filing_instance(cik, filing, **options)
            records, receipt = parse_filing_instance(body, cik=cik, symbol=normalized_symbol, filing=filing,
                source_url=url, entity_name=submissions_payload.get("name"))
        except (USMarketDataFetchError, requests.RequestException) as exc:
            archives.append({"accession": accession, "status": "unavailable", "reason": str(exc)})
            if getattr(getattr(exc, "response", None), "status_code", None) in {403, 429}:
                break
            continue
        persist(records)
        existing.add(accession)
        archives.append({**receipt, "status": "persisted"})
    latest_local_filing = fundamentals_store.latest_us_sec_filing_fact(
        db,
        symbol=normalized_symbol,
    )
    freshness = evaluate_sec_filing_freshness(
        local_accession_number=(
            latest_local_filing.accession_number if latest_local_filing else None
        ),
        local_filing_date=(latest_local_filing.filed_date if latest_local_filing else None),
        local_fetched_at=(latest_local_filing.fetched_at if latest_local_filing else None),
        expected_accession_number=(
            latest_remote_filing.accession_number if latest_remote_filing else None
        ),
        expected_filing_date=(
            latest_remote_filing.filing_date if latest_remote_filing else None
        ),
        last_checked_at=submissions_snapshot.fetched_at,
    )

    return {
        "status": "success" if freshness.status == "current" and required.keys() <= existing else "partial",
        "symbol": normalized_symbol,
        "cik": cik,
        "fetched_count": fetched_count,
        "filing_archives": archives,
        "missing_accessions": sorted(required.keys() - existing),
        "inserted_count": result["inserted_count"],
        "updated_count": result["updated_count"],
        "submissions_fetched_count": len(submissions_snapshot.filings),
        "submissions_cache_persisted": submissions_cache_persisted,
        "sic_classification": classification,
        "prior_local_accession_number": (
            prior_local_filing.accession_number if prior_local_filing else None
        ),
        "latest_local_accession_number": (
            latest_local_filing.accession_number if latest_local_filing else None
        ),
        "latest_remote_accession_number": (
            latest_remote_filing.accession_number if latest_remote_filing else None
        ),
        "freshness": freshness.to_dict(),
        "message": "US SEC company facts refreshed from EDGAR.",
    }


def get_us_sec_fundamental_summary(db: Session, *, symbol: str) -> dict:
    stock = get_us_stock(db, symbol=symbol)
    metrics: list[dict] = []
    entity_name = stock.sec_company_name

    for metric, tags in SEC_FUNDAMENTAL_METRIC_TAGS.items():
        selected_fact = _latest_us_sec_fact_for_tags(
            db,
            symbol=stock.symbol,
            tags=tags,
        )
        if selected_fact is None:
            continue

        entity_name = selected_fact.entity_name or entity_name
        metrics.append(_us_sec_metric_to_dict(metric, selected_fact))

    return {
        "symbol": stock.symbol,
        "cik": stock.cik,
        "entity_name": entity_name,
        "metric_count": len(metrics),
        "metrics": metrics,
    }


def get_us_sec_financial_contract(
    db: Session,
    *,
    symbol: str,
    mode: str = "current_comparable",
    periods: int = 8,
    as_of: datetime | None = None,
) -> dict:
    return financials_service.build_us_sec_financial_contract(
        db,
        symbol=symbol,
        mode=mode,
        periods=periods,
        as_of=as_of,
    )


def get_us_sec_insider_transactions(
    db: Session,
    *,
    symbol: str,
    from_date: date | None = None,
    to_date: date | None = None,
    codes: list[str] | tuple[str, ...] | None = None,
    include_derivatives: bool = True,
    limit: int = 100,
    cursor: str | None = None,
    now: datetime | None = None,
) -> dict:
    return ownership_service.read_insider_transactions(
        db,
        symbol=symbol,
        from_date=from_date,
        to_date=to_date,
        codes=codes,
        include_derivatives=include_derivatives,
        limit=limit,
        cursor=cursor,
        now=now,
    )


def get_us_sec_institutional_holdings(
    db: Session,
    *,
    symbol: str,
    manager_limit: int = 50,
) -> dict:
    return ownership_13f_analytics.get_13f_symbol_contract(
        db,
        symbol=symbol,
        manager_limit=manager_limit,
    )


def refresh_us_sec_insider_transactions(
    db: Session,
    *,
    symbol: str,
    max_filings: int = 50,
) -> dict:
    return ownership_service.sync_form4_symbol(
        db,
        symbol=symbol,
        max_filings=max_filings,
    )
