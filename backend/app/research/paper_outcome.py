"""Point-in-time hypothetical outcomes, never execution fills or realized profit.

``decision_at`` pins the journal version. ``outcome_as_of`` separately bounds
future outcome observations. Input bars must already be resolved by their owner;
this module performs no acquisition, market-data fallback, or database writes.
"""
from __future__ import annotations

from datetime import datetime
import json
from typing import Iterable

from sqlalchemy.orm import Session

from app.research.market_policy import market_timezone
from app.research.trade_journal import proposal_at
from app.research.trade_proposal import PaperBar, ProposalVersion, content_hash, utc_text
from app.research.screening_management import close_invalidated, next_stop, entry_quality_failure
from app.watchlists.radar_outcome_v2_service import (
    OutcomePathBar, calculate_outcome_path,
)


HORIZONS = (10, 15)
OUTCOME_VERSION = "research.paper_outcome.v1"


def _path_metrics(version: ProposalVersion, bars: list[PaperBar]) -> dict:
    """Reuse Radar's price path math, discarding its ATR and signal labels.

    Signal-relative MFE/MAE use the frozen proposed entry; Radar's entry-relative
    fields use next-open and must not be presented as this proposal's Trade-R.
    """
    if not bars:
        return {}
    strategy = version.strategy
    result = calculate_outcome_path(
        bars=[OutcomePathBar(
            trade_date=bar.trade_date, open_price=bar.open_price,
            high_price=bar.high_price, low_price=bar.low_price, close_price=bar.close_price,
            source=bar.source_ref,
        ) for bar in bars],
        reference_price=strategy.entry_price, signal_atr=None, direction=strategy.direction,
    )
    favorable = result["signal_mfe_pct"] * strategy.entry_price / 100
    adverse = result["signal_mae_pct"] * strategy.entry_price / 100
    return {
        "basis": "hypothetical_full_window_from_proposed_entry_not_position_excursions",
        "mfe_price": favorable, "mae_price": adverse,
        "mfe_pct": result["signal_mfe_pct"], "mae_pct": result["signal_mae_pct"],
        "mfe_trade_r": favorable / version.initial_stop_distance,
        "mae_trade_r": adverse / version.initial_stop_distance,
        "close_trade_r": strategy.direction * (bars[-1].close_price - strategy.entry_price)
        / version.initial_stop_distance,
        "open_gap_pct": result["signal_open_gap_pct"],
        "observed_sessions": len(bars),
    }


