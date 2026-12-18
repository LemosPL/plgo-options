"""Counterparty-specific pricing methodologies, calibrated from real trades.

Mirrors web/static/app.js's CPTY_PRICING/applyCptyPricing exactly — same models,
same calibrated numbers — so the optimizer's own candidate prices match what the
Pricing tab shows for the same counterparty, instead of both silently agreeing
only when Pricing is set to "mid vol surface" (which is all the optimizer ever
used before this). Keep the two in sync if either changes.

Two shapes, tagged by "model":

"otm_flat_vol_itm_intrinsic" (Flowdesk FIL) — one flat elevated vol (ignoring
your skew), forward shaded a few % against the option we trade on ITM legs;
only DEEP ITM legs (|delta| >= ITM_INTRINSIC_DELTA) drop to intrinsic, blended
in across a delta band, never below intrinsic.

"two_sided_vol" (Keyrock FIL) — split by WHICH SIDE we trade, not by strike: a
flat bid vol when we sell (they buy from us), a flat ask vol when we buy (they
sell to us), widening further once the strike is far from spot.

A counterparty/asset pair absent from CPTY_PRICING (Wave, G20, and ETH for
both Flowdesk and Keyrock as of writing — none calibrated yet) returns None
from resolve_price, and callers fall back to the mid vol surface, same as the
Pricing tab's own uncalibrated-counterparty behavior.
"""
from __future__ import annotations

import math

from scipy.stats import norm

from ..optimization.math_utils import bs_greeks, bs_price
from . import exchange_quotes

# Deep-in-the-money cut-off for counterparties that mark ITM legs at intrinsic:
# intrinsic only once |delta| (their vol, shaded forward) reaches this, blended
# linearly over +/- ITM_BLEND_BAND. Override per counterparty/asset with
# itm_intrinsic_delta / itm_blend_band. Same numbers as app.js.
ITM_INTRINSIC_DELTA = 0.85
ITM_BLEND_BAND = 0.05   # blend for |delta| in 0.80-0.90

CPTY_PRICING: dict[str, dict[str, dict]] = {
    "Flowdesk": {
        "FIL": {
            "model": "otm_flat_vol_itm_intrinsic",
            "otm_flat_vol": 95.0,          # flat wing vol (%) applied to every OTM leg
            "itm_forward_lean_pct": 4.5,   # forward shaded against the traded option on ITM legs
            "itm_intrinsic_delta": ITM_INTRINSIC_DELTA,  # intrinsic only at/above this |delta|
            "itm_blend_band": ITM_BLEND_BAND,
        },
        # ETH: not calibrated yet — fill in as ETH trades with Flowdesk.
    },
    "KeyRock": {
        "FIL": {
            "model": "two_sided_vol",
            "bid_vol": 116.0,              # vol they BUY from us at (legs we sell)
            "ask_vol": 163.0,              # vol they SELL to us at (legs we buy)
            "far_ask_vol": 185.0,          # ask vol once the strike is far from spot
            "far_wing_threshold": 0.5,     # |ln(K/spot)| beyond which far_ask_vol applies
        },
        # ETH: not calibrated yet — fill in as ETH trades with Keyrock.
    },
    # Wave, G20: not calibrated yet — resolve_price returns None, callers use mid vol.
    # An exchange: priced off its live two-sided book (pricing.exchange_quotes),
    # loaded before a run that selects it. Not mirrored in app.js: the Pricing
    # tab shows Deribit legs at mid until it learns this model.
    "Deribit": {
        "ETH": {"model": "exchange_book", "venue": "Deribit"},
    },
    # OKX ETH-USD options: same model, OKX's own book (exchange_quotes.parse_okx).
    "OKX": {
        "ETH": {"model": "exchange_book", "venue": "OKX"},
    },
}


# Vol each counterparty MARKS our open positions at (its statements), as
# opposed to CPTY_PRICING above, which is what it QUOTES on new trades. Flat
# across strikes: the brokers' FIL marks carry no skew. Used for MTM wherever
# a leg has no live exchange mark (all FIL legs). A pair absent here falls back
# to the mid of its two-sided quote if it has one, else the vol surface.
CPTY_MARK_VOL: dict[str, dict[str, float]] = {
    # Flowdesk statement, 19 Oct 2026, 30OCT26 legs: 129-132% implied, spot 1.018.
    # Flat 130% reprices that book within $7k of their -$9.11M.
    "Flowdesk": {"FIL": 130.0},
}


def mark_vol_pct(counterparty: str, asset: str, spot: float, strike: float) -> float | None:
    """Flat mark vol (%) for a leg held with this counterparty, or None when
    there is nothing calibrated for it (callers then use the vol surface)."""
    name = next((k for k in CPTY_MARK_VOL if k.lower() == str(counterparty).strip().lower()), None)
    vol = CPTY_MARK_VOL.get(name, {}).get(asset.upper()) if name else None
    if vol is not None:
        return vol
    name = next((k for k in CPTY_PRICING if k.lower() == str(counterparty).strip().lower()), None)
    method = CPTY_PRICING.get(name, {}).get(asset.upper()) if name else None
    if method and method["model"] == "two_sided_vol" and spot > 0 and strike > 0:
        far = method.get("far_ask_vol")
        logm = abs(math.log(strike / spot))
        ask = far if (far is not None and logm > method["far_wing_threshold"]) else method["ask_vol"]
        return (method["bid_vol"] + ask) / 2.0
    return None


