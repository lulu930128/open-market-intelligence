"""Explicit first publication or catch-up of registered cold data."""

import argparse
from datetime import datetime, timezone
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.config import settings
from app.db.market_history import prepare_owned_history_reader
from app.jobs.cold_roll import run

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publication", required=True)
    args = parser.parse_args()
    if (
        not settings.postgres_publication_id
        or str(settings.postgres_publication_id) != args.publication
    ):
        raise ValueError("Unexpected database")
    prepare_owned_history_reader()
    results = run(datetime.now(timezone.utc))
    for name, entry in results.items():
        print(name, entry["status"], entry["changed"])
