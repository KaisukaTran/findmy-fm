"""Honest scoreboard: is the current book making money, compared with doing nothing?

``build`` is a pure read over fills, sessions, hourly equity snapshots, the audit log and the
runtime state. Nothing in trading reads it and it writes nothing. Two rules shape every number:

* **Unknown is None, never 0.** A held coin with no price makes NAV unknowable, so every figure
  resting on NAV is None ("—" on screen) and the coin is named.
* **No hindsight.** Benchmarks only use prices known at the time: BTC from the book's first hour,
  each coin at the price its own session opened at.

What each number means: docs/scoreboard.md.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app import book, portfolio, risk, runtime
from app import equity_history as eh
from app.clock import utcnow
from app.config import settings
from app.models import SESSION_ACTIVE, AuditLog, EquitySnapshot, Fill, KssSession

logger = logging.getLogger(__name__)

AGE_BUCKETS = (30, 60, 90)             # days; a session counts when it is OLDER than the bound
_SESSION_REF = re.compile(r"^pyramid:(\d+):")
_BREAKER_ACTIONS = ("freeze", "rearm", "reset")
_LATE_BTC_BASE = timedelta(hours=3)


def _days(delta: timedelta) -> float:
    return delta.total_seconds() / 86400.0


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def fmt_duration(days: float | None) -> str:
    """``12.3 ngày``, hours below one day, minutes below one hour. Empty when unknown."""
    if days is None:
        return ""
    if days >= 1 or days == 0:
        return f"{days:.1f} ngày" if days else "0 ngày"
    return f"{days * 24:.1f} giờ" if days * 24 >= 1 else f"{days * 1440:.0f} phút"


# --- breaker ---------------------------------------------------------------


def breaker_view(db: Session, now: datetime | None = None) -> dict:
    """Frozen now? why, since when, and the total time frozen since the current book started.

    Past freezes come from the audit rows ``circuit`` freeze/rearm/reset. The runtime state decides
    whether it is frozen NOW and covers a freeze with no row (a Telegram ``/freeze`` made before
    those were audited).
    A logged freeze whose end was never logged (state cleared outside the app) is counted in
    ``unknown_freezes`` instead of being given an invented length."""
    now = now or utcnow()
    start = book.current_book(db)["start"]
    frozen = runtime.is_frozen(db)
    try:
        frozen_at = datetime.fromisoformat(runtime.get(db, runtime.KEY_FROZEN_AT) or "")
    except ValueError:
        frozen_at = None

    spans: list[tuple[datetime, datetime]] = []
    open_at: datetime | None = None
    unknown = 0
    rows = (
        db.query(AuditLog.action, AuditLog.created_at)
        .filter(AuditLog.actor == "circuit", AuditLog.action.in_(_BREAKER_ACTIONS))
        .order_by(AuditLog.id)
    )
    for action, at in rows:
        if action == "freeze":
            if open_at is not None and (start is None or open_at >= start):
                unknown += 1
            open_at = at
        elif open_at is not None:
            spans.append((open_at, at))
            open_at = None

    since: datetime | None = None
    if frozen:
        since = frozen_at
        # Pressing /freeze again while frozen re-stamps the runtime time; the logged freeze is the
        # real beginning. One logged before this book started is another book's, though.
        if open_at is not None and (since is None or (
                open_at <= since and (start is None or open_at >= start))):
            since = open_at
        if since is not None:
            spans.append((since, now))
    elif open_at is not None and (start is None or open_at >= start):
        unknown += 1

    lo = start or datetime.min
    total = sum(max(0.0, _days(min(b, now) - max(a, lo))) for a, b in spans)
    days = max(0.0, _days(now - since)) if since is not None else None
    return {
        "frozen": frozen,
        "reason": (runtime.get(db, runtime.KEY_FROZEN_REASON) or None) if frozen else None,
        "since": _iso(since),
        "days_frozen_now": days,
        "duration_text": fmt_duration(days),
        "total_frozen_days": total,
        "unknown_freezes": unknown,
    }


# --- pieces of the board ---------------------------------------------------


def _btc_hold(snaps: list[EquitySnapshot], capital: float, flows: list[tuple[datetime, float]],
              btc_now: float | None) -> dict:
    """Same dollars on the same dates, all in BTC: the starting capital at the book's first known
    BTC price, each later flow at the first price known after it. No trading fee is charged."""
    out = {"return_pct": None, "value": None, "base_price": None, "base_at": None, "price": None}
    priced = [(s.ts + eh.HOUR, float(s.btc_price)) for s in snaps if s.btc_price and s.btc_price > 0]
    if not priced:
        return out
    price = btc_now if btc_now and btc_now > 0 else priced[-1][1]
    units = capital / priced[0][1]
    for t, amount in flows:
        units += amount / next((p for at, p in priced if at >= t), price)
    contributed = capital + sum(a for _, a in flows)
    value = units * price
    out.update(value=value, base_price=priced[0][1], base_at=_iso(priced[0][0]), price=price,
               return_pct=(value / contributed - 1) * 100 if contributed > 0 else None)
    return out


def _session_entries(db: Session, start: datetime | None) -> list[tuple[str, float]]:
    """``(symbol, entry price)`` of every session that really bought since ``start``. A deleted
    session is still counted through its fills: dropping it would be hindsight."""
    q = db.query(Fill.source_ref, Fill.symbol, Fill.price).filter(
        Fill.side == "BUY", Fill.source_ref.like("pyramid:%"))
    if start is not None:
        q = q.filter(Fill.executed_at >= start)
    first: dict[int, tuple[str, float]] = {}
    for ref, symbol, price in q.order_by(Fill.executed_at, Fill.id):
        m = _SESSION_REF.match(ref)
        if m:
            first.setdefault(int(m.group(1)), (symbol, float(price)))
    entries = dict(db.query(KssSession.id, KssSession.entry_price).all())
    out = [(sym, float(entries.get(sid) or 0) or px) for sid, (sym, px) in first.items()]
    return [(sym, px) for sym, px in out if px > 0]


def _coin_hold(entries: list[tuple[str, float]], prices: dict[str, float]) -> dict:
    """One equal dollar amount into each session's coin at its entry price, held until now. One
    coin without a price makes the mean unknown: leaving it out would flatter the result."""
    missing = sorted({s for s, _ in entries if not prices.get(s) or prices[s] <= 0})
    ret = None
    if entries and not missing:
        ret = (sum(prices[s] / px for s, px in entries) / len(entries) - 1) * 100
    return {"return_pct": ret, "sessions": len(entries), "unpriced": missing}


def _open_sessions(db: Session, prices: dict[str, float], now: datetime) -> dict:
    """Capital and unrealized P&L locked in ACTIVE sessions, in total and beyond each age."""
    rows = []
    for s in db.query(KssSession).filter(KssSession.status == SESSION_ACTIVE):
        qty, cost = float(s.total_filled_qty or 0), float(s.total_cost or 0)
        price = prices.get(s.symbol) or 0
        upnl = 0.0 if qty <= 0 else (qty * price - cost if price > 0 else None)
        opened = s.started_at or s.created_at
        rows.append((_days(now - opened) if opened else 0.0, cost, upnl))

    def bucket(sel: list[tuple]) -> dict:
        known = all(u is not None for _, _, u in sel)
        return {"count": len(sel), "capital": sum(c for _, c, _ in sel),
                "unrealized": sum(u for _, _, u in sel) if known else None}

    return {**bucket(rows),
            "aged": [{"days": d, **bucket([r for r in rows if r[0] > d])} for d in AGE_BUCKETS]}


def _utilisation(snaps: list[EquitySnapshot], start: datetime, capital: float,
                 now: datetime) -> dict:
    """Time integral of the snapshots' cost basis and equity since the book start. A missing hour
    keeps the last known value."""
    if not snaps:
        return {"dollar_days": None, "avg_utilisation_pct": None}
    states = [(start, 0.0, capital)] + [
        (s.ts + eh.HOUR, float(s.cost_basis), float(s.equity)) for s in snaps]
    used = total = 0.0
    for i, (t, cost, equity) in enumerate(states):
        end = min(states[i + 1][0] if i + 1 < len(states) else now, now)
        dt = max(0.0, _days(end - t))
        used += cost * dt
        total += equity * dt
    return {"dollar_days": used, "avg_utilisation_pct": used / total * 100 if total > 0 else None}


def _missing_hours(snaps: list[EquitySnapshot], start: datetime, now: datetime) -> dict:
    """Finished hours since the book start that have no snapshot. The newest one is not due until
    the writer's lag has passed."""
    lo = eh.hour_floor(start)
    due = eh.hour_floor(now - timedelta(minutes=eh.LIVE_MAX_LAG_MIN))
    expected = max(0, int((due - lo) / eh.HOUR))
    have = len({s.ts for s in snaps if lo <= s.ts < due})
    return {"expected_hours": expected, "missing_hours": max(0, expected - have)}


