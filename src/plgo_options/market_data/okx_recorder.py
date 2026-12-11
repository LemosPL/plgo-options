"""OKX vs Deribit recorder: the touch of every ETH option of the next two quarterly
expiries on both venues, to measure whether OKX's book would make optimizer legs
cheaper than Deribit's (and by how much, at what size) before integrating OKX.

One tick (Cloud Scheduler: POST /api/okx-recorder/tick every 5 minutes):

    1) the next N quarterlies (default 2), from Deribit's instrument list
    2) both venues at the same moment, a handful of requests in all: Deribit's quotes
       (sizes included) from one WebSocket subscribe (deribit_quotes.QuoteFeed: every
       instrument's current quote arrives within ~0.1 s) plus its book summary (forward,
       mark vol); OKX's tickers plus its option summary per expiry (forward, mark vol)
       -- so the two venues' quotes are within ~1 s of each other
    3) one file, <root>/YYYY-MM-DD/HHMMSS.csv.gz, one row per venue and instrument:

        venue, expiry, strike, cp, bid, bid_amount, ask, ask_amount, mark_iv, forward,
        ts_ms, recv_ms

Prices are in ETH per 1 ETH of underlying on both venues (coin-quoted options), amounts
in ETH: a Deribit contract is 1 ETH, an OKX one 0.1 ETH (ctVal 1 x ctMult 0.1), so OKX's
sizes are converted. Files written before 8 Dec 2026 13:30 UTC were rewritten the same
way. mark_iv in %, forward in USD. ts_ms is the venue's clock, recv_ms
ours. ~260 rows, a few KB gzipped, per tick: ~2 MB a day at one tick per 5 minutes.
Public endpoints only, no API key; nothing here places an order.

A tick that fails on the network (no DNS, a timeout, a 429 or 5xx), or gets one venue only,
is taken again after RETRY_WAITS: on a laptop the tick launchd runs on wake comes before the
network (7-11 Dec 2026: 26 of ~130 hourly ticks lost to "nodename nor servname"). The whole
snapshot is retried, so both venues' quotes stay within a second of each other.
"""

from __future__ import annotations

import asyncio
import csv
import datetime as dt
import gzip
import io
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx
import pandas as pd

from .deribit_quotes import QuoteFeed
from .smile_recorder import API as DERIBIT_API, quarterlies

OKX_API = "https://www.okx.com/api/v5"
OKX_FAMILY = "ETH-USD"
OKX_CONTRACT_ETH = 0.1  # ETH-USD option: ctVal 1 x ctMult 0.1 (public/instruments)
RETRY_WAITS = (10.0, 30.0, 60.0)  # seconds before each retry: ~100 s in all, inside Cloud Run's 300 s
COLUMNS = ["venue", "expiry", "strike", "cp", "bid", "bid_amount", "ask", "ask_amount",
           "mark_iv", "forward", "ts_ms", "recv_ms"]


def data_root() -> Path:
    """OKX_RECORDER_DIR, else DB_DIR/okx_recorder (the persistent mount on Cloud Run),
    else data/cache/okx_recorder."""
    if os.environ.get("OKX_RECORDER_DIR"):
        return Path(os.environ["OKX_RECORDER_DIR"])
    if os.environ.get("DB_DIR"):
        return Path(os.environ["DB_DIR"]) / "okx_recorder"
    return Path("data/cache/okx_recorder")


