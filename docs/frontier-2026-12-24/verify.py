"""Is `frontier_run.simulate` the same model as the calibrated runner? Exact comparisons only.

1. Calibration's committed numbers (docs/calibration-2026-12-24/results.json, window 2026-08-01..12-22,
   already published): deadline 180 and 60, breaker on and off, both bounds, seeds 0-3. No new config is run there.
2. The untouched `run_portfolio` against `simulate`, 2024-01-01..2024-06-30, daily curve to the cent, for
   every breaker policy and for coverage 100 / deadline 14.

    python docs/frontier-2026-12-24/verify.py
"""
import json
from pathlib import Path

import frontier_run as fr
import numpy as np

DB, UNI = Path("/tmp/oos/market.db"), Path("/tmp/oos/universe.npz")


def main() -> None:
    bad = 0
    ref = json.loads((fr.HERE.parent / "calibration-2026-12-24/results.json").read_text())
    d = fr.Data(DB, UNI, "2026-08-01", "2026-12-22")
    n = 0
    for nm, old in (("c30_d180_A0", "new180_rungs_d40"), ("c30_d60_A0", "new60_rungs_d40"),
                    ("c30_d180_A1", "new180_rungs_d40_nobrk"), ("c30_d60_A1", "new60_rungs_d40_nobrk")):
        for b in fr.BOUNDS:
            for s in range(4):
                r, _ = fr.run_one(d, nm, b == "pess", s, "2026-08-01", "2026-12-22")
                o = ref[f"oos|{old}|{b}|{s}"]
                same = all(r[k] == o[k] for k in ("ret", "dd", "opened", "open_end", "capped_pct"))
                if "A0" in nm:
                    same &= r["freeze"] == o["freeze"]
                bad += not same
                n += 1
                if not same:
                    print("DIFF", nm, b, s, r, o)
    print(f"committed calibration numbers: {n} runs, {bad} different")

    fr.oos.install()
    fr.cps.step_session, fr.cps.SessionState = fr.cal._step, fr.cal._state
    d = fr.Data(DB, UNI, "2024-01-01", "2024-06-30")
    n = 0
    for nm in [fr.name(30, 60, p) for p in fr.POLICIES] + ["c100_d14_A0", "c60_d30_A2n30"]:
        for b in fr.BOUNDS:
            _, fast = fr.run_one(d, nm, b == "pess", 0, "2024-01-01", "2024-06-30")
            cfg = fr.config(nm, b == "pess", 0)
            fr.oos.CAPTURE["breaker"] = brk = fr.book_for(cfg, nm, d.since)
            fr.cps.run_portfolio(d.series, cfg, d.since, d.until, listing_ts=d.elig)
            ref_ = np.array([(r["nav_own"], r["nav_own"] - r["cash"], r["deployed"], r["open_n"])
                             for r in fr.oos.CAPTURE["daily"]])
            same = ref_.shape == fast[:, :4].shape and bool((ref_ == fast[:, :4]).all())
            bad += not same
            n += 1
            print(nm, b, "same" if same else "DIFFERENT", "final", fast[-1, 0], "frozen hours", brk.frozen_bars)
    print(f"untouched engine, 2024H1: {n} runs; total different: {bad}")
    raise SystemExit(bool(bad))


if __name__ == "__main__":
    main()
