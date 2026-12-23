"""Build the offline research dataset from Binance's public data archive.

WHY THIS EXISTS
    Every selection question this project has tried to answer died of sample size. With 6
    concurrent slots and ~0.55 average pairwise correlation the live book yields ~1.6
    independent bets at a time, so a signal worth having (IC 0.05) needs years of trading
    before its confidence interval clears zero. The 2026-08-31 gate measurement and the
    2026-09-06 ranking measurement both returned "CI includes zero" for exactly that reason,
    not because every signal tested was worthless.

    `data.binance.vision` removes the constraint: spot klines back to 2017-08, futures
    open-interest / long-short / taker-flow metrics back to 2020-09-01, funding back to
    2020-01 — free, no API weight, and **including delisted pairs**. A live probe finds 723
    USDT spot pairs in the archive against ~150 in the live universe, so a study built from
    today's tradable list would silently drop ~80% of the history and select on survival.

WHAT IT DOES
    Downloads, verifies and normalises those archives into one SQLite file that the study
    scripts read. Resumable: an interrupted run re-uses what is already stored.

    python scripts/research_dataset.py symbols
    python scripts/research_dataset.py klines --start 2021-01 --end 2026-08 [--interval 1d]
    python scripts/research_dataset.py metrics --start 2024-01 --end 2026-08 --top 100

    # Where data.binance.vision itself is blocked, or the current (unfinished) month is needed:
    # read the S3 bucket behind it. Monthly files where published, daily files for the rest, up
    # to and including --until; non-crypto pairs are dropped by the app's own asset-guard rules.
    python scripts/research_dataset.py --out /tmp/oos/market.db klines --source s3 \
        --start 2023-12 --until 2026-12-22 --interval 1h --workers 16

TRAPS HANDLED HERE (each cost someone a day somewhere)
    * Spot archive timestamps switched from MILLISECONDS to MICROSECONDS on 2025-01-01.
      Joining the two eras unnormalised misaligns every date by a factor of 1000.
    * Newer archive files carry a CSV HEADER row; older ones do not.
    * Every zip has a sibling .CHECKSUM, and Binance reissues files silently after fixing
      data. We verify on download and store the hash.
    * Leveraged tokens (…UPUSDT / …DOWNUSDT / …BULLUSDT / …BEARUSDT) are not coins; they
      decay by construction and would pollute any cross-sectional study.
    * A missing month is normal (the pair had not listed yet) — 404 is data, not an error.

Stdlib only, so it runs in the app venv with no new dependency. (`--source s3` also imports
`app.data` for the universe rules, so the study and the live guard cannot drift apart.)
"""

from __future__ import annotations

import argparse
import concurrent.futures as futures
import hashlib
import io
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:           # `--source s3` imports app.data
    sys.path.insert(0, str(ROOT))

BASE = "https://data.binance.vision"
S3_LIST = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
DEFAULT_DB = Path("data/research/market.db")

# Binance's WAF throttles bulk pulls to SSL errors if hit hard; a handful of workers is the
# documented-safe shape. This is a background job, not a latency-sensitive path.
WORKERS = 6
RETRIES = 3

# Leveraged tokens and wrapped/stable quote-side pairs are not coins for a cross-sectional study.
# A leveraged token is always <COIN><SUFFIX>, so the part before the suffix must itself look
# like a ticker. Without that length floor the rule eats real coins: JUP (Jupiter) ends in "UP"
# with a one-letter remainder, and a study that silently drops Jupiter is a study with a hole.
_LEVERAGED = re.compile(r"^(?P<coin>.{3,})(UP|DOWN|BULL|BEAR)$")
_STABLE_BASES = {
    "USDC", "BUSD", "TUSD", "USDP", "PAX", "DAI", "FDUSD", "USDS", "SUSD", "EUR", "GBP",
    "AUD", "TRY", "BRL", "RUB", "USDT", "UST", "USTC", "AEUR", "USD1", "XUSD",
}


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested in tests/app/test_research_dataset.py)
# ---------------------------------------------------------------------------

