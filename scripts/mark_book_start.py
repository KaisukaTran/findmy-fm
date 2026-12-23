"""Record when the current book (measurement run) started: one ``book/start`` audit row.

Run it as the last step of a book reset, or later with ``--at`` for a book already running:

    python scripts/mark_book_start.py
    python scripts/mark_book_start.py --at 2026-12-24T00:00:00+07:00

Uses DATABASE_URL like the app does. Safe to run while the app is up: it inserts one audit row and
touches no order, session, fill or setting. Refuses a second row for the same book unless --force.
A time without an offset is read as UTC. See docs/scoreboard.md.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--at", type=datetime.fromisoformat, default=None,
                    help="ISO start time (no offset = UTC); default: now")
    ap.add_argument("--force", action="store_true",
                    help="write even if this book already has a row or already traded before --at")
    args = ap.parse_args(argv)

    from app import book, runtime, timefmt
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        runtime.sync_from_db(db)            # the persisted knobs, as the running app sees them
        payload = book.mark_book_start(db, at=args.at, force=args.force)
    except (book.BookAlreadyMarked, ValueError) as exc:
        print(f"Not written: {exc}", file=sys.stderr)
        return 1
    finally:
        db.close()
    print(f"book/start written: {payload['start_at']} UTC "
          f"({timefmt.local_dt(payload['start_at'])} local) · "
          f"account_equity ${payload['account_equity']:,.2f} · "
          f"{len(payload['config'])} settings · git {payload['git_sha'] or 'unknown'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
