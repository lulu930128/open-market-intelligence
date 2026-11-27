from __future__ import annotations

from collections import OrderedDict
from datetime import date, datetime, timedelta
from typing import Any
from math import isfinite
from zoneinfo import ZoneInfo


def point_date(value: Any) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value

    if isinstance(value, datetime):
        return value.date()

    try:
        return datetime.fromisoformat(str(value)).date()
    except (TypeError, ValueError):
        return None


def _number(value: Any) -> float | None:
    if value is None:
        return None

    try:
        return float(str(value).replace(",", ""))
    except ValueError:
        return None


def _positive_int(value: Any) -> int | None:
    if value is None:
        return None

    try:
        parsed = int(float(str(value).replace(",", "")))
    except ValueError:
        return None

    return parsed if parsed > 0 else None


def _sum_nullable(values: list[Any]) -> int | float | None:
    valid_values = [value for value in values if value is not None]

    if not valid_values:
        return None

    return sum(valid_values)


def intraday_overlay_point(
    intraday: dict,
    *,
    null_fields: tuple[str, ...] = (),
) -> tuple[dict, dict] | None:
    source_points = intraday.get("points") or []
    valid_points: list[tuple[datetime, dict]] = []

    for point in source_points:
        if not isinstance(point, dict):
            continue

        point_time = point.get("time")
        close = _number(point.get("price"))
        if point_time is None or close is None:
            continue

        try:
            parsed_time = datetime.fromisoformat(str(point_time))
        except ValueError:
            continue

        valid_points.append((parsed_time, point))

    if not valid_points:
        return None

    latest_date = max(point_time.date() for point_time, _ in valid_points)
    session_points = [
        (point_time, point)
        for point_time, point in valid_points
        if point_time.date() == latest_date
    ]
    session_points.sort(key=lambda item: item[0])

    first_point = session_points[0][1]
    last_point = session_points[-1][1]
    open_price = _number(first_point.get("open")) or _number(first_point.get("price"))
    close_price = _number(last_point.get("price"))
    high_values = [
        value
        for _, point in session_points
        for value in (_number(point.get("high")), _number(point.get("price")))
        if value is not None
    ]
    low_values = [
        value
        for _, point in session_points
        for value in (_number(point.get("low")), _number(point.get("price")))
        if value is not None
    ]
    volumes = [
        value
        for _, point in session_points
        if (value := _positive_int(point.get("volume"))) is not None
    ]

    overlay = {
        "time": latest_date,
        "open": open_price,
        "high": max(high_values) if high_values else close_price,
        "low": min(low_values) if low_values else close_price,
        "close": close_price,
        "volume": sum(volumes) if volumes else None,
        **{field: None for field in null_fields},
    }
    metadata = {
        "source": intraday.get("source"),
        "trade_date": latest_date,
        "point_count": len(session_points),
        "latest_time": session_points[-1][0],
        "previous_close": _number(intraday.get("previous_close")),
        "provisional": True,
    }

    return overlay, metadata


def append_intraday_overlay(
    *,
    points: list[dict],
    intraday: dict,
    end_date: date,
    null_fields: tuple[str, ...] = (),
    finalized_through: date | None = None,
    require_session_evidence: bool = False,
) -> tuple[list[dict], dict | None]:
    overlay_result = (qualified_taiwan_overlay(intraday, session_date=end_date, null_fields=null_fields)
                      if require_session_evidence else intraday_overlay_point(intraday, null_fields=null_fields))
    if overlay_result is None:
        return points, None

    overlay, metadata = overlay_result
    overlay_date = point_date(overlay["time"])
    if overlay_date is None or overlay_date > end_date:
        return points, None
    if finalized_through is not None and overlay_date <= finalized_through:
        return points, None

    next_points = [
        point
        for point in points
        if point_date(point.get("time")) != overlay_date
    ]
    next_points.append(overlay)
    next_points.sort(key=lambda point: point_date(point.get("time")) or date.min)

    return next_points, metadata


