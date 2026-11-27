from datetime import date
from types import SimpleNamespace

import pytest

from app.us_market.errors import USMarketDataFetchError
from app.us_market.sec_fundamentals.filing_instance import parse_filing_instance


def test_extracted_filing_verifies_issuer_period_form_currency_and_dimensions():
    filing = SimpleNamespace(form="10-Q", report_date=date(2026, 9, 30), filing_date=date(2026, 11, 3),
                             accession_number="0000000001-26-000001")
    issuer = '<entity><identifier scheme="http://www.sec.gov/CIK">0000000001</identifier>{}</entity>'
    period = "<period><instant>2026-09-30</instant></period>"
    body = f'''<xbrl xmlns="http://www.xbrl.org/2003/instance"
        xmlns:dei="http://xbrl.sec.gov/dei/2026" xmlns:g="http://fasb.org/us-gaap/2026"
        xmlns:currency="http://www.xbrl.org/2003/iso4217" xmlns:custom="urn:issuer">
        <context id="group">{issuer.format("")}{period}</context>
        <context id="segment">{issuer.format("<segment/>")}{period}</context>
        <unit id="money"><measure>currency:JPY</measure></unit>
        <unit id="invented"><measure>custom:USD</measure></unit>
        <dei:DocumentPeriodEndDate contextRef="group">2026-09-30</dei:DocumentPeriodEndDate>
        <dei:DocumentType contextRef="group">10-Q</dei:DocumentType>
        <g:Assets contextRef="group" unitRef="money">1234</g:Assets>
        <g:Assets contextRef="segment" unitRef="money">888</g:Assets>
        <g:Assets contextRef="group" unitRef="invented">999</g:Assets>
    </xbrl>'''.encode()
    options = dict(symbol="EXAMPLE", cik="0000000001", filing=filing, source_url="https://www.sec.gov/example.xml")
    rows, receipt = parse_filing_instance(body, **options)
    assert [(r.value_text, r.unit, r.accession_number) for r in rows] == [("1234", "JPY", filing.accession_number)]
    assert receipt["fact_count"] == receipt["current_period_facts"] == 1
    for incorrect in (body.replace(b">10-Q<", b">10-K<"), body.replace(b">0000000001<", b">0000000002<")):
        with pytest.raises(USMarketDataFetchError):
            parse_filing_instance(incorrect, **options)
