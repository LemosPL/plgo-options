"""OKX vs Deribit, net of fees: the report on the recorder's data (okx_recorder.py) that says
whether trading ETH options on OKX as well as Deribit is worth it.

Everything is per ETH of underlying, in USD, and net of each venue's taker fee: a buy costs the ask plus the fee, a sale brings the bid less the fee
(exchange_quotes.option_fee_usd: 0.03% of the underlying capped at 12.5% of the price on both, OKX's
rate unconfirmed). Only the touch is recorded, so sizes are the best price's, not the book's depth.

Forward-matched: OKX's forward runs a few bps over Deribit's (7 bps on December, 4 on March, 7-14
Dec 2026), which by itself makes OKX's puts cheaper and its calls dearer. That is given back on the
hedge (the bot hedges OKX's options on OKX's perp, at OKX's level), so an OKX price is taken at OKX's
own forward and moved to Deribit's by the option's delta (Black at Deribit's mark vol): what is left
is what trading on OKX saves once hedged. The basis section shows the gap itself.

    coverage   per expiry: ticks, and how many strikes each venue quotes two-sided, and both
    touch      per moneyness bucket and venue: median spread and median size at the touch
    basis      per expiry: OKX's forward over Deribit's (bps) and its mark vol under Deribit's
    edge       per bucket and side: how often OKX's touch beats Deribit's after fees, by how much
    legs       the legs the execution bot has traded (instrument, side, a typical size): at each
               tick, what sending to OKX first (only where it is cheaper after fees, up to its touch
               size) would have saved, as a share of what Deribit's touch costs over its mid (half
               the spread plus the fee), and how much more of the leg the two touches together fill
               than Deribit's alone
    daily      the legs' saving per UTC day, as the legs section adds them up: is it steady?
"""

from __future__ import annotations

import datetime as dt
import re

import numpy as np
import pandas as pd
from scipy.special import ndtr

from ..pricing.exchange_quotes import option_fee_usd

BUCKETS = [(0.0, 0.8, "K/F < 0.8"), (0.8, 0.95, "0.8-0.95"), (0.95, 1.05, "0.95-1.05"),
           (1.05, 1.25, "1.05-1.25"), (1.25, np.inf, "K/F > 1.25")]
_NAME = re.compile(r"^ETH-(\d{1,2}[A-Z]{3}\d{2})-(\d+(?:\.\d+)?)-([CP])$")


def leg_of(instrument: str) -> tuple[str, float, str] | None:
    """ETH-25DEC26-1500-C -> ("2026-12-25", 1500.0, "C"); None for a perp or another asset."""
    m = _NAME.match(instrument or "")
    if not m:
        return None
    day = dt.datetime.strptime(m.group(1).title(), "%d%b%y").date()
    return day.isoformat(), float(m.group(2)), m.group(3)


def bucket(k_over_f: float) -> str:
    for lo, hi, name in BUCKETS:
        if lo <= k_over_f < hi:
            return name
    return BUCKETS[-1][2]


def forward_delta(cp, strike, F, iv_pct, years):
    """Black's forward delta (calls N(d1), puts N(d1) - 1); NaN where vol or time is missing."""
    sig = np.asarray(iv_pct, float) / 100.0 * np.sqrt(np.maximum(np.asarray(years, float), 1e-6))
    with np.errstate(divide="ignore", invalid="ignore"):
        d1 = (np.log(np.asarray(F, float) / np.asarray(strike, float)) + 0.5 * sig ** 2) / sig
    n = ndtr(d1)
    return np.where(np.asarray(cp) == "C", n, n - 1.0)


def years_left(tick: pd.Series, expiry: pd.Series) -> pd.Series:
    """From a tick (2026-12-07T115942, UTC) to an expiry's 08:00 UTC, in years."""
    t0 = pd.to_datetime(tick, format="%Y-%m-%dT%H%M%S")
    t1 = pd.to_datetime(expiry) + pd.Timedelta(hours=8)
    return (t1 - t0).dt.total_seconds() / (365.0 * 86400)


