"""Trade Plan methods of ExecutionRuntime. All effects use its lane, transaction and sender."""

from collections import defaultdict
from copy import deepcopy
import json

from market_sessions.us import US_MARKET_TIMEZONE
from execution.validation import identifier, require
from .contracts import BrokerKey, command_from, command_payload, decimal, digest
from .display_cost import project_costs
from .position import allocate, exit_side, facts, scope, us_position_balance
from .protection import needs_reconciliation, occupied, validate_market, in_window
from .review import stamp
from .storage import state_from
from .trade_plan import normalize, replay
from .us_plan import sell_limit, session_evidence


def pending(c, order):
    return max(0, occupied(c, order) - order["filled_shares"])


def _position_observation(market, key, fact, receipt, epoch):
    """Display-only receipt. Never infer cost from a plan, fill, quote or earlier balance."""
    qty = fact["quantity"]
    basis = fact.get("cost_basis")
    allowed = {"cash": ("AVG_PRICE0", "Inventory.PRICE"), "margin": ("AVG_PRICE3",),
               "short_selling": ("AVG_PRICE4",)}
    cost = fact.get("average_cost") if (
        market == "TW" and qty > 0 and basis in allowed.get(key[1], ())
    ) else None
    return dict(quantity=qty, at=receipt["received_at"], epoch=epoch,
                snapshot_id=receipt["snapshot_id"], average_cost=cost, cost_basis=basis if cost else None)


