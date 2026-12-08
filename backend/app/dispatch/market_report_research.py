"""Journal and roster adapter. Preserve stock order and all directions from the research page."""
from app.research import trade_journal
from app.research.candidate_evidence import read_research_prices
from app.research.observation_summary import describe, display_quote, frozen_nomination_maps, published_maps
from app.research.trade_journal_http_service import read_stock_groups, stock_groups


def research_scope(db, at):
    """Group dispatch is limited to the journal and the shared fixed roster."""
    heads, _ = trade_journal.list_stock_proposal_heads(
        db, as_of=at, limit=None, offset=0, market="TW", latest_events=True, summaries=True)
    groups = stock_groups(heads)
    fixed = []
    while True:
        page = read_stock_groups(db, 100, len(fixed), market="TW", as_of=at,
                                 watchlist="fixed", latest_events=True)
        fixed.extend(page.items)
        if not page.has_more:
            break
    return groups, fixed


def research_snapshot(db, at, *, replay):
    groups, fixed = research_scope(db, at)
    symbols = list(dict.fromkeys(g.symbol for g in [*fixed, *groups]))
    quotes, maps = {}, {}
    for start in range(0, len(symbols), 100):
        batch = symbols[start:start + 100]
        quotes.update({s: display_quote(value, at) for s, value in read_research_prices(db, batch, at).items()})
        maps.update(published_maps(db, batch, at))

    saved = frozen_nomination_maps(db, [*groups, *fixed], at)
    cache = {}
    first = trade_journal.first_screening_basis(db, market="TW", as_of=at)

    def project(group):
        symbol = group.symbol
        quote = quotes.get(symbol, {})
        scenarios = [describe(item, quote, at, maps.get(symbol), basis_cache=cache, frozen=saved.get(item.revision_id)) for item in group.scenarios]
        for item, scenario in zip(group.scenarios, scenarios, strict=True):
            scenario["journal_revision"] = getattr(item, "revision", None)
            recorded = getattr(item, "recorded_at", None)
            scenario["journal_recorded_at"] = recorded.isoformat() if recorded else None
            key = symbol, scenario["event_id"], scenario["direction"]
            scenario["first_saved_basis"] = first.get(key)
        return dict(symbol=symbol, name=group.stock_name, quote=quote, empty_reason=group.empty_reason,
                    scenarios=scenarios)

    return dict(checked_at=at.isoformat(), journal_read="ok", fixed_scope="current_roster", groups=[project(g) for g in groups],
                fixed=[project(g) for g in fixed],
                missing_quotes=[s for s in symbols if not quotes.get(s)])


_CLOSED = {"INVALIDATED", "EXPIRED", "SCHEDULED"}
_LEVELS = {"WAIT_EDGE", "AT_EDGE", "LOCAL_ONLY", "AT_TRIGGER", "CROSSED_WAIT_CLOSE", "ADVERSE_CROSS"}


def _observations(groups):
    return {(g["symbol"], s["creation_id"]): s for g in groups for s in g["scenarios"]}


def _change(previous, current, day, previous_at, current_at):
    """Compare owner states. Never infer a crossing from a price alone."""
    from datetime import datetime

    if current["state"] == "SCHEDULED":
        return "scheduled"
    if previous is None:
        return "added" if current["state"] not in _CLOSED else "inactive"
    if current["state"] in _CLOSED and previous["state"] not in _CLOSED:
        return "closed"
    if current["state"] in _CLOSED:
        return "inactive"
    if previous["revision_id"] != current["revision_id"]:
        return "revised"
    if any(previous.get(k) != current.get(k) for k in ("evidence_hash", "event_id", "direction", "basis_date")):
        return "basis_changed"
    unavailable = {"NOT_COMPARABLE", "NO_QUOTE", "DATA_UNKNOWN"}
    if previous["state"] in unavailable and current["state"] not in unavailable:
        return "restored"
    if current["state"] in unavailable and previous["state"] not in unavailable:
        return "lost"
    if current["state"] == previous["state"] and current["state"] not in _LEVELS:
        return "unresolved" if current["state"] in unavailable else "unchanged"
    if not (previous["state"] in _LEVELS and current["state"] in _LEVELS):
        return "availability"
    before, after = (s.get("comparison_basis") or {} for s in (previous, current))
    if not all(b.get("status") == "aligned" and b.get("revision") for b in (before, after)):
        return "unresolved"
    if any(before.get(k) != after.get(k) for k in ("revision", "anchor_trade_date", "trade_date")):
        return "basis_changed"
    quotes = [s.get("quote") or {} for s in (previous, current)]
    if any(q.get("trade_date") != day or not q.get("actual_trade_occurred") for q in quotes):
        return "unresolved"
    try:
        a, b = (datetime.fromisoformat(q["trade_at"]) for q in quotes)
        if (not a.tzinfo or not b.tzinfo or a > previous_at or b > current_at or b < a
                or (b == a and previous["state"] != current["state"])):
            return "unresolved"
    except (KeyError, ValueError, TypeError):
        return "unresolved"
    return "unchanged" if previous["state"] == current["state"] else "moved"


def compare_research(research, phase, at, *, directory=None):
    """Freeze comparison once, including non-highlighted and fixed-only scenarios."""
    from collections import Counter
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.dispatch.discord_report_events import previous_delivery

    baseline, groups = previous_delivery(phase, at, directory=directory)
    prior = _observations(groups)
    today = at.astimezone(ZoneInfo("Asia/Taipei")).date().isoformat()
    current = research["groups"] + research["fixed"]
    observed = _observations(current)
    previous_events = {(symbol, s["event_id"]) for (symbol, _), s in prior.items() if s.get("event_id")}
    previous_at = datetime.fromisoformat(baseline["checked_at"]) if baseline else None
    counts = Counter()
    for group in current:
        for s in group["scenarios"]:
            key = (group["symbol"], s["creation_id"])
            old = prior.get(key)
            change = _change(old, s, today, previous_at, at) if baseline else "initial"
            if change == "added" and (group["symbol"], s.get("event_id")) in previous_events:
                change = "updated"
            elif change == "added" and s.get("journal_recorded_at"):
                recorded = datetime.fromisoformat(s["journal_recorded_at"])
                if recorded.tzinfo and previous_at < recorded <= at:
                    change = "new_research" if s.get("journal_revision") == 1 else "updated"
            s["change"] = dict(kind=change, previous_revision=(old or {}).get("revision_id"),
                               previous_state=(old or {}).get("state"), previous_position=(old or {}).get("position"),
                               previous_trade_at=((old or {}).get("quote") or {}).get("trade_at"))
            if observed[key] is s:
                counts[change] += 1
    research["comparison"] = dict(baseline=baseline, counts=dict(counts),
                                  absent_from_scope=len(prior.keys() - observed.keys()))
    return research