def _num(x) -> float | None:
    """A quote field as a number; empty, missing or zero -> None (no quote)."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v or None


def _eth(contracts) -> float | None:
    """An OKX size in contracts -> ETH."""
    n = _num(contracts)
    return None if n is None else round(n * OKX_CONTRACT_ETH, 6)


def deribit_rows(quotes: dict[str, dict], summary: list[dict], recv_ms: int) -> list[dict]:
    """Deribit quotes (QuoteFeed.quotes) and book summary rows (forward, mark vol) -> rows."""
    summ = {s["instrument_name"]: s for s in summary}
    out = []
    for name, q in sorted(quotes.items()):
        _, e, k, cp = name.split("-")  # ETH-26MAR27-2000-C
        s = summ.get(name, {})
        out.append({"venue": "deribit", "expiry": dt.datetime.strptime(e, "%d%b%y").date().isoformat(),
                    "strike": float(k), "cp": cp,
                    "bid": _num(q.get("best_bid_price")), "bid_amount": _num(q.get("best_bid_amount")),
                    "ask": _num(q.get("best_ask_price")), "ask_amount": _num(q.get("best_ask_amount")),
                    "mark_iv": _num(s.get("mark_iv")), "forward": _num(s.get("underlying_price")),
                    "ts_ms": q.get("timestamp"), "recv_ms": recv_ms})
    return out


def okx_rows(day: str, tickers: list[dict], summary: list[dict], recv_ms: int) -> list[dict]:
    """OKX tickers and option summary (ETH-USD family) -> rows of one expiry ('2027-03-26')."""
    code = dt.date.fromisoformat(day).strftime("%y%m%d")
    summ = {s["instId"]: s for s in summary}
    out = []
    for t in tickers:
        parts = t["instId"].split("-")  # ETH-USD-270326-2000-C
        if len(parts) != 5 or parts[2] != code:
            continue
        s = summ.get(t["instId"], {})
        mv = _num(s.get("markVol"))
        out.append({"venue": "okx", "expiry": day, "strike": float(parts[3]), "cp": parts[4],
                    "bid": _num(t.get("bidPx")), "bid_amount": _eth(t.get("bidSz")),
                    "ask": _num(t.get("askPx")), "ask_amount": _eth(t.get("askSz")),
                    "mark_iv": mv * 100 if mv else None, "forward": _num(s.get("fwdPx")),
                    "ts_ms": int(t["ts"]) if t.get("ts") else None, "recv_ms": recv_ms})
    return out


async def _okx(c: httpx.AsyncClient, day: str) -> list[dict]:
    code = dt.date.fromisoformat(day).strftime("%y%m%d")
    tk, sm = await asyncio.gather(
        c.get(f"{OKX_API}/market/tickers", params={"instType": "OPTION", "instFamily": OKX_FAMILY}),
        c.get(f"{OKX_API}/public/opt-summary", params={"instFamily": OKX_FAMILY, "expTime": code}))
    for r in (tk, sm):
        r.raise_for_status()
        if r.json().get("code") != "0":
            raise RuntimeError(f"OKX {r.url}: {r.json().get('msg')}")
    return okx_rows(day, tk.json()["data"], sm.json()["data"], int(time.time() * 1000))


async def _deribit(c: httpx.AsyncClient, names: list[str],
                   feed_fn: Callable[[], QuoteFeed] = QuoteFeed) -> list[dict]:
    feed = feed_fn()
    try:
        summary = c.get(f"{DERIBIT_API}/get_book_summary_by_currency", params={"currency": "ETH", "kind": "option"})
        ok, r = await asyncio.gather(feed.start(names), summary)
        if not ok:
            raise RuntimeError(f"quote feed did not start: {feed.error}")
        quotes = dict(feed.quotes)
    finally:
        await feed.close()
    r.raise_for_status()
    return deribit_rows(quotes, r.json()["result"], int(time.time() * 1000))


async def snapshot(n_expiries: int = 2) -> tuple[list[dict], list[str]]:
    """Both venues' rows of the next n quarterlies, and per-venue errors (one venue
    failing keeps the other's rows)."""
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.get(f"{DERIBIT_API}/get_instruments",
                        params={"currency": "ETH", "kind": "option", "expired": "false"})
        r.raise_for_status()
        inst = r.json()["result"]
        expiries = quarterlies(inst, n_expiries, time.time())
        names = [i["instrument_name"] for i in inst if i["instrument_name"].split("-")[1] in expiries]
        days = [dt.datetime.strptime(e, "%d%b%y").date().isoformat() for e in expiries]
        got = await asyncio.gather(_deribit(c, names), *(_okx(c, d) for d in days), return_exceptions=True)
    rows, errors = [], []
    for what, g in zip(["deribit"] + [f"okx {d}" for d in days], got):
        if isinstance(g, BaseException):
            errors.append(f"{what}: {type(g).__name__}: {g}")
        else:
            rows += g
    return rows, errors


def write(rows: list[dict], root: Path, now: dt.datetime) -> Path:
    path = root / f"{now:%Y-%m-%d}" / f"{now:%H%M%S}.csv.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=COLUMNS)
    w.writeheader()
    w.writerows(rows)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(gzip.compress(buf.getvalue().encode()))
    tmp.replace(path)  # readers never see a half-written tick
    return path


def transient(ex: BaseException) -> bool:
    """A failure the next try may not see: the network (DNS, connect, timeout) or a 429 / 5xx."""
    if isinstance(ex, httpx.HTTPStatusError):
        return ex.response.status_code == 429 or ex.response.status_code >= 500
    return isinstance(ex, (httpx.TransportError, OSError, asyncio.TimeoutError))