def normalize_ts(raw: str | int) -> int:
    """Archive timestamp -> milliseconds since epoch.

    Spot files switched to microseconds on 2025-01-01 while older files stay in milliseconds,
    and both appear in one symbol's history. Detect by magnitude rather than by filename date:
    a millisecond stamp for any plausible date is 13 digits, a microsecond stamp is 16.
    """
    v = int(raw)
    if v >= 1_000_000_000_000_000:      # >= ~2001 in microseconds
        return v // 1000
    return v


def is_study_symbol(symbol: str, quote: str = "USDT") -> bool:
    """True for a spot pair worth putting in a cross-sectional study."""
    if not symbol.endswith(quote):
        return False
    base = symbol[: -len(quote)]
    if not base or _LEVERAGED.match(base):
        return False
    return base not in _STABLE_BASES


# --- `--source s3` universe rules ------------------------------------------------------------
# The live app refuses these bases through `app.data.providers` (stable/fiat list) and
# `app.data.asset_guard` (denylist, wrapped seeds, product TAGS). The first two are imported and
# used as they are. The tags come from a live binance.com endpoint, so offline the classes they
# mark need a static stand-in; `--guard-snapshot` takes a saved product snapshot instead.
_TAG_STANDIN = {
    "stablecoin": {"UST", "PAX", "USDSB", "USDSOLD", "USDE", "BFUSD", "RLUSD", "U", "KGST", "RWUSD"},
    "commodity": {"XAUT", "PAXG"},
    "wrapped": {"BNSOL"},           # staked duplicate of SOL; same reason WBETH is refused
}
# bStocks tickers are <STOCK>B and the first ones entered the archive in 2026-06. Every crypto
# base ending in B (BNB, DGB, TRB, CKB, SHIB, MOB, PHB, VIB, AMB, ARB, BB, YB) is older, so the
# listing month separates the two with no name list to maintain. A crypto coin ending in B that
# lists AFTER that date would be dropped by mistake: pass --guard-snapshot to settle it by tag.
STOCK_TOKEN_SINCE = "2026-06"
# `_LEVERAGED` reads SYRUP as "SYR" + "UP"; it is Maple's token, not a leveraged product.
_NOT_LEVERAGED = {"SYRUP"}
# Tags that describe TODAY's status, not what the asset is. Applying them to history would drop
# coins because of what happened to them later (survivorship), so a study must ignore them.
_HINDSIGHT_REASONS = {"monitoring", "delist_announced", "market_halted"}


def guard_excluded(base: str, first_month: str = "", snapshot: dict | None = None) -> str | None:
    """Why a base must stay out of the study universe, or None to keep it.

    Same verdict as the live guard for what an asset IS (stock token, commodity, stable, wrapped,
    leveraged, denylisted); deliberately silent on what became of it later."""
    from app.data import asset_guard, providers

    base = base.upper()
    if not base:
        return "empty"
    if base not in _NOT_LEVERAGED and _LEVERAGED.match(base):
        return "leveraged"
    if providers._is_excluded_base(base):
        return "stable_or_fiat"
    reason = asset_guard._classify(base, snapshot, stale=snapshot is None)
    if reason and reason not in _HINDSIGHT_REASONS:
        return reason
    if snapshot and base in snapshot.get("products", {}):
        # The tag is authoritative -- but `_tag_reason` reports Monitoring FIRST, so re-check the
        # record without that tag before clearing the base.
        rec = dict(snapshot["products"][base])
        rec["tags"] = [t for t in rec.get("tags") or [] if t != asset_guard.TAG_MONITORING]
        return asset_guard._tag_reason(rec)
    for why, bases in _TAG_STANDIN.items():
        if base in bases:
            return why
    if len(base) > 2 and base.endswith("B") and first_month >= STOCK_TOKEN_SINCE:
        return "stock_token"
    return None


