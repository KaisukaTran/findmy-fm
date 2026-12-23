"""
Tests for scripts/research_dataset.py — the offline archive loader behind every
cross-sectional study.

WHY this file exists: each helper below encodes a documented trap in Binance's public
archive, and every one of them fails SILENTLY in a study rather than raising.

  - Spot timestamps switched from milliseconds to MICROSECONDS on 2025-01-01, and both eras
    appear inside one symbol's history. Unnormalised, a 2025 bar lands ~52,000 years in the
    future and every forward-return join quietly drops it.
  - Newer archive files carry a CSV header row, older ones do not. A header parsed as data
    becomes a garbage bar at epoch 0.
  - Leveraged tokens (…UP/…DOWN/…BULL/…BEAR) decay by construction; in a cross-sectional
    ranking they look like coins with a permanent negative drift.
  - The whole point of using the archive is that DELISTED pairs are still in it, so the
    symbol filter must not reject anything merely for being dead.

No network, no DB: only the pure functions are exercised here.
"""

from __future__ import annotations

import hashlib
import io
import sqlite3
import urllib.parse
import zipfile

import pytest

import scripts.research_dataset as rd
from scripts.research_dataset import (
    checksum_matches,
    is_study_symbol,
    month_range,
    months_from_listing,
    normalize_ts,
    parse_kline_csv,
    parse_metrics_csv,
)

# A real 2024 row (milliseconds) and a real 2025 row (microseconds), same shape.
ROW_MS = "1704067200000,42283.58,42554.57,42261.02,42475.23,1271.35,1704153599999,53956000.1,52341,600.1,25000.0,0"
ROW_US = "1735689600000000,93429.99,94903.00,93129.99,94419.76,1044.98,1735775999999999,98218000.5,44120,500.0,47000.0,0"


class TestNormalizeTs:
    def test_milliseconds_pass_through(self):
        assert normalize_ts("1704067200000") == 1704067200000

    def test_microseconds_are_scaled_down(self):
        # 2025-01-01 in the archive's post-switch unit must land on the same instant in ms.
        assert normalize_ts("1735689600000000") == 1735689600000

    def test_the_two_eras_agree_on_ordering(self):
        # The failure this prevents: an unnormalised 2025 bar sorts after the year 54000.
        assert normalize_ts(ROW_MS.split(",")[0]) < normalize_ts(ROW_US.split(",")[0])

    def test_accepts_int_as_well_as_str(self):
        assert normalize_ts(1704067200000) == 1704067200000


class TestIsStudySymbol:
    def test_ordinary_pair_is_kept(self):
        assert is_study_symbol("SOLUSDT")

    def test_delisted_pair_is_kept(self):
        # Survivorship-freedom is the reason we use the archive at all.
        assert is_study_symbol("SRMUSDT")

    def test_leveraged_tokens_are_dropped(self):
        for sym in ("1INCHUPUSDT", "1INCHDOWNUSDT", "ETHBULLUSDT", "ETHBEARUSDT"):
            assert not is_study_symbol(sym), sym

    def test_stable_and_fiat_bases_are_dropped(self):
        for sym in ("USDCUSDT", "BUSDUSDT", "FDUSDUSDT", "EURUSDT", "TRYUSDT"):
            assert not is_study_symbol(sym), sym

    def test_other_quotes_are_dropped(self):
        assert not is_study_symbol("ETHBTC")
        assert not is_study_symbol("SOLBTC")

    def test_a_coin_whose_name_ends_in_up_is_not_leveraged(self):
        # The suffix rule applies to the BASE, and only as a whole-token suffix.
        assert is_study_symbol("SUPERUSDT")
        assert is_study_symbol("JUPUSDT")


class TestMonthRange:
    def test_inclusive_both_ends(self):
        assert month_range("2024-11", "2025-02") == ["2024-11", "2024-12", "2025-01", "2025-02"]

    def test_single_month(self):
        assert month_range("2026-09", "2026-09") == ["2026-09"]

    def test_empty_when_reversed(self):
        assert month_range("2026-09", "2026-08") == []


