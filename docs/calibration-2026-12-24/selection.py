"""Did the scanner pick worse coins than chance? Same schedule, same engine, same wallet; only the coins differ.

    python docs/calibration-2026-12-24/selection.py --book old.db --market market.db --universe /tmp/calib/universe.npz

1. Placebo books: every real session keeps its open hour and first wave, but its coin is redrawn from the
   point-in-time top-100 (not already held, listed >= 24 days). `replay.replay` in shared-wallet mode, N draws.
2. Forward returns of the entered coins minus the mean of that hour's eligible coins, day-clustered bootstrap.
Entries here are priced at the hour's close for both sides; sessions without bars are dropped from both.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import calib_run as cr  # noqa: E402
import replay as rp  # noqa: E402

HOUR = 3_600_000


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", required=True)
    ap.add_argument("--market", required=True)
    ap.add_argument("--universe", required=True, help="universe.npz written by calib_run.py")
    ap.add_argument("--draws", type=int, default=200)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    u = dict(np.load(a.universe))
    syms, close, t0 = [str(s) for s in u["syms"]], u["close"], int(u["t0"])
    member = cr.oos.membership(u["qv24"], cr.oos.TOP_N)
    listed = cr.oos.listing_ts_from_1d(Path(a.market))
    sess, fills, bars, _ = rp.load(a.book, a.market)
    col = {s: j for j, s in enumerate(syms)}
    real = [s for s in sess if bars[s["symbol"]]]
    hour = {s["id"]: (rp.ms(s["created_at"]) - t0) // HOUR for s in real}

    def pool(h: int) -> list[int]:
        ts = t0 + h * HOUR
        return [j for j in np.flatnonzero(member[h]) if syms[j] in listed and ts - listed[syms[j]] >= 24 * 24 * HOUR
                and not np.isnan(close[h, j])]
    exits = {rp.sid_of(f): (rp.ms(f["executed_at"]) - t0) // HOUR for f in fills if f["side"] == "SELL"}
    pools = {h: pool(h) for h in set(hour.values())}
    inside = [col[s["symbol"] + "USDT"] in pools[hour[s["id"]]] for s in real]
    out = {"sessions": len(real), "in_study_universe_at_entry": int(sum(inside))}

    # ---- 2. forward returns
    end = close.shape[0] - 1
    for name, k in (("3d", 72), ("7d", 168), ("30d", 720), ("to_end", None)):
        by = defaultdict(list)
        lv = []
        for s in real:
            h = hour[s["id"]]
            e = end if k is None else h + k
            j = col[s["symbol"] + "USDT"]
            base = np.nanmean([close[e, x] / close[h, x] - 1 for x in pools[h]])
            by[h // 24].append(100 * (close[e, j] / close[h, j] - 1 - base))
            lv.append((100 * (close[e, j] / close[h, j] - 1), 100 * base))
        days, rng = list(by.values()), np.random.default_rng(1)
        bs = [np.mean(np.concatenate([days[i] for i in rng.integers(0, len(days), len(days))])) for _ in range(4000)]
        out[f"fwd_{name}"] = {"entered_pct": round(float(np.mean([x[0] for x in lv])), 2),
                              "universe_pct": round(float(np.mean([x[1] for x in lv])), 2),
                              "diff": round(float(np.mean(np.concatenate(days))), 2),
                              "ci95": [round(float(x), 2) for x in np.percentile(bs, [2.5, 97.5])]}
    print(json.dumps(out, indent=1))

    # ---- 1. placebo books
    need = {syms[j] for p in pools.values() for j in p}
    con = rp.ro(a.market)
    for s in need:
        b = s[:-4]
        if b not in bars or not bars[b]:
            bars[b] = {r[0]: dict(r) for r in con.execute(
                "SELECT ts, open, high, low, close FROM candles WHERE symbol=? AND interval='1h' AND ts>=? AND ts<=?",
                (s, rp.ms("2026-09-20"), rp.END))}

    def book(coins: dict[int, str], pess: bool) -> tuple[float, int, float]:
        ss = [s | {"symbol": coins[s["id"]], "entry_price": bars[coins[s["id"]]][t0 + hour[s["id"]] * HOUR]["close"]}
              for s in real]
        r = rp.replay(ss, [], bars, pess, "shared")
        _t, cash, _dep, mv = r["curve"][-1]
        n_open = sum(x["open"] for x in r["sessions"].values())
        return 100 * ((cash + mv) / rp.CAPITAL - 1), n_open, min(c[1] for c in r["curve"])
    for pess in (True, False):
        tag = "pess" if pess else "opt"
        base = book({s["id"]: s["symbol"] for s in real}, pess)
        draws = []
        for d in range(a.draws):
            rng = random.Random(d)
            held: dict[str, int] = {}
            coins = {}
            for s in sorted(real, key=lambda x: x["created_at"]):
                h = hour[s["id"]]
                free = [j for j in pools[h] if held.get(syms[j], -1) < h] or pools[h]
                j = rng.choice(free)
                held[syms[j]] = exits.get(s["id"], 10**9)      # held as long as the real session was
                coins[s["id"]] = syms[j][:-4]
            draws.append(book(coins, pess))
        x = np.array([d[0] for d in draws])
        out[f"placebo_{tag}"] = {
            "real_coins_pct": round(base[0], 2), "random_median_pct": round(float(np.median(x)), 2),
            "random_p5_p95": [round(float(v), 2) for v in np.percentile(x, [5, 95])],
            "share_of_random_books_worse_than_real": round(float(np.mean(x < base[0])), 3),
            "open_end_real": base[1], "open_end_random_median": float(np.median([d[1] for d in draws])),
            "min_cash_random": round(min(d[2] for d in draws), 1)}
        print(tag, out[f"placebo_{tag}"], flush=True)
    if a.out:
        Path(a.out).write_text(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
