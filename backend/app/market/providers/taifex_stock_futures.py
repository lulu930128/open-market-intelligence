"""TAIFEX percentage margin table for stock futures only."""
from datetime import datetime
import re

from bs4 import BeautifulSoup

from ._http import get

URL = "https://www.taifex.com.tw/cht/5/stockMargining"
HEADER = "序號 股票期貨英文代碼 股票期貨標的證券代號 股票期貨中文簡稱 股票期貨標的證券 保證金所屬級距 結算保證金適用比例 維持保證金適用比例 原始保證金適用比例".split()


def parse_table(html: str):
    document = BeautifulSoup(html, "html.parser")
    table = document.select_one("table.table_f")
    if not table or not table.find_next_sibling() or "同標的證券之股票期貨" not in table.find_next_sibling().get_text(strip=True):
        raise ValueError("incomplete stock table")
    stamp = table.find_previous(string=re.compile(r"更新日期\s*[：:]\s*\d{4}/\d{2}/\d{2}"))
    if not stamp:
        raise ValueError("missing publication date")
    as_of = datetime.strptime(re.search(r"\d{4}/\d{2}/\d{2}", stamp)[0], "%Y/%m/%d").date()
    header, *rows = [[cell.get_text(strip=True) for cell in tr.select("th,td")] for tr in table.select("tr")]
    if header != HEADER or not rows or len(rows) > 5000:
        raise ValueError("unexpected stock table")
    result = {}
    for index, row in enumerate(rows, 1):
        number, code, symbol, name, _, tier, *rates = row
        if (number != str(index) or code in result or not re.fullmatch(r"[A-Z0-9]{2}F", code)
                or not re.fullmatch(r"[0-9]{4}", symbol) or not name.endswith("期貨")
                or len(rates) != 3 or any(not re.fullmatch(r"\d+(\.\d+)?%", x) for x in rates)):
            raise ValueError("invalid stock contract")
        clearing, maintenance, initial = (float(x[:-1]) for x in rates)
        if not 0 < clearing <= maintenance <= initial <= 100:
            raise ValueError("invalid margin")
        mini = name.startswith("小型")
        result[code] = dict(stock_id=symbol, code=code, name=name, tier=tier, mini=mini,
                            shares=100 if mini else 2000, initial_pct=initial,
                            maintenance_pct=maintenance, clearing_pct=clearing)
    return as_of, list(result.values())


def fetch_table():
    with get(URL, provider="taifex", resource="stock_futures_margin",
             timeout_seconds=12, allow_redirects=False, stream=True) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_content(65536):
            data.extend(chunk)
            if len(data) > 2_000_000:
                raise ValueError("oversized table")
        return parse_table(data.decode("utf-8"))
