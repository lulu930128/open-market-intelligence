"""Versioned TW intent in the execution Journal. No IO or independent sender."""

from datetime import date, timedelta
from dataclasses import dataclass, field

from execution.validation import identifier, integer, require
from .us_contracts import UsCommand, us_symbol
from .us_plan import preorder_allowed, sell_limit, valid_limit, validate_session
from .contracts import Command, command_from, day, decimal, digest
from .protection import in_window, order_terms, validate_market
from .review import stamp


def normalize(value):
    p = dict(value)
    us = p.get("market") == "US"
    for key in ("plan_id", "account_ref"):
        identifier(p[key])
    if us:
        us_symbol(p["symbol"])
        require((p["venue"], p["position_type"], p["lot"]) == ("US", "cash", "Shares")
                and p.get("settlement_mode") in ("MUT", "TWD"), "INVALID_US_TRADE_SCOPE")
    else:
        identifier(p["symbol"])
        require(
            p["venue"] in ("TWSE", "TPEX") and p["position_type"] in ("cash", "short_selling"),
            "INVALID_TRADE_SCOPE",
        )
        require(
            p["lot"] in ("Common", "Odd") and (p["lot"] == "Common" or p["position_type"] == "cash"),
            "UNSUPPORTED_CREDIT_LOT",
        )
    integer(p["quantity"], positive=True)
    unit = 1000 if p["lot"] == "Common" else 1
    require(p["quantity"] % unit == 0 and (us or unit > 1 or p["quantity"] < 1000), "INVALID_LOT_QUANTITY")
    for key in ("entry_limit", "position_id", "stop_loss", "research_id", "valid_until"):
        p.setdefault(key, None)
    p.setdefault("targets", [])
    if p.get("after_tp1_stop") is None:
        p.pop("after_tp1_stop", None)  # Preserve legacy spec digests.
    p.setdefault("until_cancelled", False)
    require(
        type(p["until_cancelled"]) is bool and bool(p["entry_limit"]) != bool(p["position_id"]),
        "ENTRY_OR_POSITION_REQUIRED",
    )
    start = date.fromisoformat(day(p["valid_from"]))
    if p["until_cancelled"]:
        require(p["valid_until"] is None, "AMBIGUOUS_TERM")
    else:
        if p["valid_until"] is None:
            p["valid_until"] = (start + timedelta(days=6)).isoformat()
        require(day(p["valid_until"]) >= p["valid_from"], "INVALID_PLAN_DATES")
    require(
        set(p) - {"after_tp1_stop"}
        == ({"market", "settlement_mode"} if us else set()) | set(
            "plan_id account_ref symbol venue position_type lot quantity valid_from valid_until until_cancelled entry_limit position_id stop_loss targets research_id".split()
        ),
        "INVALID_PLAN_FIELDS",
    )
    for target in p["targets"]:
        require(set(target) == {"limit_price", "quantity"}, "INVALID_TARGET")
        integer(target["quantity"], positive=True)
        require(target["quantity"] % unit == 0, "INVALID_TARGET_LOT")
    require(sum(t["quantity"] for t in p["targets"]) <= p["quantity"], "EXCESS_TARGET_QUANTITY")
    for price in [p["entry_limit"], p["stop_loss"], *(t["limit_price"] for t in p["targets"])]:
        require(price is None or type(price) is str and decimal(price) > 0, "INVALID_PLAN_PRICE")
    require(not p["position_id"] or p["targets"] or p["stop_loss"], "POSITION_RULE_REQUIRED")
    if "after_tp1_stop" in p:
        require(p["entry_limit"] and p["stop_loss"] and p["targets"] and
                p["targets"][0]["quantity"] < p["quantity"] and type(p["after_tp1_stop"]) is str,
                "TP1_PROTECTION_NEEDS_ENTRY_AND_RESIDUAL")
        sign = 1 if p["position_type"] == "cash" else -1
        prices = [p["stop_loss"], p["entry_limit"], p["after_tp1_stop"],
                  *(t["limit_price"] for t in p["targets"])]
        require(all(sign * (decimal(b) - decimal(a)) > 0 and decimal(b) > 0
                    for a, b in zip(prices, prices[1:])), "INVALID_TP1_PROTECTION_SEQUENCE")
    return p


