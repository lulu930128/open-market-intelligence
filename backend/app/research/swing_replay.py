"""Directional close-to-close diagnostics on retained daily rotations, never simulated fills."""
from datetime import date
from statistics import fmean


def evaluate(boards, prices, top=10):
    days = [date.fromisoformat(b["basis"]) for b in boards]
    if days != sorted(set(days), reverse=True) or top < 1:
        raise ValueError("Invalid rotation order or top count")
    results = []
    for horizon in (1, 5, 20, 60):
        for cohort, rank in (("v1", "legacy_rank"), ("v2", "rank"), ("universe", None)):
            returns, daily = [], []
            selected = missing_entry = missing_exit = pending = 0
            sides = {"long": [], "short": []}
            for i, board in enumerate(boards):
                if board["quality"] == "unavailable":
                    continue
                sample = [r for r in board["items"] if not rank or r[rank] <= top]
                if i < horizon + 1:
                    pending += len(sample)
                    continue
                bucket = []
                selected += len(sample)
                for row in sample:
                    entry = prices.get((row["symbol"], days[i-1]))
                    exit_price = prices.get((row["symbol"], days[i-1-horizon]))
                    if not entry:
                        missing_entry += 1
                        continue
                    if not exit_price:
                        missing_exit += 1
                        continue
                    sign = 1 if row["direction"] == "long" else -1
                    gross = 100 * sign * (exit_price[0]/entry[0] - 1)
                    sides[row["direction"]].append(gross)
                    bucket.append(gross)
                if bucket:
                    daily.append(fmean(bucket))
                    returns.extend(bucket)
            results.append(dict(hold=horizon, cohort=cohort, signal_days=len(daily), selected=selected,
                                pending=pending, missing_entry=missing_entry, missing_exit=missing_exit,
                                measured=len(returns), mean_daily_pct=round(fmean(daily), 4) if daily else None,
                                win_pct=round(100*sum(r > 0 for r in returns)/len(returns), 2) if returns else None,
                                sides={k: dict(count=len(v), mean_pct=round(fmean(v), 4) if v else None)
                                       for k, v in sides.items()}))
    return results


def replay(db, market, basis, count, top=10):
    from app.jobs.swing_rotation import rotations
    from app.research.swing_context import price_panel
    boards = rotations(db, market, basis, count)
    days = [date.fromisoformat(b["basis"]) for b in boards]
    symbols = sorted({r["symbol"] for b in boards for r in b["items"]})
    prices = price_panel(db, market, symbols, days[:-1]) if symbols and count > 1 else {}
    return dict(market=market, basis=str(basis), top=top,
                snapshots={b["basis"]: dict(quality=b["quality"], rows=len(b["items"])) for b in boards},
                results=evaluate(boards, prices, top),
                limitations=["RECONSTRUCTED_SNAPSHOTS_MAY_HAVE_REVISIONS_AND_CURRENT_SECTORS",
                             "NEXT_CLOSE_ENTRY_RAW_PRICES_NO_CORPORATE_ACTIONS_FEES_OR_BORROW",
                             "MEAN_DAILY_EQUAL_WEIGHT_BY_SIGNAL_DAY_OVERLAPPING_HORIZONS",
                             "UNIVERSE_IS_RANKED_ROWS_ONLY_NOT_MARKET",
                             "PENDING_EXCLUDED_MISSING_PRICES_NOT_REPLACED"])
