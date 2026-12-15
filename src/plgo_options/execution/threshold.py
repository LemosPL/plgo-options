"""Threshold execution: work a large option order as a taker, crossing only when
the book is cheap against the smoothing spline.

The cost of taking one book level, USD per contract, is

    buy:  level price - fair + taker fee        sell:  fair - level price + taker fee

with fair from smile_fit.spline_fair: the arbitrage-free smoothing spline through
the expiry's out-of-the-money vols, every strike included (the traded one too), each at
its mid moved toward the thinner side by 0.15 x the size imbalance x the half-spread
(smile_fit.MICRO_KAPPA). The fee is the order's venue's (pricing.exchange_quotes.option_fee_usd: Deribit's, or OKX's).

The threshold is in vol points (x the option's vega = USD), so one setting carries
across strikes and expiries. It ramps linearly from ``start_vp`` when the order is
created to ``end_vp`` one hour before the deadline, then sits at ``hard_vp`` for the
final hour. It never goes above ``hard_vp``: whatever is still open at the deadline
stays unfilled and is reported, rather than crossed at any price.

Floor (TICK_FLOOR): in the final stretch the threshold in USD is never under the touch's taker
fee plus one price step (Deribit's tick, 0.0001 ETH under 0.005 ETH, 0.0005 above), about the
least a take can cost. Without it, a low-vega option (cheap wings, deep in the money) never fills:
on 30 Nov 2026, 25DEC26 2400C at 0.002 ETH had 0.9 vol points = $0.26 against a $0.45 fee.
Replayed (6-17 Nov, the 9 Nov order, 0.5/0.7/0.9): in the final stretch only, it fills 80-84%
instead of 67-74% for $40-300 more all-in an order (<= 0.01 vp); always on, 80-89% filled, but
it takes low-vega legs early at the floor and costs 1-5% more ($0.4-2.1k).

Each pass (every 5 s) takes the top of the book only, when it costs <= the threshold:
up to ``cap`` contracts, the remaining size and the size shown there, as one IOC limit
order at that price; after a fill the option rests 2 minutes (execution/bot.py).
scripts/execution_threshold_study.py replays the same rule on recorded books; with
5-minute snapshots (3-6 Nov 2026), 25DEC26 2500C, 10,000 over 12 h, the top of the book
only, a ramp of 0.5 -> 0.7 vol points cost ~$1.80 per contract, filled in ~8 h, against
~$5 for taking it all at once.
"""

from __future__ import annotations

import functools
import math
from collections.abc import Callable
from dataclasses import dataclass

from plgo_options.pricing.exchange_quotes import deribit_option_fee_usd, option_fee_usd

from .models import BookDepth, Side

FINAL_HOUR = 3600.0   # the hard limit's stretch at the end is at most this long...
FINAL_SHARE = 1.0     # ...and at most this share of the order's life (1.0: the full hour, if the order is that long)
QTY_STEP = 1.0  # Deribit's minimum ETH option amount
QTY_STEPS = {"deribit": QTY_STEP, "okx": 0.1}  # OKX: one contract (lotSz 1, minSz 1) is 0.1 ETH


def venue_step(venue: str = "deribit") -> float:
    """The smallest ETH option amount, and its increment, on ``venue``."""
    return QTY_STEPS.get(venue, QTY_STEP)


def floor_step(qty: float, step: float) -> float:
    """qty rounded down to a whole number of ``step`` (0.30000000000000004 shown as 0.3)."""
    return round(math.floor(qty / step + 1e-9) * step, 6)
