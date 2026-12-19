"""Thin plan control and cache-only market-owner evidence -> existing Native pipe."""

from datetime import datetime, timedelta, timezone, time
from contextlib import nullcontext
from decimal import Decimal
import json
import logging

from app.market.trading_calendar import (
    TAIWAN_TZ, has_taiwan_calendar_year, is_taiwan_trading_day, taiwan_order_acceptance_window,
)
from app.market.taiwan_price_rules import normalize_taiwan_stock_price
from app.market_data.contracts import AuthorityClass, RegulatoryFlag
from .candidate_control import ControlUnavailable, command, request_control, require_draft_revisions


logger = logging.getLogger(__name__)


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

    result = read_taiwan_quote_snapshot(db, stock_id=plan["symbol"], requested_at=now, require_price_limits=True)
    return market_evidence(plan, plan_digest, now, result.resolved.quote)


def protection_market_evidence(strategy, now, quote, trading_status=None):
    """One daily official price basis; Native rechecks windows at each effect.

    No quote fetch here. Intraday matching restrictions remain explicit; unknown
    status selects aggressive legal limit, never invents permission for MKT.
    """
    today = now.astimezone(TAIWAN_TZ).date()
    venue = quote.instrument.venue if quote else "TWSE"
    plan = {"symbol": strategy["symbol"], "venue": venue, "lot": "Common",
        "legs": [{"leg_id": str(i), "limit_price": p} for i, p in enumerate(strategy["targets"])]}
    proof = market_evidence(plan, "protection", now, quote)
    source = proof["source"]
    reasons = [] if source else ["OFFICIAL_PRICE_LIMITS_UNVERIFIED"]
    if quote is None or quote.instrument.symbol != strategy["symbol"] or quote.instrument.instrument_type.value != "stock":
        reasons.append("INSTRUMENT_EVIDENCE_MISSING")
    if strategy.get("venue", venue) != venue:
        reasons.append("VENUE_MISMATCH")
    if trading_status and trading_status.official and trading_status.status.value != "tradable":
        reasons.append("INSTRUMENT_NOT_TRADABLE")
    if not proof["calendar_known"] or not proof["trading_day"]:
        reasons.append("TRADING_DAY_UNCONFIRMED")
    def at(hour, minute=0):
        return datetime.combine(today, time(hour, minute), TAIWAN_TZ).isoformat()
    windows = {}
    for lot in ("Common", "Odd"):
        start, end, _ = taiwan_order_acceptance_window(today, lot)
        windows[lot] = [start.isoformat(), end.isoformat()]
    windows.update(Continuous=[at(9), at(13, 25)], Odd_AfterMarket=[at(13, 40), at(14, 30)])
    allowed = bool(quote and trading_status and trading_status.official
        and trading_status.instrument == quote.instrument
        and trading_status.status.value == "tradable"
        and not trading_status.regulatory_flags.intersection({RegulatoryFlag.DISPOSITION, RegulatoryFlag.RESTRICTED, RegulatoryFlag.ABNORMAL})
        and trading_status.lineage.authority is AuthorityClass.EXCHANGE
        and trading_status.lineage.content_hash
        and trading_status.lineage.event_at and trading_status.lineage.event_at.astimezone(TAIWAN_TZ).date() == today
        and all(value is None or value <= now for value in (trading_status.effective_at,
            trading_status.lineage.event_at, trading_status.lineage.received_at, trading_status.lineage.fetched_at)))
    source = {**source, "market_order_eligibility": {
        "status": "ALLOWED" if allowed else "UNVERIFIED_OR_RESTRICTED",
        "trading_status": trading_status.model_dump(mode="json") if trading_status else None,
        "fallback": "AGGRESSIVE_LIMIT"}}
    return {"contract": "omi.protection-market.v1", "symbol": strategy["symbol"],
        "trade_date": today.isoformat(), "evaluated_at": now.isoformat(), "valid_until": at(14, 30),
        "source": source, "windows": windows, "market_order_allowed": allowed,
        "limits": {key: source[key] for key in ("lower", "upper")} if "lower" in source else None,
        "targets": {p["limit_price"]: p["legal"] for p in proof["legs"]}, "reasons": reasons}


