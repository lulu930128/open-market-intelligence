"""Explicit stock futures reference refresh. No quotes, orders or broker margin."""
from datetime import date, datetime, timedelta
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from zoneinfo import ZoneInfo

from app.config import PROJECT_ROOT
from .providers.taifex_stock_futures import URL, fetch_table

_SNAPSHOT = PROJECT_ROOT / "data" / "taifex_stock_futures" / "margin.json"
_LOCK = Lock()
_TZ = ZoneInfo("Asia/Taipei")


def read_contracts(stock_id: str | None = None):
    result = dict(status="unavailable", as_of=None, fetched_at=None, source_url=URL,
                  specification_url="https://www.taifex.com.tw/cht/2/sTF", contracts=[], refresh_error=None,
                  limitations=["僅收錄股票期貨，未含 ETF、調整契約及各月份掛牌狀態。",
                               "一般契約單位。保證金比例以百分數表示，需另取期貨價格，券商可能加收。"])
    try:
        data = json.loads(_SNAPSHOT.read_text(encoding="utf-8"))
        today = datetime.now(_TZ).date()
        basis = date.fromisoformat(data["as_of"])
        age = today - basis
        if (data["version"] != 1 or not data["contracts"] or age.days < 0
                or datetime.fromisoformat(data["fetched_at"]).tzinfo is None):
            raise ValueError
        rows = [x for x in data["contracts"] if stock_id is None or x["stock_id"] == stock_id]
        rows.sort(key=lambda x: (x["stock_id"], not x["mini"], x["code"]))
        status = "available" if rows else "not_listed"
        if age > timedelta(days=3):
            status = "stale"
            result["limitations"].append("公告日期已超過三個日曆日，請重新查核。")
        result.update(status=status, as_of=data["as_of"], fetched_at=data["fetched_at"], contracts=rows)
    except (ValueError, KeyError, OSError, TypeError):
        result["limitations"].append("尚無可讀的期交所快照。")
    return result


def refresh_contracts():
    if not _LOCK.acquire(blocking=False):
        return dict(read_contracts(), refresh_error="refresh_busy")
    try:
        basis, rows = fetch_table()
        now = datetime.now(_TZ)
        previous = read_contracts()
        if basis > now.date() or (previous["as_of"] and basis.isoformat() < previous["as_of"]):
            return dict(previous, refresh_error="unexpected_publication_date")
        payload = dict(version=1, as_of=basis.isoformat(), fetched_at=now.isoformat(), contracts=rows)
        _SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=_SNAPSHOT.parent, delete=False, mode="w", encoding="utf-8") as out:
            json.dump(payload, out, ensure_ascii=False)
        Path(out.name).replace(_SNAPSHOT)
        return read_contracts()
    except Exception as exc:
        return dict(read_contracts(), refresh_error=type(exc).__name__)
    finally:
        _LOCK.release()