def _fill_model() -> dict:
    if settings.live_trading:
        return {"key": "live", "text": "khớp thật trên sàn"}
    if settings.paper_fill_touch_1m:
        return {"key": "touch_1m", "text": "giả lập: LIMIT khớp khi nến 1 phút chạm giá"
                + (" và đi xuyên qua" if settings.paper_fill_needs_trade_through else "")}
    return {"key": "instant", "text": "giả lập: khớp theo giá hiện tại, không kiểm tra nến 1 phút"}


def _config_changes(then: dict, current: dict) -> list[dict]:
    return [{"key": k, "from": v, "to": current[k]} for k, v in sorted(then.items())
            if k in current and current[k] != v]


def _config_timeline(db: Session, start: datetime | None) -> list[dict]:
    """Every KSS setting change since the book started, oldest first. The value of a secret-bearing
    setting is never returned, whatever its row holds."""
    if start is None:
        return []
    rows = (
        db.query(AuditLog)
        .filter(AuditLog.action == "setting_changed", AuditLog.created_at >= start)
        .order_by(AuditLog.id)
    )
    out = []
    for r in rows:
        try:
            d = json.loads(r.detail or "{}")
        except ValueError:
            d = {}
        hidden = bool(d.get("redacted")) or r.entity in runtime.KSS_SECRET_FIELDS
        out.append({"at": _iso(r.created_at), "key": r.entity, "by": r.actor, "redacted": hidden,
                    "from": None if hidden else d.get("old"), "to": None if hidden else d.get("new")})
    return out