def deliver_protection_market(db, *, control=request_control, now=None, strategies=None, acquire_missing=False, completion_clock=None):
    from app.market.public_quote_platform import read_taiwan_quote_snapshot

    now = now or datetime.now(timezone.utc)
    if strategies is None:
        strategies = command(control, ["protection-catalog"])["strategies"]
    results = []
    snapshots = {}
    evaluated_at = {}
    attempted = set()
    for strategy in strategies:
        strategy_id = None
        try:
            strategy_id = strategy["strategy_id"]
            if now.astimezone(TAIWAN_TZ).time() >= time(14, 30):
                results.append({"strategy_id": strategy_id, "status": "WAITING_SESSION"})
                continue
            # End this read-owned transaction before IPC. Do not leave SQLAlchemy
            # autobegin active for the caller's next explicit write transaction.
            symbol = strategy["symbol"]
            if symbol not in snapshots:
                with db.begin() if db is not None and not db.in_transaction() else nullcontext():
                    snapshots[symbol] = read_taiwan_quote_snapshot(db, stock_id=symbol,
                        requested_at=now, require_price_limits=True)
            # TW quote snapshots carry published limits. The separate intraday
            # instrument.trading_status capability has no official cached reader.
            snapshot = snapshots[symbol]
            evaluated = evaluated_at.get(symbol, now)
            evidence = protection_market_evidence(strategy, evaluated, snapshot.resolved.quote)
            if (acquire_missing and db is not None and strategy.get("trade_plan") and symbol not in attempted
                    and evidence["limits"] is None and "TRADING_DAY_UNCONFIRMED" not in evidence["reasons"]):
                from app.market.public_quote_platform import acquire_taiwan_price_limits
                attempted.add(symbol)
                acquire_taiwan_price_limits(db, stock_id=symbol, requested_at=now)
                evaluated_at[symbol] = evaluated = completion_clock() if completion_clock else datetime.now(timezone.utc)
                with db.begin() if not db.in_transaction() else nullcontext():
                    snapshots[symbol] = snapshot = read_taiwan_quote_snapshot(
                        db, stock_id=symbol, requested_at=evaluated, require_price_limits=True)
                evidence = protection_market_evidence(strategy, evaluated, snapshot.resolved.quote)
            evidence["source"]["quote_resolution"] = {"reason": snapshot.resolved.health.selection_reason,
                                                       "limitations": list(snapshot.limitations)}
            route = "trade-market" if strategy.get("trade_plan") else "protection-market"
            receipt = command(control, [route, strategy_id, "--evidence-json", json.dumps(evidence)])
            # Native retains the first evaluation of unchanged, equally valid evidence.
            pinned = receipt.get("market_evidence") or {}
            matched = (receipt.get("strategy_id") == strategy_id and ("evaluated_at" in pinned)
                       and pinned == dict(evidence, evaluated_at=pinned["evaluated_at"])
                       and datetime.fromisoformat(pinned["evaluated_at"]) <= evaluated)
            results.append({"strategy_id": strategy_id, "status": "DELIVERED" if matched else "READBACK_UNCONFIRMED",
                            "market_order_allowed": evidence["market_order_allowed"], "reasons": evidence["reasons"]})
        except Exception as exc:
            logger.exception("Protection market delivery failed for strategy %s", strategy_id)
            results.append({"strategy_id": strategy_id, "status": "UNAVAILABLE",
                            "reason": str(exc) if isinstance(exc, ControlUnavailable) else type(exc).__name__})
    return results


def deliver_order_protection_market(db, receipt, order, *, control=request_control, now=None):
    """An authorized submit/revision delivers cached evidence immediately.

    A delivery failure is separate from the already-known broker outcome;
    the existing scheduled delivery can resume the same strategy later.
    """
    rules = order.get("protection") or {}
    execution = receipt.get("execution") or {}
    if order.get("market", "TW") != "TW" or not rules.get("enabled") or not execution.get("strategy_id"):
        return receipt
    strategy = {"strategy_id": execution["strategy_id"], "symbol": order["symbol"],
        "targets": [str(t["limit_price"]) for t in rules.get("targets", [])]
            or ([rules["take_profit"]] if rules.get("take_profit") else [])}
    try:
        delivered = deliver_protection_market(db, control=control, now=now, strategies=[strategy])
    except Exception as exc:
        delivered = [{"strategy_id": strategy["strategy_id"], "status": "UNAVAILABLE", "reason": type(exc).__name__}]
    return {**receipt, "protection_market_delivery": delivered}


class ExitPlanService:
    def __init__(self, db=None, *, control=request_control, evidence=read_exit_market, clock=None):
        self.db, self.control, self.evidence = db, control, evidence
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def deliver_protection_market(self, now):
        return deliver_protection_market(self.db, control=self.control, now=now, acquire_missing=True, completion_clock=self.clock)

    def trade_status(self, plan_id=None, *, market="TW"):
        return command(self.control, ["trade-status", *([plan_id] if plan_id else [])], market=market)

    def trade_change(self, plan_id, action, value, *, market="TW"):
        if action == "revise-draft":
            require_draft_revisions(self.control, market)
        return command(self.control, ["trade-change", plan_id, action, "--value", json.dumps(value, allow_nan=False)], market=market)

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