# RMS half-spreads (smile_fit.fit_error): above it the expiry's spline is not trusted and its
# orders wait. Replayed on 3-11 Nov 2026 (2,161 snapshots): median 0.14, 99th percentile 0.85;
# Deribit's 08:00 UTC expiry thins the books daily (1.4 to 5.0); 10 Nov's rich call wing peaked
# at 1.13 with the spline still sane, so it keeps trading.
MAX_FIT_ERROR = 1.25
# The threshold's floor in USD, the fee plus one tick at the touch: "always", "final" (in the final stretch
# only) or "" (never). scripts/execution_replay.py --floors compares them.
TICK_FLOOR = "final"
# Following the market: the threshold is never under the MARKET_Q quantile of what the touch cost over the
# last MARKET_LOOKBACK seconds (the bot's once-a-minute ticks, vol points), once it has MARKET_MIN of them,
# and never over hard_vp. On a wide day the fixed ramp sits under the whole market and nothing fills until
# the final hour (4 Dec 2026: 25DEC26 1500P/1550P/1600C, the touch 0.59-0.72 vp at its cheapest, median
# 1.0, against a 0.5-0.6 limit); this takes the cheap end of that day's market instead. On a calm day the
# quantile is under the ramp and nothing changes. MARKET_Q = 0 turns it off. Replayed (6-17 Nov, the 9 Nov
# order, scripts/execution_replay.py --markets): 0.10 is $105 (2 h) and $512 (6 h) cheaper all-in per window.
MARKET_Q = 0.10
MARKET_LOOKBACK = 3600.0
MARKET_MIN = 20


def tick_eth(price_eth: float) -> float:
    """Deribit's ETH option price step at this price."""
    return 0.0005 if price_eth >= 0.005 else 0.0001


@dataclass(frozen=True)
class ThresholdOrder:
    """A parent order as the bot works it (one row of the exec_orders table)."""

    id: int
    instrument: str  # e.g. ETH-25DEC26-2500-C
    side: Side
    qty: float
    filled: float
    created_ts: float
    deadline_ts: float
    start_vp: float
    end_vp: float
    hard_vp: float
    cap: float  # contracts per take
    mode: str = "paper"
    status: str = "working"
    leftover_rfq: bool = False  # at the deadline, the remainder goes out as a Block RFQ (leftovers.py)
    hedge_of: tuple[int, ...] = ()  # a perp hedge: the option orders whose fills it keeps pace with (perp.py)
    venue: str = "deribit"  # where it trades: "deribit" or "okx" (each venue's options hedged on its own perp)
    # Routed: one leg worked on both venues as two orders sharing its quantity (bot.py, "Routing"); the group is
    # the Deribit order's id, group_filled what the other order of the group has filled
    route_group: int | None = None
    group_filled: float = 0.0

    @property
    def is_perp(self) -> bool:
        return self.instrument.endswith("-PERPETUAL")

    @property
    def expiry(self) -> str:
        return self.instrument.split("-")[1]

    @property
    def strike(self) -> float:
        return float(self.instrument.split("-")[2])

    @property
    def cp(self) -> str:
        return self.instrument.split("-")[3]

    @property
    def remaining(self) -> float:
        return max(self.qty - self.filled - self.group_filled, 0.0)


def final_stretch(created_ts: float, deadline_ts: float) -> float:
    """Seconds at hard_vp before the deadline: FINAL_SHARE of the order's life, at most FINAL_HOUR."""
    return min(FINAL_HOUR, FINAL_SHARE * max(deadline_ts - created_ts, 0.0))


def market_vp(costs_vp, q: float | None = None) -> float | None:
    """The MARKET_Q quantile of the touch's recent costs (vol points), None with fewer than MARKET_MIN or q = 0."""
    q = MARKET_Q if q is None else q
    xs = sorted(x for x in costs_vp if x is not None and math.isfinite(x))
    if q <= 0 or len(xs) < MARKET_MIN:
        return None
    pos = q * (len(xs) - 1)
    lo = math.floor(pos)
    return xs[lo] + (xs[min(lo + 1, len(xs) - 1)] - xs[lo]) * (pos - lo)


