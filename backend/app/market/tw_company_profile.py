"""Market-owned cache reader and projection for Taiwan company profiles.

This is intentionally a compatibility seam: acquisition remains owned by the
existing dataset lifecycle while AI and other consumers stop querying the
storage model directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.db.models import RawFetchResult, SourceRegistry, StockProfile
from app.parsers.tpex_company_profile import LISTING_VERSION, parse_listing_dates
from app.sources.defaults import TPEX_LISTING_SOURCE_NAME, TPEX_LISTING_URL


@dataclass(frozen=True)
class TaiwanListing:
    listed_date: date
    raw_result_id: int
    fetched_at: datetime
    source_name: str | None


# Retain only the parsed dates of the last immutable payload. Receipt selection,
# visibility and same-venue name matching are always done for the current read.
_listing_payload = None


def _utc(value):
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _tpex_listings(db, profiles, cutoff):
    global _listing_payload
    receipt = (db.query(RawFetchResult.id, RawFetchResult.content_hash, RawFetchResult.fetched_at)
               .join(SourceRegistry, SourceRegistry.id == RawFetchResult.source_id)
               .filter(SourceRegistry.source_name == TPEX_LISTING_SOURCE_NAME,
                       SourceRegistry.parser_type == "tpex_company_listing",
                       RawFetchResult.url == TPEX_LISTING_URL, RawFetchResult.status_code == 200,
                       RawFetchResult.parser_version == LISTING_VERSION, RawFetchResult.content_hash.is_not(None),
                       RawFetchResult.fetched_at <= cutoff)
               .order_by(RawFetchResult.fetched_at.desc(), RawFetchResult.id.desc()).first())
    if not receipt:
        return {}
    cached = _listing_payload
    if not cached or cached[0] != tuple(receipt):
        raw = db.get(RawFetchResult, receipt.id)
        if raw is None or raw.content_hash != receipt.content_hash:
            return {}
        try:
            cached = (tuple(receipt), parse_listing_dates(raw))
        except ValueError:
            return {}
        _listing_payload = cached
    return {profile.stock_id: TaiwanListing(day, receipt.id, _utc(receipt.fetched_at), TPEX_LISTING_SOURCE_NAME)
            for profile in profiles
            if (day := cached[1].get((profile.stock_id, (profile.short_name or "").strip())))}


def supplemental_listings(db, profiles):
    """Resolve a page of directory rows with one receipt selection, without modifying ORM state."""
    cutoff = datetime.now(timezone.utc)
    candidates = [p for p in profiles if p.market == "TPEX" and p.listed_date is None]
    if not candidates:
        return {}
    valid = set(db.query(RawFetchResult.id, RawFetchResult.source_id)
                .join(SourceRegistry, SourceRegistry.id == RawFetchResult.source_id)
                .filter(RawFetchResult.id.in_({p.raw_result_id for p in candidates}),
                        RawFetchResult.content_hash.is_not(None), RawFetchResult.content_hash != "",
                        RawFetchResult.parser_version.is_not(None), RawFetchResult.parser_version != "",
                        RawFetchResult.fetched_at <= cutoff))
    matched = [p for p in candidates if (p.raw_result_id, p.source_id) in valid]
    return _tpex_listings(db, matched, cutoff) if matched else {}


def listing_source(listing: TaiwanListing):
    return {"raw_result_id": listing.raw_result_id, "source_name": listing.source_name,
            "fetched_at": listing.fetched_at.isoformat()}


@dataclass(frozen=True)
class TaiwanCompanyProfileRead:
    stock_id: str
    company_name: str | None
    market: str
    industry: str | None
    listed_date: date | None
    established_date: date | None
    paid_in_capital: int | None
    issued_shares: int | None
    report_date: date | None
    updated_at: datetime | None
    source_id: int
    raw_result_id: int
    source_name: str | None
    parser_version: str | None
    fetched_at: datetime | None
    content_hash: str | None
    lineage_complete: bool
    limitations: tuple[str, ...]
    listing: TaiwanListing | None = None


def read_taiwan_company_profile(
    db: Session,
    stock_id: str,
    *, cutoff: datetime | None = None,
) -> TaiwanCompanyProfileRead | None:
    """Read one persisted profile without provider IO or mutation."""

    normalized_stock_id = str(stock_id or "").strip().upper()
    if not normalized_stock_id:
        raise ValueError("stock_id is required")
    row = (
        db.query(StockProfile, RawFetchResult, SourceRegistry)
        .outerjoin(RawFetchResult, RawFetchResult.id == StockProfile.raw_result_id)
        .outerjoin(SourceRegistry, SourceRegistry.id == StockProfile.source_id)
        .filter(StockProfile.stock_id == normalized_stock_id)
        .first()
    )
    if row is None:
        return None
    profile, raw, source = row
    lineage_complete = bool(
        raw is not None
        and source is not None
        and raw.source_id == profile.source_id == source.id
        and raw.id == profile.raw_result_id
        and raw.content_hash
        and raw.parser_version
        and raw.fetched_at
    )
    limitations = (
        ()
        if lineage_complete
        else ("TW_COMPANY_PROFILE_CANONICAL_LINEAGE_INCOMPLETE",)
    )
    listing = None
    cutoff = _utc(cutoff) if cutoff else datetime.now(timezone.utc)
    if lineage_complete and _utc(raw.fetched_at) <= cutoff:
        if profile.listed_date:
            listing = TaiwanListing(profile.listed_date, raw.id, _utc(raw.fetched_at), source.source_name)
        elif profile.market == "TPEX":
            listing = _tpex_listings(db, [profile], cutoff).get(profile.stock_id)
    return TaiwanCompanyProfileRead(
        stock_id=profile.stock_id,
        company_name=profile.company_name,
        market=profile.market,
        industry=profile.industry,
        listed_date=listing.listed_date if listing else profile.listed_date,
        listing=listing,
        established_date=profile.established_date,
        paid_in_capital=profile.paid_in_capital,
        issued_shares=profile.issued_shares,
        report_date=profile.report_date,
        updated_at=profile.updated_at,
        source_id=profile.source_id,
        raw_result_id=profile.raw_result_id,
        source_name=source.source_name if source is not None else None,
        parser_version=raw.parser_version if raw is not None else None,
        fetched_at=raw.fetched_at if raw is not None else None,
        content_hash=raw.content_hash if raw is not None else None,
        lineage_complete=lineage_complete,
        limitations=limitations,
    )


def read_taiwan_listing(db, instrument, cutoff):
    profile = read_taiwan_company_profile(db, instrument.symbol, cutoff=cutoff)
    return profile.listing if profile and profile.market == instrument.venue else None


def _json_value(value: Any) -> Any:
    isoformat = getattr(value, "isoformat", None)
    return isoformat() if callable(isoformat) else value


def project_taiwan_company_profile(
    stock: Any,
    profile: TaiwanCompanyProfileRead | None,
) -> dict[str, Any]:
    """Project the stable Taiwan company-profile consumer contract."""

    stock_id = str(getattr(stock, "stock_id", "") or "").strip() or None
    stock_name = getattr(stock, "stock_name", None)
    company_name = getattr(profile, "company_name", None) or stock_name
    market = (
        getattr(profile, "market", None)
        or getattr(stock, "market", None)
        or "TW"
    )
    payload = {
        "stock_id": stock_id,
        "stock_name": stock_name,
        "company_name": company_name,
        "market": market,
        "exchange": market,
        "instrument_type": getattr(stock, "instrument_type", None),
        "industry": (
            getattr(profile, "industry", None)
            or getattr(stock, "industry", None)
        ),
        "category": getattr(stock, "category", None),
        "listed_date": _json_value(getattr(profile, "listed_date", None)),
        "established_date": _json_value(
            getattr(profile, "established_date", None)
        ),
        "paid_in_capital": getattr(profile, "paid_in_capital", None),
        "issued_shares": getattr(profile, "issued_shares", None),
        "is_active": getattr(stock, "is_active", None),
        "currency": "TWD",
        "source": (
            "stock_master+stock_profile"
            if profile is not None
            else "stock_master"
        ),
        "as_of": _json_value(
            getattr(profile, "updated_at", None)
            or getattr(stock, "updated_at", None)
            or getattr(stock, "last_seen_at", None)
        ),
        "source_name": getattr(profile, "source_name", None),
        "raw_result_id": getattr(profile, "raw_result_id", None),
        "lineage_complete": bool(
            profile is not None and getattr(profile, "lineage_complete", False)
        ),
        "limitations": list(getattr(profile, "limitations", ()) or ()),
    }
    if (listing := getattr(profile, "listing", None)) and listing.raw_result_id != profile.raw_result_id:
        payload["listing_source"] = listing_source(listing)
    important_fields = (
        "stock_id",
        "stock_name",
        "company_name",
        "market",
        "instrument_type",
        "industry",
        "listed_date",
        "issued_shares",
    )
    missing_fields = [
        field for field in important_fields if payload.get(field) is None
    ]
    payload["missing_fields"] = missing_fields
    payload["status"] = (
        "missing"
        if stock is None
        else "partial"
        if missing_fields
        else "ready"
    )
    return payload


__all__ = [
    "TaiwanCompanyProfileRead",
    "project_taiwan_company_profile",
    "read_taiwan_company_profile",
    "read_taiwan_listing",
    "supplemental_listings",
    "listing_source",
]