class TradeLifecycle:
    def _plan_day(self):
        if self.market == "US":
            return self._now().astimezone(US_MARKET_TIMEZONE).date().isoformat()
        return self.trade_date

    def _preorder_periods(self, con):
        """Publish connection demand with committed US rules. Status never opens the Journal."""
        periods = set()
        for t in self._trades(con).values():
            if not t.authorized or t.stopped:
                continue
            if t.protection and t.spec["targets"] and self._plan_lineage(con, t):
                # Entry expiry and pause do not disable protection on existing shares.
                periods.add(("", None))
            elif t.state == "ARMED" and not t.ended and t.spec["entry_limit"]:
                periods.add((t.spec["valid_from"], t.spec["valid_until"]))
        return tuple(periods)

    def _entry_can_still_fill(self, con, command):
        order = self._exit_order_status(con, command.execution_id)
        return pending(command, order) or needs_reconciliation(order)

    @staticmethod
    def _stop_quote_key(symbol):
        # TW plan risk always follows the Common tape. Order sizing stays in Trade.terms.
        return symbol, False

    def _effective_stop(self, con, t):
        level = t.spec.get("after_tp1_stop")
        if level and sum(self._confirmed_shares(con, c) for purpose, c in t.claims
                         if purpose == "TP:0") >= t.spec["targets"][0]["quantity"]:
            return level
        return t.spec["stop_loss"]

    def _stop_rule(self, t, con=None):
        if t.authorized and t.protection and not t.stopped and t.spec["stop_loss"]:
            return t.key[1], decimal(self._effective_stop(con, t) if con is not None else t.spec["stop_loss"])
        return None

    @staticmethod
    def _stop_crossed(rule, price):
        side, threshold = rule
        return price <= threshold if side == "cash" else price >= threshold

    def _stop_levels(self, con):
        # Negative filter only. Refresh on committed fills, including late fills,
        # without waiting for a subscription refresh or a new inventory snapshot.
        levels = defaultdict(set)
        trades = self._trades(con)
        positions = None
        for pid, t in trades.items():
            rule = self._stop_rule(t, con)
            if rule and self._plan_lineage(con, t):
                if self.market == "TW":
                    if positions is None:
                        positions = self._allocations(con, trades)
                    if self._trade_history_only(con, pid, t, positions.get(t.key, {})):
                        continue
                levels[self._stop_quote_key(t.key[0])].add(rule)
        return dict(levels)

    def _possible_trade_stop(self, key, tick):
        rules = self._trade_stop_levels.get(key)
        if not rules or not tick.get("trade_progress"):
            return False
        price = decimal(tick["price"])
        return any(self._stop_crossed(rule, price) for rule in rules)

    def _trade_records(self, con, after=0, through=2**63-1):
        return [
            (r[0], json.loads(r[1]))
            for r in con.execute(
                "SELECT occurred_at,payload FROM journal WHERE kind='TRADE_PLAN' AND seq>? AND seq<=? ORDER BY seq",
                (after, through),
            )
        ]

    def _trades(self, con):
        through = con.execute("SELECT coalesce(max(seq),0) FROM journal WHERE kind='TRADE_PLAN'").fetchone()[0]
        # Cache only committed prefixes. Writer-local plan mutations and rollback
        # cannot publish a speculative revision under a later reused sequence.
        with self._workflow_lock:
            after, plans = self._committed_trades
            if through < after:
                after, plans = 0, {}
            result = deepcopy(plans)
            if through != after:
                result = replay(self._trade_records(con, after, through), initial=result)
                if con not in self._writable_workflows and through >= self._committed_trades[0]:
                    self._committed_trades = through, deepcopy(result)
            return result

    def _trade_event(self, con, pid, action, *, at=None, **fields):
        self._append(
            con, "TRADE_PLAN", None, dict(version=1, plan_id=pid, action=action, **fields), occurred_at=at
        )
        if (action in ("arm", "revise", "enable-protection", "disable-protection", "stop", "end")
                or self.market == "US" and action in ("pause", "resume", "cancel", "delete")):
            self._stop_rule_changes.add(con)

    def _current_inventory(self):
        if self.market == "US":
            r = self._monitor_inventory()
            return r if self._desired == "ONLINE" and r and not r.get("error") else {}
        r = (self._cash_inventory or {}).get("receipt")
        if (
            r
            and r.get("snapshot_id") == (self._cash_inventory or {}).get("snapshot_id")
            and self.session.connected
            and self.session.date_matches()
            and self._desired == "ONLINE"
            and (r["session_generation"], r["trade_date"]) == (self.session.generation, self.trade_date)
        ):
            return r
        return {}

    def _account_ref(self, con):
        if self.market == "US" and self.account_id:
            return digest(["KGI", "US", self.account_id])
        current = self._current_inventory().get("account_ref")
        if current:
            return current
        row = con.execute(
            "SELECT payload FROM journal WHERE kind='POSITION_ALLOCATION' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        return json.loads(row[0])["account_ref"] if row else None

    def _trade_orders(self, con, t):
        return [
            dict(
                self._exit_order_status(con, c.execution_id),
                purpose=purpose,
                action=c.action,
                condition=c.condition,
                lot=c.lot,
            )
            for purpose, c in t.claims
        ]

    def _confirmed_shares(self, con, command):
        return state_from(json.loads(self._row(con, command.execution_id)["state"])).cumulative_filled

    def _plan_lineage(self, con, t):
        qty = t.spec["quantity"] if t.spec["position_id"] else 0
        for purpose, command in t.claims:
            qty += self._confirmed_shares(con, command) * (1 if purpose == "ENTRY" else -1)
        return max(0, qty)

    def _unlinked_exits(self, con, strategies, trades):
        # Use the broker trade day, not the time at which a historical fill
        # arrived. Exclude every exit already attributed by an execution owner.
        linked = {c.execution_id for s in strategies.values() for c in s.exits}
        linked.update(c.execution_id for t in trades.values() for purpose, c in t.claims if purpose != "ENTRY")
        for p in self._exit_plans(con).values():
            linked.update(command_from(c["command"]).execution_id for c in p.claims)
        exits = defaultdict(list)
        for row in con.execute("SELECT o.execution_id,o.trade_date,i.payload,f.source_time,f.quantity shares FROM fills f "
                               "JOIN orders o USING(execution_id) JOIN intents i USING(execution_id) "
                               "WHERE o.account_id=? ORDER BY o.trade_date,f.source_time", (self.account_id,)):
            if row["execution_id"] not in linked:
                c = command_from(json.loads(row["payload"]))
                if c.action == exit_side(scope(c)[1])[0]:
                    exits[scope(c)].append((row["trade_date"], row["source_time"], row["shares"]))
        return exits

    @staticmethod
    def _legacy_exit_overlap(con, entry, exits):
        if not exits:
            return 0
        fills = con.execute("SELECT source_time,quantity FROM fills WHERE execution_id=?",
                            (entry.execution_id,)).fetchall()
        overlap = 0
        for day, clock, sold in exits:
            if day < entry.trade_date:
                continue
            # A late report remains on its broker day. For equal-resolution
            # timestamps keep possible overlap; do not claim a known ordering.
            eligible = sum(row["quantity"] for row in fills
                           if day > entry.trade_date or row["source_time"] <= clock)
            overlap += min(sold, max(0, eligible - overlap))
        return overlap

    def _allocations(self, con, trades, *, record=False):
        receipt = self._current_inventory()
        account = self._account_ref(con)
        observed = facts(receipt)
        # Allocation events record changes, not repeat confirmations. Keep the
        # display timestamp separate from every ownership / dispatch input.
        display_key = f"position-observations.v1/{self.market}/{account}"
        saved = con.execute("SELECT value FROM metadata WHERE key=?", (display_key,)).fetchone()
        observations = json.loads(saved[0]) if saved else {}
        changed = False
        old = {}
        for row in con.execute("SELECT payload FROM journal WHERE kind='POSITION_ALLOCATION' ORDER BY seq"):
            item = json.loads(row[0])
            if item["account_ref"] == account:
                old[tuple(item["key"])] = item

        # Only cumulative shares belong in the allocation equation. Replaying
        # cancellation proofs for every historic order on each tick is both
        # unnecessary and expensive. Dispatch still checks exact terminal proof.
        owners = defaultdict(dict)
        unassigned = defaultdict(dict)
        exits = None
        strategies = self._strategies(con)
        for sid, s in strategies.items():
            if s.entry.account_id != self.account_id:
                continue
            key, owner = scope(s.entry), "strategy/" + sid
            if self.market == "TW" and s.entry.action == exit_side(key[1])[0]:
                # A manual sale / cover is an exit, not a new long / short owner.
                continue
            lineage = self._confirmed_shares(con, s.entry) - sum(self._confirmed_shares(con, c) for c in s.exits)
            prior = old.get(key, {})
            suspect = prior.get("unattributed_exit_shares", {}).get(owner, 0)
            if (self.market == "TW" and lineage > 0 and owner not in prior.get("nominal", {})
                    and s.entry.trade_date < self.trade_date):
                if exits is None:
                    exits = self._unlinked_exits(con, strategies, trades)
                suspect = self._legacy_exit_overlap(con, s.entry, exits[key])
            if suspect and lineage > prior.get("retired", {}).get(owner, 0):
                unassigned[key][owner] = min(suspect, lineage - prior.get("retired", {}).get(owner, 0))
            owners[key][owner] = lineage, s.rules.enabled
        for pid, t in trades.items():
            if not t.authorized or t.spec["account_ref"] != account:
                continue
            owners[t.key]["plan/" + pid] = (self._plan_lineage(con, t), True)
        result = {}
        for key in sorted(set(observed) | set(old) | set(owners) | set(unassigned)):
            prior = old.get(key, {})
            fact = observed.get(key, {})
            opening = None
            if self.market == "US" and fact:
                balance = receipt.get("order_balances", {}).get(key[0])
                pending_sell = receipt.get("sell_pending", {}).get(key[0], True)
                fact, opening = us_position_balance(fact, prior, balance, pending_sell)
            qty = fact.get("quantity")
            retired = dict(prior.get("retired", {}))
            amounts = {k: max(0, n - retired.get(k, 0)) for k, (n, _) in owners[key].items()}
            # Disabled legacy lineage remains visible without reserving a second pool.
            passive = {k for k in amounts if not owners[key][k][1]}
            for k in passive:
                # A verified entirely new external odd balance cannot inherit old fills.
                if fact.get("new_odd"):
                    legacy = self._strategies(con)[k.split("/", 1)[1]]
                    if legacy.entry.trade_date < self.trade_date:
                        retired[k] = owners[key][k][0]
                        amounts[k] = 0
                if qty is not None and amounts[k] > qty:
                    retired[k] = retired.get(k, 0) + amounts[k] - qty
                    amounts[k] = qty
            active = [k for k in amounts if k not in passive]
            # Legacy positions predate allocation events. An explicit broker
            # flat closes their historical lineage without manufacturing exits.
            for k in active:
                if (
                    k.startswith("strategy/")
                    and k not in prior.get("nominal", {})
                    and (
                        (qty == 0 or fact.get("new_odd"))
                        and self._strategies(con)[k.split("/", 1)[1]].entry.trade_date < self.trade_date
                    )
                ):
                    retired[k] = owners[key][k][0]
                    amounts[k] = 0
            for owner, uncertain in list(unassigned[key].items()):
                if qty == 0 or fact.get("new_odd"):
                    retired[owner] = owners[key][owner][0]
                    amounts[owner] = 0
                    del unassigned[key][owner]
                else:
                    amounts[owner] = max(0, amounts[owner] - uncertain)
            bounds = allocate(qty, {k: amounts[k] for k in active}, prior, retired) if qty is not None else {}
            amounts.update(bounds.get("backed", {}))
            conflict = bounds.get("upper") != bounds.get("backed")
            epoch = prior.get("epoch", 0) + int(qty == 0 and prior.get("last") != 0)
            last = prior.get("last") if qty is None else qty
            state = dict(
                key=list(key),
                account_ref=account,
                last=last,
                retired=retired,
                epoch=epoch,
                conflict=conflict,
                **bounds,
            )
            if opening is not None:
                state["us_opening"] = opening
            if self.market == "US" and (fact.get("included_sell_quantity") or prior.get("included_sell_quantity")):
                state["included_sell_quantity"] = fact.get("included_sell_quantity", 0)
            if unassigned[key] or prior.get("unattributed_exit_shares"):
                state["unattributed_exit_shares"] = dict(unassigned[key])
            if record and qty is not None and any(prior.get(k) != v for k, v in state.items()):
                self._append(
                    con,
                    "POSITION_ALLOCATION",
                    None,
                    dict(
                        state,
                        snapshot_id=receipt["snapshot_id"],
                        session_generation=receipt["session_generation"],
                        received_at=receipt["received_at"],
                    ),
                )
            known = qty is not None
            observation_key = json.dumps(key)
            cached = observations.get(observation_key, {})
            witness = {}
            source = None
            if prior.get("received_at"):
                witness = dict(at=prior["received_at"], snapshot_id=prior.get("snapshot_id"))
                source = "allocation_history"
            if (cached.get("quantity") == last and cached.get("epoch", epoch) == epoch
                    and cached.get("at") and (not witness or stamp(cached["at"]) >= stamp(witness["at"]))):
                # Legacy v1 observations carry time and quantity only. Never pair
                # their timestamp with the older allocation's snapshot identity.
                witness = cached
                source = "broker_observation"
            if known:
                confirmation = _position_observation(self.market, key, fact, receipt, epoch)
                if not witness or stamp(confirmation["at"]) >= stamp(witness["at"]):
                    witness = confirmation
                    source = "broker_observation"
                    if record and cached != confirmation:
                        observations[observation_key] = confirmation
                        changed = True
            managed = sum(n for k, n in amounts.items() if owners[key][k][1]) if known else None
            free = qty - bounds["pool"] if known else None
            # Individually ambiguous shares cannot be sold as unmanaged stock.
            # Proven allocations (including new owners) have already been assigned.
            disputed_legacy = min(free, sum(unassigned[key].values())) if known else 0
            if known:
                free -= disputed_legacy
            result[key] = dict(
                position_id="pos-" + digest([account, self.market.lower(), key, epoch]),
                account_ref=account,
                symbol=key[0],
                position_type=key[1],
                broker_reported_quantity=qty,
                last_verified_quantity=last,
                last_verified_at=witness.get("at"),
                last_verified_source=source,
                last_verified_average_cost=witness.get("average_cost"),
                last_verified_cost_basis=witness.get("cost_basis"),
                last_verified_cost_at=witness.get("at") if witness.get("average_cost") else None,
                managed_quantity=managed,
                unmanaged_quantity=free,
                unmanaged_protection_enabled=False,
                unmanaged_state="WAITING_PLAN" if free else None,
                protection_enabled=known
                and any(
                    k.startswith("strategy/") or self._trade_enabled(trades[k[5:]])
                    for k in active
                    if amounts[k]
                ),
                allocation_upper=bounds.get("upper", {}),
                pending_inventory=bounds.get("waiting", {}),
                disputed_quantity=bounds["pool"] - managed + disputed_legacy if known else None,
                state="RECONCILING"
                if not known or conflict or disputed_legacy
                else "CLOSED"
                if not qty
                else "MANAGED"
                if managed
                else "WAITING_PLAN",
                reconciliation_status="ALLOCATION_CONFLICT"
                if conflict or disputed_legacy
                else "OBSERVED"
                if known
                else "UNKNOWN",
                last_verified_snapshot_id=witness.get("snapshot_id"),
                snapshot_id=receipt.get("snapshot_id"),
                source_as_of=receipt.get("source_as_of"),
                received_at=receipt.get("received_at"),
                session_generation=receipt.get("session_generation"),
                quantity_basis=fact.get("quantity_basis"),
                average_cost=fact.get("average_cost"),
                cost_basis=fact.get("cost_basis"),
                reasons=fact.get("reasons", ["POSITION_NOT_OBSERVED"]),
                limits=fact.get("limits", {}),
                allocations=bounds.get("backed", {}),
                unattributed_exit_shares=dict(unassigned[key]),
                passive_lineage={k: amounts[k] for k in passive} if known else {},
                retired=retired,
            )
            if self.market == "US":
                result[key].update(broker_raw_quantity=fact.get("reported"),
                                   included_sell_quantity=fact.get("included_sell_quantity", 0))
        if changed:
            con.execute("INSERT INTO metadata(key,value) VALUES (?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (display_key, json.dumps(observations, separators=(",", ":"))))
        return result

    def _record_inventory(self):
        if not self._current_inventory().get("account_ref"):
            return
        with self._transaction() as con:
            trades = self._trades(con)
            positions = self._allocations(con, trades, record=True)
            for pid, held in self._exit_plans(con).items():
                pos = positions.get((held.plan.symbol, "cash"), {})
                if held.state == "ARMED" and pos.get("broker_reported_quantity") == 0:
                    self._exit_plan_append(con, "EXIT_PLAN_FLAT", pid, {"snapshot_id": pos["snapshot_id"]})
            for pid, t in trades.items():
                if not t.authorized or t.ended:
                    continue
                pos = positions.get(t.key, {})
                if (
                    pos.get("broker_reported_quantity") is not None
                    and pos["retired"].get("plan/" + pid)
                    and not pos["allocation_upper"].get("plan/" + pid)
                    and not pos["pending_inventory"].get("plan/" + pid)
                ):
                    self._trade_event(con, pid, "end", reason="BROKER_POSITION_CLOSED")
        return positions

    def _exit_commands_by_scope(self, con):
        result = defaultdict(list)
        for row in con.execute("SELECT execution_id FROM orders"):
            c = self._command(con, row[0])
            if (c.action, c.condition) == exit_side(scope(c)[1]):
                result[scope(c)].append(c)
        return result

    def _reservations(self, con, key, *, exclude=None, commands=None):
        action, condition = exit_side(key[1])
        amounts, bound = {}, {}
        if commands is None:
            commands = self._exit_commands_by_scope(con)
        for c in commands.get(key, ()):
            order = self._exit_order_status(con, c.execution_id)
            identity = c.execution_id
            if order["broker_order_id"]:
                identity = BrokerKey(self.account_id, c.trade_date, order["broker_order_id"]).identity
                bound[identity] = c
            amounts[identity] = 0 if c.execution_id == exclude else pending(c, order)
        if self.market == "US":
            snapshot = self._us_order_snapshot
            if not snapshot or snapshot[:2] != (self.session.generation, self.trade_date):
                return sum(amounts.values()), False
            batch = snapshot[2]
            if not any(x.source == "SubAccount.OrderReport" and x.status in ("AVAILABLE", "PARTIAL") for x in batch.sources):
                return sum(amounts.values()), False
            totals = {}
            for e in batch.us_order_totals:
                if e["symbol"] == key[0] and e["action"] == "Sell":
                    totals.setdefault((e["broker_order_id"], e["original_order_id"]), []).append(e)
            for d in batch.diagnostics:
                if d.account_matches is False or d.fields.get("symbol") not in (None, "", key[0]):
                    continue
                if d.source == "SubAccount.OrderReport" and not any(
                        e["broker_order_id"] == d.fields.get("OrderNo") and
                        e["original_order_id"] == d.fields.get("orig_seqnum") for e in batch.us_order_totals):
                    return sum(amounts.values()), False
            for (oid, origin), rows in totals.items():
                if any(c for c in commands.get(key, ()) if
                       self._row(con, c.execution_id)["broker_id"] == oid and self._us_origin(con, c.execution_id) == origin):
                    continue
                if not (all(e.get("rejected") for e in rows) or any(e["cancelled"] or e.get("expired") for e in rows)):
                    amounts[(oid, origin)] = max(e["quantity"] for e in rows) - max(e["cumulative_filled"] for e in rows)
            return sum(amounts.values()), True
        evidence = self._cash_inventory or {}
        if (
            evidence.get("generation") != self.session.generation
            or "orders" not in evidence
            or evidence.get("report_error")
        ):
            return sum(amounts.values()), False
        if any(
            d.account_matches is not False
            and d.trade_date in (None, self.trade_date)
            and d.fields.get("StockID") in (None, "", key[0])
            for d in evidence["diagnostics"]
        ):
            return sum(amounts.values()), False
        latest = {}
        for report in evidence["orders"]:
            if (report.symbol, report.action, report.condition, report.key.trade_date) != (
                key[0],
                action,
                condition,
                self.trade_date,
            ):
                continue
            identity = report.key.identity
            if identity in bound and not amounts[identity]:
                continue
            previous = latest.get(identity)
            if (
                previous
                and previous.source_time == report.source_time
                and (previous.kind, previous.remaining) != (report.kind, report.remaining)
            ):
                return sum(amounts.values()), False
            if not previous or previous.source_time < report.source_time:
                latest[identity] = report
        for identity, report in latest.items():
            if report.kind != "CANCELLED":
                if report.remaining is None or report.lot not in ("Common", "Odd", "Odd_AfterMarket"):
                    return sum(amounts.values()), False
                amounts[identity] = max(
                    amounts.get(identity, 0), report.remaining * (1000 if report.lot == "Common" else 1)
                )
        return sum(amounts.values()), True

    def _physical_free(self, con, pos, *, exclude=None, commands=None, held_plans=None):
        key = pos["symbol"], pos["position_type"]
        reserved, verified = self._reservations(con, key, exclude=exclude, commands=commands)
        if not verified or pos["reconciliation_status"] == "UNKNOWN":
            return reserved, None
        if self.market == "US":
            free = max(0, pos["broker_reported_quantity"] - reserved)
            if pos.get("included_sell_quantity"):
                free = min(free, pos["broker_raw_quantity"])
            return reserved, free
        sold = self._cash_sold_since(
            con, key[0], (self._cash_inventory or {}).get("journal_seq", 0), kind=key[1]
        )
        if sold is None:
            return reserved, None
        held = self._exit_plan_reservations(con, key[0], None, plans=held_plans) if key[1] == "cash" else 0
        return reserved, max(0, pos["broker_reported_quantity"] - reserved - sold - held)

    @staticmethod
    def _trade_enabled(t):
        return bool(t.authorized and t.protection and (t.spec["stop_loss"] or t.spec["targets"] or t.stopped))

    def _trade_history_only(self, con, pid, t, pos, orders=None):
        if self.market != "TW" or not t.authorized:
            return False
        entered = t.spec["quantity"] if t.spec["position_id"] else 0
        exited = 0
        for purpose, command in t.claims:
            shares = self._confirmed_shares(con, command)
            if purpose == "ENTRY":
                entered += shares
            else:
                exited += shares
        if not (t.ended or t.stopped or t.state in ("CANCELLED", "ARCHIVED") or t.expired(self.trade_date)
                or entered == t.spec["quantity"]):
            return False
        if exited > entered or entered - exited > pos.get("retired", {}).get("plan/" + pid, 0):
            return False
        orders = self._trade_orders(con, t) if orders is None else orders
        return not any(pending(c, o) or needs_reconciliation(o) for (_, c), o in zip(t.claims, orders))

    def _working_trades(self, con):
        trades = self._trades(con)
        positions = self._allocations(con, trades) if self.market == "TW" and trades else {}
        return {pid: t for pid, t in trades.items() if t.authorized
                and not self._trade_history_only(con, pid, t, positions.get(t.key, {}))}

    def _trade_view(self, con, pid, t, positions):
        orders = self._trade_orders(con, t)
        pos = positions.get(t.key, {})
        key = "plan/" + pid
        managed = (
            pos.get("allocations", {}).get(key, 0)
            if pos.get("reconciliation_status") in ("OBSERVED", "ALLOCATION_CONFLICT")
            else None
        )
        entered = sum(o["filled_shares"] for o in orders if o["purpose"] == "ENTRY")
        reserved = sum(pending(c, o) for (purpose, c), o in zip(t.claims, orders) if purpose == "ENTRY")
        remaining = max(0, t.spec["quantity"] - entered - reserved) if t.spec["entry_limit"] else 0
        history_only = self._trade_history_only(con, pid, t, pos, orders)
        enabled = self._trade_enabled(t) and not history_only
        market = self._market_with_flags(t.market, t.key[0]) or {}
        now = self._now()
        reasons = list(market.get("reasons", []))
        if not self.session.connected or not self.session.date_matches():
            reasons.append("SESSION_UNAVAILABLE")
        if market.get("trade_date") != self.trade_date or not stamp(market["evaluated_at"]) <= now < stamp(
            market["valid_until"]
        ):
            reasons.append("MARKET_EVIDENCE_MISSING_OR_EXPIRED")
        if pos.get("reconciliation_status") not in ("OBSERVED", "ALLOCATION_CONFLICT"):
            reasons.append(pos.get("reconciliation_status", "POSITION_NOT_OBSERVED"))
        if not t.authorized or t.state != "ARMED":
            entry = t.state
        elif t.stopped or t.ended:
            entry = "STOP" if t.stopped else t.ended
        elif t.spec["position_id"]:
            entry = "HELD"
        elif t.expired(self._plan_day()):
            entry = "EXPIRED"
        elif any(o["rollover_fill_gap"] for o in orders if o["purpose"] == "ENTRY"):
            entry = "RECONCILING"
        elif reserved and entered + reserved > t.spec["quantity"]:
            entry = "RECONCILING"
            reasons.append("ENTRY_RESERVATION_EXCEEDS_TARGET")
        elif self.market == "US" and reserved and any(
            o["purpose"] == "ENTRY" and needs_reconciliation(o) for o in orders
        ):
            entry = "RECONCILING"
        elif reserved:
            entry = "WAITING_FILL"
        elif not remaining:
            entry = "FILLED"
        elif market.get("trade_date") != self.trade_date or "SESSION_UNAVAILABLE" in reasons:
            entry = "WAITING_SESSION"
        elif not market.get("targets", {}).get(t.spec["entry_limit"]):
            entry = "WAITING_VALID_PRICE"
        elif market.get("reasons") or not t.terms("ENTRY", remaining, self.trade_date, now):
            entry = "WAITING_SESSION"
        else:
            entry = "WAITING_ENTRY"
        monitoring_blocked = bool(reasons)
        if any(needs_reconciliation(o) for o in orders):
            reasons.append("ORDER_RECONCILIATION_REQUIRED")
            reasons.extend(sorted({o["rollover_fill_gap"] for o in orders if o["rollover_fill_gap"]}))
        if any(
            o.get("rejection_proven") and o["trade_date"] == self.trade_date and o["revision"] == t.revision
            for o in orders
        ):
            reasons.append("BROKER_REJECTED_WAITING_NEW_REVISION_OR_SESSION")
        if managed and not pos.get("limits", {}).get(t.spec["lot"]) and not pos.get("included_sell_quantity"):
            reasons.append("EXIT_CAPACITY_UNAVAILABLE")
            monitoring_blocked |= self.market == "US"
        if self.market == "US" and managed and self._physical_free(con, pos)[1] is None:
            reasons.append("US_OPEN_ORDER_RESERVATIONS_UNVERIFIED")
            monitoring_blocked = True
        if self.market == "US":
            tick = self._prices.get((t.key[0], False))
            _, meta = self._tick_provenance.get((t.key[0], False), (None, {}))
            stop_evidence = dict(symbol=t.key[0], quote_lot="Shares", execution_lot="Shares",
                                 qualified_within_5s=self._fresh_native_trade(tick, now),
                                 stop_signal_qualified=self._stop_stream_ready(tick, now),
                                 session_basis="US_REGULAR_CALENDAR", session_generation=meta.get("session_generation"),
                                 quote_epoch=meta.get("quote_epoch"), trade_progress=bool(tick and tick["trade_progress"]),
                                 last_observation={k:tick.get(k) for k in ("source", "price", "observed_at", "received_at",
                                     "qualified_at", "total_volume", "time_basis", "delay_time", "age_seconds")} if tick else None,
                                 best_bid=self._current_us_bid(t.key[0], now),
                                 bid_freshness_basis="CALLBACK_RECEIPT", bid_max_age_seconds=5)
        else:
            stop_evidence = self._tw_stop_price_evidence(t.key[0], t.spec["lot"], now)
        if self.market == "US" and t.stopped:
            price = sell_limit(t.trigger, self._current_us_bid(t.key[0], now), now)
            stop_evidence.update(user_floor_usd="0.50" if decimal(t.trigger["price"]) >= 1 else "0.000001",
                                 candidate_limit_usd=price, route_unverified=True)
            stop_reserved = sum(pending(c, o) for (purpose, c), o in zip(t.claims, orders) if purpose == "STOP")
            if managed and managed > stop_reserved and price is None:
                reasons.append("US_STOP_FRESH_BID_REQUIRED")
        stop_evidence["exit_capacity"] = {
            "lot_limit_shares": pos.get("limits", {}).get(t.spec["lot"]),
            "managed_shares": managed,
            "basis": "SCOPED_POSITION_AND_ORDER_RESERVATIONS" if self.market == "US" else "BROKER_MIN_SALEQTY_AORDQTY_BEFORE_LOCAL_RESERVATIONS",
        }
        if managed and t.spec["stop_loss"] and not t.stopped:
            if not stop_evidence["stop_signal_qualified"]:
                monitoring_blocked = True
                reasons.append("STOP_TICK_UNQUALIFIED")
        working = sum(
            pending(c, o)
            for (purpose, c), o in zip(t.claims, orders)
            if purpose.startswith("TP:")
            and o["state"] in ("ACCEPTED", "PARTIALLY_FILLED")
            and not o["cancel_stage"]
            and not o["reconcile_required"]
        )
        stop_ready = bool(
            enabled
            and managed
            and t.spec["stop_loss"]
            and not t.stopped
            and not monitoring_blocked
            and in_window(market, t.spec["lot"], now)
        )
        if pos.get("disputed_quantity"):
            reasons.append("PARTIAL_ALLOCATION_DISPUTED")
        if pos.get("pending_inventory", {}).get(key):
            reasons.append("FILL_AWAITING_INVENTORY")
        reported_orders = [dict(o, filled_shares=None) if o.get("fill_status") == "UNQUALIFIED" else o
                           for o in orders]
        return dict(
            plan=t.spec,
            effective_stop_loss=self._effective_stop(con, t),
            created_spec=t.submitted,
            revision=t.revision,
            digest=t.digest,
            state=t.state,
            entry_state=entry,
            entry_filled=entered,
            entry_remaining=remaining,
            entry_reserved=reserved,
            managed_quantity=managed,
            requests=[
                {k: v for k, v in r.items() if k not in ("version", "plan_id")}
                | dict(outcome="APPLIED", revision=r["expected_revision"] + 1)
                for r in t.requests.values()
            ],
            managed_quantity_upper=pos.get("allocation_upper", {}).get(key, 0)
            if managed is not None
            else None,
            protection_enabled=enabled,
            stop_monitoring_ready=stop_ready,
            stop_monitoring_evidence=stop_evidence,
            tp_working_quantity=working,
            tp_orders=[o for o in reported_orders if o["purpose"].startswith("TP:")],
            protection_ready=bool(enabled and managed and (stop_ready or working >= managed)),
            stop_triggered=t.stopped,
            trigger=t.trigger,
            has_outstanding_orders=any(
                pending(c, o) or needs_reconciliation(o)
                for (_, c), o in zip(t.claims, orders)
            ),
            archived=t.state == "ARCHIVED",
            history_only=history_only,
            reasons=reasons,
            orders=reported_orders,
            market_evidence=t.market,
        )

    def trade_status(self, plan_id=None):
        with self._journal.connection(readonly=True) as con:
            con.execute("BEGIN")
            trades = self._trades(con)
            positions = self._allocations(con, trades)
            if plan_id is not None:
                require(plan_id in trades, "TRADE_PLAN_NOT_FOUND")
                return self._trade_view(con, plan_id, trades[plan_id], positions)
            project_costs(con, positions, self.market, self.account_id)
            commands = self._exit_commands_by_scope(con)
            held_plans = self._exit_plans(con)
            for pos in positions.values():
                reserved, free = self._physical_free(con, pos, commands=commands, held_plans=held_plans)
                limits = [n for n in pos["limits"].values() if n is not None]
                pos.update(
                    open_order_reserved_quantity=reserved,
                    executable_quantity=min(free, max(limits)) if free is not None and limits else None,
                )
            return dict(
                contract="omi.trade-plans.v1", market=self.market,
                after_tp1_supported=True,
                account_ref=self._account_ref(con),
                positions=list(positions.values()),
                plans=[self._trade_view(con, pid, t, positions) for pid, t in trades.items()],
            )

    def trade_change(self, pid, action, value):
        identifier(pid)
        draft_only = action == "revise-draft"
        with self._transaction() as con:
            trades = self._trades(con)
            t = trades.get(pid)
            if action == "create":
                spec = normalize(value)
                require(spec.get("market", "TW") == self.market, "TRADE_SCOPE_MISMATCH")
                require(
                    spec["plan_id"] == pid and spec["account_ref"] == self._account_ref(con),
                    "TRADE_SCOPE_MISMATCH",
                )
                require(not t or t.spec == spec, "TRADE_ID_CONFLICT")
                if not t:
                    self._trade_event(con, pid, action, plan=spec, submitted=value)
            else:
                require(t is not None, "TRADE_PLAN_NOT_FOUND")
                if draft_only:
                    # Check under the same writer lock as replay and the revision/digest pin.
                    require(t.state == "DRAFT" and not t.authorized, "UNAUTHORIZED_DRAFT_REQUIRED")
                    action = "revise"  # preserve the existing event and receipt vocabulary
                prior = t.requests.get(value.get("request_id"))
                if prior:
                    require(
                        prior == dict(version=1, plan_id=pid, action=action, **value), "IDEMPOTENCY_CONFLICT"
                    )
                else:
                    require(
                        action
                        in (
                            "revise",
                            "arm",
                            "resume",
                            "pause",
                            "cancel",
                            "delete",
                            "enable-protection",
                            "disable-protection",
                        ),
                        "INVALID_ACTION",
                    )
                    if action == "revise":
                        if any(value["plan"].get(k) != t.spec.get(k) for k in ("quantity", "entry_limit")):
                            pos = self._allocations(con, trades).get(t.key, {})
                            require(not self._trade_history_only(con, pid, t, pos), "NEW_EXPOSURE_REQUIRES_NEW_PLAN")
                        require(value["plan"].get("market", "TW") == self.market and
                                value["plan"]["account_ref"] == t.spec["account_ref"], "TRADE_SCOPE_MISMATCH")
                        entered = sum(
                            o["filled_shares"] for o in self._trade_orders(con, t) if o["purpose"] == "ENTRY"
                        )
                        require(value["plan"]["quantity"] >= entered, "TARGET_BELOW_FILLED")
                        if t.expired(self._plan_day()) and t.authorized and not t.ended:
                            self._trade_event(con, pid, "end", reason="EXPIRED")
                    if action in ("arm", "resume"):
                        # US entry consent can precede login. The Journal binds the account,
                        # while allocation and dispatch still require current broker inventory.
                        account = self._current_inventory().get("account_ref")
                        if self.market == "US" and t.spec["entry_limit"]:
                            require(bool(self.account_id) and t.spec["account_ref"] == self._account_ref(con),
                                    "TRADE_SCOPE_MISMATCH")
                            require(account is None or account == t.spec["account_ref"], "TRADE_SCOPE_MISMATCH")
                        else:
                            require(account == t.spec["account_ref"], "TRADE_SCOPE_MISMATCH")
                        require(
                            not t.expired(self._plan_day()) and not t.ended and not t.stopped, "ENTRY_ENDED"
                        )
                        if action == "arm" and t.spec["position_id"]:
                            pos = self._allocations(con, trades).get(t.key, {})
                            require(
                                pos.get("position_id") == t.spec["position_id"]
                                and (pos.get("unmanaged_quantity") or 0) >= t.spec["quantity"]
                                and (self._physical_free(con, pos)[1] or 0) >= t.spec["quantity"],
                                "POSITION_NOT_AVAILABLE",
                            )
                    self._trade_event(con, pid, action, **value)
                    updated = self._trades(con)  # validate transition, digest and revision before commit
                    if action == "arm" and t.spec["position_id"]:
                        self._allocations(con, updated, record=True)
        if not draft_only:
            self._wake_strategies()
        return self.trade_status(pid)

    def trade_market(self, pid, evidence):
        changed = False
        with self._transaction() as con:
            trades = self._trades(con)
            t = trades[pid]
            require(self.market == "TW", "NATIVE_US_MARKET_EVIDENCE_REQUIRED")
            validate_market(evidence, t.key[0])
            require(
                evidence["trade_date"] == self.trade_date
                and stamp(evidence["evaluated_at"]) <= self._now()
                and (not t.market or stamp(t.market["evaluated_at"]) <= stamp(evidence["evaluated_at"])),
                "INVALID_MARKET_DATE",
            )
            if not t.market or any(t.market[k] != v for k, v in evidence.items() if k != "evaluated_at"):
                pos = self._allocations(con, trades).get(t.key, {})
                if not self._trade_history_only(con, pid, t, pos):
                    self._trade_event(con, pid, "market", market=evidence)
                    changed = True
        if changed:
            self._wake_strategies()
        return {"strategy_id": pid, "market_evidence": evidence if changed else t.market}

    def _trade_tick(self, con, key, tick, *, generation=None):
        if key != self._stop_quote_key(tick["symbol"]) or tick["odd_lot"] or not tick.get("trade_progress"):
            return
        trades = self._trades(con)
        positions = None
        price = decimal(tick["price"])
        for pid, t in trades.items():
            rule = self._stop_rule(t, con)
            if t.key[0] != key[0] or not rule or not self._stop_crossed(rule, price):
                continue
            if positions is None:
                positions = self._allocations(con, trades)
            pos = positions.get(t.key, {})
            if not any(
                pos.get(field, {}).get("plan/" + pid) for field in ("allocations", "pending_inventory")
            ):
                continue
            _, meta = self._tick_provenance[key]
            self._trade_event(con, pid, "stop", tick={
                **tick, "quote_lot": "Shares" if self.market == "US" else "Common", "execution_lot": t.spec["lot"],
                "stop_loss": self._effective_stop(con, t), "quote_epoch": meta["quote_epoch"],
                "tick_id": meta["tick_id"], "volume": meta["volume"], "delay_time": meta["delay_time"],
                "session_generation": self.session.generation if generation is None else generation,
            })
            self._stop_transactions.add(con)
            self._transaction_plan_stops.setdefault(con, {})[pid] = tick["symbol"]

    def _trade_candidate(self, con, pid, t, positions, *, exclude=None, now):
        if not t.authorized or t.spec["account_ref"] != self._current_inventory().get("account_ref"):
            return None
        if not t.market or self._market_with_flags(t.market, t.key[0])["reasons"]:
            return None
        pos = positions.get(t.key)
        rows = [
            (purpose, c, self._exit_order_status(con, c.execution_id))
            for purpose, c in t.claims
            if c.execution_id != exclude
        ]
        rejected = {
            purpose
            for purpose, c, o in rows
            if o.get("rejection_proven") and c.trade_date == self.trade_date and c.revision == t.revision
        }
        managed = (pos or {}).get("allocations", {}).get("plan/" + pid, 0)
        reserved = sum(pending(c, o) for purpose, c, o in rows if purpose != "ENTRY")
        if self.market == "US" and t.stopped and any(pending(c,o) or needs_reconciliation(o)
                                                       for purpose,c,o in rows if purpose != "STOP"):
            return None
        free = max(0, managed - reserved)
        if free:
            free = min(free, self._physical_free(con, pos, exclude=exclude)[1] or 0)
        if free:
            legs = (
                [("STOP", free)]
                if t.stopped
                else [
                    (
                        f"TP:{i}",
                        target["quantity"]
                        - sum(occupied(c, o) for purpose, c, o in rows if purpose == f"TP:{i}"),
                    )
                    for i, target in enumerate(t.spec["targets"])
                ]
            )
            for purpose, amount in legs:
                if amount <= 0 or purpose in rejected:
                    continue
                size = min(free, amount)
                terms = t.terms(purpose, size, self.trade_date, now)
                if not terms:
                    continue
                if self.market == "US":
                    size = min(size, pos["limits"].get("Shares") or 0)
                    if size:
                        return purpose, size
                    continue
                lot = "Odd" if terms["lot"].startswith("Odd") else "Common"
                size = min(size, pos["limits"].get(lot) or 0)
                if size and (lot == "Odd" or size >= 1000):
                    return purpose, size
        if "ENTRY" in rejected or not t.entry_active(self._plan_day()) or self._protection_pending.is_set():
            return None
        if any(o["filled_shares"] for purpose, _, o in rows if purpose != "ENTRY"):
            return None
        entries = [(c, o) for purpose, c, o in rows if purpose == "ENTRY"]
        if any(pending(c, o) or needs_reconciliation(o) for c, o in entries):
            return None
        amount = t.spec["quantity"] - sum(o["filled_shares"] for _, o in entries)
        if amount > 0 and t.terms("ENTRY", amount, self.trade_date, now):
            return "ENTRY", amount
        return None

    def _trade_pre_send(self, pid, purpose, command):
        if not self.session.connected or not self.session.date_matches() or self._desired != "ONLINE":
            return False
        if self.market != "US" and purpose != "ENTRY":
            self._refresh_cash_inventory(credit_subtotal=True)
        with self._transaction() as con:
            trades = self._trades(con)
            t = trades[pid]
            now = self._now()
            if self.market == "US" and purpose == "STOP":
                if sell_limit(t.trigger, self._current_us_bid(command.symbol, now), now) != command.price:
                    return False
            if t.revision != command.revision or self.trade_date != command.trade_date:
                return False
            candidate = self._trade_candidate(
                con, pid, t, self._allocations(con, trades), exclude=command.execution_id, now=now
            )
            if not candidate or candidate[0] != purpose:
                return False
            terms = t.terms(*candidate, self.trade_date, now)
            return bool(terms and all(getattr(command, k) == v for k, v in terms.items()))

    def _coordinate_trade(self, pid, *, priority_stop):
        # Each pass consumes a durable transition, a terminal proof, or returns.
        fresh_exit_capacity = False
        while self.session.connected and self.session.date_matches() and self._desired == "ONLINE":
            cancel = None
            refresh = False
            with self._transaction() as con:
                trades = self._trades(con)
                t = trades[pid]
                if not t.authorized or priority_stop and not t.stopped:
                    return
                if t.spec["account_ref"] != self._current_inventory().get("account_ref"):
                    return
                positions = self._allocations(con, trades)
                pos = positions.get(t.key, {})
                managed = pos.get("allocations", {}).get("plan/" + pid)
                rows = [(purpose, c, self._exit_order_status(con, c.execution_id)) for purpose, c in t.claims]
                if not t.ended:
                    reason = (
                        "EXPIRED"
                        if t.expired(self._plan_day())
                        else "EXIT_FILLED"
                        if any(o["filled_shares"] for purpose, _, o in rows if purpose != "ENTRY")
                        else None
                    )
                    if reason:
                        self._trade_event(con, pid, "end", reason=reason)
                        t.ended = reason
                reserved = sum(pending(c, o) for purpose, c, o in rows if purpose != "ENTRY")
                # A dated Deal may arrive after today's residual was claimed.
                # Cancel only today's excess through the normal ACK/terminal
                # path. The next pass recomputes all fills, including the race.
                exposure = defaultdict(int)
                for purpose, c, o in rows:
                    exposure[purpose] += occupied(c, o)
                revision = self._last_rule_revision(t)
                for purpose, c, o in rows:
                    if purpose == "ENTRY":
                        obsolete = (not t.entry_active(self._plan_day()) or c.revision < revision
                                    or exposure[purpose] > t.spec["quantity"])
                    else:
                        obsolete = not t.protection or (managed is not None and reserved > managed)
                        if purpose.startswith("TP:") and not obsolete:
                            index = int(purpose.split(":")[1])
                            obsolete = (t.stopped or c.revision < revision
                                        or exposure[purpose] > t.spec["targets"][index]["quantity"])
                    if (
                        obsolete
                        and pending(c, o)
                        and not (self.market == "US" and o["rod_expired"])
                        and c.trade_date == self.trade_date
                        and o["broker_order_id"]
                        and o["cancel_stage"] in (None, "NOT_SENT")
                        and o["state"] not in ("CANCELLED", "FILLED", "REJECTED")
                    ):
                        cancel = (
                            c.execution_id,
                            self._key(self.account_id, self.trade_date, o["broker_order_id"]),
                        )
                        break
                now = self._now()
                candidate = self._trade_candidate(con, pid, t, positions, now=now)
                if cancel and (not candidate or candidate[0] != "STOP"):
                    candidate = None
                if candidate and self.market == "US" and candidate[0] != "ENTRY" and not fresh_exit_capacity:
                    # Refresh before choosing the final bid. The broker reads can
                    # take longer than the entire quote freshness window.
                    refresh = True
                elif candidate:
                    purpose, amount = candidate
                    command = t.command(self.account_id, purpose, amount, self.trade_date, now)
                    if not command:
                        return
                    require(self._claim_command(con, command, {"trade_plan_id": pid}), "TRADE_CLAIM_CONFLICT")
                    self._trade_event(
                        con,
                        pid,
                        "claim",
                        at=now.isoformat(),
                        purpose=purpose,
                        command=command_payload(command),
                    )
                elif not cancel:
                    return
            if refresh:
                self._refresh_us_capacity()
                self._prepare_trade_market(pid, t)
                fresh_exit_capacity = True
                continue
            fresh_exit_capacity = False
            if candidate:
                result = self._dispatch_claimed(
                    command, readback=False, before_send=lambda: self._trade_pre_send(pid, purpose, command)
                )
                if result["submit_stage"] == "NOT_SENT" or result["state"] in ("UNKNOWN", "REJECTED"):
                    return
            else:
                result = self.cancel(*cancel)
                if result["cancel_stage"] == "NOT_SENT":
                    return
                self.query(urgent=True, wake_coordinator=False)
                if self.market == "US":
                    self._refresh_us_monitor()
                    if t.stopped:
                        # A book update during TP cancellation can supply the
                        # first usable bid. Reprice before testing residual terms.
                        self._prepare_trade_market(pid, t)
                else:
                    self._refresh_cash_inventory(credit_subtotal=True)

    @staticmethod
    def _last_rule_revision(t):
        return max(
            (r["expected_revision"] + 1 for r in t.requests.values() if r["action"] == "revise"), default=0
        )

    def _coordinate_trades(self, priority_stop):
        with self._journal.connection(readonly=True) as con:
            trades = self._working_trades(con)
        for pid, t in sorted(trades.items(), key=lambda pair: not pair[1].stopped):
            if t.authorized and (t.stopped or not priority_stop):
                if priority_stop:
                    self._prepare_trade_market(pid, t)
                    self._coordinate_trade(pid, priority_stop=True)
                else:
                    with self.operation("_coordinate_strategies", blocking=False, background=True):
                        self._prepare_trade_market(pid, t)
                        self._coordinate_trade(pid, priority_stop=False)

    def _prepare_trade_market(self, pid, t):
        if self.market != "US":
            return
        now = self._now()
        bid = self._current_us_bid(t.key[0], now) if t.stopped else None
        instrument = self._quote_owner.us_instrument(t.key[0])
        m = session_evidence(t, instrument, self.environment, now, bid)
        if m and (not t.market or any(t.market.get(k) != v for k, v in m.items() if k != "evaluated_at")):
            with self._transaction() as con:
                self._trade_event(con, pid, "market", market=m)

    def _refresh_us_capacity(self):
        self.query(urgent=True, wake_coordinator=False)
        self._refresh_us_monitor()