# --- the board -------------------------------------------------------------


def build(db: Session, now: datetime | None = None) -> dict:
    """The whole scoreboard as a JSON-able dict. Read-only. See the module docstring."""
    now = now or utcnow()
    bk = book.current_book(db)
    start, marker = bk["start"], bk["marker"]
    since = start or now
    notes: list[str] = []

    capital = eh.start_capital(db, start)
    flows = [(f[0], float(f[1])) for f in portfolio._capital_flows(db)
             if start is None or f[0] >= start]
    contributed = capital + sum(a for _, a in flows)

    # Fills of this book
    fills = db.query(Fill.side, Fill.realized_pnl, Fill.fee, Fill.source_ref).filter(
        Fill.executed_at >= since).all()
    realized = sum(float(f.realized_pnl or 0) for f in fills)
    fees = sum(float(f.fee or 0) for f in fills)
    sells = [float(f.realized_pnl or 0) for f in fills if f.side == "SELL"]
    wins, losses = sum(1 for p in sells if p > 0), sum(1 for p in sells if p < 0)
    deadline = [f for f in fills if (f.source_ref or "").endswith(":deadline")]

    # Prices: one read for the positions, one for everything else the board compares with.
    positions = portfolio.positions_view(db)
    unpriced = eh.unpriced_coins(positions)
    entries = _session_entries(db, start)
    wanted = {s for s, _ in entries} | {
        s for (s,) in db.query(KssSession.symbol).filter(KssSession.status == SESSION_ACTIVE)}
    prices: dict[str, float] = {}
    if start is not None:
        try:
            prices = portfolio.get_current_prices(sorted(wanted | {"BTC"})) or {}
        except Exception:  # noqa: BLE001 - no price is a state this board reports, not an error
            logger.exception("scoreboard: price fetch failed")
    # The positions' own prices win, so NAV and the session rows use one number per coin.
    prices = {**prices, **{p["symbol"]: p["current_price"] for p in positions
                           if (p["current_price"] or 0) > 0}}

    # NAV: the identity portfolio.summary_view uses, on the one position read above.
    nav = unrealized = pnl = ret = None
    if not unpriced:
        cost = sum(p["total_cost"] for p in positions)
        value = sum(p["market_value"] for p in positions)
        unrealized = value - cost
        all_realized = sum(float(r or 0) for (r,) in db.query(Fill.realized_pnl))
        nav = risk.capital_anchor(db) - cost + all_realized + value
        pnl = realized + unrealized
        ret = pnl / contributed * 100 if contributed > 0 else None

    snaps = eh._book_snapshots(db).all() if start is not None else []
    btc = _btc_hold(snaps, capital, flows, prices.get("BTC"))
    coins = _coin_hold(entries, prices)

    points = [(since, capital)] + (eh.adjusted_points(db, start) if start is not None else [])
    if nav is not None:
        points.append((now, nav - (contributed - capital)))
    dd = eh.max_drawdown_from(points) if snaps else None
    peak = max(v for _, v in points)
    current_dd = (peak - points[-1][1]) / peak * 100 if snaps and nav is not None and peak > 0 else None

    current_config = book.effective_config(db)
    changes = _config_changes(marker["config"], current_config) if marker else []
    timeline = _config_timeline(db, start)
    hours = _missing_hours(snaps, start, now) if start is not None else {
        "expected_hours": 0, "missing_hours": 0}
    breaker = breaker_view(db, now)

    # Anything that weakens the comparison is said out loud.
    if unpriced:
        notes.append("Không có giá cho coin đang giữ: " + ", ".join(unpriced)
                     + " — mọi số dựa trên NAV để trống, không coi coin đó là $0.")
    if coins["unpriced"]:
        notes.append("Không có giá để so với giữ coin: " + ", ".join(coins["unpriced"]))
    if marker and marker["account_equity"] not in (None, settings.account_equity):
        notes.append(f"ACCOUNT_EQUITY đã đổi từ {marker['account_equity']:,.2f} thành "
                     f"{settings.account_equity:,.2f} sau khi sổ bắt đầu.")
    if start is not None and db.query(Fill.id).filter(Fill.executed_at < start).first():
        notes.append("Còn lệnh khớp từ trước khi sổ bắt đầu; vị thế mang sang (nếu có) làm lệch lãi/lỗ.")
    if btc["base_at"] and datetime.fromisoformat(btc["base_at"]) - since > _LATE_BTC_BASE:
        notes.append("Thiếu giá BTC lúc sổ bắt đầu; mốc BTC lấy từ giờ đầu tiên có giá.")
    if breaker["unknown_freezes"]:
        notes.append(f"{breaker['unknown_freezes']} lần đóng băng không ghi lúc kết thúc nên "
                     "không cộng vào tổng số ngày.")

    return {
        "generated_at": _iso(now),
        "book": {
            "start": _iso(start), "source": bk["source"],
            "age_days": max(0.0, _days(now - start)) if start is not None else None,
            "git_sha": marker["git_sha"] if marker else None,
            "config": marker["config"] if marker else current_config,
            "config_is": "book_start" if marker else "current_settings",
            # Net difference start -> now; the timeline is every step on the way.
            "config_changes": changes,
            "config_timeline": timeline,
            "config_change_count": len(timeline),
        },
        "nav": {
            "value": nav, "start_capital": capital, "net_deposits": contributed - capital,
            "contributed": contributed, "pnl": pnl, "return_pct": ret, "realized": realized,
            "unrealized": unrealized, "fees": fees, "unpriced": unpriced,
        },
        "benchmarks": {
            "cash": {"return_pct": 0.0, "vs_pct": ret},
            "btc": {**btc, "vs_pct": (ret - btc["return_pct"]
                                      if ret is not None and btc["return_pct"] is not None else None)},
            "coin_hold": coins,
        },
        "drawdown": {
            "max_pct": dd["pct"] if dd else None, "max_usd": dd["usd"] if dd else None,
            "peak_at": _iso(dd["peak_at"]) if dd else None,
            "trough_at": _iso(dd["trough_at"]) if dd else None,
            "current_pct": current_dd,
        },
        "open_sessions": _open_sessions(db, prices, now),
        "deadline_exits": {"count": len({f.source_ref for f in deadline}), "fills": len(deadline),
                           "realized": sum(float(f.realized_pnl or 0) for f in deadline)},
        "capital": _utilisation(snaps, since, capital, now),
        "breaker": breaker,
        "data_quality": {**hours, "snapshots": len(snaps), "unpriced": unpriced,
                         "fill_model": _fill_model(), "notes": notes},
        "win_rate": {"sells": len(sells), "wins": wins, "losses": losses,
                     "pct": wins / (wins + losses) * 100 if wins + losses else None},
    }


