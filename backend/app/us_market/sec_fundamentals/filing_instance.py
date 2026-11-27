"""Issuer-wide numeric facts in an EDGAR filing's extracted XBRL instance."""

import hashlib
from io import BytesIO
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree as ET

from app.us_market.errors import USMarketDataFetchError
from app.us_market.sources import parse_sec_companyfacts


_XBRL = "{http://www.xbrl.org/2003/instance}"
_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"


def _unit(node, namespaces):
    def measure(element):
        if element is None or not element.text:
            return None
        prefix, _, value = element.text.strip().rpartition(":")
        uris = namespaces.get(prefix)
        if uris == {"http://www.xbrl.org/2003/iso4217"} and len(value) == 3 and value.isascii() and value.isalpha() and value.isupper():
            return value
        if uris == {_XBRL[1:-1]} and value in {"shares", "pure"}:
            return value
        return None

    plain = [measure(m) for m in node.findall(_XBRL + "measure")]
    if plain:
        return plain[0] if len(plain) == 1 else None
    numerator = node.findall(f"{_XBRL}divide/{_XBRL}unitNumerator/{_XBRL}measure")
    denominator = node.findall(f"{_XBRL}divide/{_XBRL}unitDenominator/{_XBRL}measure")
    if len(numerator) == len(denominator) == 1 and measure(numerator[0]) and measure(denominator[0]):
        return f"{measure(numerator[0])}/{measure(denominator[0])}"
    return None


def _context(node, cik, report_date):
    identifier = node.find(f"{_XBRL}entity/{_XBRL}identifier")
    if identifier is None or (identifier.text or "").strip().zfill(10) != cik:
        return None
    if (node.find(f".//{_XBRL}segment") is not None or node.find(f".//{_XBRL}scenario") is not None
            or (identifier.get("scheme") or "").lower().rstrip("/") not in {"http://www.sec.gov/cik", "https://www.sec.gov/cik"}):
        return None
    period = node.find(_XBRL + "period")
    if period is None:
        return None
    start = period.findtext(_XBRL + "startDate")
    end = period.findtext(_XBRL + "endDate") or period.findtext(_XBRL + "instant")
    try:
        if date.fromisoformat(end) > report_date or (start and date.fromisoformat(start) > date.fromisoformat(end)):
            return None
    except (ValueError, TypeError):
        return None
    return start, end


def parse_filing_instance(body, *, cik, symbol, filing, source_url, entity_name=None):
    if not filing.report_date or not filing.filing_date:
        raise USMarketDataFetchError("SEC_FILING_PERIOD_UNVERIFIED")
    try:
        namespaces = defaultdict(set)
        parser = ET.iterparse(BytesIO(body), events=("start-ns",))
        for _, (prefix, uri) in parser:
            namespaces[prefix].add(uri)
        root = parser.root
    except ET.ParseError as exc:
        raise USMarketDataFetchError("SEC_FILING_INSTANCE_XML_INVALID") from exc
    if root.tag != _XBRL + "xbrl":
        raise USMarketDataFetchError("SEC_FILING_INSTANCE_ROOT_INVALID")
    contexts = {n.get("id"): scope for n in root.findall(_XBRL + "context")
                if (scope := _context(n, cik, filing.report_date))}
    units = {node.get("id"): _unit(node, namespaces) for node in root.findall(_XBRL + "unit")}
    focus = defaultdict(set)
    values = {}
    conflicts = set()
    for node in root:
        period = contexts.get(node.get("contextRef"))
        if not period or node.get(_NIL) in {"true", "1"} or not node.text:
            continue
        namespace, _, tag = node.tag.partition("}")
        if namespace.startswith(("{http://xbrl.sec.gov/dei/", "{https://xbrl.sec.gov/dei/")):
            if tag in {"DocumentFiscalYearFocus", "DocumentFiscalPeriodFocus", "DocumentPeriodEndDate", "DocumentType"}:
                focus[tag].add(node.text.strip())
            continue
        if namespace.startswith(("{http://fasb.org/us-gaap/", "{https://fasb.org/us-gaap/")):
            taxonomy = "us-gaap"
        elif namespace.startswith(("{http://xbrl.ifrs.org/taxonomy/", "{https://xbrl.ifrs.org/taxonomy/")) and namespace.endswith("/ifrs-full"):
            taxonomy = "ifrs-full"
        else:
            continue
        unit = units.get(node.get("unitRef"))
        if not unit:
            continue
        try:
            number = Decimal(node.text.strip())
        except InvalidOperation:
            continue
        if not number.is_finite():
            continue
        key = (taxonomy, tag, unit, *period)
        if key in values and values[key] != number:
            conflicts.add(key)
        else:
            values[key] = number
    def unique(field):
        items = focus[field]
        return next(iter(items)) if len(items) == 1 else None
    expected_end = filing.report_date.isoformat()
    if focus["DocumentPeriodEndDate"] != {expected_end}:
        raise USMarketDataFetchError("SEC_FILING_INSTANCE_REPORT_PERIOD_MISMATCH")
    if focus["DocumentType"] != {filing.form}:
        raise USMarketDataFetchError("SEC_FILING_INSTANCE_FORM_MISMATCH")
    common = {"form": filing.form, "filed": filing.filing_date.isoformat(), "accn": filing.accession_number,
              "fy": unique("DocumentFiscalYearFocus"), "fp": unique("DocumentFiscalPeriodFocus")}
    facts = {}
    current = 0
    for (taxonomy, tag, unit, start, end), number in values.items():
        if (taxonomy, tag, unit, start, end) in conflicts:
            continue
        concept = facts.setdefault(taxonomy, {}).setdefault(tag, {"units": {}})
        item = {**common, "end": end, "val": str(number)}
        if start:
            item["start"] = start
        concept["units"].setdefault(unit, []).append(item)
        current += int(end == expected_end)
    if not current:
        raise USMarketDataFetchError("SEC_FILING_NO_ISSUER_WIDE_CURRENT_NUMERIC_FACTS")
    rows = parse_sec_companyfacts({"cik": cik, "entityName": entity_name, "facts": facts},
                                  symbol=symbol, source_url=source_url)
    return rows, {"accession": filing.accession_number, "source_url": source_url,
                  "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body),
                  "issuer_context_count": len(contexts), "conflicting_keys": len(conflicts),
                  "fact_count": len(rows), "current_period_facts": current}