def _paper_assessment(version: ProposalVersion, bars: list[PaperBar], complete: bool) -> dict:
    strategy = version.strategy
    direction = strategy.direction
    result = {
        "fill_assessment": "unfilled" if complete else "unknown",
        "triggered": False if complete else None, "state": "untriggered" if complete else "pending",
        "entry_price": None, "entry_trade_date": None, "exits": [],
        "gross_pnl": None, "net_pnl": None, "trade_r": None, "net_trade_r": None,
        "cost_amount": None, "limitations": [],
    }
    entry = None
    entry_index = 0
    remaining = 1.0
    target_index = 0
    management = strategy.management
    entry_policy = None
    if management is not None:
        from app.research.screening_contract import MultiStrategySettings
        for item in version.evidence.items:
            snapshot = json.loads(item.snapshot_json)
            if isinstance(snapshot, dict) and "screening_settings" in snapshot:
                entry_policy = MultiStrategySettings.model_validate(snapshot["screening_settings"])
                break
    active_stop = strategy.stop_price
    pending_exit = None
    for index, bar in enumerate(bars):
        if entry is not None and pending_exit:
            result["exits"].append({"kind": pending_exit, "price": bar.open_price,
                "fraction": remaining, "trade_date": bar.trade_date.isoformat(),
                "held_sessions": index - entry_index + 1})
            result["state"], remaining = pending_exit, 0
            break
        entered_at_open = False
        if entry is None:
            if version.mid_swing is not None and index >= version.mid_swing.entry_validity_sessions:
                break
            if strategy.entry_rule == "next_open":
                entry = bar.open_price
                entered_at_open = True
            elif strategy.entry_rule == "at_or_above" and bar.high_price >= strategy.entry_price:
                entry = max(bar.open_price, strategy.entry_price)
                entered_at_open = bar.open_price >= strategy.entry_price
            elif strategy.entry_rule == "at_or_below" and bar.low_price <= strategy.entry_price:
                entry = min(bar.open_price, strategy.entry_price)
                entered_at_open = bar.open_price <= strategy.entry_price
            if entry is None:
                if management is not None and close_invalidated(strategy, bar.close_price):
                    result.update(triggered=False, fill_assessment="unfilled", state="invalidated_before_entry")
                    return result
                continue
            entry_index = index
            result.update(triggered=True, entry_price=entry, entry_trade_date=bar.trade_date.isoformat())
            if strategy.paper_eligibility != "eligible":
                result.update(fill_assessment=("unfilled" if strategy.paper_eligibility == "ineligible" else "unknown"),
                              state="paper_fill_assessed")
                result["limitations"].append("paper_qualification:" + strategy.paper_eligibility)
                return result
            # A next-open/threshold gap can invalidate the assumed bracket itself.
            if direction * (entry - strategy.stop_price) <= 0 or direction * (strategy.targets[0].price - entry) <= 0:
                result.update(fill_assessment="unknown", state="invalidated")
                result["limitations"].append("entry_gap_outside_strategy_bracket")
                return result
            result.update(fill_assessment="paper", state="open")
            if management is not None:
                failure = entry_quality_failure(strategy, entry, entry_policy) if entry_policy is not None else "SCREENING_FROZEN_QUALITY_MISSING"
                if failure:
                    result.update(fill_assessment="unknown", state="entry_quality_unresolved")
                    result["limitations"].extend([failure, "daily_path_cannot_establish_later_qualified_fill"])
                    return result

        stop_hit = bar.low_price <= active_stop if direction == 1 else bar.high_price >= active_stop
        target_hit = direction * ((bar.high_price if direction == 1 else bar.low_price)
                                  - strategy.targets[target_index].price) >= 0
        gap_stop = direction * (bar.open_price - active_stop) <= 0
        if index == entry_index and not entered_at_open and (stop_hit or target_hit):
            result.update(fill_assessment="ambiguous", state="ambiguous")
            result["limitations"].append("entry_exit_order_unknown_in_daily_bar")
            return result
        if stop_hit and target_hit and not gap_stop:
            result.update(fill_assessment="ambiguous", state="ambiguous")
            result["limitations"].append("stop_target_order_unknown_in_daily_bar")
            return result
        if stop_hit:
            result["exits"].append({"kind": "stop", "price": bar.open_price if gap_stop else active_stop,
                                    "fraction": remaining, "trade_date": bar.trade_date.isoformat(),
                                    "held_sessions": index - entry_index + 1})
            remaining = 0
            result["state"] = "stop"
        elif target_hit:
            while target_index < len(strategy.targets):
                target = strategy.targets[target_index]
                extreme = bar.high_price if direction == 1 else bar.low_price
                if direction * (extreme - target.price) < 0:
                    break
                result["exits"].append({"kind": "target", "price": target.price,
                                        "fraction": target.fraction, "trade_date": bar.trade_date.isoformat(),
                                        "held_sessions": index - entry_index + 1})
                remaining = max(0.0, remaining - target.fraction)
                target_index += 1
            if remaining < 1e-9:
                remaining = 0
                result["state"] = "target"
        if remaining == 0:
            break
        if management is not None:
            active_stop = next_stop(strategy, current_stop=active_stop, entry=entry, bar=bar,
                first_target_taken=target_index > 0)
            if close_invalidated(strategy, bar.close_price):
                pending_exit = "structure_exit"
            elif management.time_exit_sessions is not None and index - entry_index + 1 >= management.time_exit_sessions:
                pending_exit = "time_exit"

    if entry is None:
        return result
    if remaining and complete and management is None:
        result["exits"].append({"kind": "expiry", "price": bars[-1].close_price,
                                "fraction": remaining, "trade_date": bars[-1].trade_date.isoformat(),
                                "held_sessions": len(bars) - entry_index})
        result["state"] = "expired"
        remaining = 0
    if remaining:
        if management is not None:
            result.update(state="open_at_observation_limit" if complete else "open",
                remaining_fraction=remaining, next_stop_price=active_stop, pending_next_open_exit=pending_exit,
                partial_gross_pnl=sum(direction * (exit["price"] - entry) * strategy.shares * exit["fraction"] for exit in result["exits"]),
                unrealized_gross_pnl=direction * (bars[-1].close_price - entry) * strategy.shares * remaining)
        result["limitations"].append("observation_limit_not_forced_exit" if complete and management is not None else "outcome_window_incomplete")
        return result
    gross = sum(direction * (exit["price"] - entry) * strategy.shares * exit["fraction"]
                for exit in result["exits"])
    result.update(gross_pnl=gross, trade_r=gross / version.initial_risk_amount)
    costs = version.costs
    required = (costs.commission_rate, costs.minimum_commission, costs.sell_tax_rate,
                costs.slippage_per_share, costs.other_cost)
    if any(value is None for value in required) or (
        direction == -1 and costs.short_borrow_per_share_session is None
    ):
        result["limitations"].append("cost_unknown")
        return result
    entry_notional = entry * strategy.shares
    cost = max(entry_notional * costs.commission_rate, costs.minimum_commission)
    if direction == -1:
        cost += entry_notional * costs.sell_tax_rate
    for exit in result["exits"]:
        shares = strategy.shares * exit["fraction"]
        notional = exit["price"] * shares
        cost += max(notional * costs.commission_rate, costs.minimum_commission)
        if direction == 1:
            cost += notional * costs.sell_tax_rate
        else:
            cost += shares * costs.short_borrow_per_share_session * exit["held_sessions"]
    cost += 2 * strategy.shares * costs.slippage_per_share + costs.other_cost
    result.update(cost_amount=cost, net_pnl=gross - cost,
                  net_trade_r=(gross - cost) / version.initial_risk_amount)
    result["limitations"].append("cost_model_assumptions_not_broker_verified")
    return result


