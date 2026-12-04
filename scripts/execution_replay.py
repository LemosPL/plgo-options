#!/usr/bin/env python3
"""Replay the execution bot's threshold rule on recorded quotes, for several start thresholds.

The bot (execution/bot.py) prices each option every 5 seconds against the expiry's smoothing
spline and takes the top of the book when its cost, fee included, is under a threshold that
ramps from start_vp to end_vp, then holds hard_vp in the final hour. This replays the same
decision (execution/threshold.decide, unchanged) on the books it would have seen:

  * every strike's top of book with its size, at each 5-second step, rebuilt from the quote
    recorder (each file starts with every quote, then one row per change);
  * marks, open interest and the future from the smile recorder's 5-minute snapshots (the
    future moved with the index in between; Deribit's mark vol interpolated);
  * one spline per step for the expiry (smile_fit.otm_quotes + spline_smile, as the bot).

Step 1 (--precompute, slow: ~60 ms a fit, run once, all cores) caches, for each step, the
index and each leg's fair value, vol, vega, whether it is inside the spline, its top of
book and Deribit's mark vol, an hour a file under data/cache/execution_replay/<expiry>/.

Step 2 (default) works the same parent orders from each window start (every --every hours
with a full window recorded) for each start threshold, with the bot's cap and rest after a
fill, and reports per threshold, over the windows:

  * filled share, and hours until the last leg finished;
  * cost per contract against the spline, Deribit's mark and the fee, in vol points
    (the cost over the filled contracts' vega), as the Execution Bot page shows;
  * shortfall against arrival: each fill against the leg's fair value when the order
    started, which adds what the market did while we waited (the spline moves with it,
    so the cost against the spline leaves it out). Noisy: it is mostly the market's drift.

--validate replays the 9 Nov 2026 paper run (orders 16-19, start 0.5) and prints it next to
the fills the bot recorded, to check the replay sees what the bot saw.

Caveats: the recording never saw our takes, so what a take consumed stays consumed only until
the maker changes that quote, then counts as refilled at the recorded price (a maker who was
really hit may requote worse); the bot's own feed and the recorder's are two
WebSocket connections, so the same second can differ slightly.

    .venv/bin/python -u scripts/execution_replay.py --precompute
    .venv/bin/python -u scripts/execution_replay.py --validate
    .venv/bin/python -u scripts/execution_replay.py --starts 0.3,0.35,0.4,0.45,0.5
    .venv/bin/python -u scripts/execution_replay.py --ramps 0.3/0.5/0.9,0.5/0.7/0.9,0.5/0.7/1.2 --hours-list 6,12,24

--ramps scores each start/end/hard ramp and deadline all-in: the fills against the spline, the fees,
and what was left at the deadline crossed at the touch then (a lower bound for a large remainder).
Steps where the spline is off its quotes are skipped, as the bot's guard does.

6-17 Nov 2026, the 9 Nov order (15,979 contracts, 25DEC26), paired against 0.5/0.7/0.9 per window:
0.5/0.7/1.2 is $100-190 cheaper (about 1 s.e.), 0.3/0.5/0.9 and 0.7/0.9/1.2 cost $1.4-2k more;
24 h deadlines cost ~0.9 vol points all-in against ~1.0 at 12 h, ~1.14 at 6 h, ~1.17 at 2 h and ~1.20 at 1.5 h; fees are about
60% of the fills' cost; Saturday windows fill under 10% (the remainder dominates).
Without the deep ITM 2200 put (--drop 2200-P; its book is wide, it is what is left over): ~0.95 vp all-in at
2 h, ~0.91 at 6 h, ~0.71 at 24 h; the fills ~0.6 vp with the fee, the rest crossed at the deadline ~1.1 vp.
--finals (the hard limit's final stretch as a share of the order's life, 20 Nov 2026, same order): barely
matters: at 2 h, 0.946 vp all-in with the final hour, 0.940 with 30 min, 0.937 with 12 min (fewer fills, more left
over); at 24 h, 0.709 with the final hour, 0.695 with the last 6 h. Within the noise: the bot keeps the final hour.
--floors (30 Nov 2026, same order, 0.5/0.7/0.9; threshold.TICK_FLOOR): the fee + one tick floor in the final hour
only fills 80-84% instead of 67-74% at 2-24 h for $40-300 more all-in (<= 0.01 vp); always on, 80-89% but 1-5% more.
--markets (4 Dec 2026, same order, 0.5/0.7/0.9, windows every hour; threshold.MARKET_Q): the threshold never under the
last hour's 10% cheapest touch is $105 cheaper all-in per window at 2 h (s.e. $21, 1.178 -> 1.174 vp) and $512 at 6 h
(s.e. $161, 1.161 -> 1.138 vp); the 25% quantile, $139 at 2 h but only $47 (s.e. $209) at 6 h. These calm weeks
rarely sit above the ramp: the case for it is a wide day (4 Dec: nothing filled under 0.5-0.6 vp for 3 hours).
"""

