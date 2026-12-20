"""Read-only research diagnostic. Run with the repository Python and -B."""
import argparse
from datetime import date
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from sqlalchemy.orm import Session
from app.db.session import engine
from app.research.swing_replay import replay


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("market", choices=["TW", "US"])
    parser.add_argument("basis", type=date.fromisoformat)
    parser.add_argument("--count", type=int, default=25)
    parser.add_argument("--top", type=int, default=10)
    args = parser.parse_args()
    if not 3 <= args.count <= 126 or not 1 <= args.top <= 500:
        parser.error("expected 3..126 sessions and 1..500 top ranks")
    if engine.dialect.name != "postgresql":
        parser.error("verified PostgreSQL publication required")
    with engine.connect() as conn:
        conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.exec_driver_sql("SET LOCAL statement_timeout='30s'")
        with Session(bind=conn, autoflush=False) as db:
            print(json.dumps(replay(db, **vars(args))))


if __name__ == "__main__":
    main()