def net_quotes(df: pd.DataFrame, okx_rate: float | None = None) -> pd.DataFrame:
    """One row per tick and instrument with both venues side by side (outer join), prices in USD
    per ETH, OKX's forward-matched to Deribit's (module docstring), buy (ask + fee) and sell
    (bid - fee) net of each venue's fee.
    A venue's buy and sell are left out (NaN) unless it quotes both sides: around Deribit's 08:00 UTC
    expiry a book can hold only a stray 1-contract bid, which is no price to trade at."""
    key = ["tick", "expiry", "strike", "cp"]
    d = df[df.venue == "deribit"].set_index(key)
    o = df[df.venue == "okx"].set_index(key)
    m = d.join(o, lsuffix="_dbt", rsuffix="_okx", how="outer").reset_index()
    f_dbt = m.groupby(["tick", "expiry"]).forward_dbt.transform("max")
    f_okx = m.groupby(["tick", "expiry"]).forward_okx.transform("max")
    m["F"] = f_dbt.fillna(f_okx)
    m["F_okx"] = f_okx.fillna(m.F)
    m["k"] = m.strike / m.F
    m["bucket"] = m.k.map(bucket)
    iv = m.mark_iv_dbt.fillna(m.mark_iv_okx)
    m["delta"] = forward_delta(m.cp, m.strike, m.F, iv, years_left(m.tick, m.expiry))
    shift = (m.delta * (m.F - m.F_okx)).fillna(0.0)   # OKX's price at Deribit's forward
    for v in ("dbt", "okx"):
        venue = "deribit" if v == "dbt" else "okx"
        rate = okx_rate if v == "okx" else None
        for side in ("ask", "bid"):
            usd = m[f"{side}_{v}"] * m.F if v == "dbt" else m[f"{side}_{v}"] * m.F_okx + shift
            fee = [option_fee_usd(venue, f, p, rate) if p == p else np.nan for f, p in zip(m.F, usd)]
            m[f"{side}_usd_{v}"] = usd
            m[f"{'buy' if side == 'ask' else 'sell'}_{v}"] = usd + fee if side == "ask" else usd - fee
        m[f"two_sided_{v}"] = m[f"ask_{v}"].notna() & m[f"bid_{v}"].notna()
        m.loc[~m[f"two_sided_{v}"], [f"buy_{v}", f"sell_{v}"]] = np.nan
    m["two_sided_both"] = m.two_sided_dbt & m.two_sided_okx
    # one venue's bid over the other's ask (quotes ~1 s apart): before fees
    m["crossed"] = m.two_sided_both & ((m.bid_okx > m.ask_dbt) | (m.bid_dbt > m.ask_okx))
    return m


def coverage(m: pd.DataFrame) -> list[dict]:
    out = []
    for e, g in m.groupby("expiry"):
        per_tick = g.groupby("tick").agg(dbt=("two_sided_dbt", "sum"), okx=("two_sided_okx", "sum"),
                                         both=("two_sided_both", "sum"))
        out.append({"expiry": e, "ticks": int(len(per_tick)),
                    **{f"{c}_two_sided": float(per_tick[c].median()) for c in ("dbt", "okx", "both")}})
    return out


def basis(m: pd.DataFrame) -> list[dict]:
    """Per expiry, over ticks both venues quote: OKX's forward over Deribit's (bps) and OKX's mark
    vol less Deribit's (vol points, median over strikes both quote two-sided)."""
    out = []
    for e, g in m[m.two_sided_both].groupby("expiry"):
        gap = 1e4 * (g.F_okx / g.F - 1)
        per_tick = gap.groupby(g.tick).first()
        out.append({"expiry": e, "fwd_gap_bps_median": round(float(per_tick.median()), 1),
                    "fwd_gap_bps_p10": round(float(per_tick.quantile(0.1)), 1),
                    "fwd_gap_bps_p90": round(float(per_tick.quantile(0.9)), 1),
                    "iv_gap_pts_median": round(float((g.mark_iv_okx - g.mark_iv_dbt).median()), 2)})
    return out


