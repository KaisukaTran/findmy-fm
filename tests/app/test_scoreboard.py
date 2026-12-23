"""app.scoreboard: the current book against cash, BTC and its own coins. Reporting only."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import audit, book, circuit, notify, portfolio, runtime, scoreboard
from app.clock import utcnow
from app.config import settings
from app.main import app
from app.models import (
    AuditLog,
    Deposit,
    EquitySnapshot,
    Fill,
    KssSession,
    PendingOrder,
    Position,
)

H = timedelta(hours=1)
D = timedelta(days=1)
T0 = datetime(2026, 9, 1, 0, 0)          # book start in the fixed-clock tests


@pytest.fixture(autouse=True)
def _capital(monkeypatch):
    monkeypatch.setattr(settings, "account_equity", 7000.0)


@pytest.fixture
def prices(monkeypatch):
    """Live prices as a mutable dict; a coin left out has no price. No network."""
    book_prices: dict[str, float] = {}
    monkeypatch.setattr(portfolio, "get_current_prices",
                        lambda syms, **kw: {s: book_prices[s] for s in syms if s in book_prices})
    return book_prices


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def _snap(db, ts, equity=7000.0, cost=0.0, btc=100.0, realized=0.0):
    db.add(EquitySnapshot(ts=ts, equity=equity, cash=equity - cost, market_value=cost,
                          cost_basis=cost, unrealized=0.0, realized_cum=realized,
                          active_sessions=0, btc_price=btc, source="live"))
    db.commit()


def _fill(db, sym, side, qty, price, at, ref, *, pnl=0.0, fee=0.0):
    db.add(Fill(symbol=sym, side=side, quantity=qty, price=price, executed_at=at,
                source_ref=ref, realized_pnl=pnl, fee=fee))
    db.commit()


def _open(db, sym, qty, price, at, sid, *, entry=None):
    """An ACTIVE session holding ``qty`` bought at ``price``, with its fill and position."""
    db.add(KssSession(id=sid, symbol=sym, entry_price=entry or price, distance_pct=2, max_waves=10,
                      isolated_fund=1000, tp_pct=3, timeout_x_min=1, gap_y_min=1, status="active",
                      avg_price=price, total_filled_qty=qty, total_cost=qty * price,
                      created_at=at, started_at=at))
    db.add(Position(symbol=sym, quantity=qty, avg_entry_price=price, total_cost=qty * price))
    _fill(db, sym, "BUY", qty, price, at, f"pyramid:{sid}:wave:0")


# --- NAV, P&L, benchmarks ----------------------------------------------------


def test_nav_matches_the_summary_card_and_splits_the_pnl(db, prices):
    book.mark_book_start(db, at=T0)
    _open(db, "AAA", 10, 100.0, T0 + H, 1)
    _fill(db, "BBB", "SELL", 1, 60.0, T0 + 2 * H, "pyramid:2:tp", pnl=50.0, fee=1.5)
    prices.update(AAA=80.0, BTC=100.0)
    s = scoreboard.build(db, now=T0 + D)
    n = s["nav"]
    assert n["value"] == pytest.approx(portfolio.summary_view(db)["total_equity"]) == 6850.0
    assert (n["realized"], n["unrealized"], n["fees"]) == (50.0, -200.0, 1.5)
    assert n["pnl"] == -150.0 and n["return_pct"] == pytest.approx(-150 / 70)
    assert s["benchmarks"]["cash"] == {"return_pct": 0.0, "vs_pct": n["return_pct"]}


def test_deposit_is_not_a_gain_and_buys_btc_at_its_own_date(db, prices):
    book.mark_book_start(db, at=T0)
    _snap(db, T0, btc=100.0)
    _snap(db, T0 + 10 * H, btc=200.0)
    db.add(Deposit(amount=7000.0, created_at=T0 + 11 * H + timedelta(minutes=30)))
    db.commit()
    _snap(db, T0 + 11 * H, equity=14000.0, btc=200.0)
    prices["BTC"] = 200.0
    s = scoreboard.build(db, now=T0 + 13 * H)
    n = s["nav"]
    assert n["value"] == 14000.0 and n["contributed"] == 14000.0 and n["net_deposits"] == 7000.0
    assert n["pnl"] == 0.0 and n["return_pct"] == 0.0
    # 7000 doubled to 14000, the deposit bought at 200 stays 7000: 21000 / 14000.
    assert s["benchmarks"]["btc"]["return_pct"] == pytest.approx(50.0)
    assert s["benchmarks"]["btc"]["vs_pct"] == pytest.approx(-50.0)
    assert s["drawdown"]["max_pct"] == 0.0 and s["drawdown"]["current_pct"] == 0.0


def test_old_book_rows_are_ignored(db, prices):
    for k in range(5):                                   # the previous book, 7000 -> 3500
        _snap(db, T0 - 200 * H + k * H, equity=3500.0, cost=3000.0, btc=10.0, realized=-3500.0)
    _open(db, "AAA", 1, 100.0, T0 + timedelta(minutes=5), 1)
    _snap(db, T0, equity=7000.0, cost=100.0, btc=100.0)
    prices.update(AAA=100.0, BTC=110.0)
    s = scoreboard.build(db, now=T0 + 3 * H)
    assert s["book"]["source"] == "first_fill" and s["data_quality"]["snapshots"] == 1
    assert s["drawdown"]["max_pct"] == 0.0
    assert s["benchmarks"]["btc"]["return_pct"] == pytest.approx(10.0)


def test_coin_hold_is_equal_dollars_per_session_at_entry_price(db, prices):
    book.mark_book_start(db, at=T0)
    _open(db, "AAA", 50, 100.0, T0 + H, 1)               # bigger position, same weight
    _fill(db, "BBB", "BUY", 1, 10.0, T0 + H, "pyramid:2:wave:0")      # session row deleted since
    _fill(db, "BBB", "BUY", 1, 5.0, T0 + 2 * H, "pyramid:2:wave:1")   # a rung is not an entry
    prices.update(AAA=150.0, BBB=8.0)
    c = scoreboard.build(db, now=T0 + D)["benchmarks"]["coin_hold"]
    assert c["sessions"] == 2 and c["return_pct"] == pytest.approx((50 - 20) / 2)
    del prices["BBB"]                                    # not held, but the comparison needs it
    s = scoreboard.build(db, now=T0 + D)
    assert s["benchmarks"]["coin_hold"]["return_pct"] is None
    assert s["benchmarks"]["coin_hold"]["unpriced"] == ["BBB"] and s["nav"]["value"] is not None


# --- drawdown, utilisation, data quality ---------------------------------------


def test_trough_between_fills_counts_in_max_drawdown(db, prices):
    book.mark_book_start(db, at=T0)
    _open(db, "AAA", 10, 100.0, T0 + H, 1)
    for k, eq in enumerate([7000.0, 5250.0, 6900.0]):    # no fill anywhere near the trough
        _snap(db, T0 + (2 + k) * H, equity=eq, cost=1000.0)
    prices.update(AAA=93.0, BTC=100.0)
    dd = scoreboard.build(db, now=T0 + 6 * H)["drawdown"]
    assert dd["max_pct"] == pytest.approx(25.0) and dd["max_usd"] == 1750.0
    assert dd["trough_at"] == (T0 + 4 * H).isoformat()
    assert dd["current_pct"] == pytest.approx(1.0)


def test_start_capital_is_the_first_drawdown_point(db, prices):
    book.mark_book_start(db, at=T0)
    _snap(db, T0, equity=6300.0)
    assert scoreboard.build(db, now=T0 + 2 * H)["drawdown"]["max_pct"] == pytest.approx(10.0)


def test_utilisation_is_a_time_integral_and_missing_hours_are_counted(db, prices):
    book.mark_book_start(db, at=T0)
    _snap(db, T0, cost=0.0)
    _open(db, "AAA", 35, 100.0, T0 + 11 * H, 1)
    prices["AAA"] = 100.0
    _snap(db, T0 + 11 * H, cost=3500.0)                  # holds 3500 from hour 12 to hour 24
    s = scoreboard.build(db, now=T0 + 24 * H + timedelta(minutes=5))
    dq = s["data_quality"]
    # hour 23 finished 5 minutes ago: the writer is not late yet, so 23 hours are due.
    assert (dq["expected_hours"], dq["missing_hours"]) == (23, 21)
    assert s["capital"]["dollar_days"] == pytest.approx(1750.0, rel=0.02)
    assert s["capital"]["avg_utilisation_pct"] == pytest.approx(25.0, rel=0.02)


def test_fill_model_is_named(db, prices, monkeypatch):
    monkeypatch.setattr(settings, "paper_fill_touch_1m", True)
    assert scoreboard.build(db)["data_quality"]["fill_model"]["key"] == "touch_1m"
    monkeypatch.setattr(settings, "paper_fill_touch_1m", False)
    assert scoreboard.build(db)["data_quality"]["fill_model"]["key"] == "instant"


# --- stuck sessions --------------------------------------------------------------


def test_stuck_loser_shows_beside_a_perfect_win_rate(db, prices, client):
    now = utcnow()
    _open(db, "AAA", 10, 100.0, now - 95 * D, 1)
    _fill(db, "BBB", "SELL", 1, 10.0, now - D, "pyramid:2:tp", pnl=5.0)
    prices.update(AAA=40.0, BTC=100.0)
    s = scoreboard.build(db, now=now)
    assert s["win_rate"]["pct"] == 100.0
    assert s["open_sessions"]["count"] == 1 and s["open_sessions"]["unrealized"] == -600.0
    assert [a["unrealized"] for a in s["open_sessions"]["aged"]] == [-600.0] * 3
    html = client.get("/partials/scoreboard").text
    row = html[html.index("Win-rate (chỉ đếm lệnh bán)"):]
    assert "100%" in row and "còn mở 1 phiên" in row and "-$600.00" in row
    assert html.index("NAV từ đầu sổ") < html.index("So với giữ BTC") < html.index("Win-rate")


def test_age_boundaries_are_strictly_older_than(db, prices):
    now = T0 + 200 * D
    ages = [30, 30.01, 60, 60.01, 90, 90.01]
    for i, days in enumerate(ages, start=1):
        _open(db, f"C{i}", 1, 100.0, now - timedelta(days=days), i)
        prices[f"C{i}"] = 90.0
    aged = scoreboard.build(db, now=now)["open_sessions"]["aged"]
    assert [(a["days"], a["count"]) for a in aged] == [(30, 5), (60, 3), (90, 1)]
    assert [a["capital"] for a in aged] == [500.0, 300.0, 100.0]
    assert [a["unrealized"] for a in aged] == [-50.0, -30.0, -10.0]


def test_deadline_exits_are_summed_per_session(db, prices):
    book.mark_book_start(db, at=T0)
    _fill(db, "AAA", "SELL", 1, 5.0, T0 + H, "pyramid:1:deadline", pnl=-20.0)
    _fill(db, "AAA", "SELL", 1, 5.0, T0 + H, "pyramid:1:deadline", pnl=-10.0)
    _fill(db, "BBB", "SELL", 1, 5.0, T0 + H, "pyramid:2:sl", pnl=-99.0)
    assert scoreboard.build(db, now=T0 + D)["deadline_exits"] == {
        "count": 1, "fills": 2, "realized": -30.0}


# --- honesty: an unpriced coin ------------------------------------------------------


def test_unpriced_coin_blanks_nav_figures_and_is_named(db, prices, client):
    now = utcnow()
    _open(db, "GHOST", 10, 100.0, now - 40 * D, 1)
    _open(db, "AAA", 1, 100.0, now - 2 * D, 2)
    _fill(db, "BBB", "SELL", 1, 10.0, now - D, "pyramid:3:tp", pnl=5.0)
    _snap(db, now.replace(minute=0, second=0, microsecond=0) - 5 * H, equity=6650.0, cost=1100.0)
    prices.update(AAA=120.0, BBB=10.0, BTC=100.0)
    s = scoreboard.build(db, now=now)
    n = s["nav"]
    assert n["unpriced"] == ["GHOST"]
    assert n["value"] is n["return_pct"] is n["unrealized"] is n["pnl"] is None
    assert s["benchmarks"]["btc"]["vs_pct"] is None and s["benchmarks"]["cash"]["vs_pct"] is None
    assert s["drawdown"]["current_pct"] is None
    assert s["open_sessions"]["unrealized"] is None
    assert n["realized"] == 5.0                                  # what is known is still shown
    assert s["drawdown"]["max_pct"] == pytest.approx(5.0)
    assert s["open_sessions"]["aged"][0]["capital"] == 1000.0
    html = client.get("/partials/scoreboard").text
    card = html[html.index("NAV từ đầu sổ"):html.index("So với giữ tiền mặt")]
    assert "—" in card and "$0.00" not in card and "GHOST" in html
    line = scoreboard.summary_line(db)
    assert "NAV — (—)" in line and "GHOST" in line


# --- breaker -------------------------------------------------------------------------


def _breaker_log(db, action, at):
    row = audit.log(db, "circuit", action)
    row.created_at = at
    db.commit()


def _freeze_state(db, reason, at):
    runtime.freeze(db, reason)
    runtime.set(db, runtime.KEY_FROZEN_AT, at.isoformat())


def test_past_freezes_are_summed_and_clipped_to_the_book(db):
    book.mark_book_start(db, at=T0)
    _breaker_log(db, "freeze", T0 - 5 * D)               # began in the old book...
    _breaker_log(db, "rearm", T0 + D)                    # ...1 day of it falls in this one
    _breaker_log(db, "reset", T0 + 2 * D)                # reset while not frozen: nothing
    _breaker_log(db, "freeze", T0 + 3 * D)
    _breaker_log(db, "reset", T0 + 5 * D)
    b = scoreboard.breaker_view(db, now=T0 + 10 * D)
    assert b["frozen"] is False and b["since"] is None and b["reason"] is None
    assert b["total_frozen_days"] == pytest.approx(3.0) and b["unknown_freezes"] == 0


def test_still_frozen_counts_up_to_now_from_the_first_freeze(db):
    book.mark_book_start(db, at=T0)
    _breaker_log(db, "freeze", T0 + D)
    _freeze_state(db, "drawdown 16.0% > limit 15%", T0 + 4 * D)   # /freeze pressed again later
    b = scoreboard.breaker_view(db, now=T0 + 57 * D)
    assert b["frozen"] and b["reason"].startswith("drawdown 16.0%")
    assert b["since"] == (T0 + D).isoformat()
    assert b["days_frozen_now"] == b["total_frozen_days"] == pytest.approx(56.0)
    assert b["duration_text"] == "56.0 ngày"


def test_manual_freeze_without_an_audit_row_and_an_old_unclosed_one(db):
    _breaker_log(db, "freeze", T0 - 50 * D)              # old book: state was wiped, never logged
    book.mark_book_start(db, at=T0)
    assert scoreboard.breaker_view(db, now=T0 + D)["total_frozen_days"] == 0.0
    _freeze_state(db, "telegram", T0 + D)
    b = scoreboard.breaker_view(db, now=T0 + 1.5 * D)
    assert b["since"] == (T0 + D).isoformat() and b["total_frozen_days"] == pytest.approx(0.5)
    assert b["duration_text"] == "12.0 giờ" and b["unknown_freezes"] == 0


def test_freeze_with_no_logged_end_is_reported_not_guessed(db, prices):
    book.mark_book_start(db, at=T0)
    _breaker_log(db, "freeze", T0 + D)
    s = scoreboard.build(db, now=T0 + 9 * D)
    assert s["breaker"]["unknown_freezes"] == 1 and s["breaker"]["total_frozen_days"] == 0.0
    assert any("đóng băng" in n for n in s["data_quality"]["notes"])


def test_real_circuit_rows_are_understood(db, monkeypatch):
    """Through circuit.evaluate / reset themselves, so a renamed action cannot slip by."""
    monkeypatch.setattr(circuit, "metrics", lambda db: {
        "drawdown_pct": 99.0, "daily_loss_pct": 0.0, "consecutive_losses": 0})
    monkeypatch.setattr(notify, "event", lambda *a, **k: True)
    assert circuit.evaluate(db)["frozen"]
    b = scoreboard.breaker_view(db)
    assert b["frozen"] and "drawdown" in b["reason"] and b["since"]
    circuit.reset(db)
    b = scoreboard.breaker_view(db)
    assert not b["frozen"] and b["unknown_freezes"] == 0 and b["total_frozen_days"] > 0


# --- book config -----------------------------------------------------------------------


def test_config_is_labelled_and_later_changes_are_listed(db, prices, client, monkeypatch):
    s = scoreboard.build(db)
    assert s["book"]["config_is"] == "current_settings" and s["book"]["config_changes"] == []
    assert "Cài đặt hiện tại" in client.get("/partials/scoreboard").text
    monkeypatch.setattr(settings, "scan_tp_pct", 3.0)
    book.mark_book_start(db)
    monkeypatch.setattr(settings, "scan_tp_pct", 4.5)
    b = scoreboard.build(db)["book"]
    assert b["config_is"] == "book_start" and b["config"]["scan_tp_pct"] == 3.0
    assert b["config_changes"] == [{"key": "scan_tp_pct", "from": 3.0, "to": 4.5}]
    assert "heartbeat_url" not in b["config"]
    html = client.get("/partials/scoreboard").text
    assert "Cài đặt lúc bắt đầu sổ" in html and "scan_tp_pct 3.0 → 4.5" in html


# --- surfaces -----------------------------------------------------------------------------


def test_empty_book_renders_everywhere(db, prices, client):
    r = client.get("/api/scoreboard")
    assert r.status_code == 200 and r.json()["book"]["start"] is None
    assert r.json()["nav"]["value"] == 7000.0 and r.json()["win_rate"]["pct"] is None
    html = client.get("/partials/scoreboard")
    assert html.status_code == 200 and "Sổ mới" in html.text
    assert client.get("/partials/freeze-banner").text.strip() == ""
    assert "chưa có lệnh nào" in notify.handle_command("/score")


def test_partials_are_csp_clean_and_escape_the_reason(db, prices, client):
    now = utcnow()
    _open(db, "AAA", 10, 100.0, now - 95 * D, 1)
    prices.update(AAA=40.0, BTC=100.0)
    _freeze_state(db, "<script>alert(1)</script>", now - 56 * D)
    for url in ("/partials/scoreboard", "/partials/freeze-banner"):
        t = client.get(url).text.lower()
        assert "<script" not in t and "style=" not in t and "<style" not in t and " onclick" not in t
    banner = client.get("/partials/freeze-banner").text
    assert "ĐANG ĐÓNG BĂNG" in banner and "56.0 ngày" in banner
    assert "&lt;script&gt;" in banner and "lệnh thoát vẫn chạy" in banner


def test_dashboard_puts_the_banner_on_top_and_the_scoreboard_first(client):
    html = client.get("/").text
    order = [html.index(u) for u in (
        "/partials/freeze-banner", "/partials/summary", 'data-tab-panel="overview"',
        "/partials/scoreboard", "/partials/session-map")]
    assert order == sorted(order)


def test_telegram_score_summary_digest_and_status(db, prices):
    now = utcnow()
    _open(db, "AAA", 10, 100.0, now - 40 * D, 1)
    _snap(db, (now - 40 * D).replace(minute=0, second=0, microsecond=0), cost=1000.0, btc=100.0)
    prices.update(AAA=30.0, BTC=110.0)
    _freeze_state(db, "drawdown 16% > limit 15%", now - 12 * D)
    score = notify.handle_command("/score")
    for part in ("$6,300.00 (-10.00%)", "Giữ BTC +10.00%", "thua BTC 20.00 điểm", "Phiên > 30 ngày: 1",
                 "ĐÓNG BĂNG 12.0 ngày", "chỉ đếm lệnh BÁN"):
        assert part in score, part
    line = "🎯 NAV $6,300.00 (-10.00%) · thua BTC 20.00 điểm % · 🧊 Breaker ĐÓNG BĂNG 12.0 ngày"
    assert line in notify.handle_command("/summary") and line in notify.build_digest(db)
    status = notify.handle_command("/status")
    assert "frozen_since: " in status and "(12.0 ngày)" in status
    assert "/score" in notify.handle_command("/help")


def test_summary_and_digest_survive_a_scoreboard_failure(db, prices, monkeypatch):
    monkeypatch.setattr(scoreboard, "build", lambda db: 1 / 0)
    assert "Equity" in notify.handle_command("/summary") and "không tính được" in notify.build_digest(db)


# --- hard rule: reading changes nothing -----------------------------------------------------


def _dump(db) -> dict:
    db.expire_all()
    tables = ("pending_orders", "kss_sessions", "kss_waves", "fills", "positions",
              "runtime_config", "audit_log", "equity_snapshots", "deposits")
    return {t: [tuple(r) for r in db.execute(text(f"SELECT * FROM {t} ORDER BY 1"))] for t in tables}


def test_build_leaves_every_trading_table_unchanged(db, prices, client):
    now = utcnow()
    book.mark_book_start(db, at=now - 41 * D)
    _open(db, "AAA", 10, 100.0, now - 40 * D, 1)
    db.add(PendingOrder(symbol="AAA", side="BUY", quantity=1, price=90.0, status="pending",
                        source_ref="pyramid:1:wave:1"))
    db.add(Deposit(amount=10.0, created_at=now - D))
    _snap(db, now.replace(minute=0, second=0, microsecond=0) - 3 * H, cost=1000.0)
    _freeze_state(db, "drawdown", now - D)
    before = _dump(db)
    assert all(before[t] for t in ("pending_orders", "kss_sessions", "fills", "runtime_config"))
    settings_before = settings.model_dump()
    for have in ({"AAA": 50.0, "BTC": 100.0}, {}):       # priced, then with nothing priced
        prices.clear()
        prices.update(have)
        json.dumps(scoreboard.build(db))
        assert not db.new and not db.dirty and not db.deleted
        for url in ("/api/scoreboard", "/partials/scoreboard", "/partials/freeze-banner",
                    "/partials/performance"):
            assert client.get(url).status_code == 200
        notify.handle_command("/score")
    db.commit()                                          # nothing half-written waits in the session
    assert _dump(db) == before
    assert settings.model_dump() == settings_before
    assert db.query(AuditLog).count() == 1               # only the marker written above
