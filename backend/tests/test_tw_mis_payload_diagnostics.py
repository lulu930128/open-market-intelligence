"""Malformed MIS responses remain failures with bounded internal evidence."""
from hashlib import sha256
import json

import pytest
import requests

from app.market.providers import twse_mis
from app.market.tw_breadth_acquisition_contract import AcquisitionBatchEvidence
from test_tw_breadth_acquisition_evidence import clock, offline, provider


@pytest.mark.parametrize("body,code", [
    (b"<html>temporary service failure</html>", "TWSE_MIS_INVALID_JSON"),
    (b'{"rtcode":"5000","msgArray":[]}', "TWSE_MIS_PAYLOAD_UNAVAILABLE"),
    (b'{"rtcode":"0000","msgArray":{}}', "TWSE_MIS_INVALID_MESSAGE_ARRAY"),
    (b'{"rtcode":"0000"}', "TWSE_MIS_INVALID_MESSAGE_ARRAY"),
])
def test_parse_failure_retains_safe_response_identity(clock, monkeypatch, body, code):
    response = requests.Response()
    response.status_code = 200
    response._content = body
    response.headers["Content-Type"] = "text/html" if body.startswith(b"<") else "application/json"
    calls = []
    def transport(*args, **kwargs):
        calls.append(kwargs)
        return response
    monkeypatch.setattr(provider, "http_get", transport)
    diagnostics = {}
    assert provider._fetch_messages(["2330"], "TWSE", 20, diagnostics=diagnostics) == ([], 1, 1)
    assert len(calls) == 1
    batch = AcquisitionBatchEvidence.model_validate(diagnostics["batches"][0]).model_dump(mode="json")
    assert batch["error"] == "parse_error" and batch["parse_detail_code"] == code
    assert batch["response_status_code"] == 200
    assert batch["response_size_bytes"] == len(body)
    assert batch["response_digest_sha256"] == sha256(body).hexdigest()
    assert body.decode() not in json.dumps(batch)
    assert not provider._STOCK_ROWS


def test_confirmed_empty_message_array_is_not_parse_failure():
    response = requests.Response()
    response.status_code = 200
    response._content = b'{"rtcode":"0000","msgArray":[]}'
    assert twse_mis.fetch_stock_messages(["2330"], request=lambda *a, **k: response) == []