from __future__ import annotations

import argparse
import datetime as dt
import glob
import gzip
import json
import math
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plgo_options.execution.models import BookDepth  # noqa: E402
from plgo_options.execution import threshold  # noqa: E402
from plgo_options.execution.threshold import MAX_FIT_ERROR, ThresholdOrder, decide  # noqa: E402
from plgo_options.pricing.exchange_quotes import deribit_option_fee_usd  # noqa: E402
from plgo_options.pricing.smile_fit import fit_error, otm_quotes, spline_fair, spline_smile  # noqa: E402

QUOTES = ROOT / "data" / "cache" / "quote_recorder"
SMILES = ROOT / "data" / "cache" / "smile_recorder"
CACHE = ROOT / "data" / "cache" / "execution_replay"
STEP, COOLDOWN, H = 5.0, 120.0, 3600.0   # the bot's rest after a fill (execution/bot.py)
# The 9 Nov 2026 paper run: Optimizer v2's Thursday solution on 25DEC26, the box left out
LEGS = [("ETH-25DEC26-2000-P", "buy", 5000), ("ETH-25DEC26-2200-P", "sell", 2573),
        ("ETH-25DEC26-2400-C", "buy", 5000), ("ETH-25DEC26-2500-C", "buy", 3406)]
FIELDS = ("fair", "iv", "vega", "inside", "bid", "bsize", "ask", "asize", "mark_iv")


# ---------- step 1: the books and the spline at every step ----------
def _quote_files() -> list[tuple[float, Path]]:
    out = []
    for p in sorted(QUOTES.glob("*/*.csv.gz")):
        day, hms = p.parent.name, p.name[:6]
        t = dt.datetime.strptime(day + hms, "%Y-%m-%d%H%M%S").replace(tzinfo=dt.timezone.utc).timestamp()
        out.append((t, p))
    return out


def _smile_snaps(expiry: str) -> list[tuple[float, Path]]:
    out = []
    for p in sorted(SMILES.glob("*/*.json.gz")):
        day, hms = p.parent.name, p.name[:6]
        try:
            t = dt.datetime.strptime(day + hms, "%Y-%m-%d%H%M%S").replace(tzinfo=dt.timezone.utc).timestamp()
        except ValueError:
            continue
        out.append((t, p))
    return out


def _load_snap(p: Path, expiry: str) -> tuple[float, dict[str, dict]]:
    d = json.loads(gzip.decompress(p.read_bytes()))
    return (d["t0"] + d["t1"]) / 2, {b["instrument_name"]: b for b in d["books"].get(expiry, [])}


