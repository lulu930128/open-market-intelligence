"""Explicit, non-trading TAIFEX index margin reference."""
from datetime import date
import re

from bs4 import BeautifulSoup
import requests

from ._http import get

URL = "https://www.taifex.com.tw/cht/5/indexMarging"
NAMES = {"微型臺指期貨": "TMF", "小型臺指": "MXF", "臺股期貨": "TXF"}


def parse_margins(html):
    soup = BeautifulSoup(html, "html.parser")
    stamp = re.search(r"更新日期\s*[:：]\s*(\d{4}/\d{2}/\d{2})", soup.get_text())
    if not stamp:
        raise ValueError("missing reference date")
    day = date.fromisoformat(stamp[1].replace("/", "-"))
    amounts = {}
    for table in soup.select("table"):
        header = False
        for tr in table.select("tr"):
            if tr.find_parent("table") is not table:
                continue
            cells = [c.get_text(strip=True) for c in tr.find_all(["th","td"], recursive=False)]
            if cells == ["商品別", "結算保證金", "維持保證金", "原始保證金"]:
                header = True
            elif header and len(cells) == 4 and cells[0] in NAMES:
                symbol = NAMES[cells[0]]
                amount = int(cells[3].replace(",", ""))
                if amount <= 0 or symbol in amounts:
                    raise ValueError("ambiguous margin")
                amounts[symbol] = amount
    if amounts.keys() != set(NAMES.values()):
        raise ValueError("incomplete reference")
    return dict(as_of=day.isoformat(), source_url=URL, initial_twd=amounts)


def fetch_margins():
    try:
        with get(URL, provider="taifex", resource="index_futures_margin", timeout_seconds=10,
                 allow_redirects=False, stream=True) as response:
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_content(65536):
                data.extend(chunk)
                if len(data) > 2_000_000:
                    raise ValueError("oversized reference")
            return parse_margins(data.decode("utf-8"))
    except (requests.RequestException, ValueError):
        pass
    return dict(as_of=None, source_url=URL, initial_twd={})