class TestParseKlineCsv:
    def test_parses_both_eras_into_milliseconds(self):
        rows = parse_kline_csv(f"{ROW_MS}\n{ROW_US}")
        assert len(rows) == 2
        assert rows[0][0] == 1704067200000
        assert rows[1][0] == 1735689600000

    def test_header_row_is_skipped_not_stored_as_a_bar(self):
        header = ("open_time,open,high,low,close,volume,close_time,quote_volume,count,"
                  "taker_buy_volume,taker_buy_quote_volume,ignore")
        rows = parse_kline_csv(f"{header}\n{ROW_MS}")
        assert len(rows) == 1
        assert rows[0][0] == 1704067200000

    def test_fields_land_in_the_documented_order(self):
        (ts, o, h, low, c, vol, qvol, trades), = parse_kline_csv(ROW_MS)
        assert (o, h, low, c) == (42283.58, 42554.57, 42261.02, 42475.23)
        assert vol == 1271.35 and qvol == 53956000.1 and trades == 52341

    def test_a_damaged_row_does_not_lose_the_month(self):
        rows = parse_kline_csv(f"{ROW_MS}\nnot,a,real,row\n{ROW_US}")
        assert len(rows) == 2

    def test_blank_and_short_lines_ignored(self):
        assert parse_kline_csv("\n\n1,2,3\n") == []


class TestParseMetricsCsv:
    LINE = ("2020-09-01 00:00:00,BTCUSDT,39080.23100000,456144339.23360443,"
            "1.17547937,1.23012681,1.35731217,0.78373373")

    def test_parses_a_real_row(self):
        (ts, oi, oiv, top_acct, top_pos, glob, taker), = parse_metrics_csv(self.LINE)
        assert ts == 1598918400000                      # 2020-09-01T00:00:00Z
        assert oi == 39080.231 and oiv == 456144339.23360443
        assert (top_acct, top_pos, glob, taker) == (1.17547937, 1.23012681, 1.35731217, 0.78373373)

    def test_header_is_skipped(self):
        header = ("create_time,symbol,sum_open_interest,sum_open_interest_value,"
                  "count_toptrader_long_short_ratio,sum_toptrader_long_short_ratio,"
                  "count_long_short_ratio,sum_taker_long_short_vol_ratio")
        assert parse_metrics_csv(f"{header}\n{self.LINE}") == parse_metrics_csv(self.LINE)


class TestMonthsFromListing:
    XML = (
        "<ListBucketResult>"
        "<Contents><Key>data/spot/monthly/klines/SOLUSDT/1d/SOLUSDT-1d-2024-11.zip</Key></Contents>"
        "<Contents><Key>data/spot/monthly/klines/SOLUSDT/1d/SOLUSDT-1d-2024-11.zip.CHECKSUM</Key></Contents>"
        "<Contents><Key>data/spot/monthly/klines/SOLUSDT/1d/SOLUSDT-1d-2024-12.zip</Key></Contents>"
        "</ListBucketResult>"
    )

    def test_returns_months_once_each(self):
        # The .CHECKSUM sibling must not double every month.
        assert months_from_listing(self.XML, "SOLUSDT", "1d") == ["2024-11", "2024-12"]

    def test_does_not_match_another_symbol_or_interval(self):
        assert months_from_listing(self.XML, "SOLUSDT", "4h") == []
        assert months_from_listing(self.XML, "ETHUSDT", "1d") == []


class TestChecksum:
    def test_matches_the_sibling_file_format(self):
        import hashlib
        payload = b"binance"
        digest = hashlib.sha256(payload).hexdigest()
        assert checksum_matches(payload, f"{digest}  BTCUSDT-1d-2024-01.zip")

    def test_rejects_a_reissued_file(self):
        # Binance silently reissues corrected archives; a stale cache must be detected.
        assert not checksum_matches(b"new content", "0" * 64 + "  BTCUSDT-1d-2024-01.zip")


# ---------------------------------------------------------------------------
# --source s3 (2026-12-23). Fixture zips are built in the test; nothing touches the network.
# ---------------------------------------------------------------------------

