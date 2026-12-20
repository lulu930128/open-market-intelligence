"""Project retained daily rotations without triggering a scan."""
import json
from functools import lru_cache

from app.config import PROJECT_ROOT
from app.db.models import JobRun
from app.research.swing_board import candidates, page, score_board
from app.research.swing_context import metadata, metrics, price_panel, sessions


@lru_cache(maxsize=3)
def _checkpoint(path, modified, size, day):
    from app.jobs.scheduler import _read_research_checkpoint
    return candidates("TW", day, _read_research_checkpoint(path))


def snapshot(db, market, day):
    if market == "TW":
        from copy import deepcopy
        path = PROJECT_ROOT / "data" / "tw_swing_discovery_checkpoint" / "mid_swing" / f"{day}.json"
        if path.is_file():
            stat = path.stat()
            return deepcopy(_checkpoint(path, stat.st_mtime_ns, stat.st_size, day))
    else:
        from sqlalchemy import func
        from app.jobs.us_watchlist_research import JOB_TYPE
        job = (db.query(JobRun.result_json).filter(JobRun.job_type == JOB_TYPE, JobRun.status == "success",
               func.json_extract(JobRun.request_json, "$.basis_trade_date") == str(day),
               func.coalesce(func.json_extract(JobRun.request_json, "$.selection"), "watchlist") == "watchlist")
               .order_by(JobRun.id.desc()).first())
        if job and job[0]:
            return candidates(market, day, json.loads(job[0]))
    return candidates(market, day, {})


def rotations(db, market, basis, count):
    dates = sessions(market, basis, count+25)
    boards = [snapshot(db, market, day) for day in dates[:count]]
    symbols = sorted({s for b in boards for s in b["assessed"]})
    legacy = sorted({s for b in boards for s, v in b["assessed"].items() if not v})
    anchors = (0, 1, 5, 20, 25)
    requested = sorted({dates[i+j] for i in range(count) for j in anchors})
    prices = price_panel(db, market, legacy, requested) if legacy else {}
    sectors, flow = metadata(db, market, symbols, dates[:count]) if symbols else ({}, {})
    for i, b in enumerate(boards):
        rows = {}
        for s, observed in b.pop("assessed").items():
            values = observed or {str(j): prices.get((s, dates[i+j])) for j in anchors}
            rows[s] = metrics(values, sectors.get(s), flow.get((s, dates[i])), market,
                              "scan" if observed else "raw")
        score_board(b, rows)
    return boards


def read_board(db, market, basis, limit, stage, offset):
    current, prior = rotations(db, market, basis, 2)
    return page(current, prior, limit, stage, offset)