def qualified_taiwan_overlay(intraday: dict, *, session_date: date, null_fields: tuple[str, ...] = ()) -> tuple[dict, dict] | None:
    """Display-only OHLC: an explicit session snapshot or an unbroken 1m prefix.

    A delayed prefix is valid through its own as-of; missing opening/interior
    buckets, quote-only prices and cumulative samples are never aggregated.
    """
    tz = ZoneInfo("Asia/Taipei")

    def stamp(value):
        try:
            parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
            return parsed.astimezone(tz) if parsed.utcoffset() is not None else None
        except (TypeError, ValueError):
            return None

    def prices(values):
        parsed = [_number(value) for value in values]
        if any(value is None or not isfinite(value) or value <= 0 for value in parsed):
            return None
        opening, high, low, close = parsed
        return parsed if low <= min(opening, close) <= max(opening, close) <= high else None

    def result(values, volume, as_of, source, method, **evidence):
        opening, high, low, close = values
        return ({"time": session_date, "open": opening, "high": high, "low": low, "close": close,
                 "volume": volume, **{field: None for field in null_fields}, "official_final": False,
                 "finalization": "provisional", "release_status": "intraday_provisional", "trading_scope": "regular_session",
                 "indicator_eligible": False, "technical_eligible": False, "is_partial": True, "finalized": False,
                 "source": source, "limitations": ["INTRADAY_PROVISIONAL_NOT_COMPLETED_TECHNICAL"]},
                {"source": source, "trade_date": session_date, "latest_time": as_of, "provisional": True,
                 "official_final": False, "technical_eligible": False, "method": method,
                 "previous_close": _number(intraday.get("previous_close")), **evidence})

    # The existing read owner already attaches its typed canonical observation.
    # Require all session fields and an independently qualified volume scope.
    quote = intraday.get("canonical_observation") or {}
    if isinstance(quote, dict):
        lineage = quote.get("lineage") or {}
        quantity = quote.get("cumulative_quantity") or {}
        at, volume_at = stamp(lineage.get("event_at")), stamp(quote.get("cumulative_event_at"))
        values = prices([quote.get(key) for key in ("open_price", "high_price", "low_price", "last_trade_price")])
        volume = _number(quantity.get("value"))
        if (quote.get("state") == "available" and quote.get("trade_state") == "trade_observed"
                and point_date(quote.get("trade_date")) == session_date
                and at and at.date() == session_date and volume_at == at and values
                and quote.get("cumulative_scope") == "regular_board_lot" and quantity.get("unit") == "share"
                and volume is not None and isfinite(volume) and volume >= 0 and volume.is_integer()
                and lineage.get("source") and lineage.get("raw_receipt_id")):
            return result(values, int(volume), at, lineage["source"], "canonical_session_ohlc",
                          volume_scope="regular_board_lot_cumulative", raw_receipt_id=lineage["raw_receipt_id"],
                          received_at=lineage.get("received_at"), fetched_at=lineage.get("fetched_at"), point_count=1,
                          freshness=quote.get("cumulative_freshness"),
                          delayed=quote.get("cumulative_freshness") in {"stale", "delayed"})

    coverage = intraday.get("series_coverage") or {}
    start = stamp(coverage.get("expected_from"))
    if (not start or start.date() != session_date or point_date(coverage.get("trade_date")) != session_date
            or intraday.get("effective_interval", intraday.get("interval")) != "1m"
            or intraday.get("bar_volume_scope") != "latest_trade_date_interval_bar_sum"):
        return None
    selected = []
    for point in intraday.get("points") or []:
        at = stamp(point.get("time"))
        if at is None or at.date() != session_date:
            continue
        if point.get("bar_type") not in {"regular_interval", "closing_auction"} or point.get("synthetic") is True:
            continue
        values = prices([point.get(key) for key in ("open", "high", "low", "close")])
        volume = _number(point.get("volume"))
        if (not values or volume is None or not isfinite(volume) or volume < 0 or not volume.is_integer()
                or point.get("canonical_volume_unit") != "shares"):
            return None
        selected.append((at, values, int(volume)))
    selected.sort(key=lambda item: item[0])
    if not selected or selected[0][0] != start:
        return None
    if any(at != start + timedelta(minutes=index) for index, (at, _, _) in enumerate(selected)):
        return None
    end = stamp(coverage.get("expected_to"))
    if end is None or selected[-1][0] >= end:
        return None
    values = [selected[0][1][0], max(item[1][1] for item in selected), min(item[1][2] for item in selected), selected[-1][1][3]]
    return result(values, sum(item[2] for item in selected), selected[-1][0] + timedelta(minutes=1),
                  intraday.get("source"), "canonical_1m_session_prefix", point_count=len(selected),
                  volume_scope="session_prefix_interval_sum", delayed=selected[-1][0] + timedelta(minutes=1) < end,
                  series_coverage=coverage)


def aggregate_ohlc_points(
    *,
    points: list[dict],
    timeframe: str,
    sum_fields: tuple[str, ...] = ("volume",),
) -> list[dict]:
    points_by_date: "OrderedDict[date, dict]" = OrderedDict()
    for point in sorted(
        points,
        key=lambda item: point_date(item.get("time")) or date.min,
    ):
        normalized_date = point_date(point.get("time"))
        if normalized_date is None:
            continue
        # A chart contract must contain at most one OHLC row per trading date.
        # Queries are ordered oldest-to-newest, so a later/more recently written
        # row replaces an older duplicate deterministically.
        points_by_date[normalized_date] = point

    sorted_points = list(points_by_date.values())

    if timeframe == "daily":
        return sorted_points

    groups: "OrderedDict[date, list[dict]]" = OrderedDict()

    for point in sorted_points:
        point_time = point_date(point.get("time"))
        if point_time is None:
            continue

        if timeframe == "weekly":
            key = point_time - timedelta(days=point_time.weekday())
        else:
            key = date(point_time.year, point_time.month, 1)

        groups.setdefault(key, []).append(point)

    results: list[dict] = []

    for key, grouped_points in groups.items():
        first = grouped_points[0]
        last = grouped_points[-1]
        highs = [
            point.get("high")
            for point in grouped_points
            if point.get("high") is not None
        ]
        lows = [
            point.get("low")
            for point in grouped_points
            if point.get("low") is not None
        ]
        result = {
            "time": key,
            "open": first.get("open"),
            "high": max(highs) if highs else None,
            "low": min(lows) if lows else None,
            "close": last.get("close"),
        }
        if any(point.get("official_final") is False for point in grouped_points):
            result.update(official_final=False, indicator_eligible=False, technical_eligible=False,
                          is_partial=True, finalized=False, finalization="provisional")

        for field in sum_fields:
            result[field] = _sum_nullable([point.get(field) for point in grouped_points])
        if "trade_value" in sum_fields and any("trade_value_unit" in point for point in grouped_points):
            units = {point.get("trade_value_unit") for point in grouped_points}
            result["trade_value_unit"] = next(iter(units)) if len(units) == 1 else None
            if not result["trade_value_unit"] or any(p.get("trade_value") is None for p in grouped_points):
                result["trade_value"] = None

        results.append(result)

    return results
