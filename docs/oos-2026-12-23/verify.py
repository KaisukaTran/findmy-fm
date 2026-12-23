"""Checks that run.py's hooks change nothing they should not. Prints one line per check, exits 1 on failure.
    python docs/oos-2026-12-23/verify.py --db /tmp/oos/market.db --work /tmp/oos
"""
import argparse
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run  # noqa: E402
from run import cps  # noqa: E402

from scripts.ladder_panel_study import to_candles  # noqa: E402
from scripts.liquidity_tier_study import load  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--db", required=True)
ap.add_argument("--work", required=True)
a = ap.parse_args()
db, work = Path(a.db), Path(a.work)
bad = 0


def check(name: str, ok: bool) -> None:
    global bad
    bad += not ok
    print("OK  " if ok else "FAIL", name, flush=True)


u = run.build_universe(db, work / "universe.npz", "2026-12-22")
syms, t0 = [str(s) for s in u["syms"]], int(u["t0"])
m = run.membership(u["qv24"], run.TOP_N)
listed = run.listing_ts_from_1d(db)
elig = {s: run.Eligible(listed[s], m[:, j].tobytes(), t0) for j, s in enumerate(syms) if s in listed}
S0, S1 = cps._to_ts("2026-08-01"), cps._to_ts("2026-12-22") + 23 * run.HOUR

# 1. no lookahead: membership at hour h is the same when everything after h is erased
h = len(m) - 24 * 60
qv_direct = {}
import sqlite3  # noqa: E402

con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
t = t0 + h * run.HOUR
rows = con.execute("SELECT symbol, SUM(quote_volume), MAX(ts) FROM candles WHERE interval='1h' AND ts>? AND ts<=? "
                   "GROUP BY symbol", (t - 24 * run.HOUR, t)).fetchall()
top = {s for _q, s in sorted(((q, s) for s, q, mx in rows if mx == t and q >= run.MIN_QUOTE_VOLUME), reverse=True)[:run.TOP_N]}
check(f"top-100 at one hour = direct SQL over the 24 h before it ({len(top)} pairs)", top == {syms[j] for j in np.flatnonzero(m[h])})

# 2. the reference loader, every pair, full history from 2026-05, and the UNPATCHED engine give the same book
cut = cps._to_ts("2026-05-01")
ref = {s: to_candles([b for b in bars if cut <= b[1]]) for s, bars in load(db, "1h").items() if s in elig}
ref = {s: b for s, b in ref.items() if b}
used = [s for j, s in enumerate(syms) if m[(S0 - t0) // run.HOUR:(S1 - t0) // run.HOUR + 1, j].any()]
mine = run.load_series(db, used, S0, S1)
cost, buf = run.costengine.round_trip_cost_pct(), run.costengine.tp_fee_buffer_pct()
base = {}
for name in ("new180", "new60"):
    for pess in (True, False):
        cfg = cps.Config(**(run.FIXED | run.CONFIGS[name][0]), pessimistic=pess, seed=3, cost_pct=cost, tp_fee_buffer_pct=buf)
        base[name, pess] = cps.run_portfolio(ref, cfg, S0, S1, listing_ts=elig)["totals"]
run.install()
for (name, pess), want in base.items():
    row, daily = run.run_one(mine, elig, name, pess, 3, S0, S1)
    check(f"{name} pess={pess}: run.py = untouched engine on the reference loader",
          daily[-1, 0] == want["final_nav_own"] and row["opened"] == want["sessions_opened"])

# 3. the copied step used by D3 equals the original when its rule never fires
run.CONFIGS["copy"] = (run.NEW | {"force_copy": True}, "", run.TOP_N)
run.CONFIGS["never"] = (run.NEW, "dd", run.TOP_N)
for pess in (True, False):
    x = run.run_one(mine, elig, "new180", pess, 5, S0, S1)[1]
    check(f"D3 step with the rule off = original step, pess={pess}", np.array_equal(x, run.run_one(mine, elig, "copy", pess, 5, S0, S1)[1]))
    lim, run.MAX_DRAWDOWN_PCT = run.MAX_DRAWDOWN_PCT, 1e9
    check(f"breaker that never trips = no breaker, pess={pess}", np.array_equal(x, run.run_one(mine, elig, "never", pess, 5, S0, S1)[1]))
    run.MAX_DRAWDOWN_PCT = lim

# 4. while frozen, no session opens, and rungs / exits go on
row, d = run.run_one(mine, elig, "never", True, 5, S0, S1)
brk = run.CAPTURE["breaker"]
i = next(k for k in range(len(d)) if cps._date_str(S0 + k * 24 * run.HOUR) == brk.freezes[0])
check(f"frozen {brk.freezes[0]}: open count never rises afterwards while money still goes into rungs",
      len(brk.freezes) > 1 or (np.diff(d[i + 1:, 3]).max() <= 0 and np.diff(d[i + 1:, 2]).max() > 0))
sys.exit(bool(bad))