@dataclass
class Trade:
    spec: dict
    submitted: dict | None = None
    revision: int = 1
    state: str = "DRAFT"
    authorized: bool = False
    protection: bool = True
    stopped: bool = False
    ended: str | None = None
    market: dict | None = None
    claims: list = field(default_factory=list)
    requests: dict = field(default_factory=dict)
    trigger: dict | None = None

    @property
    def digest(self):
        return digest(self.spec)

    @property
    def key(self):
        return self.spec["symbol"], self.spec["position_type"]

    def expired(self, today):
        return bool(self.spec["valid_until"] and today > self.spec["valid_until"])

    def entry_active(self, today):
        return (
            self.authorized
            and self.state == "ARMED"
            and not self.ended
            and not self.stopped
            and self.spec["entry_limit"]
            and self.spec["valid_from"] <= today
            and not self.expired(today)
        )

    def terms(self, purpose, quantity, today, now):
        p, m = self.spec, self.market
        if not m or m["trade_date"] != today or not self.authorized:
            return None
        entry = purpose == "ENTRY"
        us = p.get("market") == "US"
        if entry and (not self.entry_active(today) or not us and not in_window(m, p["lot"], now)):
            return None
        if not entry and (not self.protection or (purpose == "STOP") != self.stopped):
            return None
        action = "Buy" if entry == (p["position_type"] == "cash") else "Sell"
        target = (
            p["entry_limit"]
            if entry
            else None
            if self.stopped
            else p["targets"][int(purpose.split(":")[1])]["limit_price"]
        )
        if us:
            preorder = (entry or purpose.startswith("TP:")) and preorder_allowed(m, now)
            if not (in_window(m, "Shares", now) or preorder) or quantity % m["board_lot"]:
                return None
            if self.stopped:
                target = sell_limit(self.trigger, m.get("bid"), now)
            if target is None or not valid_limit(target):
                return None
            return dict(action=action, condition="CASH", lot="Shares", quantity=quantity, price=target)
        terms = order_terms(m, quantity, action, now, target=target)
        if (
            not terms
            or (entry and terms["lot"] != p["lot"])
            or (p["position_type"] != "cash" and terms["lot"] != "Common")
        ):
            return None
        return dict(**terms, action=action, condition=p["position_type"].upper())

    def command(self, account, purpose, quantity, today, now):
        terms = self.terms(purpose, quantity, today, now)
        if not terms:
            return None
        token = "plan-" + digest(
            [account, self.spec["plan_id"], self.revision, purpose, today, len(self.claims)]
        )
        if self.spec.get("market") == "US":
            c = UsCommand(account, today, token, token, self.key[0], terms["action"], quantity, terms["price"],
                          self.spec["settlement_mode"], self.market["environment"], self.market["instrument_revision"],
                          strategy_id=self.spec["plan_id"], revision=self.revision)
            c.validate()
            return c
        c = Command(account, today, token, token, self.spec["symbol"], revision=self.revision, **terms)
        c.validate()
        return c


def replay(records, *, initial=None):
    plans = {} if initial is None else initial
    for at, event in records:
        pid, action = event["plan_id"], event["action"]
        require(event["version"] == 1, "TRADE_EVENT_VERSION")
        if action == "create":
            spec = normalize(event["plan"])
            require(pid not in plans and spec["plan_id"] == pid, "TRADE_ID_CONFLICT")
            plans[pid] = Trade(spec, submitted=event.get("submitted", spec))
            continue
        t = plans[pid]
        if action == "market":
            (validate_session if t.spec.get("market") == "US" else validate_market)(event["market"], t.key[0])
            t.market = event["market"]
        elif action == "stop":
            require(t.authorized and not t.stopped, "INVALID_STOP")
            t.stopped, t.trigger = True, event["tick"]
        elif action == "end":
            t.ended = event["reason"]
        elif action == "claim":
            c = command_from(event["command"])
            require(
                t.command(c.account_id, event["purpose"], c.quantity, c.trade_date, stamp(at)) == c,
                "TRADE_CLAIM_MISMATCH",
            )
            t.claims.append((event["purpose"], c))
        else:
            identifier(event["request_id"])
            require(
                event["request_id"] not in t.requests
                and event["expected_digest"] == t.digest
                and event["expected_revision"] == t.revision,
                "STALE_TRADE_REVISION",
            )
            t.requests[event["request_id"]] = event
            if action == "revise":
                spec = normalize(event["plan"])
                require(spec["plan_id"] == pid and event["reason"].strip(), "INVALID_REVISION")
                if t.authorized:
                    if "after_tp1_stop" in spec or "after_tp1_stop" in t.spec:
                        require(spec.get("after_tp1_stop") == t.spec.get("after_tp1_stop")
                                and spec["targets"][0] == t.spec["targets"][0],
                                "TP1_PROTECTION_REQUIRES_NEW_PLAN")
                    mutable = {"stop_loss", "targets", "valid_until", "until_cancelled"}
                    if (
                        t.spec["entry_limit"]
                        and not t.stopped
                        and not t.ended
                        and t.state in ("ARMED", "PAUSED")
                    ):
                        mutable.update(("entry_limit", "quantity"))
                    require(
                        all(spec[k] == v for k, v in t.spec.items() if k not in mutable),
                        "NEW_EXPOSURE_REQUIRES_NEW_PLAN",
                    )
                t.spec, t.market = spec, None
            elif action in ("enable-protection", "disable-protection"):
                require(t.authorized, "UNAUTHORIZED_PROTECTION")
                t.protection = action == "enable-protection"
            else:
                transitions = {
                    "arm": (("DRAFT",), "ARMED"),
                    "resume": (("PAUSED",), "ARMED"),
                    "pause": (("ARMED",), "PAUSED"),
                    "cancel": (("DRAFT", "ARMED", "PAUSED"), "CANCELLED"),
                    "delete": (("DRAFT", "ARMED", "PAUSED", "CANCELLED"), "ARCHIVED"),
                }
                require(
                    action in transitions and t.state in transitions[action][0], "INVALID_TRADE_TRANSITION"
                )
                t.state = transitions[action][1]
                t.authorized |= action == "arm"
            t.revision += 1
    return plans