def touch(m: pd.DataFrame) -> list[dict]:
    """Median spread (USD per ETH, fee-free) and median touch size (ETH) per bucket and venue,
    over the strikes both venues quote two-sided, so the two are compared on the same strikes."""
    both = m[m.two_sided_both]
    out = []
    for name in [b[2] for b in BUCKETS]:
        g = both[both.bucket == name]
        if g.empty:
            continue
        row = {"bucket": name, "pairs": int(len(g))}
        for v in ("dbt", "okx"):
            row[f"spread_usd_{v}"] = round(float((g[f"ask_usd_{v}"] - g[f"bid_usd_{v}"]).median()), 2)
            row[f"size_eth_{v}"] = round(float(pd.concat([g[f"ask_amount_{v}"], g[f"bid_amount_{v}"]]).median()), 1)
        out.append(row)
    return out


def edge(m: pd.DataFrame) -> list[dict]:
    """Per bucket and side, OKX's edge after fees (USD per ETH; > 0: OKX's better): how often it
    is better, its median when better, and its mean over every pair (losses included)."""
    out = []
    for name in [b[2] for b in BUCKETS]:
        g = m[m.bucket == name]
        for side, e in (("buy", g.buy_dbt - g.buy_okx), ("sell", g.sell_okx - g.sell_dbt)):
            e = e.dropna()
            if e.empty:
                continue
            better = e[e > 0]
            out.append({"bucket": name, "side": side, "pairs": int(len(e)),
                        "okx_better_pct": round(100 * len(better) / len(e), 1),
                        "median_when_better_usd": round(float(better.median()), 2) if len(better) else 0.0,
                        "mean_usd": round(float(e.mean()), 2)})
    return out


def _leg_ticks(m: pd.DataFrame, bot_legs: list[dict]):
    """Per bot leg it can price: (leg, per tick: Deribit's cost over mid, OKX-first's saving, the touches'
    fills, OKX's gain per ETH and whether it quotes), over the ticks Deribit quotes the leg two-sided."""
    idx = m.set_index(["expiry", "strike", "cp"]).sort_index()
    for leg in bot_legs:
        parsed = leg_of(leg["instrument"])
        if parsed is None or parsed not in idx.index:
            continue
        g = idx.loc[[parsed]]
        qty, buy = float(leg["qty"]), leg["side"] == "buy"
        p_d, a_d = (g.buy_dbt, g.ask_amount_dbt) if buy else (g.sell_dbt, g.bid_amount_dbt)
        p_o, a_o = (g.buy_okx, g.ask_amount_okx) if buy else (g.sell_okx, g.bid_amount_okx)
        ok = p_d.notna()
        if not ok.any():
            continue
        p_d, a_d, p_o, a_o = p_d[ok], a_d[ok].fillna(0), p_o[ok], a_o[ok].fillna(0)
        mid = ((g.ask_usd_dbt + g.bid_usd_dbt) / 2)[ok]
        gain = ((p_d - p_o) if buy else (p_o - p_d)).fillna(-np.inf)
        okx_take = np.where(gain > 0, np.minimum(a_o, qty), 0.0)
        yield leg, pd.DataFrame({
            "tick": g.tick[ok].to_numpy(), "dbt_cost": (((p_d - mid) if buy else (mid - p_d)) * qty).to_numpy(),
            "saving": np.where(gain > 0, gain, 0.0) * okx_take, "gain": gain.to_numpy(),
            "okx_quoted": p_o.notna().to_numpy(), "fill_d": (np.minimum(a_d, qty) / qty).to_numpy(),
            "fill_both": (np.minimum(a_d + np.where(gain >= 0, a_o, 0.0), qty) / qty).to_numpy()})


def daily(m: pd.DataFrame, bot_legs: list[dict]) -> list[dict]:
    """Per UTC day: the legs' saving and Deribit's cost as ``legs`` adds them (each leg's mean over the
    day's ticks, summed over the legs), and the day's ticks."""
    per = []
    for leg, t in _leg_ticks(m, bot_legs):
        t = t.assign(day=pd.to_datetime(t.tick.str.slice(0, 10)).dt.strftime("%Y-%m-%d"))
        per.append(t.groupby("day").agg(saving=("saving", "mean"), cost=("dbt_cost", "mean"), ticks=("tick", "nunique")))
    if not per:
        return []
    d = pd.concat(per).groupby(level=0).agg(saving=("saving", "sum"), cost=("cost", "sum"), ticks=("ticks", "max"))
    return [{"day": day, "ticks": int(r.ticks), "saving_usd": round(float(r.saving), 2),
             "dbt_cost_usd": round(float(r.cost), 2),
             "saving_pct": round(100 * float(r.saving / r.cost), 1) if r.cost > 0 else None}
            for day, r in d.iterrows()]


