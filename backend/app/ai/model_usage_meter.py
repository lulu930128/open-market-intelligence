"""Content-free producer for local processes. Vendor unchanged, independent of Hub uptime."""
import contextlib
import json
import logging
import math
import os
from pathlib import Path
import re
import tempfile
import time
import uuid

METRICS = ("input_tokens", "output_tokens", "cached_tokens", "reasoning_tokens", "elapsed_ms",
           "first_text_ms", "eval_ns", "load_ns", "audio_ms", "estimated_usd")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:+-]{0,119}\Z")
STATES = {"completed", "failed", "cancelled", "interrupted", "unknown", "truncated",
          "tool_requested", "rejected", "incomplete", "unsupported", "running"}


def home():
    return Path(os.environ.get("MODEL_USAGE_HOME") or Path(os.environ["LOCALAPPDATA"]) / "ModelUsageHub")


def label(value, default="unknown"):
    return value if isinstance(value, str) and LABEL.fullmatch(value) else default


def measurement(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def spool(event):
    """Atomic handoff. Never contact a server on the inference path."""
    try:
        directory = home() / "inbox"
        directory.mkdir(parents=True, exist_ok=True)
        safe = {k: event[k] for k in ("id", "at", "platform", "provider", "model", "kind", "status")}
        for k in ("platform", "provider", "model", "kind"):
            safe[k] = label(safe[k])
        safe["status"] = safe["status"] if safe["status"] in STATES else "unknown"
        safe.update({k: measurement(event[k]) for k in METRICS if k in event})
        if event.get("retry") is not None:
            safe["retry"] = event["retry"]
        target = directory / (uuid.UUID(safe["id"]).hex + ("-0.json" if safe["status"] == "running" else "-1.json"))
        with tempfile.NamedTemporaryFile(dir=directory, suffix=".part", delete=False, mode="w", encoding="utf8") as f:
            json.dump(safe, f, allow_nan=False)
        os.replace(f.name, target)
    except Exception:
        logging.getLogger(__name__).warning("Model usage spool unavailable")


def start(platform, provider, model, kind="text", retry=None):
    event = dict(id=str(uuid.uuid4()), at=int(time.time()), platform=platform, provider=provider,
                 model=model, kind=kind, status="running", retry=retry)
    spool(event)
    return event


@contextlib.contextmanager
def attempt(platform, provider, model, kind="text", retry=None):
    event = start(platform, provider, model, kind, retry)
    clock = time.monotonic()
    try:
        yield event
    except BaseException as exc:
        event["status"] = "interrupted" if isinstance(exc, (KeyboardInterrupt, GeneratorExit)) else "failed"
        raise
    finally:
        if event["status"] == "running":
            event["status"] = "unknown"
        event["elapsed_ms"] = round((time.monotonic() - clock) * 1000, 2)
        spool(event)


def response_metrics(event, data):
    if not isinstance(data, dict):
        return
    if event["provider"] == "ollama":
        event.update(input_tokens=data.get("prompt_eval_count"), output_tokens=data.get("eval_count"),
                     load_ns=data.get("load_duration"), eval_ns=data.get("eval_duration"))
        event["status"] = ("failed" if data.get("error") else "truncated" if data.get("done_reason") == "length"
                           else "completed" if data.get("done") is True else "unknown")
    else:
        usage = data.get("usage") or {}
        if isinstance(usage, dict):
            event.update(input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"))
            for group, name in (("input_tokens_details", "cached_tokens"), ("output_tokens_details", "reasoning_tokens")):
                details = usage.get(group)
                if isinstance(details, dict):
                    event[name] = details.get(name)
        event["status"] = data.get("status") if data.get("status") in ("completed", "failed", "incomplete") else "unknown"