def _hour(args: tuple[str, float, list[str]]) -> str:
    """Cache one hour of steps: index, and per leg FIELDS (NaN where there is no fit)."""
    expiry, h0, legs = args
    out = CACHE / expiry / f"{dt.datetime.fromtimestamp(h0, dt.timezone.utc):%Y%m%d%H}.npz"
    if out.exists() and "fit" in np.load(out).files:   # older hours lack the fit error: redone
        return f"{out.name} cached"
    files = [(t, p) for t, p in _quote_files() if h0 - 120 <= t < h0 + H]
    snaps = [(t, p) for t, p in _smile_snaps(expiry) if h0 - 900 <= t < h0 + H + 900]
    steps = np.arange(h0, h0 + H, STEP)
    S = np.full(len(steps), np.nan)
    fit = np.full(len(steps), np.nan)   # the spline's RMS distance from its quotes, in half-spreads (the bot's guard)
    data = {f: np.full((len(steps), len(legs)), np.nan) for f in FIELDS}
    if not files or len(snaps) < 2:
        np.savez_compressed(out, steps=steps, S=S, fit=fit, **data)
        return f"{out.name} no data"
    loaded = [_load_snap(p, expiry) for _, p in snaps]
    snap_t = np.array([t for t, _ in loaded])
    snap_books = [b for _, b in loaded]
    marks = {n: np.array([b[n]["mark_iv"] if n in b else np.nan for b in snap_books]) for n in legs}
    name_ok = lambda n: n == "index" or f"-{expiry}-" in n  # noqa: E731
    frames = []
    for i, (t, p) in enumerate(files):
        try:
            f = pd.read_csv(p)
        except Exception:
            continue
        f = f[f.instrument.map(name_ok)]
        frames.append((t, files[i + 1][0] if i + 1 < len(files) else t + 60, f.sort_values("recv_ms")))
    for j, t in enumerate(steps):
        cur = [fr for fr in frames if fr[0] <= t + 1e-9][-1:]  # the file covering t, or the last before it
        if not cur or t - cur[0][0] > 75:                     # no file within a minute: a gap
            continue
        f = cur[0][2]
        state = f[f.recv_ms <= t * 1000].groupby("instrument").last()
        if "index" not in state.index:
            continue
        S_t = float(state.loc["index", "bid"])
        k = int(np.searchsorted(snap_t, t, side="right")) - 1
        if k < 0 or t - snap_t[k] > 900:
            continue
        books0 = snap_books[k]
        idx0 = next(iter(books0.values()))["index_price"] if books0 else None
        if not idx0:
            continue
        books = []
        for name, b in books0.items():
            r = state.loc[name] if name in state.index else None
            bid = float(r.bid) if r is not None and pd.notna(r.bid) and r.bid > 0 else None
            ask = float(r.ask) if r is not None and pd.notna(r.ask) and r.ask > 0 else None
            ba = float(r.bid_amount) if r is not None and pd.notna(r.bid_amount) else 0.0
            aa = float(r.ask_amount) if r is not None and pd.notna(r.ask_amount) else 0.0
            books.append({**b, "best_bid_price": bid, "best_ask_price": ask, "best_bid_amount": ba,
                          "best_ask_amount": aa, "estimated_delivery_price": S_t, "index_price": S_t,
                          "underlying_price": b["underlying_price"] * S_t / idx0})
        now = dt.datetime.fromtimestamp(t, dt.timezone.utc)
        try:
            q = otm_quotes(expiry, books, now)
            smile = spline_smile(q) if q is not None else None
        except Exception:
            q = None
        if q is None or smile is None:
            continue
        S[j] = S_t
        fit[j] = fit_error(q, smile)[0]
        by = {b["instrument_name"]: b for b in books}
        for i, name in enumerate(legs):
            b = by.get(name)
            if b is None:
                continue
            _, _, K, cp = name.split("-")
            fv = spline_fair(q, float(K), cp, smile)
            m = marks[name]
            ok = np.isfinite(m)
            data["mark_iv"][j, i] = np.interp(t, snap_t[ok], m[ok]) if ok.sum() >= 2 else np.nan
            data["fair"][j, i], data["iv"][j, i], data["vega"][j, i] = fv["fair"], fv["iv"], fv["vega"]
            data["inside"][j, i] = float(fv["inside"])
            for fld, key in (("bid", "best_bid_price"), ("bsize", "best_bid_amount"),
                             ("ask", "best_ask_price"), ("asize", "best_ask_amount")):
                data[fld][j, i] = b[key] if b[key] is not None else np.nan
    np.savez_compressed(out, steps=steps, S=S, fit=fit, **data)
    return f"{out.name} {int(np.isfinite(S).sum())}/{len(steps)} steps"


def precompute(expiry: str, legs: list[str], workers: int) -> None:
    (CACHE / expiry).mkdir(parents=True, exist_ok=True)
    files = _quote_files()
    h_first = math.floor(files[0][0] / H) * H
    h_last = math.floor(files[-1][0] / H) * H - H     # the last full hour
    hours = np.arange(h_first, h_last + H, H)
    print(f"{len(hours)} hours, {workers} workers", flush=True)
    with ProcessPoolExecutor(workers) as ex:
        for msg in ex.map(_hour, [(expiry, float(h), legs) for h in hours]):
            print(msg, flush=True)