def month_range(start: str, end: str) -> list[str]:
    """Inclusive list of 'YYYY-MM' strings."""
    y, m = (int(x) for x in start.split("-"))
    ey, em = (int(x) for x in end.split("-"))
    out = []
    while (y, m) <= (ey, em):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def parse_kline_csv(text: str) -> list[tuple]:
    """CSV body -> rows of (open_ms, open, high, low, close, volume, quote_volume, trades).

    Skips the header row that newer archive files carry, and any row that is not numeric —
    a corrupt line must not take the whole month down.
    """
    rows: list[tuple] = []
    for line in text.splitlines():
        if not line:
            continue
        parts = line.split(",")
        if len(parts) < 9:
            continue
        try:
            ts = normalize_ts(parts[0])
            rows.append((ts, float(parts[1]), float(parts[2]), float(parts[3]),
                         float(parts[4]), float(parts[5]), float(parts[7]), int(float(parts[8]))))
        except (ValueError, TypeError):
            continue                    # header line, or a damaged row
    return rows


def parse_metrics_csv(text: str) -> list[tuple]:
    """Futures metrics CSV -> (ts_ms, open_interest, oi_value, top_acct_ratio,
    top_pos_ratio, global_acct_ratio, taker_buy_sell_ratio)."""
    rows: list[tuple] = []
    for line in text.splitlines():
        parts = line.split(",")
        if len(parts) < 8:
            continue
        try:
            ts = int(datetime.strptime(parts[0], "%Y-%m-%d %H:%M:%S")
                     .replace(tzinfo=timezone.utc).timestamp() * 1000)
            rows.append((ts, float(parts[2]), float(parts[3]), float(parts[4]),
                         float(parts[5]), float(parts[6]), float(parts[7])))
        except (ValueError, TypeError):
            continue
    return rows


def checksum_matches(payload: bytes, checksum_text: str) -> bool:
    """The .CHECKSUM sibling is '<sha256>  <filename>'."""
    want = checksum_text.strip().split()[0].lower()
    return hashlib.sha256(payload).hexdigest() == want


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------

# Set by `--source s3` to a keep-alive client: a fresh TLS handshake per file made a 47k-request
# load ~7x slower. None = one connection per request, as the default source has always done.
_CLIENT = None


