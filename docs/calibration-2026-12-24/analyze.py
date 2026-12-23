"""Tables of report.md from results.json (+ the old book for the real curve).

    python docs/calibration-2026-12-24/analyze.py --book old.db --work /tmp/calib > tables.txt
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import date
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
R = json.loads((HERE / "results.json").read_text())


def col(plan, name, b, key="ret"):
    out, s = [], 0
    while (r := R.get(f"{plan}|{name}|{b}|{s}")) is not None:
        out.append(r[key])
        s += 1
    return out


def boot(d, n=10000):
    d, g = np.asarray(d, float), np.random.default_rng(1)
    m = d[g.integers(0, len(d), (n, len(d)))].mean(1)
    return f"{d.mean():+6.1f} [{np.percentile(m, 2.5):+.1f}; {np.percentile(m, 97.5):+.1f}]"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", required=True)
    ap.add_argument("--work", required=True)
    a = ap.parse_args()
    con = sqlite3.connect(f"file:{a.book}?mode=ro", uri=True)
    snap = dict(con.execute("SELECT substr(ts,1,13), equity FROM equity_snapshots"))
    real = 100 * (snap["2026-12-23 00"] / 7000 - 1)
    print(f"real book at the study's last mark (2026-12-23 00:00 UTC): {real:.2f}%\n")
    names = list(dict.fromkeys(k.split("|")[1] for k in R if k.startswith("book|")))
    print("BOOK window: median [5%;95%] return, gap to real, opened, open at end, starved, first/last freeze, seeds <= real")
    for n in names:
        for b in ("pess", "opt"):
            x = np.array(col("book", n, b))
            fr = [sorted(v for v in col("book", n, b, k) if v) for k in ("freeze", "freeze_last")]
            print(f"  {n:18} {b:4} n={len(x)} {np.median(x):6.1f} mean {x.mean():6.1f} [{np.percentile(x, 5):6.1f};{np.percentile(x, 95):6.1f}] "
                  f"gap {np.median(x) - real:+5.1f} opened {np.median(col('book', n, b, 'opened')):.0f} "
                  f"open_end {np.median(col('book', n, b, 'open_end')):.0f} starved {np.median(col('book', n, b, 'starved')):.0f} "
                  f"freeze {'/'.join(v[len(v) // 2] if v else '-' for v in fr)} "
                  f"capped% {np.median(col('book', n, b, 'capped_pct')):.0f} <=real {np.mean(x <= real):.0%}")
    print("\nPaired steps (mean change of return, points, seed bootstrap 95%)")
    lad = [n for n in names if n[0] == "b"]
    pairs = [*zip(lad, lad[1:], strict=False), ("b0_study", "b5_pace"), ("c_full_deadline60", "b5_pace"), *(("b0_study", n) for n in names if n.startswith("c_only"))]
    for p, q in pairs:
        print(f"  {p:18} -> {q:18}", " | ".join(
            f"{b} {boot(np.subtract(col('book', q, b), col('book', p, b)))}" for b in ("pess", "opt")))
    print("\nEquity / cost of open sessions / open sessions: real vs median seed (pessimistic | optimistic)")
    rows = {r[0]: r[1:] for r in con.execute(
        "SELECT substr(ts,1,10), equity, cost_basis, active_sessions FROM equity_snapshots WHERE substr(ts,12,2)='23'")}
    for d in ("2026-09-21", "2026-09-27", "2026-09-30", "2026-10-04", "2026-10-07", "2026-10-13", "2026-10-31", "2026-11-19",
              "2026-11-25", "2026-11-30", "2026-12-06", "2026-12-22"):
        i = (date.fromisoformat(d) - date(2026, 9, 21)).days
        s = f"  {d} real {rows[d][0]:5.0f}/{rows[d][1]:5.0f}/{rows[d][2]:3}"
        for n in ("b0_study", "b5_pace"):
            for b in ("pess", "opt"):
                k = len(col("book", n, b))
                m = np.median([np.load(f"{a.work}/daily/book_{n}_{b}_{j}.npy")[i] for j in range(k)], 0)
                s += f"  {n[:2]}-{b} {m[0]:5.0f}/{m[2]:5.0f}/{m[3]:3.0f}"
        print(s)
    print("\nOOS window (2026-08-01 -> 2026-12-22): median return")
    on = list(dict.fromkeys(k.split("|")[1] for k in R if k.startswith("oos|")))
    for n in on:
        print(f"  {n:24}", " | ".join(
            f"{b} {np.median(col('oos', n, b)):6.1f} dd {np.median(col('oos', n, b, 'dd')):4.0f} opened "
            f"{np.median(col('oos', n, b, 'opened')):4.0f} capped% {np.median(col('oos', n, b, 'capped_pct')):3.0f}" for b in ("pess", "opt")))
    print("\nOOS pairs, A - B (points of return, 20 paired seeds, bootstrap 95%; share of seeds > 0)")
    for title, x, y in (("deadline 60 - 180 at coverage 30", "new60", "new180"),
                        ("coverage 30 - 1 at deadline 60", "new60", "cov1_60"),
                        ("coverage 30 - 1 at deadline 180", "new180", "cov1_180")):
        print(" ", title)
        for lab, pre, suf in (("original, no breaker", "orig_", "_nobrk"), ("original + breaker", "orig_", ""),
                              *((f"calibrated{lt}{lb}", "", tag + sb)
                                for tag, lt in (("_rungs_d40", ", rung rules, 40/day"), ("_d40", ", 40/day"),
                                                ("_rungs", ", rung rules, 20/hour"), ("", ", 20/hour"))
                                for sb, lb in (("", " + breaker"), ("_nobrk", " no breaker")))):
            A, B = pre + x + suf, pre + y + suf
            if not col("oos", A, "pess") or not col("oos", B, "pess"):
                continue
            ds = {b: np.subtract(col("oos", A, b), col("oos", B, b)) for b in ("pess", "opt")}
            print(f"    {lab:52}", " | ".join(f"{b} {boot(d)} {np.mean(d > 0):.0%}" for b, d in ds.items()))


if __name__ == "__main__":
    main()