def _mid_dates(version, selected, expected, horizon):
    """An unbroken entry prefix pins the fill; later missing bars never bridge it."""
    entry_dates = expected[:version.mid_swing.entry_validity_sessions]
    strategy = version.strategy
    for index, day in enumerate(entry_dates):
        bar = selected.get(day)
        if bar is None:
            break
        touched = (strategy.entry_rule == "next_open"
                   or strategy.entry_rule == "at_or_above" and bar.high_price >= strategy.entry_price
                   or strategy.entry_rule == "at_or_below" and bar.low_price <= strategy.entry_price)
        if touched:
            dates = expected[:index + horizon]
            return dates, len(dates) == index + horizon, index
        if strategy.management is not None and close_invalidated(strategy, bar.close_price):
            return entry_dates[:index+1], True, None
    return entry_dates, len(entry_dates) == version.mid_swing.entry_validity_sessions, None


def calculate_paper_outcomes(
    *, version: ProposalVersion, decision_at: datetime, outcome_as_of: datetime,
    bars: Iterable[PaperBar], horizon_sessions: int | None = None,
) -> dict:
    """Pure replay for a selected T+7..20; legacy default remains T+10/T+15.

    Legacy horizons use the calendar after effectiveness. Explicit mid_swing
    uses a separate entry-validity window and counts holding sessions from fill,
    including the fill day. Later revisions are separate prospective
    hypotheses; they are never spliced into an earlier version's paper position.
    A missing session breaks the evaluable prefix; later bars never bridge a gap.
    Multiple providers for a date are rejected, since selection belongs upstream.
    """
    if version.contract_version == "research.observation.v1":
        raise ValueError("OBSERVATION_HAS_NO_PAPER_TRADE")
    utc_text(decision_at)
    utc_text(outcome_as_of)
    if max(version.recorded_at, version.effective_at, version.evidence.cutoff) > decision_at:
        raise ValueError("Proposal version was unavailable at decision_at.")
    if outcome_as_of < decision_at:
        raise ValueError("Outcome knowledge time precedes decision_at.")
    # Storage capacity/preference never changes the established API default.
    selected_horizon = horizon_sessions
    quality_horizons = None
    if version.mid_swing is not None:
        if version.strategy.management is not None:
            quality_horizons = tuple(h for h in (20, 40) if h <= version.mid_swing.holding_sessions)
            if selected_horizon is not None and (type(selected_horizon) is not int or selected_horizon not in quality_horizons):
                raise ValueError("Quality replay must use a 20/40 checkpoint within its frozen observation window.")
        elif selected_horizon is not None and (type(selected_horizon) is not int
                                            or selected_horizon != version.mid_swing.holding_sessions):
            raise ValueError("Mid-swing replay must use its frozen holding horizon.")
        if quality_horizons is None:
            selected_horizon = version.mid_swing.holding_sessions
    elif selected_horizon is not None and (type(selected_horizon) is not int or not 7 <= selected_horizon <= 20):
        raise ValueError("Outcome horizon must be 7 to 20 trading sessions.")
    anchor = version.effective_at.astimezone(market_timezone(version.market)).date()
    expected = version.planned_trade_dates
    selected: dict = {}
    for bar in bars:
        if bar.symbol != version.symbol:
            raise ValueError("Outcome bar symbol does not match proposal.")
        if bar.market != version.market:
            raise ValueError("Outcome bar market does not match proposal.")
        if bar.trade_date not in expected or max(bar.source_available_at, bar.received_at) > outcome_as_of:
            continue
        if not bar.final:
            continue
        previous = selected.get(bar.trade_date)
        if previous is not None:
            if previous.source_ref != bar.source_ref:
                raise ValueError("Resolve provider selection before evaluating paper outcomes.")
            old_key = (max(previous.source_available_at, previous.received_at), previous.source_available_at, previous.received_at)
            key = (max(bar.source_available_at, bar.received_at), bar.source_available_at, bar.received_at)
            if key == old_key and previous != bar:
                raise ValueError("Conflicting bar revisions have indistinguishable availability.")
            if key <= old_key:
                continue
        selected[bar.trade_date] = bar
    results = []
    for horizon in (selected_horizon,) if selected_horizon is not None else quality_horizons or HORIZONS:
        dates = expected[:horizon]
        calendar_complete = len(dates) == horizon
        fill_index = None
        if version.mid_swing is not None:
            dates, calendar_complete, fill_index = _mid_dates(version, selected, expected, horizon)
        missing = [day.isoformat() for day in dates if day not in selected]
        visible = [selected[day] for day in dates if day in selected]
        limitations = ["research_only_not_execution", "daily_ohlc_unordered",
                       "path_metrics_are_hypothetical_not_realized_profit"]
        costs = version.costs
        if any(value is None for value in (costs.commission_rate, costs.minimum_commission,
                                           costs.sell_tax_rate, costs.slippage_per_share, costs.other_cost)) or (
            version.strategy.direction == -1 and costs.short_borrow_per_share_session is None
        ):
            limitations.append("cost_unknown")
        if missing:
            limitations.append("missing_daily_bars:" + ",".join(missing))
        if not version.calendar_verified:
            limitations.append("trading_calendar_year_unverified")
        if not calendar_complete:
            limitations.append(f"frozen_calendar_insufficient:{len(dates)}/{horizon}")
        discontinuous = any(bar.price_basis != version.evidence.price_basis
                            or bar.corporate_action == "discontinuous" for bar in visible)
        if any(bar.corporate_action == "unknown" for bar in visible):
            limitations.append("corporate_action_coverage_unknown")
        prefix = []
        for day in dates:
            if day not in selected:
                break
            prefix.append(selected[day])
        if discontinuous:
            limitations.append("corporate_action_or_price_basis_discontinuity")
            metrics = {}
            assessment = {"fill_assessment": "unknown", "triggered": None, "state": "unevaluable",
                          "trade_r": None, "net_trade_r": None, "gross_pnl": None, "net_pnl": None,
                          "exits": [], "limitations": []}
        else:
            metrics = _path_metrics(version, prefix[fill_index:]) if version.mid_swing and fill_index is not None else (
                {} if version.mid_swing else _path_metrics(version, prefix))
            assessment = _paper_assessment(version, prefix, not missing and calendar_complete
                and (version.calendar_verified if version.mid_swing else True))
        limitations.extend(assessment.pop("limitations"))
        results.append({
            "horizon_sessions": horizon, "horizon_end_trade_date": dates[-1].isoformat()
                if calendar_complete and (version.mid_swing is None or fill_index is not None) else None,
            "expected_trade_dates": [day.isoformat() for day in dates], "missing_trade_dates": missing,
            "coverage": "complete" if not missing and calendar_complete else "partial",
            "path_metrics": metrics, "paper": assessment,
            "limitations": list(dict.fromkeys(limitations)),
            "bar_receipts": [bar.model_dump(mode="json") for bar in visible],
        })
        if version.mid_swing is not None:
            results[-1].update(holding_clock="simulated_fill_inclusive",
                entry_valid_until_date=expected[version.mid_swing.entry_validity_sessions - 1].isoformat(),
                holding_sessions_observed=max(0, len(prefix) - fill_index) if fill_index is not None else 0,
                entry_trade_date=expected[fill_index].isoformat() if fill_index is not None else None)
            if fill_index is not None and missing:
                results[-1]["limitations"].append("holding_window_incomplete")
    payload = {
        "contract_version": OUTCOME_VERSION, "creation_id": version.creation_id,
        "revision_id": version.revision_id, "revision": version.revision,
        "evidence_cutoff": utc_text(version.evidence.cutoff), "evidence_hash": version.evidence_hash,
        "strategy_hash": content_hash(version.strategy.model_dump(mode="json")),
        "cost_hash": content_hash(version.costs.model_dump(mode="json")),
        "decision_at": utc_text(decision_at), "outcome_as_of": utc_text(outcome_as_of),
        "window_anchor_trade_date": anchor.isoformat(),
        "one_r_basis": "creation_initial_stop_risk", "initial_stop_distance": version.initial_stop_distance,
        "initial_risk_amount": version.initial_risk_amount,
        "actual_fill": None, "realized_trade_r": None, "outcomes": results,
    }
    payload["replay_hash"] = content_hash(payload)
    return payload


def evaluate_proposal(
    db: Session, *, creation_id: str, decision_at: datetime,
    outcome_as_of: datetime, bars: Iterable[PaperBar], horizon_sessions: int | None = None,
) -> dict:
    """Minimal read-only Backend entry; no HTTP/AI/MCP wiring until G6."""
    return calculate_paper_outcomes(
        version=proposal_at(db, creation_id=creation_id, decision_at=decision_at),
        decision_at=decision_at, outcome_as_of=outcome_as_of, bars=bars, horizon_sessions=horizon_sessions,
    )
