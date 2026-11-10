"""Thin plan control and cache-only market-owner evidence -> existing Native pipe."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json

from app.market.trading_calendar import (
    TAIWAN_TZ, has_taiwan_calendar_year, is_taiwan_trading_day, taiwan_order_acceptance_window,
)
from app.market.taiwan_price_rules import normalize_taiwan_stock_price
from app.market_data.contracts import AuthorityClass
from .candidate_control import command, request_control


def market_evidence(plan, plan_digest, now, quote):
    """Project canonical published bounds; previous close is never a fallback."""
    today = now.astimezone(TAIWAN_TZ).date()
    start, end, first_match = taiwan_order_acceptance_window(today, plan["lot"])
    limits = quote.price_limits if quote else None
    reasons = []
    source = {}
    if quote is None or (quote.instrument.symbol, quote.instrument.venue, quote.instrument.instrument_type.value) != (
            plan["symbol"], plan["venue"], "stock"):
        reasons.append("INSTRUMENT_EVIDENCE_MISSING")
    if limits is None or limits.trade_date != today or quote.trade_date != today:
        reasons.append("DAILY_PRICE_LIMITS_UNKNOWN")
    else:
        lineage = limits.lineage
        # Limits have their own event date/authority; actual-trade freshness is
        # irrelevant to AUTO_PLACE_LIMIT, including before the first match.
        stamps = (lineage.event_at, lineage.received_at, lineage.fetched_at)
        if (lineage.authority is not AuthorityClass.EXCHANGE or lineage.event_at is None
            or lineage.event_at.astimezone(TAIWAN_TZ).date() != today
            or not lineage.content_hash or any(value and value > now for value in stamps)):
            reasons.append("OFFICIAL_PRICE_LIMITS_UNVERIFIED")
        else:
            source = {"lower": str(limits.lower), "upper": str(limits.upper),
                "lineage": lineage.model_dump(mode="json"), "basis": "PUBLISHED_SESSION_PRICE_LIMITS",
                "first_match": first_match.isoformat()}
    legs = []
    for leg in plan["legs"]:
        why = list(reasons)
        value = Decimal(leg["limit_price"])
        if not value.is_finite() or value <= 0 or Decimal(str(normalize_taiwan_stock_price(value))) != value:
            why.append("INVALID_PRICE_TICK")
        if limits is not None and not limits.lower <= value <= limits.upper:
            why.append("OUTSIDE_DAILY_PRICE_LIMITS")
        legs.append({"leg_id": leg["leg_id"], "limit_price": leg["limit_price"], "legal": not why, "reasons": why})
    return {"contract": "omi.exit-market.v1", "plan_digest": plan_digest, "symbol": plan["symbol"],
        "venue": plan["venue"], "lot": plan["lot"], "trade_date": today.isoformat(),
        "evaluated_at": now.isoformat(), "valid_until": (now + timedelta(seconds=90)).isoformat(),
        "accept_from": start.isoformat(), "accept_until": end.isoformat(),
        "calendar_known": has_taiwan_calendar_year(today.year), "trading_day": is_taiwan_trading_day(today),
        "source": source, "legs": legs}


def read_exit_market(db, plan, plan_digest, now):
    from app.market.public_quote_platform import read_taiwan_quote_snapshot

    result = read_taiwan_quote_snapshot(db, stock_id=plan["symbol"], requested_at=now)
    return market_evidence(plan, plan_digest, now, result.resolved.quote)


class ExitPlanService:
    def __init__(self, db=None, *, control=request_control, evidence=read_exit_market, clock=None):
        self.db, self.control, self.evidence = db, control, evidence
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def create(self, value):
        return command(self.control, ["exit-plan-create", "--plan-json", json.dumps(value, allow_nan=False)])

    def list(self):
        return command(self.control, ["exit-plan-list"])

    def status(self, plan_id):
        return command(self.control, ["exit-plan-status", plan_id])

    def preview(self, plan_id):
        current = self.status(plan_id)
        evidence = self.evidence(self.db, current["plan"], current["digest"], self.clock())
        return command(self.control, ["exit-plan-market", plan_id, "--evidence-json",
                                      json.dumps(evidence, allow_nan=False)])

    def state(self, plan_id, *, arm, request_id, expected_revision, expected_digest):
        return command(self.control, ["exit-plan-arm" if arm else "exit-plan-pause", plan_id,
            "--request-id", request_id, "--expected-revision", str(expected_revision),
            "--expected-digest", expected_digest])

    def evaluate_ready(self):
        return command(self.control, ["exit-plan-evaluate"])

    def evaluate(self, plan_id):
        # Explicit operator evaluation shares the scheduler path. Both ask
        # the same Native coordinator; neither owns orders or a broker session.
        self.preview(plan_id)
        result = command(self.control, ["exit-plan-evaluate"])
        return {"evaluation": result, "plan": self.status(plan_id)}