# --- text surfaces (Telegram) ------------------------------------------------


def _usd(v: float | None) -> str:
    return "—" if v is None else f"{'-' if v < 0 else ''}${abs(v):,.2f}"


def _pct(v: float | None) -> str:
    return "—" if v is None else f"{v:+.2f}%"


def _breaker_text(b: dict) -> str:
    if not b["frozen"]:
        return "Breaker: bình thường"
    how_long = f" {b['duration_text']}" if b["duration_text"] else ""
    return f"🧊 Breaker ĐÓNG BĂNG{how_long} ({b['reason'] or 'không rõ lý do'})"


def _vs_btc_text(vs: float | None) -> str:
    return "—" if vs is None else f"{'hơn' if vs >= 0 else 'thua'} BTC {abs(vs):.2f} điểm %"


def summary_line(db: Session) -> str:
    """One line for ``/summary`` and the digest: NAV, versus BTC, breaker. Never raises: those two
    messages must go out even when this comparison cannot be computed."""
    try:
        s = build(db)
    except Exception:  # noqa: BLE001
        logger.exception("scoreboard line failed")
        return "🎯 Bảng điểm: không tính được (xem log)"
    nav, missing = s["nav"], s["nav"]["unpriced"]
    return (f"🎯 NAV {_usd(nav['value'])} ({_pct(nav['return_pct'])})"
            + (f" thiếu giá {', '.join(missing)}" if missing else "")
            + f" · {_vs_btc_text(s['benchmarks']['btc']['vs_pct'])} · {_breaker_text(s['breaker'])}")


