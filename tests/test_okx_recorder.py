"""OKX vs Deribit recorder: both venues' rows of one expiry, one file a tick, the comparison."""

from __future__ import annotations

import asyncio
import datetime as dt

from plgo_options.market_data import okx_recorder as rec
from plgo_options.web.routes import okx_recorder as routes

DBT_QUOTES = {
    "ETH-26MAR27-2000-C": {"timestamp": 1, "best_bid_price": 0.050, "best_bid_amount": 100.0,
                           "best_ask_price": 0.052, "best_ask_amount": 50.0},
    "ETH-26MAR27-1500-P": {"timestamp": 1, "best_bid_price": 0.0, "best_bid_amount": 0.0,
                           "best_ask_price": 0.030, "best_ask_amount": 20.0},
}
DBT_SUMMARY = [{"instrument_name": "ETH-26MAR27-2000-C", "mark_iv": 70.0, "underlying_price": 2000.0},
               {"instrument_name": "ETH-26MAR27-1500-P", "mark_iv": 80.0, "underlying_price": 2000.0}]
OKX_TICKERS = [
    {"instId": "ETH-USD-270326-2000-C", "bidPx": "0.049", "bidSz": "300", "askPx": "0.051", "askSz": "400", "ts": "2"},
    {"instId": "ETH-USD-270326-1500-P", "bidPx": "0.028", "bidSz": "10", "askPx": "0.031", "askSz": "10", "ts": "2"},
    {"instId": "ETH-USD-261225-2000-C", "bidPx": "0.01", "bidSz": "1", "askPx": "0.02", "askSz": "1", "ts": "2"},
]
OKX_SUMMARY = [{"instId": "ETH-USD-270326-2000-C", "markVol": "0.69", "fwdPx": "2001.5"}]


def _rows():
    return (rec.deribit_rows(DBT_QUOTES, DBT_SUMMARY, 10)
            + rec.okx_rows("2027-03-26", OKX_TICKERS, OKX_SUMMARY, 11))


def test_rows_of_both_venues_share_expiry_strike_and_units():
    d = rec.deribit_rows(DBT_QUOTES, DBT_SUMMARY, 10)
    o = rec.okx_rows("2027-03-26", OKX_TICKERS, OKX_SUMMARY, 11)
    assert [r["expiry"] for r in d + o] == ["2027-03-26"] * 4  # the other expiry is left out
    p = next(r for r in d if r["cp"] == "P")
    assert p["bid"] is None and p["bid_amount"] is None  # no bid, not a zero bid
    assert next(r for r in d if r["cp"] == "C")["forward"] == 2000.0
    c = next(r for r in o if r["cp"] == "C")
    assert (c["strike"], c["ask"], c["ask_amount"], c["forward"]) == (2000.0, 0.051, 40.0, 2001.5)  # 400 x 0.1 ETH
    assert abs(c["mark_iv"] - 69.0) < 1e-9
    assert set(d[0]) == set(rec.COLUMNS)


def test_a_tick_is_one_file_and_compare_pairs_the_venues(tmp_path):
    rec.write(_rows(), tmp_path, dt.datetime(2026, 12, 7, 12, 0, tzinfo=dt.timezone.utc))
    assert rec.days(tmp_path)["2026-12-07"]["files"] == 1
    df = rec.load(tmp_path)
    assert len(df) == 4 and set(df.venue) == {"deribit", "okx"}
    m = rec.compare(df).set_index("cp")
    assert abs(m.loc["C", "ask_edge_usd"] - 0.001 * 2000) < 1e-9   # OKX's ask $2 cheaper
    assert abs(m.loc["C", "bid_edge_usd"] + 0.001 * 2000) < 1e-9   # and its bid $2 worse
    s = rec.summarize(df)["2027-03-26"]
    assert s["pairs"] == 2 and s["okx_ask_better_pct"] == 50.0 and s["okx_bid_better_pct"] == 0.0


def test_route_stops_after_its_end_date(monkeypatch):
    monkeypatch.setattr(routes, "SIGNALS_TOKEN", "")
    assert asyncio.run(routes.tick(until="2020-01-01", x_signals_token=None)) == {
        "skipped": "recording ended on 2020-01-01"}


class _Feed:
    def __init__(self):
        self.quotes, self.error, self.closed, self.names = {}, None, False, None

    async def start(self, names, timeout=5.0, extra=()):
        self.names = list(names)
        self.quotes = {n: DBT_QUOTES[n] for n in names}
        return True

    async def close(self):
        self.closed = True


class _Client:
    async def get(self, url, params=None):
        class R:
            def raise_for_status(self): pass
            def json(self): return {"result": DBT_SUMMARY}
        return R()


def test_deribit_side_is_one_quote_feed_and_one_summary_call():
    feed = _Feed()
    rows = asyncio.run(rec._deribit(_Client(), list(DBT_QUOTES), feed_fn=lambda: feed))
    assert feed.names == list(DBT_QUOTES) and feed.closed
    assert len(rows) == 2 and {r["mark_iv"] for r in rows} == {70.0, 80.0}


def _snaps(*outcomes):
    """A snapshot_fn giving each outcome in turn: an exception to raise, or (rows, errors)."""
    left = list(outcomes)

    async def snap(n):
        x = left.pop(0)
        if isinstance(x, BaseException):
            raise x
        return x
    return snap, left


def test_a_tick_lost_to_the_network_is_taken_again(tmp_path):
    import httpx
    import pytest
    waited = []

    async def sleep(s):
        waited.append(s)
    dns = httpx.ConnectError("[Errno 8] nodename nor servname provided, or not known")
    snap, left = _snaps(dns, httpx.ConnectTimeout(""), (_rows(), []))
    out = asyncio.run(rec.record_tick(tmp_path, waits=(10, 30, 60), sleep=sleep, snapshot_fn=snap))
    assert out["retries"] == 2 and waited == [10, 30] and out["rows"] == {"deribit": 2, "okx": 2} and not left
    assert rec.days(tmp_path)[out["asof"][:10]]["files"] == 1

    # one venue missing: taken again; still missing after the last try, the best one is written
    dbt_only = [r for r in _rows() if r["venue"] == "deribit"]
    snap, left = _snaps((dbt_only, ["okx 2027-03-26: ReadTimeout"]), (_rows(), []))
    assert asyncio.run(rec.record_tick(tmp_path, waits=(1,), sleep=sleep, snapshot_fn=snap))["rows"]["okx"] == 2
    snap, left = _snaps((dbt_only, ["okx: x"]), ([], ["deribit: y", "okx: x"]))
    out = asyncio.run(rec.record_tick(tmp_path, waits=(1,), sleep=sleep, snapshot_fn=snap))
    assert out["rows"] == {"deribit": 2, "okx": 0} and out["errors"] == ["okx: x"] and out["retries"] == 1

    # the network down throughout: fails after every try; a bug is not retried
    snap, left = _snaps(dns, dns)
    with pytest.raises(RuntimeError, match=r"nodename.*after 2 tries"):
        asyncio.run(rec.record_tick(tmp_path, waits=(1,), sleep=sleep, snapshot_fn=snap))
    snap, left = _snaps(KeyError("result"), (_rows(), []))
    with pytest.raises(KeyError):
        asyncio.run(rec.record_tick(tmp_path, waits=(1,), sleep=sleep, snapshot_fn=snap))
    assert len(left) == 1
    req = httpx.Request("GET", "https://www.okx.com")
    assert rec.transient(httpx.HTTPStatusError("", request=req, response=httpx.Response(503, request=req)))
    assert not rec.transient(httpx.HTTPStatusError("", request=req, response=httpx.Response(400, request=req)))
