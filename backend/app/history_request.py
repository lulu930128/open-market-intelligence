"""Choose archive-eligible HTTP reads without opening a database session."""

from typing import Annotated

from fastapi import Depends, Request

from app.config import settings


_MARKET_PATHS = (
    "/api/market/", "/api/us-market/", "/api/jp-market/",
    "/api/kr-market/", "/api/crypto-market/", "/api/resource-market/",
)
_HISTORY_PARAMS = ("to_date", "end_time", "end_date", "trade_date", "as_of", "day", "report_date")


async def archive_requested(request: Request) -> bool:
    if request.method != "GET" or not settings.market_history_cold_enabled:
        return False
    path = request.url.path
    if path.startswith(_MARKET_PATHS):
        return "/history" in path or any(request.query_params.get(k) for k in _HISTORY_PARAMS)
    if path.rstrip("/") == "/api/jobs":
        return request.query_params.get("status") in ("success", "error")
    return path.startswith(("/api/research/trade-proposals", "/api/system/provider-events"))


ArchiveRead = Annotated[bool, Depends(archive_requested)]