def load(expiry: str) -> tuple[np.ndarray, np.ndarray, dict[str, np.ndarray]]:
    """The cached steps. A step whose spline is off its quotes (fit > MAX_FIT_ERROR) has no fit, as the
    bot then waits: its S is NaN (mostly around Deribit's 08:00 UTC expiry)."""
    parts = [np.load(p) for p in sorted((CACHE / expiry).glob("*.npz"))]
    steps = np.concatenate([p["steps"] for p in parts])
    S = np.concatenate([p["S"] for p in parts])
    fit = np.concatenate([p["fit"] if "fit" in p.files else np.full(len(p["steps"]), np.nan) for p in parts])
    S = np.where(fit > MAX_FIT_ERROR, np.nan, S)
    data = {f: np.concatenate([p[f] for p in parts]) for f in FIELDS}
    return steps, S, data


# ---------- step 2: work the orders ----------
def work(steps, S, data, legs, t0: float, hours: float, start_vp: float, end_vp: float,
         hard_vp: float, cap: float, cooldown: float = COOLDOWN, market_q: float = 0.0) -> dict | None:
    """One window from t0: the fills of each leg, and the arrival fair values.

    What a take consumed stays consumed while the recorded quote is unchanged (same price and
    size as when we took): the recording never saw our paper takes, so without this a short
    rest would take the same contracts again. A changed quote counts as the maker refilling."""
    j0 = int(np.searchsorted(steps, t0))
    j1 = int(np.searchsorted(steps, t0 + hours * H))
    if j1 >= len(steps) or j0 >= j1:
        return None
    cover = float(np.isfinite(S[j0:j1]).mean())
    first = [next((j for j in range(j0, j1) if np.isfinite(data["fair"][j, i])), None) for i in range(len(legs))]
    if any(f is None for f in first):
        return None
    arrival = [(data["fair"][f, i], data["vega"][f, i]) for i, f in enumerate(first)]
    orders = [ThresholdOrder(id=i, instrument=n, side=side, qty=float(q), filled=0.0, created_ts=t0,
                             deadline_ts=t0 + hours * H, start_vp=start_vp, end_vp=end_vp,
                             hard_vp=hard_vp, cap=cap) for i, (n, side, q) in enumerate(legs)]
    last_fill = [-1e18] * len(legs)
    taken: list[tuple | None] = [None] * len(legs)   # (price, recorded size, contracts we took)
    fills: list[dict] = []
    done_ts = [None] * len(legs)
    # threshold.MARKET_*: the touch's cost sampled once a minute (the bot's recorded ticks), its quantile
    seen: list[list[tuple[float, float]]] = [[] for _ in legs]
    market: list[float | None] = [None] * len(legs)
    next_sample = t0
    for j in range(j0, j1):
        if not np.isfinite(S[j]):
            continue
        t = float(steps[j])
        if market_q > 0 and t >= next_sample:
            next_sample = t + 60.0
            for i, o in enumerate(orders):
                px = data["ask"][j, i] if o.side == "buy" else data["bid"][j, i]
                if o.remaining <= 0 or not np.isfinite(px) or not np.isfinite(data["fair"][j, i]):
                    continue
                seen[i].append((t, threshold.level_cost(o.side, float(px), float(S[j]), float(data["fair"][j, i]))
                                / float(data["vega"][j, i])))
                seen[i] = [x for x in seen[i] if x[0] > t - threshold.MARKET_LOOKBACK]
                market[i] = threshold.market_vp([c for _, c in seen[i]], market_q)
        for i, o in enumerate(orders):
            if o.remaining <= 0 or t - last_fill[i] < cooldown or not np.isfinite(data["fair"][j, i]):
                continue
            fair = dict(fair=data["fair"][j, i], iv=data["iv"][j, i], vega=data["vega"][j, i],
                        inside=bool(data["inside"][j, i]))
            bid, ask = data["bid"][j, i], data["ask"][j, i]
            bsz, asz = data["bsize"][j, i], data["asize"][j, i]
            px, sz = (ask, asz) if o.side == "buy" else (bid, bsz)
            left = sz
            if taken[i] is not None and taken[i][:2] == (px, sz):
                left = sz - taken[i][2]                      # the same quote we already hit
            if o.side == "buy":
                asz = left
            else:
                bsz = left
            bids = [(bid, bsz)] if np.isfinite(bid) and bsz > 0 else []
            asks = [(ask, asz)] if np.isfinite(ask) and asz > 0 else []
            d = decide(o, t, fair, float(S[j]), BookDepth(o.instrument, bids, asks, None, t), market=market[i])
            if d.action != "take":
                continue
            usd = d.limit_price * S[j]
            sign = 1.0 if o.side == "buy" else -1.0
            mark_usd = fair["fair"] + (data["mark_iv"][j, i] - fair["iv"] * 100) * fair["vega"]
            fills.append(dict(leg=i, ts=t, qty=d.qty, vega=fair["vega"], vega0=arrival[i][1],
                              spline=sign * (usd - fair["fair"]), mark=sign * (usd - mark_usd),
                              fee=deribit_option_fee_usd(float(S[j]), usd), arrival=sign * (usd - arrival[i][0]),
                              theta=d.theta_vp))
            orders[i] = o = replace(o, filled=o.filled + d.qty)
            last_fill[i] = t
            prev = taken[i][2] if taken[i] is not None and taken[i][:2] == (px, sz) else 0.0
            taken[i] = (px, sz, prev + d.qty)
            if o.remaining <= 0:
                done_ts[i] = t
    # What is left at the deadline, crossed at the touch on the last step with a fit (top-of-book price for
    # all of it, so a lower bound): puts a slow, cheap ramp on the same footing as one that finishes.
    finish = 0.0
    jl = next((j for j in range(j1 - 1, j0 - 1, -1) if np.isfinite(S[j])), None)
    for i, o in enumerate(orders):
        if o.remaining <= 0 or jl is None or not np.isfinite(data["fair"][jl, i]):
            continue
        px = data["ask"][jl, i] if o.side == "buy" else data["bid"][jl, i]
        if not np.isfinite(px):
            continue
        usd = px * S[jl]
        sign = 1.0 if o.side == "buy" else -1.0
        finish += o.remaining * (sign * (usd - data["fair"][jl, i]) + deribit_option_fee_usd(float(S[jl]), usd))
    return dict(t0=t0, cover=cover, fills=fills, orders=orders, done_ts=done_ts, finish=finish,
                qty_vega=sum(o.qty * arrival[i][1] for i, o in enumerate(orders)))