def _zip_of(rows: list[str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("bars.csv", "\n".join(rows))
    return buf.getvalue()


def _bar(ts_ms: int, close: float = 2.0) -> str:
    return f"{ts_ms * 1000},1,3,0.5,{close},10,{ts_ms},{close * 10},5,0,0,0"


class FakeBucket:
    """Answers the listing and object URLs of an S3 bucket from a dict of key -> bytes."""

    def __init__(self, objects: dict[str, bytes]):
        self.objects = dict(objects)
        for k, v in objects.items():
            self.objects[k + ".CHECKSUM"] = f"{hashlib.sha256(v).hexdigest()}  x.zip".encode()
        self.gets: list[str] = []

    def __call__(self, url: str, timeout: int = 60) -> bytes | None:
        assert url.startswith(rd.S3_LIST), f"source s3 must only talk to the bucket: {url}"
        rest = url[len(rd.S3_LIST):]
        if rest.startswith("?"):
            q = {k: v[0] for k, v in urllib.parse.parse_qs(rest[1:]).items()}
            keys = sorted(k for k in self.objects
                          if k.startswith(q["prefix"]) and k > q.get("marker", ""))
            if q.get("delimiter"):
                names = sorted({k[len(q["prefix"]):].split("/")[0] for k in keys})
                return "".join(f"<Prefix>{q['prefix']}{n}/</Prefix>" for n in names).encode()
            return "".join(f"<Contents><Key>{k}</Key><Size>{len(self.objects[k])}</Size></Contents>"
                           for k in keys).encode()
        self.gets.append(rest)
        return self.objects.get(urllib.parse.unquote(rest[1:]))


def _key(sym: str, part: str, interval: str = "1h") -> str:
    kind = "daily" if len(part) == 10 else "monthly"
    return f"data/spot/{kind}/klines/{sym}/{interval}/{sym}-{interval}-{part}.zip"


NOV, DEC1, DEC2, DEC3 = 1793491200000, 1796083200000, 1796169600000, 1796256000000


@pytest.fixture
def bucket(monkeypatch):
    b = FakeBucket({
        _key("SOLUSDT", "2026-11"): _zip_of(["open_time,open,high,low,close,v,ct,qv,n,a,b,c", _bar(NOV)]),
        _key("SOLUSDT", "2026-12-01"): _zip_of([_bar(DEC1)]),
        _key("SOLUSDT", "2026-12-02"): _zip_of([_bar(DEC2)]),
        _key("SOLUSDT", "2026-12-03"): _zip_of([_bar(DEC3)]),
        _key("NVDABUSDT", "2026-11"): _zip_of([_bar(NOV)]),
    })
    monkeypatch.setattr(rd, "_get", b)
    return b


def _load(tmp_path, *extra: str) -> int:
    return rd.main(["--out", str(tmp_path / "m.db"), "klines", "--source", "s3", "--interval", "1h",
                    "--start", "2026-11", "--until", "2026-12-02", *extra])


class TestS3Source:
    def test_month_then_days_stopping_at_until(self, tmp_path, bucket):
        assert _load(tmp_path) == 0
        db = sqlite3.connect(tmp_path / "m.db")
        assert db.execute("SELECT symbol, ts, close, quote_volume FROM candles ORDER BY ts").fetchall() == [
            ("SOLUSDT", NOV, 2.0, 20.0), ("SOLUSDT", DEC1, 2.0, 20.0), ("SOLUSDT", DEC2, 2.0, 20.0)]
        assert {p for (p,) in db.execute("SELECT part FROM parts")} == {"2026-11", "2026-12-01", "2026-12-02"}

    def test_second_run_downloads_nothing(self, tmp_path, bucket):
        _load(tmp_path)
        bucket.gets.clear()
        assert _load(tmp_path) == 0
        assert bucket.gets == []

    @pytest.mark.parametrize("damage", ["truncated", "corrupt"])
    def test_a_damaged_file_is_not_recorded_and_is_retried(self, tmp_path, bucket, damage):
        key = _key("SOLUSDT", "2026-12-01")
        good = bucket.objects[key]
        real_get = bucket.__call__

        def damaged(url, timeout=60):
            body = real_get(url, timeout)
            if url.endswith("2026-12-01.zip"):
                return good[:-5] if damage == "truncated" else b"x" * len(good)
            return body

        rd._get = damaged                       # restored by the fixture's monkeypatch
        assert _load(tmp_path) == 1
        db = sqlite3.connect(tmp_path / "m.db")
        assert "2026-12-01" not in {p for (p,) in db.execute("SELECT part FROM parts")}
        rd._get = bucket
        assert _load(tmp_path) == 0
        assert db.execute("SELECT COUNT(*) FROM candles").fetchone() == (3,)

    def test_a_failed_listing_is_an_error_not_an_empty_history(self, bucket, monkeypatch):
        monkeypatch.setattr(rd, "_get", lambda *a, **k: None)
        with pytest.raises(OSError):
            rd.s3_files("SOLUSDT", "1h", "monthly")

    def test_default_source_still_uses_the_old_host(self, tmp_path, monkeypatch):
        seen = []
        monkeypatch.setattr(rd, "_get", lambda url, timeout=60: seen.append(url))
        rd.main(["--out", str(tmp_path / "m.db"), "klines", "--start", "2024-01", "--end", "2024-01",
                 "--symbols", "SOLUSDT"])
        assert seen == ["https://data.binance.vision/data/spot/monthly/klines/SOLUSDT/1d/SOLUSDT-1d-2024-01.zip"]


class TestPlanParts:
    def test_until_on_a_month_end_uses_the_monthly_file(self):
        assert rd.plan_parts({"2026-11": 1}, {"2026-11-30": 2}, "2026-11", "2026-11-30") == {"2026-11": 1}

    def test_until_inside_a_published_month_uses_days(self):
        # Taking the whole month would leak bars from after the study's end.
        assert rd.plan_parts({"2026-11": 1}, {"2026-11-01": 2, "2026-11-20": 3}, "2026-11", "2026-11-10") \
            == {"2026-11-01": 2}


class TestGuardExcluded:
    """The study universe and the live entry guard must refuse the same KINDS of asset."""

    @pytest.mark.parametrize("base,since,why", [
        ("NVDAB", "2026-06", "stock_token"), ("IWMB", "2026-11", "stock_token"),
        ("USDC", "2018-12", "stable_or_fiat"), ("EUR", "2020-01", "stable_or_fiat"),
        ("RLUSD", "2026-01", "stablecoin"), ("PAXG", "2020-08", "commodity"),
        ("WBTC", "2023-01", "wrapped"), ("LUNA", "2020-08", "denylist"), ("BTCUP", "2020-05", "leveraged"),
    ])
    def test_refused(self, base, since, why):
        assert rd.guard_excluded(base, since) == why

    @pytest.mark.parametrize("base,since", [
        ("ARB", "2023-03"), ("YB", "2025-10"), ("BB", "2024-05"), ("SHIB", "2021-05"),
        ("SYRUP", "2025-05"), ("JUP", "2024-01"), ("HYPE", "2026-09"), ("SRM", "2020-08"),
    ])
    def test_kept(self, base, since):
        assert rd.guard_excluded(base, since) is None

    def test_snapshot_tags_win_over_the_name_rule_but_hindsight_tags_do_not_count(self):
        snap = {"products": {
            "NEWB": {"tags": [], "name": "A real coin ending in B"},
            "OLD": {"tags": ["Monitoring"], "name": "Old coin"},
            "STKB": {"tags": ["Monitoring", "bStocks"], "name": "Stock"},
        }, "delisted": ["GONE"]}
        assert rd.guard_excluded("NEWB", "2026-10", snap) is None
        assert rd.guard_excluded("OLD", "2020-01", snap) is None     # survivorship
        assert rd.guard_excluded("GONE", "2020-01", snap) is None    # survivorship
        assert rd.guard_excluded("STKB", "2026-10", snap) == "stock_token"
