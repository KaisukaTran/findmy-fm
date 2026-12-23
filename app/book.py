"""Which paper/live BOOK is running now, and since when.

A "book" is one measurement run: it starts from the starting capital with no position. A book
reset deletes fills, sessions and orders but keeps ``equity_snapshots`` (and possibly the audit
log), so every reader of the history has to know where the current book begins or it mixes two
experiments. ``current_book`` answers that; ``mark_book_start`` records it explicitly as an audit
row (actor ``book``, action ``start``) together with the settings the book started under.

Reporting only: nothing in trading reads this module, and the circuit breaker keeps its own
first-fill rule (``equity_history.mtm_drawdown``).
"""

from __future__ import annotations

import json
import logging
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app import audit, runtime
from app.clock import utcnow
from app.config import settings
from app.models import AuditLog, EquitySnapshot, Fill

logger = logging.getLogger(__name__)

ACTOR, ACTION = "book", "start"
_FLAT_USD = 0.01                       # below this a snapshot counts as "no position, no P&L"
# Never copied into the audit row / scoreboard: a heartbeat URL usually embeds a private token.
_CONFIG_EXCLUDE = frozenset({"heartbeat_url"})


class BookAlreadyMarked(RuntimeError):
    """The current book already has a ``book/start`` row (pass ``force=True`` to add another)."""


def hour_floor(dt: datetime) -> datetime:
    return dt.replace(minute=0, second=0, microsecond=0)


def effective_config(db: Session) -> dict:
    """The KSS runtime settings in force in this process, without anything secret-like."""
    return {k: v for k, v in runtime.kss_settings(db).items() if k not in _CONFIG_EXCLUDE}


def _latest_marker(db: Session) -> dict | None:
    """Newest readable ``book/start`` row as ``{"start", "account_equity", "config", "git_sha"}``."""
    rows = (
        db.query(AuditLog)
        .filter(AuditLog.actor == ACTOR, AuditLog.action == ACTION)
        .order_by(AuditLog.id.desc())
    )
    for row in rows:
        try:
            d = json.loads(row.detail or "{}")
            start = datetime.fromisoformat(d["start_at"])
        except (ValueError, TypeError, KeyError):
            logger.warning("unreadable book/start audit row %s ignored", row.id)
            continue
        return {"start": start, "account_equity": d.get("account_equity"),
                "config": d.get("config") or {}, "git_sha": d.get("git_sha")}
    return None


def _marker_is_stale(db: Session, start: datetime, first_fill: datetime | None) -> bool:
    """True when the marker belongs to an EARLIER book whose fills were deleted by a reset.

    Between a book's start and its first fill the account is flat by definition. A snapshot in
    that span that holds a position or carries realized P&L is therefore proof that some other
    book traded after the marker. The hour just before the first fill proves nothing: its live row
    is written a few minutes late and may already contain that fill."""
    lo = hour_floor(start)
    if first_fill is not None and first_fill < start:
        return False
    q = db.query(EquitySnapshot.id).filter(
        EquitySnapshot.ts >= lo,
        or_(EquitySnapshot.cost_basis > _FLAT_USD, func.abs(EquitySnapshot.realized_cum) > _FLAT_USD),
    )
    if first_fill is not None:
        q = q.filter(EquitySnapshot.ts < hour_floor(first_fill) - timedelta(hours=1))
    return q.first() is not None


def current_book(db: Session) -> dict:
    """``{"start", "source", "marker"}`` of the book running now.

    ``source`` is ``"marker"`` (a valid ``book/start`` row), ``"first_fill"`` (no usable row: the
    rule the breaker's ``mtm_drawdown`` uses) or None (nothing recorded and nothing traded)."""
    first_fill = db.query(func.min(Fill.executed_at)).scalar()
    marker = _latest_marker(db)
    if marker is not None and not _marker_is_stale(db, marker["start"], first_fill):
        return {"start": marker["start"], "source": "marker", "marker": marker}
    return {"start": first_fill, "source": "first_fill" if first_fill else None, "marker": None}


def snapshot_floor(db: Session) -> datetime | None:
    """First ``equity_snapshots.ts`` belonging to the current book; None = no known start."""
    start = current_book(db)["start"]
    return hour_floor(start) if start is not None else None


def _git_sha() -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parent,
            capture_output=True, text=True, timeout=5, check=True,
        )
        return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def mark_book_start(db: Session, at: datetime | None = None, force: bool = False) -> dict:
    """Write the ``book/start`` audit row and return its payload. Writes nothing else.

    ``at`` (default now) may be timezone-aware; naive means UTC. Raises ``BookAlreadyMarked`` when
    the current book has a row already, ``ValueError`` for a start in the future, after the
    book's first fill (which would hide real trades) or before the end of an earlier book. ``force`` overrides all but the future."""
    now = utcnow()
    start = at or now
    if start.tzinfo is not None:
        start = start.astimezone(timezone.utc).replace(tzinfo=None)
    if start > now:
        raise ValueError(f"start {start.isoformat()} UTC is in the future")
    if not force:
        book = current_book(db)
        if book["source"] == "marker":
            raise BookAlreadyMarked(
                f"this book is already marked as started at {book['start'].isoformat()} UTC")
        if book["start"] is not None and book["start"] < start:
            raise ValueError(
                f"the first fill ({book['start'].isoformat()} UTC) is before the requested start "
                f"({start.isoformat()} UTC)")
        if _marker_is_stale(db, start, book["start"]):
            raise ValueError(
                f"equity snapshots after {start.isoformat()} UTC still show an earlier book "
                "trading; use a later start")
    payload = {
        "start_at": start.isoformat(),
        "account_equity": settings.account_equity,
        "config": effective_config(db),
        "git_sha": _git_sha(),
    }
    audit.log(db, ACTOR, ACTION, **payload)
    db.commit()
    return payload