def vp(fills: list[dict], key: str, w: str = "vega") -> float:
    v = sum(f["qty"] * f[w] for f in fills)
    return sum(f["qty"] * f[key] for f in fills) / v if v else float("nan")


def summarize(run: dict, legs) -> dict:
    f = run["fills"]
    qty = sum(q for _, _, q in legs)
    filled = sum(o.filled for o in run["orders"])
    hrs = [(d - run["t0"]) / H for d in run["done_ts"] if d is not None]
    return dict(filled=filled / qty, all_done=all(d is not None for d in run["done_ts"]),
                hours=max(hrs) if len(hrs) == len(legs) else float("nan"),
                spline=vp(f, "spline"), mark=vp(f, "mark"), fee=vp(f, "fee"),
                arrival=vp(f, "arrival", "vega0"), usd_spline=sum(x["qty"] * x["spline"] for x in f),
                usd_mark=sum(x["qty"] * x["mark"] for x in f), usd_fee=sum(x["qty"] * x["fee"] for x in f),
                usd_arrival=sum(x["qty"] * x["arrival"] for x in f), max_theta=max((x["theta"] for x in f), default=0),
                usd_finish=run.get("finish", 0.0), qty_vega=run.get("qty_vega", float("nan")))


def grid(steps, S, data, legs, a, start: float, cooldowns: list[float], caps: list[float]) -> None:
    """The rest after a fill and the cap per take, at one threshold ramp."""
    t_first = math.ceil(steps[0] / H) * H
    windows = np.arange(t_first, steps[-1] - a.hours * H, a.every * H)
    print(f"\nstart {start:g}, end {max(start, a.end):g}, hard {a.hard:g}; windows of {a.hours:g} h every {a.every:g} h; "
          f"vol points per contract, mean over windows\n")
    print(f"{'rest (s)':>8} {'cap':>5} {'windows':>7} {'filled':>7} {'all done':>8} {'hours':>11} {'takes':>6} "
          f"{'vs spline':>9} {'vs mark':>8} {'fee':>6} {'vs arrival':>16} {'$ spline+fee':>12}")
    for cd in cooldowns:
        for cap in caps:
            rows = []
            for t0 in windows:
                r = work(steps, S, data, legs, float(t0), a.hours, start, max(start, a.end), a.hard, cap, cd)
                if r is None or r["cover"] < a.min_cover:
                    continue
                rows.append(summarize(r, legs) | {"takes": len(r["fills"])})
            d = pd.DataFrame(rows)
            print(f"{cd:>8.0f} {cap:>5.0f} {len(d):>7} {d.filled.mean():>7.1%} {d.all_done.mean():>8.0%} "
                  f"{d.hours.mean():>5.1f} ({d.hours.max():>4.1f}) {d.takes.mean():>6.0f} {d.spline.mean():>9.3f} "
                  f"{d.mark.mean():>8.3f} {d.fee.mean():>6.3f} {d.arrival.mean():>7.3f} (±{d.arrival.std():.2f}) "
                  f"{(d.usd_spline + d.usd_fee).mean():>12,.0f}", flush=True)


