"""Completed daily research plans delivered to the existing Native strategy owner.

Reads Canonical data only. Actual position/fill/consent truth and exit effects
remain in Native. Candidate revisions durably latch each delivery before IPC.
"""
from datetime import date, datetime, timezone
from decimal import Decimal
import json
from types import SimpleNamespace
from uuid import uuid4

from app.market.daily_ohlcv_platform import read_taiwan_official_daily
from app.market.taiwan_rules import taiwan_daily_price_release_at
from app.market.trading_calendar import TAIWAN_TZ, has_taiwan_calendar_year, next_taiwan_trading_day
from app.market_data.contracts import BarFinalization, Market
from .candidate_control import ControlRejected, ControlUnavailable, command, request_control
from .candidate_service import CandidateService, require
from .screening_contract import ScreeningManagement
from .screening_management import close_invalidated, next_stop


def completed_bar(db, symbol, day, now):
    if not has_taiwan_calendar_year(day.year):
        return None, ("calendar_coverage_missing",)
    if now < taiwan_daily_price_release_at(day):
        return None, ("daily_not_yet_released",)
    result = read_taiwan_official_daily(db, stock_id=symbol, from_date=day, to_date=day,
                                      limit=1, requested_at=now)
    limitations = tuple(result.limitations)
    qualified = []
    for bar in result.resolved.bars:
        lineage = bar.lineage
        receipts = [t for t in (lineage.received_at, lineage.fetched_at) if t is not None]
        revision = lineage.content_hash or lineage.raw_receipt_id
        if (bar.instrument.market != Market.TW or bar.instrument.symbol != symbol or bar.interval != "1d"
                or bar.end_at.astimezone(TAIWAN_TZ).date() != day or not receipts or not revision
                or bar.price_basis != "raw" or bar.finalization not in {BarFinalization.FINAL, BarFinalization.CORRECTED}):
            continue
        available = max(taiwan_daily_price_release_at(day), bar.end_at, lineage.event_at or bar.end_at)
        received = max(receipts)
        if max(available, received) > now:
            continue
        qualified.append({"trade_date": day.isoformat(), "end_at": bar.end_at.isoformat(),
            "available_at": available.isoformat(), "received_at": received.isoformat(),
            "revision": revision, "source_ref": f"{lineage.provider}:{lineage.source}",
            "price_basis": bar.price_basis, "finalization": bar.finalization.value,
            **{key: str(getattr(bar, key + "_price")) for key in ("open", "high", "low", "close")}})
        limitations += tuple(bar.limitations)
    return (qualified[0], limitations) if len(qualified) == 1 else (None, limitations + ("completed_daily_missing_or_ambiguous",))


def make_plan(view, bar, limitations=(), *, request_id=None):
    """Use original screening calculations, actual fill cost and a daily cursor."""
    rules, previous = view["rules"], view.get("management_state")
    management = rules["research_management"]
    saved_policy = management.get("screening_management")
    policy = ScreeningManagement.model_validate(saved_policy) if saved_policy is not None else None
    day = date.fromisoformat(bar["trade_date"])
    following = next_taiwan_trading_day(day)
    require(has_taiwan_calendar_year(day.year) and has_taiwan_calendar_year(following.year), "MANAGEMENT_CALENDAR_UNAVAILABLE")
    correction = previous is not None and previous["bar"]["trade_date"] == bar["trade_date"]
    held = previous["held_sessions"] + (not correction) if previous else 1
    strategy = SimpleNamespace(direction=rules["direction"], screening=None, management=policy)
    first_at = view.get("first_target_filled_at")
    first_taken = bool(first_at and datetime.fromisoformat(first_at).astimezone(TAIWAN_TZ).date() <= day)
    require(not first_taken or view.get("entry_price") is not None, "ACTUAL_ENTRY_PRICE_MISSING")
    old_stop = (previous or {}).get("stop_price", rules["stop_loss"])
    stop = next_stop(strategy, current_stop=float(old_stop), entry=float(view["entry_price"] or 0),
        bar=SimpleNamespace(high_price=float(bar["high"]), low_price=float(bar["low"])), first_target_taken=first_taken)
    # Decimal formatting is stable; never weaken a user-tightened current stop.
    stop = max(Decimal(str(stop)), Decimal(rules["stop_loss"])) if rules["direction"] == 1 else min(Decimal(str(stop)), Decimal(rules["stop_loss"]))
    reason = "STRUCTURE_EXIT" if close_invalidated(strategy, bar["close"]) else (
        "TIME_EXIT" if policy and policy.time_exit_sessions is not None and held >= policy.time_exit_sessions else None)
    return {"contract": "omi.position-management.v1", "request_id": request_id or str(uuid4()),
        "strategy_id": view["strategy_id"], "expected_revision": view["strategy_revision"],
        "position_digest": view["position_digest"], "management_digest": view["management_digest"],
        "prior_trade_date": previous["bar"]["trade_date"] if previous else None, "bar": bar,
        "effective_from": following.isoformat(), "held_sessions": held,
        "stop_price": format(stop.normalize(), "f"), "exit_reason": reason,
        "limitations": list(dict.fromkeys((*limitations, "corporate_action_coverage_unknown")))}