def get_method(counterparty: str, asset: str) -> dict | None:
    """The calibrated methodology for (counterparty, asset), or None if uncalibrated."""
    return CPTY_PRICING.get(counterparty, {}).get(asset)


def resolve_price(
    counterparty: str, asset: str, spot: float, strike: float, T: float, opt: str, side: str,
) -> tuple[float, float] | None:
    """(price, iv_pct actually used) per the counterparty's real quoting behavior
    for a leg WE trade on `side` ("buy" or "sell"), or None if uncalibrated (fall
    back to the mid vol surface). r=0 throughout, matching the rest of this
    codebase's pricing (see math_utils.bs_price / bs_greeks)."""
    method = get_method(counterparty, asset)
    if method is None:
        return None

    if method["model"] == "two_sided_vol":
        if side == "sell":
            vol_pct = method["bid_vol"]
        else:
            logm = abs(math.log(strike / spot))
            far = method.get("far_ask_vol")
            vol_pct = far if (far is not None and logm > method["far_wing_threshold"]) else method["ask_vol"]
        price = bs_price(spot, strike, T, 0.0, vol_pct / 100.0, opt)
        return price, vol_pct

    if method["model"] == "exchange_book":
        # The leg is priced at the exchange's own bid/ask vol (repriced at this
        # spot, so a hypothetical-spot run moves it too) plus the taker fee.
        # None - mid vol surface - for anything not quoted on both sides.
        quote = exchange_quotes.lookup(method["venue"], asset, strike, T, opt)
        if quote is None:
            return None
        vol_pct = quote[1] if side == "buy" else quote[0]
        price = bs_price(spot, strike, T, 0.0, vol_pct / 100.0, opt)
        fee = exchange_quotes.option_fee_usd(method["venue"], spot, price)
        return (price + fee if side == "buy" else max(price - fee, 0.0)), vol_pct

    if method["model"] == "otm_flat_vol_itm_intrinsic":
        return _flat_vol_deep_itm_intrinsic(method, spot, strike, T, opt, side)[:2]

    return None


def _flat_vol_deep_itm_intrinsic(
    method: dict, spot: float, strike: float, T: float, opt: str, side: str,
) -> tuple[float, float, float]:
    """(price, iv_pct used — 0.0 when priced at pure intrinsic, delta) for the
    Flowdesk-style model. Mirrors applyCptyPricing in app.js:

    |delta| <= lo       Black-Scholes at the flat vol (time value kept)
    lo < |delta| < hi   linear blend of the two rules
    |delta| >= hi       intrinsic on the shaded forward

    with lo/hi = itm_intrinsic_delta -/+ itm_blend_band, |delta| at the
    counterparty vol on the shaded forward, and every price floored at the
    shaded-forward intrinsic. The forward is shaded against whatever WE trade
    (buy call/sell put -> fwd up; sell call/buy put -> fwd down); the shade
    phases in with moneyness (none at the money, full by the start of the
    blend band), so the price is continuous and monotonic in strike and
    out-of-the-money legs keep their plain flat-vol price."""
    vol_pct = method["otm_flat_vol"]
    sig = vol_pct / 100.0
    lean = method.get("itm_forward_lean_pct", 0.0) / 100.0
    sign = (+1 if side == "buy" else -1) if opt == "C" else (-1 if side == "buy" else +1)
    f_shade = spot * (1 + sign * lean)
    intrinsic = max(f_shade - strike, 0.0) if opt == "C" else max(strike - f_shade, 0.0)
    intr_delta = (1.0 if opt == "C" else -1.0) if intrinsic > 0 else 0.0
    if T <= 0 or sig <= 0:
        return intrinsic, 0.0, intr_delta

    thr = method.get("itm_intrinsic_delta", ITM_INTRINSIC_DELTA)
    band = method.get("itm_blend_band", ITM_BLEND_BAND)
    lo, hi = thr - band, thr + band
    abs_delta = abs(bs_greeks(f_shade, strike, T, 0.0, sig, opt)[0])
    w = min(max((abs_delta - lo) / (hi - lo), 0.0), 1.0) if band > 0 else float(abs_delta >= thr)
    if w >= 1:
        return intrinsic, 0.0, intr_delta

    # Strike where |delta| on the shaded forward reaches lo; the shade is fully on from there.
    v = sig * math.sqrt(T)
    d1 = norm.ppf(lo) if opt == "C" else norm.ppf(1.0 - lo)
    k_lo = f_shade * math.exp(0.5 * v * v - d1 * v)
    depth = spot - strike if opt == "C" else strike - spot     # > 0 in the money
    reach = spot - k_lo if opt == "C" else k_lo - spot
    u = 0.0 if depth <= 0 else (min(depth / reach, 1.0) if reach > 0 else 1.0)
    f_vol = spot * (1 + sign * lean * u)
    bs_delta, _, _, _, bs = bs_greeks(f_vol, strike, T, 0.0, sig, opt)
    blended = w * intrinsic + (1 - w) * bs
    if blended <= intrinsic:
        return intrinsic, 0.0, intr_delta
    return float(blended), vol_pct, float(w * intr_delta + (1 - w) * bs_delta)