def ramps(steps, S, data, legs, a) -> None:
    """Threshold ramps (start/end/hard) x deadlines: completion, and the cost of the whole order, what was
    left at the deadline crossed at the touch then."""
    rs = [tuple(float(x) for x in r.split("/")) for r in a.ramps.split(",")]
    hs = [float(x) for x in (a.hours_list or str(a.hours)).split(",")]
    qty = sum(q for _, _, q in legs)
    t_first = math.ceil(steps[0] / H) * H
    print(f"\nlegs: {', '.join(f'{s} {q} {n[12:]}' for n, s, q in legs)} ({qty:,} contracts); cap {a.cap:g}, rest {a.cooldown:g} s; "
          f"windows every {a.every:g} h; steps with the spline off its quotes skipped, as the bot does")
    print("USD per window, mean (vol points per contract in brackets); all-in = fills vs spline + fees + the rest at the touch\n")
    print(f"{'hours':>5} {'start/end/hard':>15} {'floor':>6} {'final':>6} {'mkt q':>5} {'windows':>7} {'filled':>7} {'all done':>8} {'took (h)':>8} "
          f"{'fills+fee $':>12} {'rest at touch $':>15} {'all-in $':>10} {'all-in vp':>9} {'worst $':>9}")
    out = []
    finals = [float(x) for x in a.finals.split(",")] if a.finals else [threshold.FINAL_SHARE]
    floors = [x if x != "never" else "" for x in a.floors.split(",")] if a.floors else [threshold.TICK_FLOOR]
    markets = [float(x) for x in a.markets.split(",")] if a.markets else [0.0]
    threshold.FINAL_HOUR = a.final_cap * H
    for h, r, fs, fl, mq in ((h, r, fs, fl, mq) for h in hs for r in rs for fs in finals for fl in floors for mq in markets):
        threshold.FINAL_SHARE, threshold.TICK_FLOOR = fs, fl
        windows = np.arange(t_first, steps[-1] - h * H, a.every * H)
        rows = []
        for t0 in windows:
            run = work(steps, S, data, legs, float(t0), h, r[0], r[1], r[2], a.cap, a.cooldown, mq)
            if run is None or run["cover"] < a.min_cover:
                continue
            d = summarize(run, legs)
            rows.append(d | {"t0": t0, "hours_window": h, "ramp": "/".join(f"{x:g}" for x in r), "final_share": fs,
                             "tick_floor": fl, "market_q": mq})
        d = pd.DataFrame(rows)
        if d.empty:
            continue
        allin = d.usd_spline + d.usd_fee + d.usd_finish
        # vol points: all-in USD over the order's contracts x their arrival vega (as the page's cost table)
        vp_allin = (allin / d.qty_vega).mean()
        fin = threshold.final_stretch(0, h * H) / 60
        print(f"{h:>5g} {'/'.join(f'{x:g}' for x in r):>15} {fl or 'never':>6} {fin:>5.0f}m {mq:>5g} {len(d):>7} {d.filled.mean():>7.1%} {d.all_done.mean():>8.0%} "
              f"{d.hours.mean():>8.1f} {(d.usd_spline + d.usd_fee).mean():>12,.0f} {d.usd_finish.mean():>15,.0f} "
              f"{allin.mean():>10,.0f} {vp_allin:>9.3f} {allin.max():>9,.0f}", flush=True)
        out.append(d.assign(all_in=allin))
    f = CACHE / a.expiry / ((f"ramp_results_no_{a.drop.replace(',', '_')}" if a.drop else "ramp_results")
                            + ("_finals" if a.finals else "") + ("_floors" if a.floors else "") + ("_markets" if a.markets else "") + ".csv")
    pd.concat(out).to_csv(f, index=False)
    print(f"\nper window: {f}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--expiry", default="25DEC26")
    p.add_argument("--precompute", action="store_true")
    p.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    p.add_argument("--validate", action="store_true")
    p.add_argument("--starts", default="0.3,0.35,0.4,0.45,0.5")
    p.add_argument("--end", type=float, default=0.7)
    p.add_argument("--hard", type=float, default=0.9)
    p.add_argument("--cap", type=float, default=500)
    p.add_argument("--cooldown", type=float, default=COOLDOWN, help="seconds an option rests after a fill")
    p.add_argument("--grid", help="cooldowns x caps, e.g. 60,300:250,500,1000 (one start, --starts' first)")
    p.add_argument("--hours", type=float, default=12)
    p.add_argument("--every", type=float, default=2, help="hours between window starts")
    p.add_argument("--min-cover", type=float, default=0.95, help="share of steps with data a window needs")
    p.add_argument("--ramps", help="start/end/hard ramps, e.g. 0.3/0.5/0.9,0.5/0.7/0.9 (all-in cost, deadlines from --hours-list)")
    p.add_argument("--hours-list", help="deadlines for --ramps, e.g. 6,12,24")
    p.add_argument("--finals", help="final stretches for --ramps: shares of the order's life at the hard limit, "
                   "each capped at --final-cap hours, e.g. 1,0.25,0.1 (1 = the bot's final hour)")
    p.add_argument("--final-cap", type=float, default=1.0, help="hours, the longest final stretch")
    p.add_argument("--floors", help="never,final,always: when the threshold's fee + one tick floor applies "
                                    "(threshold.TICK_FLOOR)")
    p.add_argument("--markets", help="quantiles for threshold.MARKET_Q (0: off), e.g. 0,0.1,0.25: the threshold "
                   "never under that quantile of the touch's cost over the last hour")
    p.add_argument("--drop", help="legs to leave out of the order, e.g. 2200-P (with their data)")
    a = p.parse_args()
    legs = LEGS
    names = [n for n, _, _ in legs]
    if a.precompute:
        precompute(a.expiry, names, a.workers)
        return
    steps, S, data = load(a.expiry)
    if a.drop:
        drop = set(a.drop.split(","))
        keep = [i for i, (n, _, _) in enumerate(legs) if n.split("-", 2)[2] not in drop]
        legs = [legs[i] for i in keep]
        data = {k: v[:, keep] for k, v in data.items()}
    print(f"cache: {dt.datetime.fromtimestamp(steps[0], dt.timezone.utc):%d %b %H:%M} to "
          f"{dt.datetime.fromtimestamp(steps[-1], dt.timezone.utc):%d %b %H:%M} UTC, "
          f"{np.isfinite(S).mean():.0%} of steps with a fit", flush=True)

    if a.validate:
        import sqlite3
        db = sqlite3.connect(ROOT / "data" / "plgo_options.db")
        t0 = db.execute("select min(created_ts) from exec_orders where id between 16 and 19").fetchone()[0]
        run = work(steps, S, data, legs, t0, 12, 0.5, 0.7, 0.9, 500, 300.0)   # the run rested 5 minutes
        rows = db.execute("""select o.instrument, f.ts, f.qty, f.price_usd, f.fair_usd, t.vega from exec_fills f
                             join exec_orders o on o.id = f.order_id
                             join exec_ticks t on t.order_id = f.order_id and t.ts = f.ts
                             where o.id between 16 and 19""").fetchall()
        print(f"\nreplay of the 9 Nov paper run from {dt.datetime.fromtimestamp(t0, dt.timezone.utc):%H:%M} UTC "
              f"(start 0.5, end 0.7, hard 0.9, cap 500), data on {run['cover']:.0%} of steps")
        print(f"{'leg':22} {'replay: fills':>13} {'done (h)':>8} {'vs spline':>9}   {'bot: fills':>10} {'done (h)':>8} {'vs spline':>9}")
        for i, (n, side, q) in enumerate(legs):
            rf = [f for f in run["fills"] if f["leg"] == i]
            bf = [r for r in rows if r[0] == n]
            sign = 1 if side == "buy" else -1
            bvega = {r: r[5] for r in bf}                     # the vega the bot priced the fill with
            bv = sum(r[2] * bvega[r] for r in bf)
            bsp = sum(r[2] * sign * (r[3] - r[4]) for r in bf) / bv if bv else float("nan")
            rdone = (run["done_ts"][i] - t0) / H if run["done_ts"][i] else float("nan")
            bdone = (max(r[1] for r in bf) - t0) / H if bf else float("nan")
            print(f"{side + ' ' + n[12:]:22} {len(rf):>6} {sum(f['qty'] for f in rf):>6.0f} {rdone:>8.1f} "
                  f"{vp(rf, 'spline'):>9.3f}   {len(bf):>4} {sum(r[2] for r in bf):>5.0f} {bdone:>8.1f} {bsp:>9.3f}")
        return

    if a.ramps:
        ramps(steps, S, data, legs, a)
        return
    starts = [float(x) for x in a.starts.split(",")]
    if a.grid:
        cds, caps = ([float(x) for x in part.split(",")] for part in a.grid.split(":"))
        grid(steps, S, data, legs, a, starts[0], cds, caps)
        return
    t_first = math.ceil(steps[0] / H) * H
    windows = np.arange(t_first, steps[-1] - a.hours * H, a.every * H)
    res = {s: [] for s in starts}
    used = []
    for t0 in windows:
        runs = {s: work(steps, S, data, legs, float(t0), a.hours, s, max(s, a.end), a.hard, a.cap, a.cooldown)
                for s in starts}
        if any(r is None or r["cover"] < a.min_cover for r in runs.values()):
            continue
        used.append(t0)
        for s, r in runs.items():
            res[s].append(summarize(r, legs))
    print(f"\n{len(used)} windows of {a.hours:g} h, starting every {a.every:g} h from "
          f"{dt.datetime.fromtimestamp(used[0], dt.timezone.utc):%d %b %H:%M} to "
          f"{dt.datetime.fromtimestamp(used[-1], dt.timezone.utc):%d %b %H:%M} UTC; "
          f"legs: {', '.join(f'{s} {q} {n[12:]}' for n, s, q in legs)}; end {a.end:g}, hard {a.hard:g}, cap {a.cap:g}")
    print("vol points per contract, quantity x vega weighted; mean over windows (worst window in brackets)\n")
    print(f"{'start':>5} {'filled':>7} {'all done':>8} {'hours':>11} {'vs spline':>9} {'vs mark':>8} {'fee':>6} "
          f"{'all-in mk':>9} {'vs arrival':>16} {'$ spline+fee':>12}")
    for s in starts:
        d = pd.DataFrame(res[s])
        print(f"{s:>5.2f} {d.filled.mean():>7.1%} {d.all_done.mean():>8.0%} "
              f"{d.hours.mean():>5.1f} ({d.hours.max():>4.1f}) {d.spline.mean():>9.3f} {d.mark.mean():>8.3f} "
              f"{d.fee.mean():>6.3f} {(d.mark + d.fee).mean():>9.3f} {d.arrival.mean():>7.3f} (±{d.arrival.std():.2f}) "
              f"{(d.usd_spline + d.usd_fee).mean():>12,.0f}")
    out = CACHE / a.expiry / "replay_results.csv"
    pd.concat([pd.DataFrame(res[s]).assign(start=s, t0=used) for s in starts]).to_csv(out, index=False)
    print(f"\nper window: {out}")


if __name__ == "__main__":
    main()
    sys.stdout.flush()
    os._exit(0)  # app modules leave threads that hang interpreter exit