def legs(m: pd.DataFrame, bot_legs: list[dict]) -> list[dict]:
    """For each bot leg {instrument, side, qty}, over the ticks Deribit quotes it two-sided: what
    Deribit's touch costs over its mid (fee plus half the spread, on the whole leg), what OKX-first
    would save (USD), and the share of the leg the touches fill, Deribit's alone and with OKX's
    where it is no worse after fees."""
    out = []
    for leg, t in _leg_ticks(m, bot_legs):
        saving, cost = float(t.saving.mean()), float(t.dbt_cost.mean())
        out.append({"instrument": leg["instrument"], "side": leg["side"], "qty": float(leg["qty"]),
                    "ticks": len(t), "okx_quoted_pct": round(100 * float(t.okx_quoted.mean()), 1),
                    "okx_better_pct": round(100 * float((t.gain > 0).mean()), 1),
                    "saving_usd_mean": round(saving, 2), "dbt_cost_usd_mean": round(cost, 2),
                    "saving_pct_of_dbt_cost": round(100 * saving / cost, 1) if cost > 0 else None,
                    "touch_fill_dbt_pct": round(100 * float(t.fill_d.mean()), 1),
                    "touch_fill_both_pct": round(100 * float(t.fill_both.mean()), 1)})
    return out


def report(df: pd.DataFrame, bot_legs: list[dict], okx_rate: float | None = None) -> dict:
    if df.empty:
        return {}
    m = net_quotes(df, okx_rate)
    ticks = sorted(m.tick.unique())
    lg = legs(m, bot_legs)
    saving = sum(r["saving_usd_mean"] for r in lg)
    cost = sum(r["dbt_cost_usd_mean"] for r in lg)
    return {"from": ticks[0], "to": ticks[-1], "ticks": len(ticks),
            "crossed_pairs": int(m.crossed.sum()), "pairs_both_two_sided": int(m.two_sided_both.sum()),
            "coverage": coverage(m), "basis": basis(m), "touch": touch(m), "edge": edge(m), "legs": lg, "daily": daily(m, bot_legs),
            "legs_saving_usd": round(saving, 2), "legs_dbt_cost_usd": round(cost, 2),
            "legs_saving_pct": round(100 * saving / cost, 1) if cost > 0 else None}


def markdown(r: dict) -> str:
    """The report as Markdown tables."""
    if not r:
        return "No recorded data.\n"

    def table(rows: list[dict]) -> str:
        if not rows:
            return "(none)\n"
        cols = list(rows[0])
        lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
        lines += ["| " + " | ".join("" if row[c] is None else f"{row[c]:g}" if isinstance(row[c], float)
                                    else str(row[c]) for c in cols) + " |" for row in rows]
        return "\n".join(lines) + "\n"

    return (f"# OKX vs Deribit, net of fees\n\n{r['ticks']} ticks, {r['from']} to {r['to']} UTC.\n\n"
            f"## Coverage (median strikes quoted two-sided per tick)\n\n{table(r['coverage'])}\n"
            f"## Basis (OKX less Deribit)\n\n{table(r['basis'])}\n"
            f"## Touch on strikes both quote (spread USD/ETH, size ETH)\n\n{table(r['touch'])}\n"
            f"## OKX's edge after fees, forward-matched (USD/ETH, > 0 = OKX better)\n\n{table(r['edge'])}\n"
            f"## The bot's legs: OKX first where cheaper after fees\n\n{table(r['legs'])}\n"
            f"## Per day: the legs' saving\n\n{table(r.get('daily') or [])}\n"
            f"Across these legs, one of each at its size, at an average tick: Deribit's touch costs "
            f"${r['legs_dbt_cost_usd']:,.0f} over mid (fee + half spread); OKX first saves "
            f"${r['legs_saving_usd']:,.0f} of it ({r['legs_saving_pct']}%).\n\nCrossed pairs (one venue's bid over the other's ask, before fees): "
            f"{r['crossed_pairs']} of {r['pairs_both_two_sided']} quoted two-sided on both.\n")