class PositionManagementService:
    def __init__(self, db, *, control=request_control, evidence=completed_bar, clock=None):
        self.db, self.control, self.evidence = db, control, evidence
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.candidates = CandidateService(db, control=control, clock=self.clock)

    def _receipt(self, stage_id, plan, receipt):
        require(receipt.get("state") == "APPLIED" and receipt.get("request_id") == plan["request_id"]
                and receipt.get("strategy_id") == plan["strategy_id"] and receipt.get("plan") == plan,
                "MANAGEMENT_RECEIPT_MISMATCH")
        self.candidates.finish_management_delivery(stage_id, plan["request_id"], "APPLIED", receipt=receipt)
        return {"state": "APPLIED", "request_id": plan["request_id"], "trade_date": plan["bar"]["trade_date"]}

    def observe(self, stage_id):
        with self.db.begin():
            row = self.candidates.staged(stage_id)
        stage, raw = row["manual_stage"], row["raw"]
        management = (raw.get("protection") or {}).get("research_management")
        sid = (stage.get("submission") or {}).get("native_intent_id")
        if not management or not sid:
            return {"state": "NOT_SUBMITTED"}
        delivery = stage.get("management_delivery") or {}
        if delivery.get("state") in {"DISPATCHING", "UNKNOWN"}:
            plan = delivery["plan"]
            receipt = command(self.control, ["strategy-management", sid, "--request-id", plan["request_id"]])
            if receipt.get("state") == "APPLIED":
                return self._receipt(stage_id, plan, receipt)
            return {"state": "UNKNOWN", "request_id": plan["request_id"], "reason": "DELIVERY_READBACK_REQUIRED"}
        view = command(self.control, ["strategy-management", sid])
        require(view.get("contract") == "omi.position-management.v1" and view.get("strategy_id") == sid
                and view.get("market") == "TW" and view.get("symbol") == raw["symbol"]
                and view["rules"].get("research_management") == management, "MANAGEMENT_IDENTITY_MISMATCH")
        if not view["effects_enabled"] or not view["entry_filled"] or view["effective_position"] == 0:
            return {"state": "WAITING_POSITION_OR_CONSENT"}
        previous = view.get("management_state")
        day = date.fromisoformat(previous["bar"]["trade_date"] if previous else view["entry_trade_date"])
        with self.db.begin():
            bar, limitations = self.evidence(self.db, raw["symbol"], day, self.clock())
            refreshed = make_plan(view, bar, limitations) if previous and bar == previous["bar"] else None
            # Native retains an already latched close/time exit even if a
            # later bar recovers. Do not mistake that latch for new evidence
            # and repeatedly deliver the identical completed bar.
            if refreshed and (refreshed["stop_price"], previous["exit_reason"] or refreshed["exit_reason"]) == (previous["stop_price"], previous["exit_reason"]):
                day = date.fromisoformat(previous["effective_from"])
                bar, limitations = self.evidence(self.db, raw["symbol"], day, self.clock())
        if bar is None:
            return {"state": "WAITING_COMPLETED_DAILY", "trade_date": day.isoformat(), "limitations": list(limitations)}
        plan = make_plan(view, bar, limitations)
        # A known rejection can be reconsidered only when its pinned facts changed.
        old = delivery.get("plan") or {}
        if delivery.get("state") == "REJECTED" and {k:v for k,v in old.items() if k != "request_id"} == {k:v for k,v in plan.items() if k != "request_id"}:
            return {"state": "REJECTED", "reason": delivery.get("reason")}
        self.candidates.claim_management_delivery(stage_id, row["revision"], plan)
        try:
            receipt = command(self.control, ["strategy-manage-daily", sid, "--plan-json", json.dumps(plan, allow_nan=False)])
            return self._receipt(stage_id, plan, receipt)
        except ControlRejected as exc:
            self.candidates.finish_management_delivery(stage_id, plan["request_id"], "REJECTED", reason=str(exc))
            raise
        except Exception as exc:
            self.candidates.finish_management_delivery(stage_id, plan["request_id"], "UNKNOWN", reason=type(exc).__name__)
            raise ControlUnavailable("MANAGEMENT_DELIVERY_UNKNOWN") from None