def _get(url: str, timeout: int = 60) -> bytes | None:
    """GET with backoff. None on 404 (a month that does not exist is ordinary)."""
    for attempt in range(RETRIES):
        try:
            if _CLIENT is not None:
                r = _CLIENT.get(url, timeout=timeout)
                if r.status_code == 404:
                    return None
                r.raise_for_status()
                return r.content
            with urllib.request.urlopen(url, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            time.sleep(1.5 * (attempt + 1))
        except Exception:
            time.sleep(1.5 * (attempt + 1))
    return None


def archive_symbols(prefix: str = "data/spot/monthly/klines/") -> list[str]:
    """Every symbol the archive has ever held, delisted included (the point of using it)."""
    out: list[str] = []
    marker = ""
    while True:
        url = f"{S3_LIST}?delimiter=/&prefix={prefix}&max-keys=1000"
        if marker:
            url += f"&marker={marker}"
        body = _get(url, timeout=30)
        if not body:
            break
        page = re.findall(rf"<Prefix>{re.escape(prefix)}([^/]+)/</Prefix>", body.decode())
        out += page
        if "<IsTruncated>true</IsTruncated>" not in body.decode() or not page:
            break
        marker = f"{prefix}{page[-1]}/"
        time.sleep(0.05)
    return out


def months_from_listing(xml: str, symbol: str, interval: str) -> list[str]:
    """The 'YYYY-MM' parts an S3 listing page actually offers, ignoring .CHECKSUM siblings."""
    pat = rf"<Key>[^<]*/{re.escape(symbol)}-{re.escape(interval)}-(\d{{4}}-\d{{2}})\.zip</Key>"
    return sorted(set(re.findall(pat, xml)))


def months_available(symbol: str, interval: str) -> list[str]:
    """Ask the archive which months exist for this pair.

    One listing request replaces up to ~70 speculative downloads that would 404 because the
    pair had not listed yet. Over 723 symbols that is the difference between a ~50,000-request
    job and a ~20,000-request one, against a WAF that throttles bulk pullers.
    """
    prefix = f"data/spot/monthly/klines/{symbol}/{interval}/"
    body = _get(f"{S3_LIST}?prefix={prefix}&max-keys=1000", timeout=30)
    return months_from_listing(body.decode(), symbol, interval) if body else []


def fetch_zip(url: str) -> str | None:
    """Download a zip, verify its .CHECKSUM sibling, return the single member's text."""
    payload = _get(url)
    if payload is None:
        return None
    sig = _get(url + ".CHECKSUM", timeout=30)
    if sig and not checksum_matches(payload, sig.decode()):
        print(f"  CHECKSUM MISMATCH: {url}", file=sys.stderr)
        return None
    try:
        zf = zipfile.ZipFile(io.BytesIO(payload))
        return zf.read(zf.namelist()[0]).decode()
    except (zipfile.BadZipFile, IndexError, UnicodeDecodeError):
        print(f"  UNREADABLE: {url}", file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# `--source s3`: the bucket behind data.binance.vision (monthly + daily files)
# ---------------------------------------------------------------------------

def files_from_listing(xml: str, symbol: str, interval: str) -> dict[str, int]:
    """part -> byte size, for 'YYYY-MM' (monthly) or 'YYYY-MM-DD' (daily) zips on one S3 page."""
    pat = (rf"<Key>[^<]*/{re.escape(symbol)}-{re.escape(interval)}-(\d{{4}}-\d{{2}}(?:-\d{{2}})?)"
           r"\.zip</Key>.*?<Size>(\d+)</Size>")
    return {part: int(size) for part, size in re.findall(pat, xml, flags=re.S)}


def s3_url(symbol: str, interval: str, part: str) -> str:
    kind = "daily" if len(part) == 10 else "monthly"
    key = f"data/spot/{kind}/klines/{symbol}/{interval}/{symbol}-{interval}-{part}.zip"
    return f"{S3_LIST}/{urllib.parse.quote(key)}"


def s3_files(symbol: str, interval: str, kind: str, after: str = "") -> dict[str, int]:
    """Every published part of one pair. `after` skips straight past older daily files."""
    prefix = f"data/spot/{kind}/klines/{symbol}/{interval}/"
    marker = f"{prefix}{symbol}-{interval}-{after}" if after else ""
    out: dict[str, int] = {}
    while True:
        q = {"prefix": prefix, "max-keys": "1000", **({"marker": marker} if marker else {})}
        body = _get(f"{S3_LIST}?{urllib.parse.urlencode(q)}", timeout=30)
        if body is None:
            raise OSError(f"S3 listing failed: {prefix}")   # never mistake it for "no data"
        xml = body.decode()
        out |= files_from_listing(xml, symbol, interval)
        keys = re.findall(r"<Key>([^<]+)</Key>", xml)
        if "<IsTruncated>true</IsTruncated>" not in xml or not keys:
            return out
        marker = keys[-1]


def plan_parts(monthly: dict[str, int], daily: dict[str, int], start: str, until: str
               ) -> dict[str, int]:
    """Which files cover [start month, until day]: the monthly file for a whole month, daily files
    for a month whose monthly file is not published or that `until` cuts short."""
    parts: dict[str, int] = {}
    for mon in month_range(start, until[:7]):
        y, m = int(mon[:4]), int(mon[5:])
        nxt = datetime(y + m // 12, m % 12 + 1, 1, tzinfo=timezone.utc).timestamp()
        month_end = datetime.fromtimestamp(nxt - 86400, timezone.utc).strftime("%Y-%m-%d")
        if mon in monthly and month_end <= until:
            parts[mon] = monthly[mon]
        else:
            parts |= {d: n for d, n in daily.items() if d[:7] == mon and d <= until}
    return parts


def fetch_s3_part(symbol: str, interval: str, part: str, size: int) -> list[tuple] | None:
    """Rows of one file, or None when it could not be fetched INTACT (so a rerun retries it).
    Checked twice: byte size against the bucket listing, sha256 against the .CHECKSUM sibling."""
    url = s3_url(symbol, interval, part)
    payload = _get(url)
    if payload is None or len(payload) != size:
        print(f"  MISSING/TRUNCATED: {url}", file=sys.stderr)
        return None
    sig = _get(url + ".CHECKSUM", timeout=30)
    if sig is None or not checksum_matches(payload, sig.decode()):
        print(f"  CHECKSUM MISSING/MISMATCH: {url}", file=sys.stderr)
        return None
    try:
        zf = zipfile.ZipFile(io.BytesIO(payload))
        return parse_kline_csv(zf.read(zf.namelist()[0]).decode())
    except (zipfile.BadZipFile, IndexError, UnicodeDecodeError):
        print(f"  UNREADABLE: {url}", file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS candles (
  symbol TEXT NOT NULL, interval TEXT NOT NULL, ts INTEGER NOT NULL,
  open REAL, high REAL, low REAL, close REAL, volume REAL, quote_volume REAL, trades INTEGER,
  PRIMARY KEY (symbol, interval, ts)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ix_candles_ts ON candles(interval, ts);

CREATE TABLE IF NOT EXISTS metrics (
  symbol TEXT NOT NULL, ts INTEGER NOT NULL,
  open_interest REAL, oi_value REAL, top_acct_ratio REAL, top_pos_ratio REAL,
  global_acct_ratio REAL, taker_ratio REAL,
  PRIMARY KEY (symbol, ts)
) WITHOUT ROWID;

-- Resume marker AND provenance: which archive parts are already loaded.
CREATE TABLE IF NOT EXISTS parts (
  kind TEXT NOT NULL, symbol TEXT NOT NULL, part TEXT NOT NULL,
  rows INTEGER, loaded_at TEXT,
  PRIMARY KEY (kind, symbol, part)
) WITHOUT ROWID;
"""


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=60)
    db.executescript(SCHEMA)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    return db


def loaded_parts(db: sqlite3.Connection, kind: str) -> set[tuple[str, str]]:
    return {(s, p) for s, p in db.execute("SELECT symbol, part FROM parts WHERE kind=?", (kind,))}


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_symbols(args) -> int:
    syms = archive_symbols()
    study = [s for s in syms if is_study_symbol(s, args.quote)]
    print(f"archive symbols: {len(syms)}   {args.quote} pairs fit for study: {len(study)}")
    print("first 10:", study[:10])
    return 0


def _do_klines_one_month(sym: str, mon: str, interval: str) -> tuple[str, str, list[tuple] | None]:
    """One (symbol, month) unit of work — bounds a single task's row list to ~one month's worth
    (~43k rows for 1m) instead of a whole symbol's multi-year history. `cmd_klines` submits one
    of these per part so memory stays flat regardless of how many months a symbol has; a
    per-symbol task list (the original shape, still used nowhere now) OOM'd a 33GB box pulling
    ~2.5 years of 1m data for 61 symbols (2026-09-26 incident)."""
    url = f"{BASE}/data/spot/monthly/klines/{sym}/{interval}/{sym}-{interval}-{mon}.zip"
    text = fetch_zip(url)
    if text is None:
        # 404, checksum mismatch, unreadable zip, or retries exhausted — NOT "loaded". Returning
        # None keeps the part out of `parts` so the next run retries it (the pre-change code only
        # ever recorded months that downloaded; recording failures silently froze holes, incl.
        # the not-yet-published current month that `--end` defaults to).
        return sym, mon, None
    parsed = parse_kline_csv(text)
    return sym, mon, [(sym, interval, *r) for r in parsed]


def cmd_klines_s3(args) -> int:
    """`klines --source s3`. Same tables and the same resume marker as the default source."""
    global _CLIENT
    import httpx

    with httpx.Client(limits=httpx.Limits(max_connections=16, max_keepalive_connections=16)) as _CLIENT:
        try:
            return _load_klines_s3(args)
        finally:
            _CLIENT = None


def _load_klines_s3(args) -> int:
    until = args.until or datetime.fromtimestamp(time.time() - 86400, timezone.utc).strftime("%Y-%m-%d")
    db = connect(Path(args.out))
    workers = max(1, min(16, args.workers))
    snapshot = json.loads(Path(args.guard_snapshot).read_text()) if args.guard_snapshot else None
    if args.symbols:
        syms = sorted({s.strip().upper() for s in args.symbols.split(",") if s.strip()})
    else:
        syms = sorted(s for s in archive_symbols() if s.endswith(args.quote))
        syms = syms[: args.limit] if args.limit else syms

    def plan(sym: str) -> tuple[str, str | None, dict[str, int]]:
        monthly = s3_files(sym, args.interval, "monthly")
        needed = month_range(args.start, until[:7])
        # Daily files are needed only from the first month the monthly set stops covering.
        tail = next((m for m in needed if m > max(monthly, default="")), until[:7])
        daily = s3_files(sym, args.interval, "daily", after=min(tail, until[:7]))
        first = min([*monthly, *(d[:7] for d in daily)], default="")
        why = None if args.symbols else guard_excluded(sym[: -len(args.quote)], first, snapshot)
        return sym, why, ({} if why else plan_parts(monthly, daily, args.start, until))

    with futures.ThreadPoolExecutor(max_workers=workers) as pool:
        plans = list(pool.map(plan, syms))
    dropped: dict[str, list[str]] = {}
    for sym, why, _parts in plans:
        if why:
            dropped.setdefault(why, []).append(sym)
    for why, names in sorted(dropped.items()):
        print(f"excluded {why}: {len(names)}  {' '.join(names)}")
    kind = f"klines:{args.interval}"
    have = loaded_parts(db, kind)
    todo = [(s, p, n) for s, _w, parts in plans for p, n in parts.items() if (s, p) not in have]
    print(f"{sum(1 for _s, _w, parts in plans if parts)} symbols with data; {len(todo)} parts to fetch",
          flush=True)
    failed = 0
    with futures.ThreadPoolExecutor(max_workers=workers) as pool:
        # Bounded batches: a finished future holds its rows, so never queue the whole job at once.
        for at in range(0, len(todo), 500):
            batch = todo[at: at + 500]
            got = pool.map(lambda u: (u, fetch_s3_part(u[0], args.interval, u[1], u[2])), batch)
            for (sym, part, _n), rows in got:
                if rows is None:
                    failed += 1
                    continue
                db.executemany(
                    "INSERT OR IGNORE INTO candles(symbol,interval,ts,open,high,low,close,"
                    "volume,quote_volume,trades) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    [(sym, args.interval, *r) for r in rows])
                db.execute(
                    "INSERT OR REPLACE INTO parts(kind,symbol,part,rows,loaded_at) VALUES (?,?,?,?,?)",
                    (kind, sym, part, len(rows), datetime.now(timezone.utc).isoformat()))
            db.commit()
            print(f"  {at + len(batch)}/{len(todo)} parts, {failed} failed", flush=True)
    n, sym_n = db.execute("SELECT COUNT(*), COUNT(DISTINCT symbol) FROM candles WHERE interval=?",
                          (args.interval,)).fetchone()
    print(f"candles: {n} rows, {sym_n} symbols, until {until}; {failed} parts failed (rerun to retry)")
    return 1 if failed else 0


def cmd_klines(args) -> int:
    if args.source == "s3":
        return cmd_klines_s3(args)
    db = connect(Path(args.out))
    months = month_range(args.start, args.end)
    if args.symbols:
        # Exact list requested (e.g. reproducing another study's symbol sample) — skip the
        # full-archive S3 listing entirely; a month that does not exist for a symbol simply
        # 404s per-part below (data, not an error — see the module docstring).
        syms = sorted({s.strip().upper() for s in args.symbols.split(",") if s.strip()})
        print(f"explicit symbol list: {len(syms)} symbols")
    else:
        syms = sorted(s for s in archive_symbols() if is_study_symbol(s, args.quote))
    if args.like_universe:
        # Alphabetical truncation is not a universe. An hourly rebuild has to cover the coins
        # the live scanner would actually see, so rank by the median quote volume already in
        # the daily table and keep the top N.
        ranked = db.execute(
            "SELECT symbol, AVG(quote_volume) v FROM candles WHERE interval='1d' "
            "AND ts > ? GROUP BY symbol ORDER BY v DESC",
            (int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp() * 1000),)).fetchall()
        top = [r[0] for r in ranked][: args.like_universe]
        syms = [s for s in top if s in set(syms)]
        print(f"universe-like selection: {len(syms)} symbols by 2025+ median quote volume")
    elif args.limit:
        syms = syms[: args.limit]
    have = loaded_parts(db, f"klines:{args.interval}")
    todo = {s: [m for m in months if (s, m) not in have] for s in syms}
    todo = {s: m for s, m in todo.items() if m}
    print(f"{len(syms)} symbols x {len(months)} months; {sum(len(m) for m in todo.values())} parts to fetch")

    # One task PER (symbol, month) — not per symbol — so a single in-flight task's row list is
    # bounded to ~one month (~43k rows for 1m) instead of a whole multi-year history. Building
    # a task per symbol OOM'd a 33GB box pulling 2.5 years of 1m data for 61 symbols
    # (2026-09-26): with WORKERS threads all resolving large symbols at once, the accumulated
    # in-flight row lists (plus SQLite's own WAL buffering) exceeded available RAM.
    month_units: list[tuple[str, str]] = [(s, m) for s, ms in todo.items() for m in ms]
    n_parts = len(month_units)
    done_count = 0
    with futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        jobs = {pool.submit(_do_klines_one_month, s, m, args.interval): (s, m)
                for s, m in month_units}
        for fut in futures.as_completed(jobs):
            sym, mon, rows = fut.result()
            if rows is not None:
                if rows:
                    db.executemany(
                        "INSERT OR IGNORE INTO candles(symbol,interval,ts,open,high,low,close,"
                        "volume,quote_volume,trades) VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
                db.execute(
                    "INSERT OR REPLACE INTO parts(kind,symbol,part,rows,loaded_at) VALUES (?,?,?,?,?)",
                    (f"klines:{args.interval}", sym, mon, len(rows),
                     datetime.now(timezone.utc).isoformat()))
                db.commit()
            done_count += 1
            if done_count % 200 == 0 or done_count == n_parts:
                print(f"  {done_count}/{n_parts} parts ({time.time():.0f})")

    n, first, last = db.execute(
        "SELECT COUNT(*), MIN(ts), MAX(ts) FROM candles WHERE interval=?", (args.interval,)).fetchone()
    sym_n = db.execute("SELECT COUNT(DISTINCT symbol) FROM candles WHERE interval=?",
                       (args.interval,)).fetchone()[0]
    def fmt(t):
        return datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%Y-%m-%d") if t else "-"

    print(f"candles: {n} rows, {sym_n} symbols, {fmt(first)} .. {fmt(last)}")
    return 0


def _do_metrics(sym: str, days: list[str]) -> tuple[str, list[tuple], list[str]]:
    rows: list[tuple] = []
    done: list[str] = []
    for day in days:
        url = f"{BASE}/data/futures/um/daily/metrics/{sym}/{sym}-metrics-{day}.zip"
        text = fetch_zip(url)
        if text is None:
            continue
        rows += [(sym, *r) for r in parse_metrics_csv(text)]
        done.append(day)
    return sym, rows, done


def cmd_metrics(args) -> int:
    """Futures OI / long-short / taker flow. Daily partitions only, so this is the expensive
    one: scope it with --top and a short window rather than pulling five years for 1000 pairs."""
    db = connect(Path(args.out))
    day = datetime.strptime(args.start, "%Y-%m-%d")
    end = datetime.strptime(args.end, "%Y-%m-%d")
    days = []
    while day <= end:
        days.append(day.strftime("%Y-%m-%d"))
        day = datetime.fromtimestamp(day.timestamp() + 86400)
    syms = sorted(s for s in archive_symbols("data/futures/um/daily/metrics/")
                  if is_study_symbol(s, args.quote))[: args.top]
    have = loaded_parts(db, "metrics")
    todo = {s: [d for d in days if (s, d) not in have] for s in syms}
    todo = {s: d for s, d in todo.items() if d}
    print(f"{len(syms)} symbols x {len(days)} days; {sum(len(d) for d in todo.values())} parts to fetch")

    with futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        jobs = {pool.submit(_do_metrics, s, d): s for s, d in todo.items()}
        for i, fut in enumerate(futures.as_completed(jobs), 1):
            sym, rows, done = fut.result()
            if rows:
                db.executemany(
                    "INSERT OR IGNORE INTO metrics(symbol,ts,open_interest,oi_value,"
                    "top_acct_ratio,top_pos_ratio,global_acct_ratio,taker_ratio) "
                    "VALUES (?,?,?,?,?,?,?,?)", rows)
            db.executemany(
                "INSERT OR REPLACE INTO parts(kind,symbol,part,rows,loaded_at) VALUES (?,?,?,?,?)",
                [("metrics", sym, d, 0, datetime.now(timezone.utc).isoformat()) for d in done])
            db.commit()
            if i % 10 == 0:
                print(f"  {i}/{len(todo)} symbols")
    print("metrics rows:", db.execute("SELECT COUNT(*) FROM metrics").fetchone()[0])
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--out", default=str(DEFAULT_DB))
    p.add_argument("--quote", default="USDT")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("symbols", help="count what the archive holds")
    s.set_defaults(func=cmd_symbols)

    k = sub.add_parser("klines", help="download spot OHLCV")
    k.add_argument("--start", default="2021-01")
    k.add_argument("--end", default=datetime.now(timezone.utc).strftime("%Y-%m"))
    k.add_argument("--interval", default="1d")
    k.add_argument("--limit", type=int, default=0, help="first N symbols (smoke test)")
    k.add_argument("--symbols", default="",
                   help="comma list of exact symbols to fetch (bypasses the archive-wide "
                        "S3 listing and --quote/leveraged-token filtering)")
    k.add_argument("--like-universe", type=int, default=0,
                   help="top N symbols by 2025+ quote volume from the daily table, i.e. the "
                        "coins the live scanner would actually see")
    k.add_argument("--source", choices=["vision", "s3"], default="vision",
                   help="s3 = the bucket behind data.binance.vision: adds daily files for the "
                        "current month and the app's asset-guard exclusions")
    k.add_argument("--until", default="", help="[s3] last DAY to load, YYYY-MM-DD (default: yesterday)")
    k.add_argument("--workers", type=int, default=WORKERS, help="[s3] download threads, capped at 16")
    k.add_argument("--guard-snapshot", default="",
                   help="[s3] JSON saved from runtime_config key 'asset_guard_snapshot': classify "
                        "by Binance's own product tags instead of the static stand-in")
    k.set_defaults(func=cmd_klines)

    m = sub.add_parser("metrics", help="download futures OI / long-short / taker flow")
    m.add_argument("--start", default="2024-01-01")
    m.add_argument("--end", default=datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    m.add_argument("--top", type=int, default=100)
    m.set_defaults(func=cmd_metrics)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