def threshold_vp(o: ThresholdOrder, now: float, market: float | None = None) -> float:
    """start_vp at creation, linear to end_vp at the final stretch, hard_vp in it (final_stretch);
    raised to ``market`` (market_vp) when that is higher, never over hard_vp."""
    ramp_end = o.deadline_ts - final_stretch(o.created_ts, o.deadline_ts)
    if now >= ramp_end:
        return o.hard_vp
    span = max(ramp_end - o.created_ts, 1.0)
    th = o.start_vp + (o.end_vp - o.start_vp) * min(max((now - o.created_ts) / span, 0.0), 1.0)
    return th if market is None else max(th, min(market, o.hard_vp))


def level_cost(side: Side, price_eth: float, S: float, fair_usd: float,
               fee_fn: Callable[[float, float], float] = deribit_option_fee_usd) -> float:
    """USD per contract of taking one level, fee included (``fee_fn(S, price_usd)``, the venue's); S converts
    ETH prices to USD."""
    usd = price_eth * S
    edge = usd - fair_usd if side == "buy" else fair_usd - usd
    return edge + fee_fn(S, usd)



def _fee(venue: str, rate: float | None, S: float, price_usd: float) -> float:
    return option_fee_usd(venue, S, price_usd, rate)


@dataclass(frozen=True)
class Decision:
    action: str  # take | wait | no_book | outside
    theta_vp: float
    theta_usd: float
    best_cost: float | None  # USD per contract at the touch
    qty: float = 0.0
    limit_price: float | None = None  # ETH, the top of the book
    est_cost: float | None = None  # USD per contract
    detail: str = ""


def decide(o: ThresholdOrder, now: float, fair: dict, S: float, book: BookDepth,
           qty_step: float | None = None, market: float | None = None, fee_rate: float | None = None,
           adj_usd: float = 0.0) -> Decision:
    """What to take on this pass. ``fair`` is smile_fit.spline_fair's dict; ``market`` is market_vp's. The fee
    is the order's venue's (exchange_quotes.option_fee_usd), at ``fee_rate`` when the account's is known. Takes
    are whole multiples of ``qty_step``, by default the venue's (1 ETH on Deribit, 0.1 on OKX). ``adj_usd`` is
    added to every level's cost per contract: a routed OKX order's hedge on OKX's perp (bot.hedge_adj_usd)."""
    fee_fn = functools.partial(_fee, o.venue, fee_rate)
    th_vp = threshold_vp(o, now, market)
    th = th_vp * fair["vega"]
    levels = book.asks if o.side == "buy" else book.bids
    levels = [(p, a) for p, a in levels if p and a and a > 0]
    if not levels:
        return Decision("no_book", th_vp, th, None, detail=f"no {'offer' if o.side == 'buy' else 'bid'}")
    costs = [(p, a, level_cost(o.side, p, S, fair["fair"], fee_fn) + adj_usd) for p, a in levels]
    best = costs[0][2]
    if TICK_FLOOR == "always" or (TICK_FLOOR == "final" and now >= o.deadline_ts - final_stretch(o.created_ts, o.deadline_ts)):
        p0 = levels[0][0]
        th = max(th, fee_fn(S, p0 * S) + tick_eth(p0) * S)
    if not fair["inside"]:  # the spline extrapolates past its last strike: no fair value to trust
        return Decision("outside", th_vp, th, best, detail="strike outside the spline's quoted range")
    top, size, _ = costs[0]  # the top of the book only: never walk down the levels
    take = floor_step(min(o.cap, o.remaining, size), qty_step or venue_step(o.venue))
    if best > th + 1e-9:   # a cost of exactly the floor (fee + one tick) takes
        return Decision("wait", th_vp, th, best,
                        detail=f"best ${best:.2f} > threshold ${th:.2f}")
    if take <= 0:
        return Decision("wait", th_vp, th, best, detail=f"top of book shows {size:g}, under one contract ({venue_step(o.venue):g} ETH)")
    return Decision("take", th_vp, th, best, take, top, best, detail=f"{take:g} at {top} ETH")