async def record_tick(root: Path | None = None, n_expiries: int = 2, waits: tuple[float, ...] = RETRY_WAITS,
                      sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                      snapshot_fn: Callable[[int], Awaitable[tuple[list[dict], list[str]]]] | None = None) -> dict:
    """One tick: the snapshot, taken again after each of ``waits`` while it fails on the network or
    misses a venue; the best one got (most rows) is written. ``retries`` says how many it took."""
    root = root or data_root()
    snap = snapshot_fn or snapshot
    best: tuple[list[dict], list[str]] | None = None
    failed: list[str] = []
    tries = 0
    for i, wait in enumerate((0.0, *waits)):
        if wait:
            await sleep(wait)
        tries = i
        try:
            rows, errors = await snap(n_expiries)
        except Exception as ex:
            if not transient(ex):
                raise
            failed.append(f"{type(ex).__name__}: {ex}")
            continue
        if best is None or len(rows) > len(best[0]):
            best = (rows, errors)
        if not errors:
            break
    if best is None or not best[0]:
        why = "; ".join(best[1]) if best else failed[-1]
        raise RuntimeError(f"{why} (after {tries + 1} tries)")
    rows, errors = best
    now = dt.datetime.now(dt.timezone.utc)
    path = write(rows, root, now)
    n = {v: sum(r["venue"] == v for r in rows) for v in ("deribit", "okx")}
    return {"asof": now.isoformat(timespec="seconds"), "file": str(path), "rows": n,
            "expiries": sorted({r["expiry"] for r in rows}), "errors": errors, "retries": tries}


def days(root: Path | None = None) -> dict[str, dict]:
    """{day: {files, MB}} recorded under root."""
    root = root or data_root()
    if not root.exists():
        return {}
    out = {}
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        fs = list(d.glob("*.csv.gz"))
        out[d.name] = {"files": len(fs), "MB": round(sum(f.stat().st_size for f in fs) / 1e6, 2)}
    return out


def load(root: Path | None = None, day: str | None = None) -> pd.DataFrame:
    """Every recorded row (or one UTC day's), with the tick's time as ``tick``."""
    root = root or data_root()
    frames = []
    for f in sorted(root.glob(f"{day or '*'}/*.csv.gz")):
        try:
            df = pd.read_csv(f)
        except (OSError, ValueError, EOFError):
            continue
        df["tick"] = f"{f.parent.name}T{f.name[:6]}"
        frames.append(df)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=COLUMNS + ["tick"])


def compare(df: pd.DataFrame) -> pd.DataFrame:
    """One row per tick and instrument quoted on both venues: each venue's touch and
    OKX's edge in USD per ETH (ask_edge > 0: OKX's ask is cheaper; bid_edge > 0: OKX's
    bid is richer), at Deribit's forward. No fees."""
    if df.empty:
        return pd.DataFrame()
    key = ["tick", "expiry", "strike", "cp"]
    d = df[df.venue == "deribit"].set_index(key)
    o = df[df.venue == "okx"].set_index(key)
    m = d.join(o, lsuffix="_dbt", rsuffix="_okx", how="inner").reset_index()
    m["ask_edge_usd"] = (m.ask_dbt - m.ask_okx) * m.forward_dbt
    m["bid_edge_usd"] = (m.bid_okx - m.bid_dbt) * m.forward_dbt
    return m


def summarize(df: pd.DataFrame) -> dict:
    """How often, and by how much, OKX's touch beat Deribit's, per expiry."""
    m = compare(df)
    if m.empty:
        return {}
    out = {}
    for e, g in m.groupby("expiry"):
        a = g.dropna(subset=["ask_edge_usd"])
        b = g.dropna(subset=["bid_edge_usd"])
        out[e] = {"ticks": int(g.tick.nunique()), "pairs": int(len(g)),
                  "okx_ask_better_pct": round(100 * (a.ask_edge_usd > 0).mean(), 1) if len(a) else None,
                  "okx_ask_edge_usd_median": round(float(a.ask_edge_usd.median()), 2) if len(a) else None,
                  "okx_bid_better_pct": round(100 * (b.bid_edge_usd > 0).mean(), 1) if len(b) else None,
                  "okx_bid_edge_usd_median": round(float(b.bid_edge_usd.median()), 2) if len(b) else None}
    return out