def telegram_text(db: Session) -> str:
    """The ``/score`` reply."""
    from app import timefmt

    s = build(db)
    bk, nav, bench, dd = s["book"], s["nav"], s["benchmarks"], s["drawdown"]
    if bk["start"] is None:
        return "🎯 Bảng điểm: sổ mới, chưa có lệnh nào.\n" + _breaker_text(s["breaker"])
    op, dl, brk, wr = s["open_sessions"], s["deadline_exits"], s["breaker"], s["win_rate"]
    q = s["data_quality"]
    lines = [
        f"🎯 Bảng điểm — từ {timefmt.local_dt(bk['start'])[:16]} ({bk['age_days']:.1f} ngày)",
        f"NAV {_usd(nav['value'])} ({_pct(nav['return_pct'])}) trên vốn {_usd(nav['contributed'])}",
        f"Tiền mặt 0% · Giữ BTC {_pct(bench['btc']['return_pct'])} · "
        f"Giữ coin {_pct(bench['coin_hold']['return_pct'])}",
        f"→ {_vs_btc_text(bench['btc']['vs_pct'])}",
        f"Đã chốt {_usd(nav['realized'])} · Chưa chốt {_usd(nav['unrealized'])} · "
        f"Phí {_usd(nav['fees'])} (đã trừ trong lãi/lỗ)",
        f"Sụt giảm tối đa {'—' if dd['max_pct'] is None else format(dd['max_pct'], '.1f') + '%'} · "
        f"hiện tại {'—' if dd['current_pct'] is None else format(dd['current_pct'], '.1f') + '%'}",
    ]
    lines += [f"Phiên > {a['days']} ngày: {a['count']} · kẹt {_usd(a['capital'])} · "
              f"chưa chốt {_usd(a['unrealized'])}" for a in op["aged"] if a["count"]]
    lines += [
        f"Đóng do hết hạn: {dl['count']} · {_usd(dl['realized'])}",
        f"{_breaker_text(brk)} · tổng {fmt_duration(brk['total_frozen_days'])} từ đầu sổ",
        f"Thiếu {q['missing_hours']}/{q['expected_hours']} giờ dữ liệu",
        *([f"⚙️ Cài đặt đã đổi {bk['config_change_count']} lần từ đầu sổ"]
          if bk["config_change_count"] else []),
        *(f"⚠️ {n}" for n in q["notes"]),
        f"Win-rate {'—' if wr['pct'] is None else format(wr['pct'], '.0f') + '%'} chỉ đếm lệnh BÁN "
        f"({wr['wins']}/{wr['wins'] + wr['losses']}); còn mở {op['count']} phiên, "
        f"chưa chốt {_usd(op['unrealized'])}",
    ]
    return "\n".join(lines)
