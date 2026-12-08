from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.ai.evidence_passport import build_evidence_passport
from app.ai.market_payload_contract import bounded_int_param, payload_level, slot_envelope
from app.market_data.valuation import ValuationPriceEvidence
from app.portfolio.valuation import value_position


@dataclass(frozen=True)
class PortfolioContextDependencies:
    portfolio_service: Any
    read_market_valuation: Any
    now: Any


def _json_value(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def _age_days(value: Any, *, now_value: datetime) -> int | None:
    if isinstance(value, datetime):
        comparable = value
        if comparable.tzinfo is None:
            comparable = comparable.replace(tzinfo=timezone.utc)
        now_comparable = now_value
        if now_comparable.tzinfo is None:
            now_comparable = now_comparable.replace(tzinfo=timezone.utc)
        return max(0, (now_comparable - comparable).days)
    if isinstance(value, date):
        return max(0, (now_value.date() - value).days)
    return None


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed == parsed else None


def read_portfolio_context(
    db: Session,
    *,
    market_data_params: dict[str, Any] | None,
    trusted: bool,
    dependencies: PortfolioContextDependencies,
) -> dict[str, Any]:
    params = market_data_params if isinstance(market_data_params, dict) else {}
    level = payload_level(params)
    now_value = dependencies.now()
    target = {
        "type": "portfolio",
        "id": "active",
        "label": "Active portfolio",
        "market": "multi",
    }
    if not trusted:
        warning = "Portfolio context requires a server-trusted caller because it contains private position data."
        slots = {
            "holdings": slot_envelope(
                status="blocked",
                capability="private_portfolio_holdings",
                payload_level=level,
                priority="core",
                warnings=[warning],
            ),
            "valuation": slot_envelope(
                status="blocked",
                capability="portfolio_valuation",
                payload_level=level,
                warnings=[warning],
            ),
            "data_quality": slot_envelope(
                status="blocked",
                capability="portfolio_data_quality",
                payload_level=level,
                warnings=[warning],
            ),
        }
        envelope = {
            "kind": "portfolio_context",
            "generated_at": now_value,
            "as_of": None,
            "scope": {"target": target},
            "data": {
                "access": {"status": "blocked", "reason": "server_trust_required"},
                "holdings": [],
                "summary": {},
                "compact": {
                    "kind": "portfolio_compact_evidence",
                    "version": "market_compact_evidence.v1",
                    "payload_level": level,
                    "target": target,
                    "resources": {"access": "blocked"},
                    "freshness_by_domain": {"portfolio": "blocked"},
                    "slots": slots,
                },
                "slots": slots,
            },
            "missing": ["trusted_portfolio_access"],
            "warnings": [warning],
            "source_refs": [],
        }
        envelope["evidence_passport"] = build_evidence_passport(
            kind=envelope["kind"],
            missing=envelope["missing"],
            warnings=envelope["warnings"],
            source_refs=envelope["source_refs"],
            freshness={"is_current": False, "missing": envelope["missing"]},
        )
        return envelope

    market_filter = str(params.get("market") or "").strip().lower() or None
    if market_filter and market_filter not in dependencies.portfolio_service.SUPPORTED_MARKETS:
        raise ValueError("portfolio market filter must be one of: tw, us, jp, kr.")
    target["market"] = market_filter.upper() if market_filter else "multi"
    holding_limit = bounded_int_param(
        params,
        ("limit", "holding_limit"),
        default=200,
        minimum=1,
        maximum=500,
    ) if any(key in params for key in ("limit", "holding_limit")) else None
    filters = {"market": market_filter, "account_ref": params.get("account_ref"),
               "position_type": params.get("position_type"), "limit": holding_limit}
    projection = dependencies.portfolio_service.holdings_summary(db, **filters)
    holdings = projection["holdings"]
    unconfirmed = projection["unconfirmed_positions"]
    truncated = projection["holding_count"] > len(holdings)
    priced_holdings: list[dict[str, Any]] = []
    missing_prices: list[str] = []
    missing_costs: list[str] = []
    as_of_values: list[date | datetime] = []
    cost_by_currency: dict[str, float] = {}
    market_value_by_currency: dict[str, float] = {}
    signed_by_currency: dict[str, float] = {}
    pnl_by_currency: dict[str, float] = {}
    prices: dict[tuple[str, str], ValuationPriceEvidence] = {}
    valuation_source_refs: list[dict[str, str]] = []
    compatibility_price_count = 0

    for holding in holdings:
        market = str(holding.get("market") or "")
        symbol = str(holding.get("symbol") or "")
        context = holding.get("position_context") or {}
        if (market, symbol) not in prices:
            prices[market, symbol] = dependencies.read_market_valuation(
                db, market=market, symbol=symbol, requested_at=now_value,
            )
        price = prices[market, symbol]
        latest_price = _number(price.price)
        quantity = _number(holding.get("quantity"))
        cost_amount = _number(holding.get("cost_amount"))
        valuation = value_position(side=holding.get("side"), quantity=quantity,
                                   price=latest_price, cost_amount=cost_amount)
        market_value = valuation["market_value"]
        unrealized_pnl = valuation["unrealized_pnl"]
        currency = str(
            holding.get("currency") or price.currency or "unknown"
        ).upper()
        if cost_amount is not None:
            cost_by_currency[currency] = (
                cost_by_currency.get(currency, 0.0) + cost_amount
            )
        else:
            missing_costs.append(f"portfolio_cost.{market}.{symbol}")
        if market_value is not None:
            market_value_by_currency[currency] = market_value_by_currency.get(currency, 0.0) + market_value
            if valuation["signed_exposure"] is not None:
                signed_by_currency[currency] = signed_by_currency.get(currency, 0.0) + valuation["signed_exposure"]
            if unrealized_pnl is not None:
                pnl_by_currency[currency] = (
                    pnl_by_currency.get(currency, 0.0) + unrealized_pnl
                )
        else:
            missing_prices.append(f"portfolio_price.{market}.{symbol}")
        if isinstance(price.as_of, (date, datetime)):
            as_of_values.append(price.as_of)
        if price.source:
            reference = {"type": "resolved_market_data", "name": price.source}
            if reference not in valuation_source_refs:
                valuation_source_refs.append(reference)
        if "REGIONAL_DAILY_LINEAGE_NOT_YET_SHARED_CORE" in price.limitations:
            compatibility_price_count += 1
        priced_holdings.append(
            {
                **{
                    key: _json_value(value)
                    for key, value in holding.items()
                    if key not in {"note", "tags", "evidence", "position_context", "created_at", "updated_at"}
                },
                "latest_price": latest_price,
                "price_as_of": _json_value(price.as_of),
                "price_age_days": _age_days(price.as_of, now_value=now_value),
                "price_provider": price.provider,
                "price_source": price.source,
                "price_source_kind": price.source_kind,
                "price_resolved_status": price.resolved_status,
                "price_facts_usable": price.facts_usable,
                "price_research_usable": price.research_usable,
                "price_limitations": list(price.limitations),
                "currency": currency,
                "position_id": holding.get("id"),
                "scope_revision": projection["revision"],
                "has_position_context": True,
                "has_entry_price": holding.get("average_cost") is not None,
                "source_as_of": context.get("source_as_of"),
                "broker_observation": context.get("broker_observation"),
                "cost_basis": context.get("cost_basis"),
                "confirmed": holding.get("id") not in unconfirmed,
                **valuation,
            }
        )

    for row in priced_holdings:
        currency = str(row.get("currency") or "unknown").upper()
        # A sum over only the known legs is not a currency-level total.
        for field, totals in (("unrealized_pnl", pnl_by_currency), ("signed_exposure", signed_by_currency),
                              ("cost_amount", cost_by_currency), ("market_value", market_value_by_currency)):
            if row.get(field) is None:
                totals.pop(currency, None)
    for row in priced_holdings:
        denominator = market_value_by_currency.get(row["currency"]) or 0.0
        market_value = row.get("market_value")
        row["weight_within_currency"] = (
            market_value / denominator
            if isinstance(market_value, (int, float)) and denominator > 0
            else None
        )

    stale_price_count = sum(
        1
        for row in priced_holdings
        if isinstance(row.get("price_age_days"), int) and row["price_age_days"] > 7
    )
    latest_as_of = max(
        as_of_values,
        key=lambda value: value.isoformat(),
        default=None,
    )
    warnings = [
        "Portfolio values are grouped by native currency; OMI does not silently convert currencies without an explicit FX valuation contract."
    ]
    if not holdings:
        warnings.append("No active portfolio holdings match the requested filter.")
    if unconfirmed:
        warnings.append("Some positions require reconciliation. See each selected source and observation time.")
    if truncated:
        warnings.append("Portfolio valuation covers only the requested subset.")
    if stale_price_count:
        warnings.append(f"{stale_price_count} portfolio price snapshots are older than seven calendar days.")
    if missing_prices:
        warnings.append(f"{len(missing_prices)} holdings have no cached valuation price.")
    if missing_costs:
        warnings.append(
            f"{len(missing_costs)} holdings have unknown cost basis; unrealized PnL remains unknown."
        )
    if compatibility_price_count:
        warnings.append(
            f"{compatibility_price_count} regional valuation prices still use market-owned daily compatibility readers without Shared Core raw lineage."
        )
    valuation_status = (
        "not_applicable"
        if not holdings
        else "missing"
        if len(missing_prices) == len(holdings)
        else "stale"
        if stale_price_count
        else "partial"
        if missing_prices or missing_costs or unconfirmed or truncated
        else "ready"
    )
    observation = projection.get("latest_observation") or {}
    inventory_partial = observation.get("status") in ("unavailable", "partial", "conflict")
    if inventory_partial:
        warnings.append("Broker inventory is incomplete or disputed. Omitted holdings cannot be treated as zero.")
    holdings_status = "partial" if unconfirmed or truncated or inventory_partial else "ready"
    slots = {
        "holdings": slot_envelope(
            status=holdings_status,
            capability="private_portfolio_holdings",
            payload_ref="data.holdings",
            payload_level=level,
            priority="core",
        ),
        "valuation": slot_envelope(
            status=valuation_status,
            capability="portfolio_native_currency_valuation",
            payload_ref="data.valuation",
            payload_level=level,
            priority="core",
            as_of=_json_value(latest_as_of),
            missing=[*missing_prices, *missing_costs],
        ),
        "fx_normalization": slot_envelope(
            status="not_requested",
            capability="portfolio_fx_normalization",
            payload_level=level,
            next_fill="Use explicit resource-market FX quotes with caller-selected base currency before aggregating cross-currency value.",
        ),
        "data_quality": slot_envelope(
            status=(
                "partial"
                if missing_prices or missing_costs or stale_price_count or unconfirmed or truncated or inventory_partial
                else "ready"
            ),
            capability="portfolio_coverage",
            payload_ref="data.summary",
            payload_level=level,
            priority="core",
            missing=[*missing_prices, *missing_costs],
            warnings=warnings,
        ),
    }
    summary = {
        "holding_count": projection["holding_count"],
        "valued_scope_count": len(holdings),
        "revision": projection["revision"],
        "latest_observation": {
            key: value for key, value in (projection.get("latest_observation") or {}).items()
            if key in {"revision", "snapshot_id", "received_at", "source_as_of", "status", "complete",
                       "observed_at", "acquisition_started_at", "reason_code", "unresolved_count", "unresolved_observations"}
        } or None,
        "unconfirmed_positions": unconfirmed,
        "truncated": truncated,
        "priced_holding_count": len(holdings) - len(missing_prices),
        "missing_price_count": len(missing_prices),
        "missing_cost_count": len(missing_costs),
        "stale_price_count": stale_price_count,
        "market_counts": {
            market: sum(1 for row in priced_holdings if row.get("market") == market)
            for market in sorted({str(row.get("market")) for row in priced_holdings})
        },
        "currencies": sorted({row["currency"] for row in priced_holdings}),
    }
    valuation_totals = {
        "revision": projection["revision"],
        "unconfirmed_positions": unconfirmed,
        "truncated": truncated,
        "cost_by_currency": cost_by_currency,
        "market_value_by_currency": market_value_by_currency,
        "gross_exposure_by_currency": market_value_by_currency,
        "signed_exposure_by_currency": signed_by_currency,
        "unrealized_pnl_by_currency": pnl_by_currency,
        "cross_currency_total": None,
    }
    envelope = {
        "kind": "portfolio_context",
        "generated_at": now_value,
        "as_of": _json_value(latest_as_of),
        "scope": {"target": target},
        "data": {
            "access": {"status": "ready", "trust": "server_trusted"},
            "filters": filters,
            "summary": summary,
            "valuation": valuation_totals,
            "holdings": priced_holdings,
            "compact": {
                "kind": "portfolio_compact_evidence",
                "version": "market_compact_evidence.v1",
                "payload_level": level,
                "target": target,
                "resources": {
                    **summary,
                    "valuation": valuation_totals,
                },
                "freshness_by_domain": {"valuation": valuation_status},
                "freshness_by_capability": {
                    "portfolio.holdings": {"status": holdings_status, "revision": projection["revision"]},
                    "portfolio.summary": {"status": slots["data_quality"]["status"], "revision": projection["revision"]},
                    "portfolio.valuation": {"status": valuation_status, "as_of": _json_value(latest_as_of)},
                },
                "slots": slots,
            },
            "slots": slots,
        },
        "missing": list(dict.fromkeys((*missing_prices, *missing_costs))),
        "warnings": list(dict.fromkeys(warnings)),
        "source_refs": [
            {"type": "account", "name": "portfolio_holding"},
            *valuation_source_refs,
        ],
    }
    envelope["evidence_passport"] = build_evidence_passport(
        kind=envelope["kind"],
        as_of=envelope["as_of"],
        source_refs=envelope["source_refs"],
        missing=envelope["missing"],
        warnings=envelope["warnings"],
        freshness={
            "is_current": valuation_status in {"ready", "not_applicable"},
            "missing": envelope["missing"],
        },
    )
    return envelope
