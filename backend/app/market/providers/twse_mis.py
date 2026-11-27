from __future__ import annotations

from typing import Any
from time import monotonic
from hashlib import sha256

from ._http import DEFAULT_HEADERS, ResponseGetter, get, json_from_response


PROVIDER = "twse_mis"
STOCK_BATCH_TIMEOUT_SECONDS = 20
STOCK_INFO_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
REFERER_URL = "https://mis.twse.com.tw/stock/fibest.jsp?lang=zh_tw"


def _headers() -> dict[str, str]:
    return {**DEFAULT_HEADERS, "Referer": REFERER_URL}


def _fetch_payload(
    *,
    channel: str,
    resource: str,
    target: str,
    timeout_seconds: int,
    request: ResponseGetter | None = None,
    phase_timing: dict | None = None,
) -> Any:
    params = {
        "ex_ch": channel,
        "json": "1",
        "delay": "0",
    }
    transport_started = monotonic()
    try:
        if request is not None:
            response = request(
                STOCK_INFO_URL,
                params=params,
                headers=_headers(),
                timeout=timeout_seconds,
            )
        else:
            response = get(
                STOCK_INFO_URL, provider=PROVIDER, resource=resource, target=target,
                params=params, headers=_headers(), timeout_seconds=timeout_seconds,
            )
    finally:
        transport_finished = monotonic()
        if phase_timing is not None:
            phase_timing["transport_seconds"] = transport_finished - transport_started
    try:
        if phase_timing is not None:
            body = getattr(response, "content", None)
            status = getattr(response, "status_code", None)
            content_type = getattr(response, "headers", {}).get("Content-Type")
            metadata = {
                "response_status_code": status if isinstance(status, int) else None,
                "response_content_type": content_type[:120] if isinstance(content_type, str) else None,
                "response_size_bytes": len(body) if isinstance(body, bytes) else None,
                "response_digest_sha256": sha256(body).hexdigest() if isinstance(body, bytes) else None,
            }
            phase_timing.update({key: value for key, value in metadata.items() if value is not None})
        try:
            return json_from_response(response)
        except ValueError:
            if phase_timing is not None:
                phase_timing["parse_detail_code"] = "TWSE_MIS_INVALID_JSON"
            raise
    finally:
        if phase_timing is not None:
            phase_timing["decode_seconds"] = monotonic() - transport_finished


def fetch_stock_messages(
    codes: list[str],
    *,
    exchange: str = "tse",
    timeout_seconds: float = STOCK_BATCH_TIMEOUT_SECONDS,
    request: ResponseGetter | None = None,
    phase_timing: dict | None = None,
) -> list[dict]:
    normalized_exchange = str(exchange or "").strip().lower()
    if normalized_exchange not in {"tse", "otc"}:
        raise ValueError("TWSE MIS exchange must be tse or otc.")
    payload = _fetch_payload(
        channel="|".join(
            f"{normalized_exchange}_{code}.tw" for code in codes
        ),
        resource="stock_quote_batch",
        target=f"count:{len(codes)}",
        timeout_seconds=timeout_seconds,
        request=request,
        phase_timing=phase_timing,
    )
    if not isinstance(payload, dict) or str(payload.get("rtcode") or "") not in {"", "0000"}:
        if phase_timing is not None:
            phase_timing["parse_detail_code"] = "TWSE_MIS_PAYLOAD_UNAVAILABLE"
        raise ValueError("TWSE MIS live stock quote payload is unavailable.")
    messages = payload.get("msgArray")
    if not isinstance(messages, list):
        if phase_timing is not None:
            phase_timing["parse_detail_code"] = "TWSE_MIS_INVALID_MESSAGE_ARRAY"
        raise ValueError("TWSE MIS live stock quote message array is invalid.")
    return [message for message in messages if isinstance(message, dict)]


def get_stock_response(
    codes: list[str],
    *,
    exchange: str = "tse",
    timeout_seconds: int = 10,
):
    normalized_exchange = str(exchange or "").strip().lower()
    if normalized_exchange not in {"tse", "otc"}:
        raise ValueError("TWSE MIS exchange must be tse or otc.")
    normalized_codes = tuple(
        dict.fromkeys(str(code or "").strip() for code in codes if str(code or "").strip())
    )
    if not normalized_codes:
        raise ValueError("TWSE MIS stock response requires at least one code.")
    if len(normalized_codes) > 20:
        raise ValueError("TWSE MIS stock response is bounded to 20 codes.")
    channel = "|".join(
        f"{normalized_exchange}_{code}.tw" for code in normalized_codes
    )
    return get_response(
        STOCK_INFO_URL,
        timeout_seconds=timeout_seconds,
        params={"ex_ch": channel, "json": "1", "delay": "0"},
        headers=_headers(),
        omi_resource="stock_quote_batch",
        omi_target=f"count:{len(normalized_codes)}",
    )


def fetch_index_message(
    channel: str,
    *,
    target: str,
    timeout_seconds: int = 20,
    request: ResponseGetter | None = None,
) -> dict | None:
    payload = _fetch_payload(
        channel=channel,
        resource="index_snapshot",
        target=target,
        timeout_seconds=timeout_seconds,
        request=request,
    )
    if not isinstance(payload, dict):
        return None
    message = (payload.get("msgArray") or [None])[0]
    return message if isinstance(message, dict) else None


def get_response(
    url: str,
    *,
    timeout_seconds: int = 20,
    **kwargs: Any,
):
    params = kwargs.get("params") if isinstance(kwargs.get("params"), dict) else {}
    channel = str(params.get("ex_ch") or "")
    resource = str(
        kwargs.pop("omi_resource", None)
        or ("stock_quote_batch" if "|" in channel else "index_snapshot")
    )
    target = str(
        kwargs.pop("omi_target", None)
        or (f"count:{channel.count('|') + 1}" if "|" in channel else channel or "all")
    )
    return get(
        url,
        provider=PROVIDER,
        resource=resource,
        target=target,
        timeout_seconds=timeout_seconds,
        **kwargs,
    )
