"""Replay every REAL session of the old paper book through the study's `step_session`.

    python docs/calibration-2026-12-24/replay.py --book old.db --market market.db [--out replay.json]

Three replays of the same sessions (same coin, open time, entry price, first wave):
  free     each session has unlimited cash;
  shared   one $7,000 wallet, with the cash floor the book really had at each moment;
  forced   `shared`, but a rung may only fill if the real session also filled that rung (isolates exits).
  anchor   `shared` + the app's re-anchoring of the next rung below the market (see `reanchor`);
  dl60     `shared`, but the 60-day deadline is never extended (5 closes per 24 h): what the 2026-11-01
           extension to 180 days did to THESE sessions. No new session is opened with the freed cash.
Also re-marks the real positions on Binance 1h closes (is the reported equity right?).
A session opens at its real price and is stepped from the next full hour. Pairs without 1h bars in
market.db (LUNC, LUNA, WBTC, TON) cannot be stepped: their real fills are applied to the wallet as they were.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import statistics as st
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import scripts.capital_portfolio_study as cps  # noqa: E402
from app import costengine  # noqa: E402

HOUR = 3_600_000
CAPITAL = 7000.0


def ms(s: str) -> int:
    return int(datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp() * 1000)


END = ms("2026-12-22 23:00:00")
TRAIL_OFF = ms("2026-09-22 06:56:00")      # kss_trail_after_tp_pct 3 -> 0
FLOOR_OFF = ms("2026-10-10 09:03:30")      # cash floor 20% ($1,400) -> 0


def ro(p: str) -> sqlite3.Connection:
    c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def load(book: str, market: str):
    b, m = ro(book), ro(market)
    sess = [dict(r) for r in b.execute("SELECT * FROM kss_sessions ORDER BY id")]
    fills = [dict(r) for r in b.execute("SELECT * FROM fills ORDER BY executed_at, id")]
    bars = {}
    for s in {r["symbol"] for r in sess}:
        bars[s] = {r[0]: dict(r) for r in m.execute(
            "SELECT ts, open, high, low, close FROM candles WHERE symbol=? AND interval='1h' AND ts>=? AND ts<=?",
            (s + "USDT", ms("2026-09-20"), END))}
    snaps = [dict(r) for r in b.execute("SELECT * FROM equity_snapshots ORDER BY ts")]
    return sess, fills, bars, snaps


def sid_of(f: dict) -> int:
    # one manual close in the book: TON, session 10, 2026-10-15 (halted pair)
    return 10 if f["source_ref"] == "manual:close" else int(f["source_ref"].split(":")[1])


def cfg_for(pess: bool) -> cps.Config:
    return cps.Config(capital=CAPITAL, gate="reserve", pessimistic=pess, distance_pct=7.0, max_waves=10,
                      tp_pct=5.0, tp_step_pct=0.5, sl_pct=0.0, trail_after_tp_pct=3.0, deadline_days=180.0,
                      cost_pct=costengine.round_trip_cost_pct(), tp_fee_buffer_pct=costengine.tp_fee_buffer_pct())


def reanchor(state, filled_before: int, close: float) -> None:
    """app/kss/service._anchor_dca_price: the next rung is queued one step below the LOWER of the
    market and the previous rung, so a fall through several rungs does not fill them all at once."""
    n = state.next_rung
    if n > filled_before and n < state.max_waves:
        state.targets[n] = 0.93 * min(close, state.targets[n - 1])


def replay(sess, fills, bars, pess: bool, mode: str) -> dict:
    cfg, led = cfg_for(pess), cps.Ledger(CAPITAL)
    if mode == "free":
        led.cash = 1e12
    start_cash = led.cash
    real_rungs = Counter(sid_of(f) for f in fills if f["side"] == "BUY")
    queue = sorted(sess, key=lambda s: s["created_at"])
    real_cash = sorted((ms(f["executed_at"]), f) for f in fills if not bars[f["symbol"]]) if mode != "free" else []
    live, done, curve, expired = {}, {}, [], []
    t = ms("2026-09-21 09:00:00")
    while t <= END:
        cfg.trail_after_tp_pct = 3.0 if t < TRAIL_OFF else 0.0
        led.floor = 0.2 * CAPITAL if mode != "free" and t < FLOOR_OFF else 0.0
        while real_cash and real_cash[0][0] < t + HOUR:
            f = real_cash.pop(0)[1]
            led.cash += (1 if f["side"] == "SELL" else -1) * f["quantity"] * f["price"] - f["fee"]
        for sid in list(live):
            state = live[sid]
            bar = bars[state.symbol].get(t)
            if bar is None:
                continue
            if mode == "forced":
                state_cap = real_rungs[sid]
                cfg.max_waves = min(10, max(1, state_cap))
            if mode == "dl60":
                expired = [x for x in expired if x > t - 24 * HOUR]
                cfg.deadline_days = 60.0 if len(expired) < 5 else 1e9
            before = state.next_rung
            r = cps.step_session(state, bar, 0, cfg, led)
            if mode == "anchor":
                reanchor(state, before, bar["close"])
            cfg.max_waves = 10
            if r["closed"]:
                c = r["closed"]
                if c["reason"] == "deadline":
                    expired.append(t)
                led.cash += c["deployed_usd"] * (1 + c["pnl_pct"] / 100)
                done[sid] = {"at": t, "pnl": c["pnl_usd"], "n": c["waves_filled"], "cost": c["deployed_usd"],
                             "prices": state.fill_prices[:c["waves_filled"]], "open": False}
                del live[sid]
        while queue and ms(queue[0]["created_at"]) < t + HOUR:
            s = queue.pop(0)
            if not bars[s["symbol"]]:
                continue
            state = cps.SessionState(s["symbol"], [{"ts": t, "close": s["entry_price"]}, {"ts": t + HOUR}], 0,
                                     cfg, wave0=s["first_wave_usd"])
            led.cash -= s["first_wave_usd"]
            live[s["id"]] = state
        dep = sum(x.deployed_usd for x in live.values())
        mv = sum(sum(x.fill_qty) * x.last_close for x in live.values())
        curve.append((t, led.cash, dep, mv))
        t += HOUR
    for sid, x in live.items():
        n = cps._waves_touched(x)
        done[sid] = {"at": None, "pnl": sum(x.fill_qty) * x.last_close - x.deployed_usd, "n": n,
                     "cost": x.deployed_usd, "prices": x.fill_prices[:n], "open": True}
    return {"sessions": done, "curve": curve, "start_cash": start_cash, "starved": led.starved_rungs_distinct}


def real_book(sess, fills, bars) -> dict:
    out = {}
    by = defaultdict(list)
    for f in fills:
        by[sid_of(f)].append(f)
    for s in sess:
        fs = by[s["id"]]
        buy = [f for f in fs if f["side"] == "BUY"]
        cost = sum(f["quantity"] * f["price"] for f in buy)
        last = bars[s["symbol"]].get(END)
        qty = sum(f["quantity"] * (1 if f["side"] == "BUY" else -1) for f in fs)
        sold = sum(f["quantity"] * f["price"] for f in fs if f["side"] == "SELL")
        fee = sum(f["fee"] for f in fs)
        is_open = s["status"] == "active"
        mark = last["close"] if last else None
        out[s["id"]] = {"open": is_open, "n": len(buy), "cost": cost, "prices": [f["price"] for f in buy],
                        "pnl": (sold + qty * mark if is_open and mark else sold) - cost - fee if (mark or not is_open) else None,
                        "at": None if is_open else ms(fs[-1]["executed_at"])}
    return out


def valuation(fills, bars, snaps) -> dict:
    """Snapshot market value vs quantities × 1h close, coin by coin rebuilt from fills."""
    ev = sorted(((ms(f["executed_at"]), f) for f in fills), key=lambda x: x[0])
    rows, i, qty = [], 0, defaultdict(float)
    for s in snaps:
        t = ms(s["ts"])
        while i < len(ev) and ev[i][0] <= t:
            f = ev[i][1]
            qty[f["symbol"]] += f["quantity"] * (1 if f["side"] == "BUY" else -1)
            i += 1
        mv, missing = 0.0, 0.0
        for sym, q in qty.items():
            if q <= 1e-9:
                continue
            bar = bars[sym].get(t - HOUR)
            if bar:
                mv += q * bar["close"]
            else:
                missing += 1
        rows.append((s["ts"][:16], s["market_value"], mv, missing, s["equity"]))
    return rows


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", required=True)
    ap.add_argument("--market", required=True)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    sess, fills, bars, snaps = load(a.book, a.market)
    noseries = sorted(s for s, b in bars.items() if not b)
    print("no 1h bars:", noseries)
    real = real_book(sess, fills, bars)
    ids = [s["id"] for s in sess if bars[s["symbol"]]]
    sym = {s["id"]: s["symbol"] for s in sess}
    rr = {k: real[k] for k in ids}
    res = {}

    def line(tag, d):
        o = [d[k] for k in ids if d[k]["open"]]
        c = [d[k] for k in ids if not d[k]["open"]]
        r = {"closed": len(c), "closed_pnl": round(sum(x["pnl"] for x in c), 1), "open": len(o),
             "open_cost": round(sum(x["cost"] for x in o), 1), "open_pnl": round(sum(x["pnl"] for x in o), 1),
             "fills": sum(d[k]["n"] for k in ids), "pnl": round(sum(d[k]["pnl"] for k in ids), 1)}
        r["pct_of_7000"] = round(r["pnl"] / 70, 2)
        res[tag] = r
        print(tag, r)
    line("real", rr)
    for mode in ("free", "shared", "forced", "anchor", "dl60"):
        for pess in (True, False):
            tag = f"{mode}_{'pess' if pess else 'opt'}"
            rep = replay(sess, fills, bars, pess, mode)
            d = rep["sessions"]
            line(tag, d)
            res[tag]["starved"] = rep["starved"]
            both = [k for k in ids if d[k]["open"] == rr[k]["open"]]
            res[tag]["same_end_state"] = len(both)
            res[tag]["same_rung_count"] = sum(d[k]["n"] == rr[k]["n"] for k in ids)
            dev = [100 * (p / q - 1) for k in ids for p, q in zip(d[k]["prices"][1:], rr[k]["prices"][1:], strict=False)]
            res[tag]["rung_price_dev_pct"] = {"n": len(dev), "median": round(st.median(dev), 3),
                                              "mean": round(st.mean(dev), 3)}
            hrs = [(d[k]["at"] - rr[k]["at"]) / HOUR for k in ids if d[k]["at"] and rr[k]["at"]]
            res[tag]["exit_lag_h"] = {"median": round(st.median(hrs), 2), "mean": round(st.mean(hrs), 2)}
            w = sorted(((round(d[k]["pnl"] - rr[k]["pnl"], 1), k, sym[k], rr[k]["n"], d[k]["n"], rr[k]["open"], d[k]["open"])
                        for k in ids), key=lambda x: -abs(x[0]))[:12]
            res[tag]["largest_differences"] = w
            print("   ", {k: v for k, v in res[tag].items() if k not in ("closed", "open")})
            days = {}
            for (t, cash, dep, mv) in rep["curve"]:
                days[datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%m-%d")] = (round(cash), round(dep), round(cash + mv))
            res[tag]["curve"] = {k: days[k] for k in ("09-28", "10-07", "10-13", "10-31", "11-15", "11-30", "12-06", "12-22")}
            if mode != "free":
                print("   ", res[tag]["curve"])
    val = valuation(fills, bars, snaps)
    sample = val[-17:-16] + val[::250]
    print("valuation (ts, snapshot MV, rebuilt MV, coins without bars, equity)")
    for v in sample:
        print("  ", v)
    diffs = [100 * (v[2] / v[1] - 1) for v in val if v[1] > 0]
    res["valuation"] = {"sample": sample, "median_diff_pct": round(st.median(diffs), 3)}
    if a.out:
        Path(a.out).write_text(json.dumps(res, indent=1))


if __name__ == "__main__":
    main()
