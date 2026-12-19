"""Resolve the shared package when Backend starts with only backend/ on its import path."""
from pathlib import Path

__path__ = [str(Path(__file__).resolve().parents[2] / "market_sessions")]
