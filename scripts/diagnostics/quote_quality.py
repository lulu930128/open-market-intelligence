"""Offline quote evidence report. Only standard-library file and CPU operations."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from time import perf_counter_ns


UNKNOWN = "UNKNOWN"
DIMENSIONS = ("record_type", "market", "source", "symbol", "lot", "trade_date",
              "session", "session_code", "session_generation", "quote_epoch")
STAGES = ("initial_decision", "revalidation", "final_disposition")
SNAPSHOTS = ("qualified_trade", "last_qualified_trade", "last_rejected_time")
SNAPSHOT_TYPES = (*SNAPSHOTS, "snapshot", "quote_snapshot")


def label(value):
    if isinstance(value, str):
        return value.strip() or UNKNOWN
    return str(value) if type(value) is int else UNKNOWN


def lot(row):
    explicit = label(row.get("quote_lot", row.get("lot")))
    if explicit != UNKNOWN:
        return explicit
    return {"true": "Odd", "false": "Common"}.get(str(row.get("odd_lot")).lower(), UNKNOWN)


class RecordedFloat(float):
    """Retain the JSON token so rounded fractional volumes cannot pass as integers."""
    def __new__(cls, token):
        number = super().__new__(cls, token)
        number.token = token
        return number


def volume_value(value):
    """Accept SDK integral decimal strings without rounding through a float."""
    if isinstance(value, RecordedFloat):
        value = value.token
    if type(value) is int or isinstance(value, str):
        match = re.fullmatch(r"([0-9]{1,30})(?:\.0+)?", str(value).strip())
        if match:
            return int(match[1])
    return None


def check_kind(row, kind):
    if not isinstance(row, dict):
        raise ValueError("expected object for each record")
    if row.get("kind", kind) != kind:
        raise ValueError("record conflicts with --kind")


def callback_row(callback, sample, kind):
    check_kind(callback, kind)
    raw, normalized = callback["raw"], callback["normalized"]
    check_kind(raw, kind)
    check_kind(normalized, kind)
    fields = {k: sample[k] for k in (*DIMENSIONS, "generation") if k in sample}
    fields.update(raw)
    fields.update({k: v for k, v in callback.items() if k not in ("raw", "normalized")})
    fields.update(normalized)
    fields["record_type"] = "CALLBACK"
    if fields.get("source") == "KGI.USQuote.All.v1":
        fields.setdefault("market", "US")
    fields.setdefault("session_code", raw.get("trading_session"))
    fields.setdefault("observed_at", normalized.get("source_time") or raw.get("datetime"))
    fields.setdefault("source_time_raw", raw.get("datetime"))
    fields.setdefault("observation_reason", normalized.get("reason"))
    fields["total_volume"] = raw.get("total_volume", normalized.get("total_volume"))
    if type(normalized.get("session_connected")) is bool:
        fields.setdefault("transport_state", "CONNECTED" if normalized["session_connected"] else "DISCONNECTED")
    if sample.get("subscription_ok_event") is True:
        fields.setdefault("subscription_state", "OK_EVENT_OBSERVED_IN_SAMPLE")
    fields.setdefault("as_of", sample.get("ended_at"))
    # Normalized callbacks may themselves contain null trade qualification fields.
    for key in SNAPSHOTS:
        fields.pop(key, None)
    return fields


def decode(document, kind):
    """Adapt existing receipts without invoking capture, runtime or qualification code."""
    if isinstance(document, list):
        return {}, document
    check_kind(document, kind)
    sample = document.get("sample", document)
    if isinstance(sample, dict) and "callbacks" in sample:
        check_kind(sample, kind)
        metadata = {k: sample.get(k, UNKNOWN) for k in (
            "started_at", "ended_at", "callback_count", "same_session", "snapshot_ns",
            "source", "symbol", "generation", "subscription_ok_event", "handshake_observed")}
        if not isinstance(sample["callbacks"], list):
            raise ValueError("expected callbacks array")
        count = sample.get("callback_count")
        metadata["callback_count_matches"] = (len(sample["callbacks"]) == count
                                              if type(count) is int and count >= 0 else UNKNOWN)
        metadata["stored_callbacks"] = len(sample["callbacks"])
        return metadata, (callback_row(row, sample, kind) for row in sample["callbacks"])
    if "records" in document:
        if not isinstance(document["records"], list):
            raise ValueError("expected records array")
        return {}, document["records"]
    return {}, [document]


def unwrap(row, kind):
    """Follow only named receipt envelopes. Never recursively mine unrelated data."""
    check_kind(row, kind)
    envelope = False
    for key in ("result", "diagnostics", "quote_diagnostics", "price_source", "price_evidence", "quote", "event"):
        if key not in row:
            continue
        inner = row[key]
        if key == "event" and not isinstance(inner, dict):
            continue
        check_kind(inner, kind)
        row = {**row, **inner}
        del row[key]
        if key in ("price_source", "price_evidence", "quote_diagnostics", "quote"):
            envelope = True
    if not envelope and "raw" in row and "normalized" in row:
        row = callback_row(row, {}, kind)
    return row, envelope or any(k in row for k in SNAPSHOTS)


def has_event(row):
    return (label(row.get("record_type")).upper() in ("CALLBACK", "EVENT", "TRADE")
            or any(label(row.get(k)) != UNKNOWN for k in
                   ("event_id", "received_at", "observed_at", "source_time_raw")))


def state_label(row, name):
    value = row.get(name, row.get("quote_transport" if name == "transport" else "subscription_state"))
    if isinstance(value, dict):
        value = value.get("state")
    if value is None and name == "transport":
        value = row.get("transport_state", row.get("quote_state"))
    return label(value)


def expand(row, kind, envelope):
    if not envelope:
        if not row.keys() & {"symbol", "observed_at", "source_time_raw", "received_at", "event_id"}:
            raise ValueError("unrecognized quote record")
        yield row
        return
    for key in SNAPSHOTS:
        trade = row.get(key)
        if trade is None:
            continue
        check_kind(trade, kind)
        # A historical trade can predate the surrounding snapshot's current epoch.
        evidence = dict(trade, record_type=key.upper())
        for field in ("market", "source"):
            evidence.setdefault(field, row.get(field))
        if label(evidence.get("symbol")) == UNKNOWN:
            evidence["symbol"] = evidence.get("source_symbol") or row.get("symbol")
        if key == "last_rejected_time":
            evidence.setdefault("observation_reason", trade.get("direction"))
        if lot(trade) == UNKNOWN:
            evidence["quote_lot"] = lot(row)
        if key == "qualified_trade":
            for field in ("session_generation", "generation", "quote_epoch", "trade_date", "session", "session_code"):
                if field in row and not (field == "session_generation" and "generation" in trade):
                    evidence.setdefault(field, row[field])
        evidence["as_of"] = snapshot_at(row)
        yield evidence


def snapshot_at(row):
    return row.get("at", row.get("as_of", row.get("observed_at", UNKNOWN)))


def stamp(value):
    """Preserve precision as encoded. Reject naive clocks and sub-microsecond truncation."""
    if value is None or value == UNKNOWN:
        return None, UNKNOWN, "MISSING"
    if not isinstance(value, str):
        return None, UNKNOWN, "INVALID"
    compact = re.fullmatch(r"\d{14}", value)
    match = re.fullmatch(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.(\d+))?(?:Z|[+-]\d\d:\d\d)?", value)
    if not compact and not match:
        return None, UNKNOWN, "INVALID"
    digits = len(match[1] or "") if match else 0
    precision = f"FRACTION_{digits}" if digits else "SECOND"
    if digits > 6:
        return None, precision, "UNSUPPORTED_PRECISION"
    try:
        if match and value[-6:-5] in ("+", "-") and (int(value[-5:-3]) > 23 or int(value[-2:]) > 59):
            return None, precision, "INVALID"
        dt = (datetime.strptime(value, "%Y%m%d%H%M%S") if compact
              else datetime.fromisoformat(value.replace("Z", "+00:00")))
        if dt.tzinfo is None:
            return None, precision, "TIMEZONE_UNKNOWN"
        return dt.astimezone(timezone.utc), precision, "OK"
    except (ValueError, OverflowError):
        return None, UNKNOWN, "INVALID"


def distribution(values):
    ordered = sorted(values)
    n = len(ordered)
    result = {"n": n, "min": ordered[0] if n else UNKNOWN, "max": ordered[-1] if n else UNKNOWN}
    for percentile, minimum in ((50, 1), (95, 20), (99, 100)):
        result[f"p{percentile}"] = ordered[(percentile * n - 1) // 100] if n >= minimum else UNKNOWN
    return result


def age_us(reference, instant):
    if instant is None or reference is None:
        return UNKNOWN
    return (reference - instant) // timedelta(microseconds=1)


def nonnegative(value):
    return type(value) is int and value >= 0


def evidence(index, row):
    detail = {"row": index, **{k: row[k] for k in (
        "event_id", "source_symbol", "source_time_raw", "observed_at", "received_at", "as_of",
        "time_basis", "source_precision", "age_seconds", "total_volume", "volume", "price", "close",
        "delay_time", "simtrade", "suspend", "trade_progress", "observation_reason", "initial_decision",
        "revalidation", "time_qualification", "final_disposition", "queue_depth", "queue_dropped_delta",
        "queue_stats_enabled", "queue_overflow_delta", "transport_state", "subscription_state",
        "trade_activity", "cumulative_progress", "best_bid_price", "best_bid_volume",
        "best_ask_price", "best_ask_volume") if k in row}}
    if isinstance(row.get("total_volume"), RecordedFloat):
        detail["total_volume_token"] = row["total_volume"].token
    return detail


class Group:
    """Fold in file order. Only exact quantile samples and ID lookup grow per event."""
    def __init__(self, key, gap_us, limit):
        self.dimensions = dict(zip(DIMENSIONS, key))
        self.snapshot = self.dimensions["record_type"].lower() in SNAPSHOT_TYPES
        self.gap_us, self.limit = gap_us, limit
        self.quality = defaultdict(Counter)
        self.times = {}
        self.metrics = {"receipt_minus_source_us": [], "source_interval_us": [], "receipt_interval_us": []}
        self.flags = defaultdict(list)
        self.counts = Counter()
        self.paths = Counter()
        self.previous = {}
        self.seen = {}
        self.offsets, self.samples = [], []
        self.unzoned = []
        self.rows = self.id_rows = self.measured = self.overflows = 0
        self.drop_rows = self.drops = self.depth_rows = self.max_depth = 0
        self.latest_event = self.latest_trade = self.reference = None
        self.event_rows = 0
        self.transport, self.subscription = Counter(), Counter()

    def flag(self, name, detail):
        self.counts[name] += 1
        if len(self.flags[name]) < self.limit:
            self.flags[name].append(detail)

    def add(self, index, row, as_of):
        if not self.rows:
            self.first = index
        self.rows += 1
        if not self.snapshot and has_event(row):
            self.event_rows += 1
        self.last = evidence(index, row)
        if len(self.samples) < self.limit:
            self.samples.append(self.last)
        self.transport[state_label(row, "transport")] += 1
        self.subscription[state_label(row, "subscription")] += 1
        quality, previous = self.quality, self.previous
        path = (label(row.get("initial_decision")), label(row.get("revalidation", row.get("time_qualification"))),
                label(row.get("final_disposition")))
        self.paths[path] += 1
        quality["observation_reason"][label(row.get("observation_reason"))] += 1
        quality["declared_source_precision"][label(row.get("source_precision"))] += 1
        source = row.get("observed_at") or row.get("source_time_raw")
        current = {}
        for name, value in (("source", source), ("receipt", row.get("received_at"))):
            instant, precision, status = stamp(value)
            if name == "source" and row.get("time_basis") == "LOCAL_CALLBACK_RECEIPT":
                instant, status = None, "RECEIPT_FALLBACK"
            if name == "source" and status == "TIMEZONE_UNKNOWN":
                self.unzoned = [self.unzoned[0] if self.unzoned else value, value]
            quality[name + "_time"][status] += 1
            quality[name + "_format"][precision] += 1
            current[name] = instant
            if instant is None:
                continue
            low, high = self.times.get(name, (instant, instant))
            self.times[name] = min(low, instant), max(high, instant)
            if not self.snapshot and previous.get(name) is not None:
                delta = age_us(instant, previous[name])
                self.metrics[name + "_interval_us"].append(delta)
                if delta < 0 or (name == "receipt" and delta >= self.gap_us):
                    reason = name + "_regression" if delta < 0 else "receipt_gap"
                    self.flag(reason, {"from": previous["index"], "to": index, "us": delta})
                elif delta == 0:
                    quality[name + "_equal_adjacent"]["count"] += 1
        if current["source"] and current["receipt"]:
            delta = age_us(current["receipt"], current["source"])
            self.metrics["receipt_minus_source_us"].append(delta)
            if len(self.offsets) < self.limit:
                self.offsets.append({"row": index, "us": delta})
        self.reference = as_of or stamp(row.get("as_of"))[0]
        if not self.snapshot and current["receipt"]:
            self.latest_event = max(self.latest_event or current["receipt"], current["receipt"])
        if (self.dimensions["record_type"].upper() in ("QUALIFIED_TRADE", "LAST_QUALIFIED_TRADE", "TRADE")
                or (not self.snapshot and row.get("trade_progress") is True)) and current["source"]:
            self.latest_trade = max(self.latest_trade or current["source"], current["source"])
        event = label(row.get("event_id"))
        if event != UNKNOWN:
            self.id_rows += 1
            if event in self.seen:
                self.flag("repeated_event_id", {"first": self.seen[event], "row": index})
            self.seen.setdefault(event, index)
        value = row.get("total_volume")
        current["volume"] = volume_value(value)
        status = "MISSING" if value is None else "INVALID" if current["volume"] is None else "VALID"
        quality["total_volume"][status] += 1
        if current["volume"] is not None and previous.get("volume") is not None:
            change = current["volume"] - previous["volume"]
            quality["volume_change"]["UP" if change > 0 else "EQUAL" if change == 0 else "DOWN"] += 1
        else:
            quality["volume_change"][UNKNOWN] += 1
        self.previous = dict(current, index=index)
        count = row.get("queue_overflow_delta")
        enabled = row.get("queue_stats_enabled")
        if not self.snapshot and enabled is True and nonnegative(count):
            self.measured += 1
            self.overflows += count
            quality["queue_stats"]["MEASURED"] += 1
        else:
            quality["queue_stats"]["DISABLED" if enabled is False else UNKNOWN] += 1
        if not self.snapshot and enabled is True and nonnegative(row.get("queue_depth")):
            self.depth_rows += 1
            self.max_depth = max(self.max_depth, row["queue_depth"])
        if not self.snapshot and enabled is True and nonnegative(row.get("queue_dropped_delta")):
            self.drop_rows += 1
            self.drops += row["queue_dropped_delta"]
            if row["queue_dropped_delta"]:
                self.flag("queue_drop", {"row": index, "count": row["queue_dropped_delta"]})

    def result(self):
        state = {
            "transport": dict(self.transport), "subscription": dict(self.subscription),
            "events": "OBSERVED" if self.event_rows else UNKNOWN, "event_rows": self.event_rows,
            "integrity": "CONFIRMED_GAP" if self.drops else UNKNOWN,
            "gap_evidence": ["QUEUE_DROPPED_DELTA"] if self.drops else [],
            "as_of": self.reference.isoformat() if self.reference else UNKNOWN,
            "last_event_age_us": age_us(self.reference, self.latest_event),
            "last_trade_age_us": age_us(self.reference, self.latest_trade),
            "clock": {"source": self.quality["source_time"], "receipt": self.quality["receipt_time"],
                      "alignment": UNKNOWN},
            "queue": {"depth_rows": self.depth_rows, "peak_depth": self.max_depth if self.depth_rows else UNKNOWN,
                      "drop_rows": self.drop_rows, "observed_drops": self.drops if self.drop_rows else UNKNOWN,
                      "total_drops": self.drops if self.drop_rows == self.rows else UNKNOWN},
        }
        return {
            "key": self.dimensions, "rows": self.rows, "diagnostic": state,
            "interval_basis": "NOT_EVENT_STREAM" if self.snapshot else "ADJACENT_INPUT_ROWS_IN_GROUP",
            "row_range": [self.first, self.last["row"]],
            "utc_range": {name: [t.isoformat() for t in self.times[name]] if name in self.times else UNKNOWN
                          for name in ("source", "receipt")},
            "unzoned_source_first_last": self.unzoned or UNKNOWN,
            "quality": dict(self.quality),
            "paths": [dict(zip(STAGES, path), count=count) for path, count in self.paths.items()],
            "statistics": {k: distribution(v) for k, v in self.metrics.items()},
            "signed_differences": self.offsets, "observations": dict(self.flags),
            "observation_counts": dict(self.counts), "evidence": self.samples, "last_evidence": self.last,
            "event_id_rows": self.id_rows,
            "repeated_id_count": self.id_rows - len(self.seen) if self.id_rows == self.rows else UNKNOWN,
            "queue": {"measured_rows": self.measured, "observed_overflows": self.overflows if self.measured else UNKNOWN,
                      "total_overflows": self.overflows if self.measured == self.rows else UNKNOWN},
        }


def documents(stream, name, digest, costs):
    lines = name.lower().endswith(".jsonl")
    line = 0
    while True:
        start = perf_counter_ns()
        data = stream.readline() if lines else stream.read()
        costs["read_ns"] += perf_counter_ns() - start
        if lines and not data:
            return
        start = perf_counter_ns()
        digest.update(data)
        line += 1
        try:
            text = data.decode("utf-8-sig" if line == 1 else "utf-8")
            document = None if lines and not text.strip() else json.loads(text, parse_float=RecordedFloat)
        except ValueError as exc:
            raise ValueError(f"{name}:{line}: {exc}") from exc
        costs["parse_hash_ns"] += perf_counter_ns() - start
        if not lines or text.strip():
            yield document
        if not lines:
            return


def analyze_streams(streams, *, kind, gap_us=5_000_000, limit=100, as_of=None, costs=None, progress=False):
    if kind not in ("synthetic", "saved") or gap_us <= 0 or limit < 1:
        raise ValueError("invalid kind, gap or detail limit")
    reference = stamp(as_of)[0]
    if as_of is not None and not reference:
        raise ValueError("--as-of must have an explicit timezone and at most six fractional digits")
    if costs is None:
        costs = Counter()
    groups, snapshots, segments = {}, [], []
    index = snapshot_count = 0
    gaps = set()
    for name, stream in streams:
        digest = hashlib.sha256()
        first, captures = index + 1, []
        for document in documents(stream, name, digest, costs):
            start = perf_counter_ns()
            metadata, records = decode(document, kind)
            if metadata:
                captures.append(metadata)
                if metadata["callback_count_matches"] is False and metadata["callback_count"] > metadata["stored_callbacks"]:
                    gaps.add("DECLARED_CALLBACKS_MISSING_FROM_CAPTURE")
            for record in records:
                index += 1
                row, envelope = unwrap(record, kind)
                snapshot = envelope or label(row.get("record_type")).lower() in SNAPSHOT_TYPES
                if snapshot:
                    snapshot_count += 1
                if snapshot and len(snapshots) < limit:
                    historical = row.get("last_qualified_trade") or {}
                    snapshots.append({"row": index, "at": snapshot_at(row),
                                      "transport": state_label(row, "transport"),
                                      "subscription": state_label(row, "subscription"),
                                      "current_stream_trade_seen": row.get("current_stream_trade_seen", UNKNOWN),
                                      "quote_epoch": row.get("quote_epoch", UNKNOWN),
                                      "last_qualified_trade_age_seconds": historical.get("age_seconds", UNKNOWN),
                                      "rejections": row.get("rejections", UNKNOWN),
                                      "qualified_within_5s": row.get("qualified_within_5s", UNKNOWN)})
                for item in expand(row, kind, envelope):
                    fields = dict(item, lot=lot(item), symbol=item.get("symbol") or item.get("source_symbol"),
                                  record_type=item.get("record_type", "EVENT"),
                                  session_generation=item.get("session_generation", item.get("generation")))
                    key = tuple(label(fields.get(k)) for k in DIMENSIONS)
                    if key not in groups:
                        groups[key] = Group(key, gap_us, limit)
                    groups[key].add(index, item, reference)
            costs["adapt_stats_ns"] += perf_counter_ns() - start
        segment = {"file": name, "sha256": digest.hexdigest(), "records": index - first + 1,
                   "row_range": [first, index] if index >= first else [], "captures": captures}
        segments.append(segment)
        if progress:
            print(json.dumps({"segment": len(segments), "records": index, "sha256": segment["sha256"]}),
                  file=sys.stderr, flush=True)
    if not segments:
        raise ValueError("expected at least one input")
    start = perf_counter_ns()
    output = [group.result() for group in groups.values()]
    events = sum(group.event_rows for group in groups.values())
    if any(group.drops for group in groups.values()):
        gaps.add("QUEUE_DROPPED_DELTA")
    empty_window = all(s["captures"] and all(c["callback_count_matches"] is True and c["callback_count"] == 0
                                           for c in s["captures"]) for s in segments)
    single = len(segments) == 1
    identity = segments[0]["sha256"] if single else hashlib.sha256(
        b"".join(bytes.fromhex(s["sha256"]) for s in segments)).hexdigest()
    report = {
        "schema": "omi.offline-quote-quality.v1",
        "input": {"file": segments[0]["file"] if single else "SEGMENTS", "sha256": identity, "kind": kind,
                  "records": index, "segments": segments, "snapshot_count": snapshot_count,
                  "capture": segments[0]["captures"][0] if single and len(segments[0]["captures"]) == 1 else {},
                  "snapshots": snapshots},
        "diagnostic": {"schema": "omi.offline-quote-diagnostic.v1", "event_rows": events,
                       "events": "OBSERVED" if events else "NO_EVENTS" if empty_window and not index else UNKNOWN,
                       "integrity": "CONFIRMED_GAP" if gaps else UNKNOWN, "gap_evidence": sorted(gaps)},
        "detail_limit": limit, "receipt_gap_threshold_us": gap_us,
        "inference": {"clock_alignment": UNKNOWN, "network_latency": UNKNOWN,
                      "lost_events": UNKNOWN, "loss_rate": UNKNOWN, "gap_cause": UNKNOWN},
        "groups": output,
    }
    costs["adapt_stats_ns"] += perf_counter_ns() - start
    costs["offline_analysis_ns"] = costs["parse_hash_ns"] + costs["adapt_stats_ns"]
    return report


def analyze(data: bytes, name: str, **options):
    return analyze_streams([(name, BytesIO(data))], **options)


def file_streams(paths):
    for path in paths:
        if not path.is_file():
            raise ValueError(f"expected local file: {path}")
        with path.open("rb") as stream:
            yield path.name, stream


def peak_bytes():
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD),
                        ("peak", ctypes.c_size_t), ("other", ctypes.c_size_t * 7)]

        info = Counters()
        info.cb = ctypes.sizeof(info)
        handle = wintypes.HANDLE(-1)  # Current process pseudo-handle.
        if ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(info), info.cb):
            return info.peak
        return UNKNOWN
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024)


def publish(path, payload):
    # Publish only a complete file. Hard-link creation fails if the destination exists.
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        staging = Path(folder) / "report.json"
        staging.write_text(payload, encoding="utf-8", newline="\n")
        os.link(staging, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, nargs="+", help="Local files in recording order")
    parser.add_argument("--kind", required=True, choices=("saved", "synthetic"))
    parser.add_argument("--gap-us", type=int, default=5_000_000)
    parser.add_argument("--as-of", help="Explicit age reference, ISO 8601 with timezone")
    parser.add_argument("--detail-limit", type=int, default=100)
    parser.add_argument("--progress", action="store_true", help="Emit per-segment receipts on stderr")
    parser.add_argument("--output", type=Path, help="New JSON file (default stdout)")
    args = parser.parse_args()
    for path in [*args.input, args.output]:
        if path and str(path).startswith(("\\", "//")):
            parser.error("local files only")
    try:
        costs = Counter()
        start = perf_counter_ns()
        report = analyze_streams(file_streams(args.input), kind=args.kind, gap_us=args.gap_us, costs=costs,
                                 limit=args.detail_limit, as_of=args.as_of, progress=args.progress)
        output_start = perf_counter_ns()
        payload = json.dumps(report, indent=2, allow_nan=False) + "\n"
        if args.output:
            publish(args.output, payload)
        else:
            sys.stdout.write(payload)
        end = perf_counter_ns()
        print(json.dumps({**costs, "output_ns": end - output_start, "elapsed_ns": end - start,
                          "peak_process_bytes": peak_bytes(), "records": report["input"]["records"],
                          "sha256": report["input"]["sha256"]}), file=sys.stderr)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
