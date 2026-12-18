"""From an optimizer solution to execution-bot orders.

``deribit_legs`` keeps the solution's option trades booked with Deribit, names
each as a Deribit instrument (ETH-25DEC26-2500-C), nets trades on the same
instrument (an unwind and a new leg can cancel out) and rounds to whole
contracts (1 ETH on Deribit, 0.1 ETH on OKX). Everything dropped comes back with the reason, so the page can show
what will not be executed and why.

``exchange_legs`` does the same for every exchange the bot trades: Deribit and OKX, each leg
tagged with its ``venue``, netted per venue (a Deribit and an OKX trade on one strike are two
legs). OKX legs keep Deribit's names; the bot maps them (okx.py).

The solution's perp trades net into one ETH-PERPETUAL leg per exchange (qty in ETH, kind "perp",
its ``venue``): Deribit's perp, or OKX's ETH-USD-SWAP for the trades booked with OKX (the optimizer's
delta rehedge books a perp per counterparty), which the bot works alongside that exchange's options,
keeping pace with their fills (perp.py).

``preview`` adds what the bot would see right now: whether the instrument is
listed, the spline's fair value (every strike in the fit), the best cost at the touch
in USD and vol points, and the starting threshold. It warns when the batch, perp
included, leaves more than DELTA_WARN_USD of delta unhedged (the optimizer only adds a
perp when its Delta rehedge box is ticked; 1 Dec 2026: a 500 x 500 risk reversal came
with none, ~+420 ETH).

With ``route`` (the review's "Cheaper exchange"), each option leg is also priced on the other
exchange when it lists the leg, as the bot's Routing compares them: the touch's cost, fee included,
and on OKX the hedge's correction (bot.hedge_adj_usd: delta x the gap between the two perps' mids).
``route`` on the leg says which is cheaper now and by how much over the leg's quantity; ``routing``
sums the batch: what it saves at the touch against sending each leg to the exchange it was booked with.
"""

from __future__ import annotations

import datetime as dt
import math
import re
import time
from typing import Any

import httpx

from plgo_options.pricing.smile_fit import fit_error, otm_quotes, parse_exp, spline_fair, spline_smile

from . import okx_market, perp
from .models import BookDepth
from .threshold import MAX_FIT_ERROR, ThresholdOrder, decide, venue_step

API = "https://www.deribit.com/api/v2/public"
CODE = re.compile(r"\d{1,2}[A-Z]{3}\d{2}")
MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()
DELTA_WARN_USD = 150_000.0  # the optimizer's default delta band (delta_band_usd)


def expiry_code(t: dict) -> str | None:
    """Deribit expiry code of an optimizer trade: from its instrument name, else its date."""
    parts = str(t.get("instrument") or "").split("-")
    if len(parts) >= 2 and CODE.fullmatch(parts[1]):
        return parts[1]
    raw = str(t.get("expiry") or "")[:10]
    try:
        d = dt.date.fromisoformat(raw)
    except ValueError:
        return raw if CODE.fullmatch(raw) else None
    return f"{d.day}{MONTHS[d.month - 1]}{d.strftime('%y')}"


VENUES = {"deribit": "Deribit", "okx": "OKX"}
OTHER = {"deribit": "okx", "okx": "deribit"}


def deribit_legs(trades: list[dict], asset: str = "ETH") -> tuple[list[dict], list[dict]]:
    """(legs, skipped). A leg: instrument, side, qty (whole contracts), sources (labels
    of the solution's trades netted into it). Deribit's trades only (the Block RFQ's)."""
    legs, skipped = exchange_legs(trades, asset, venues=("deribit",))
    for leg in legs:
        leg.pop("venue", None)
    return legs, skipped


def exchange_legs(trades: list[dict], asset: str = "ETH",
                  venues: tuple[str, ...] = tuple(VENUES)) -> tuple[list[dict], list[dict]]:
    """deribit_legs for each of ``venues``: every option leg also has ``venue``, and is rounded to the
    nearest whole contract of its venue (threshold.venue_step: 1 ETH on Deribit, 0.1 ETH on OKX). Perp
    trades net into one perp leg per venue, hedged on that venue's own perp."""
    allowed = " or ".join(VENUES[v] for v in venues)
    net: dict[tuple[str, str], dict] = {}
    skipped = []
    hedges: dict[str, dict] = {}
    for t in trades:
        label = f"{t.get('side', '')} {abs(float(t.get('qty') or 0)):g} {t.get('opt', '')} {t.get('strike', '')} " \
                f"{expiry_code(t) or t.get('expiry', '')} @ {t.get('counterparty') or '—'}".strip()
        cpty = str(t.get("counterparty") or "").strip()
        venue = cpty.lower()
        if venue not in venues:
            skipped.append({"trade": label, "reason": f"booked with {cpty or 'no counterparty'}, not {allowed}"})
            continue
        opt = str(t.get("opt") or "").upper()
        if opt not in ("C", "P"):
            what = str(t.get("instrument") or "").strip() or (f"{asset}-PERPETUAL" if opt == "F"   # the optimizer's perp
                                                               else f"{opt or '?'} {t.get('strike', '')}".strip())
            label = f"{t.get('side', '')} {abs(float(t.get('qty') or 0)):g} {what} @ {cpty}"
            if what.upper() != f"{asset}-PERPETUAL":
                skipped.append({"trade": label, "reason": "not an option or the perp: put it on by hand"})
                continue
            qty = float(t.get("qty") or 0)
            side = str(t.get("side") or "").lower()
            hedge = hedges.setdefault(venue, {"instrument": f"{asset}-PERPETUAL", "signed": 0.0, "sources": []})
            hedge["signed"] += abs(qty) * (-1 if side.startswith("s") or (not side and qty < 0) else 1)
            hedge["sources"].append(label)
            continue
        code = expiry_code(t)
        strike = float(t.get("strike") or 0)
        if code is None or strike <= 0 or strike != int(strike):
            skipped.append({"trade": label, "reason": "no expiry code or whole strike"})
            continue
        qty = float(t.get("qty") or 0)
        side = str(t.get("side") or "").lower()
        signed = abs(qty) * (-1 if side.startswith("s") or (not side and qty < 0) else 1)
        name = f"{asset}-{code}-{int(strike)}-{opt}"
        leg = net.setdefault((venue, name), {"instrument": name, "venue": venue, "signed": 0.0, "sources": []})
        leg["signed"] += signed
        leg["sources"].append(label)
    legs = []
    for leg in net.values():
        step = venue_step(leg["venue"])
        q = round(math.floor(abs(leg["signed"]) / step + 0.5) * step, 6)
        q = int(q) if q == int(q) else q   # whole ETH stays an int (the Block RFQ's ratios take ints)
        if q < step:
            why = "nets to zero" if abs(leg["signed"]) < 1e-9 else \
                f"nets to {abs(leg['signed']):.2f}, under 1 contract ({step:g} ETH on {VENUES[leg['venue']]})"
            skipped.append({"trade": " + ".join(leg["sources"]), "reason": why})
            continue
        legs.append({"instrument": leg["instrument"], "venue": leg["venue"],
                     "side": "buy" if leg["signed"] > 0 else "sell", "qty": q, "sources": leg["sources"]})
    for venue, hedge in hedges.items():
        q = round(abs(hedge["signed"]), 2)
        if q < 0.01:
            skipped.append({"trade": " + ".join(hedge["sources"]), "reason": f"the {VENUES[venue]} perp trades net to zero"})
        else:
            legs.append({"instrument": hedge["instrument"], "side": "buy" if hedge["signed"] > 0 else "sell", "qty": q,
                         "sources": hedge["sources"], "kind": "perp", "venue": venue})
    return legs, skipped


async def _listed(asset: str) -> set[str]:
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(f"{API}/get_instruments", params={"currency": asset, "kind": "option", "expired": "false"})
        r.raise_for_status()
    return {i["instrument_name"] for i in r.json()["result"]}


async def preview(trades: list[dict], asset: str = "ETH", start_vp: float = 0.5, hours: float = 12.0,
                  listed_fn=_listed, books_fn=None, perp_fn=None,
                  okx_listed_fn=okx_market.listed, okx_books_fn=okx_market.books,
                  okx_perp_fn=okx_market.perp_book, route: bool = False) -> dict[str, Any]:
    """exchange_legs plus, per leg, what the bot would see now. The books are read as the bot reads
    them (``preview_books``): one book summary for the smile, the legs' own books for their sizes. An
    OKX leg is priced as the bot prices it: Deribit's spline and index, OKX's book. ``route``: each
    option leg priced on the other exchange too (the module's docstring)."""
    legs, skipped = exchange_legs(trades, asset)
    hedges = [x for x in legs if x.get("kind") == "perp"]
    perp_fn = perp_fn or perp.production_book
    legs = [x for x in legs if x.get("kind") != "perp"]
    now = time.time()
    on = lambda v: bool(legs) and (route or any(x["venue"] == v for x in legs))  # noqa: E731
    names = {"deribit": await listed_fn(asset) if on("deribit") else set(),
             "okx": await okx_listed_fn(asset) if on("okx") else set()}
    ok = []
    for leg in legs:
        if leg["instrument"] not in names[leg["venue"]]:
            skipped.append({"trade": " + ".join(leg["sources"]),
                            "reason": f"{leg['instrument']} is not listed on {VENUES[leg['venue']]} "
                                      f"(an interpolated expiry or strike?)"})
            continue
        exp = parse_exp(leg["instrument"].split("-")[1]).timestamp()
        leg["expires_in_h"] = round((exp - now) / 3600, 1)
        if exp <= now + hours * 3600:
            skipped.append({"trade": " + ".join(leg["sources"]),
                            "reason": f"{leg['instrument']} expires within the {hours:g} h deadline"})
            continue
        ok.append(leg)
    # route: the same leg on the other exchange, when it lists it
    alts = {i: {k: leg[k] for k in ("instrument", "side", "qty")} | {"venue": OTHER[leg["venue"]]}
            for i, leg in enumerate(ok) if route and leg["instrument"] in names[OTHER[leg["venue"]]]}
    fits: dict[str, tuple] = {}
    if ok:
        every = ok + list(alts.values())
        books = await (books_fn or preview_books)(sorted({x["instrument"].split("-")[1] for x in ok}),
                                                  sorted({x["instrument"] for x in every if x["venue"] == "deribit"}
                                                         | {x["instrument"] for x in ok}))
        on_okx = sorted({x["instrument"] for x in every if x["venue"] == "okx"})
        okx_books = await okx_books_fn(on_okx) if on_okx else {}
        for leg in every:
            expiry_books = books.get(leg["instrument"].split("-")[1], [])
            leg.update(_price_now(leg, expiry_books, now, start_vp, fits,
                                  _okx_book(leg["instrument"], expiry_books, okx_books) if leg["venue"] == "okx" else None))
    warnings = fit_warnings(fits)
    for leg in ok:
        if leg["instrument"].split("-")[1] in {w["expiry"] for w in warnings}:
            leg["note"] = "spline off its quotes: the bot waits" + (f"; {leg['note']}" if leg.get("note") else "")
    for h in hedges:
        h.update(await _perp_now(h, okx_perp_fn if h["venue"] == "okx" else perp_fn,
                                 any(x["venue"] == h["venue"] for x in ok)))
    if w := delta_warning(ok, hedges):
        warnings.append(w)
    out = {"legs": ok + hedges, "skipped": skipped, "asof": now, "warnings": warnings}
    if route:
        mids = await _perp_mids(perp_fn, okx_perp_fn)
        for i, leg in enumerate(ok):
            leg["route"] = _route_now(leg, alts.get(i), mids)
        out["routing"] = routing_summary(ok, mids)
    return out


async def _perp_mids(*fns) -> dict[str, float]:
    """Deribit's and OKX's perp mids, read at once, as the bot reads them for Routing (bot._perp_mids);
    a venue whose book is out is left out."""
    import asyncio
    books = await asyncio.gather(*(f() for f in fns), return_exceptions=True)
    return {v: (b["best_bid_price"] + b["best_ask_price"]) / 2 for v, b in zip(("deribit", "okx"), books)
            if isinstance(b, dict) and b.get("best_bid_price") and b.get("best_ask_price")}


def _route_now(leg: dict, alt: dict | None, mids: dict[str, float]) -> dict:
    """Which exchange the bot's Routing would take ``leg`` on now: each one's cost at the touch per
    contract, fee included, OKX's with the hedge's correction (bot.hedge_adj_usd); ``saving_usd``, over
    the leg's quantity, against the exchange it was booked with."""
    venue = leg["venue"]
    if alt is None:
        return {"cheaper": venue, "only": True, "note": f"not listed on {VENUES[OTHER[venue]]}: {VENUES[venue]} only"}
    cost = {venue: leg.get("best_cost_usd"), alt["venue"]: alt.get("best_cost_usd")}
    adj, notes = None, []
    if {"deribit", "okx"} <= set(mids) and leg.get("delta") is not None:
        gap = mids["okx"] - mids["deribit"]
        adj = round(-leg["delta"] * gap if leg["side"] == "buy" else leg["delta"] * gap, 2)
    elif cost["okx"] is not None:
        notes.append("OKX's without the hedge correction: a perp book is out")
    if cost["okx"] is not None and adj:
        cost["okx"] = round(cost["okx"] + adj, 2)
    if alt.get("note"):
        notes.append(f"{VENUES[alt['venue']]}: {alt['note']}")
    priced = {v: c for v, c in cost.items() if c is not None}
    if not priced:
        return {"cheaper": None, **cost, "okx_hedge_adj_usd": adj, "note": "; ".join(notes + ["no touch on either"])}
    cheaper = min(priced, key=priced.get)
    saving = round(leg["qty"] * (priced[venue] - priced[cheaper]), 2) if venue in priced else None
    return {"cheaper": cheaper, **cost, "okx_hedge_adj_usd": adj, "saving_usd": saving, "note": "; ".join(notes)}


def routing_summary(legs: list[dict], mids: dict[str, float]) -> dict:
    """The batch's routing now: legs per cheaper exchange and what that saves at the touch, against each leg
    on the exchange it was booked with, over the legs priced on both."""
    r = [x["route"] for x in legs if x.get("route")]
    both = [x for x in r if x.get("saving_usd") is not None and x.get("deribit") is not None and x.get("okx") is not None]
    return {"to": {v: sum(x.get("cheaper") == v for x in r) for v in VENUES},
            "compared": len(both), "one_venue": sum(bool(x.get("only")) for x in r),
            "saving_usd": round(sum(x["saving_usd"] for x in both), 2),
            "perp_gap_usd": round(mids["okx"] - mids["deribit"], 2) if {"deribit", "okx"} <= set(mids) else None}


def delta_warning(options: list[dict], hedges: list[dict]) -> dict | None:
    """A warning when the options' delta (each leg's forward delta on the spline, contracts = ETH) net of
    the perp legs is over DELTA_WARN_USD, or None. Legs with no delta (no book) are left out and named.

    With a perp leg, the gap is a note, not a warning: the optimizer sizes its perp (its delta rehedge, or
    an F leg of its own) against the whole book, positions already held included, which the review does
    not see; it hedges more than the batch's options whenever the book held delta already."""
    sign = lambda x: 1.0 if x["side"] == "buy" else -1.0  # noqa: E731
    priced = [x for x in options if x.get("delta") is not None]
    if not priced:
        return None
    opt = sum(sign(x) * x["qty"] * x["delta"] for x in priced)
    hedge = sum(sign(h) * h["qty"] for h in hedges)
    net, F = opt + hedge, priced[0]["F"]
    if abs(net) * F <= DELTA_WARN_USD:
        return None
    missing = [x["instrument"] for x in options if x.get("delta") is None]
    unpriced = f" Not counted (no book): {', '.join(missing)}." if missing else ""
    out = {"delta_eth": round(net, 1), "delta_usd": round(net * F), "limit_usd": DELTA_WARN_USD}
    if hedges:
        return out | {"title": "Perp hedges the book too", "level": "info",
                      "message": f"the option legs add {opt:+,.0f} ETH of delta and the perp leg {hedge:+,.0f}: "
                                 f"the optimizer sized the perp against the whole book, so the other {net:+,.0f} ETH "
                                 f"(${abs(net) * F:,.0f}) offsets delta already held. Nothing to do if that is "
                                 f"what you ran; a perp leg the optimizer did not size is worth a second look."
                                 + unpriced}
    side = "sell" if net > 0 else "buy"
    return out | {"title": "Delta left unhedged",
                  "message": f"the option legs add {opt:+,.0f} ETH of delta and no perp leg hedges it: {net:+,.0f} ETH "
                             f"(${abs(net) * F:,.0f}) is left unhedged, over the ${DELTA_WARN_USD:,.0f} band. Re-run "
                             f"the optimizer with Delta rehedge ticked, or hedge by hand: {side} ~{abs(net):,.0f} ETH "
                             f"of perp." + unpriced}


async def _perp_now(leg: dict, perp_fn, with_options: bool) -> dict:
    """The perp leg as the bot would see it now: mid, the touch's cost and size, in USD."""
    where = "OKX's ETH-USD-SWAP" if leg.get("venue") == "okx" else "Deribit's perp"
    pace = (f"on {where}, keeps pace with its exchange's option orders' fills" if with_options
            else f"on {where}, no option order with it: sent all at once")
    try:
        b = await perp_fn()
    except (httpx.HTTPError, KeyError):
        return {"note": f"perp hedge, {pace}; no book now"}
    bid, ask = b.get("best_bid_price"), b.get("best_ask_price")
    if not bid or not ask:
        return {"note": f"perp hedge, {pace}; no two-sided book now"}
    mid = (bid + ask) / 2
    touch = ask if leg["side"] == "buy" else bid
    size = b.get("best_ask_amount" if leg["side"] == "buy" else "best_bid_amount") or 0
    cost = abs(touch - mid) + perp.FEE_RATE * touch
    return {"fair_usd": round(mid, 2), "notional_usd": round(leg["qty"] * mid), "best_cost_usd": round(cost, 2),
            "best_cost_bps": round(1e4 * cost / mid, 1), "now_qty": round(min(leg["qty"], size / mid), 2),
            "note": f"perp hedge, {pace}"}


async def preview_books(expiries: list[str], instruments: list[str], feed_fn=None) -> dict[str, list[dict]]:
    """The expiries' books as the bot reads them (bot._books): every option's prices, marks and the
    forward from one book summary call, the instruments' own top of book and sizes from Deribit's quote
    channels, opened for the call (QuoteFeed: all quotes within ~0.05 s of one subscribe). Reading each
    leg's book over HTTP met Deribit's public limit beyond ~5 at once (18 Dec 2026: 7 of 12 legs lost
    their sizes); a leg the feed misses is still read that way, retried on a 429. The other strikes
    have no sizes, so the spline weighs them by spread only."""
    import httpx

    from plgo_options.market_data.deribit_quotes import QuoteFeed
    from plgo_options.market_data.smile_recorder import RateLimited

    from .bot import _books  # the bot imports this module's neighbours: import here, not at the top
    feed = (feed_fn or QuoteFeed)()
    try:
        if instruments:
            await feed.start(instruments, timeout=3.0)  # not alive: every own book over HTTP
        return await _books(expiries, instruments, feed=feed)
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 429:  # the page says so (routes: a 503 with a readable message)
            raise RateLimited("Deribit rate limit") from e
        raise
    finally:
        await feed.close()


def fit_warnings(fits: dict[str, tuple]) -> list[dict]:
    """The expiries whose spline is off its quotes (smile_fit.fit_error over the bot's MAX_FIT_ERROR):
    their fair values are not to be trusted, and the bot does not trade them until the books refill."""
    out = []
    for expiry, (q, smile) in sorted(fits.items()):
        if q is None or smile is None:
            continue
        rms, worst = fit_error(q, smile)
        if rms > MAX_FIT_ERROR:
            out.append({"expiry": expiry, "rms": round(rms, 2), "worst": round(worst, 1), "limit": MAX_FIT_ERROR,
                        "message": f"{expiry}: the spline is {rms:.2f} half-spreads off its quotes (worst strike "
                                   f"{worst:.1f}; normal is about 0.15, the bot waits above {MAX_FIT_ERROR:g}). "
                                   f"The books are thin, often around Deribit's 08:00 UTC expiry: the fair values "
                                   f"and costs below are not reliable. Try again in a few minutes."})
    return out


def _okx_book(name: str, books: list[dict], okx_books: dict[str, dict]) -> dict:
    """OKX's book for an OKX leg, with Deribit's index (its own strike's, else the expiry's), as the bot has it;
    an empty dict when OKX shows none."""
    b = okx_books.get(name)
    S = next((x.get("estimated_delivery_price") for x in books if x["instrument_name"] == name), None) \
        or next((x["estimated_delivery_price"] for x in books if x.get("estimated_delivery_price")), None)
    return b | {"estimated_delivery_price": S} if b and S else {}


def _price_now(leg: dict, books: list[dict], now: float, start_vp: float, fits: dict[str, tuple],
               venue_book: dict | None = None) -> dict:
    """fits: {expiry: (otm_quotes, spline_smile)}, filled on first use and shared by the legs. ``venue_book``:
    an OKX leg's book (_okx_book), whose touch is costed against the spline of Deribit's ``books``."""
    expiry = leg["instrument"].split("-")[1]
    book = venue_book if venue_book is not None else next(
        (b for b in books if b["instrument_name"] == leg["instrument"]), None)
    if not book:
        return {"note": f"no {VENUES.get(leg.get('venue', 'deribit'), '')} book to price against".replace("  ", " ")}
    if expiry not in fits:
        q = otm_quotes(expiry, books, dt.datetime.fromtimestamp(now, dt.timezone.utc))
        fits[expiry] = (q, spline_smile(q) if q is not None else None)
    q, smile = fits[expiry]
    if q is None:
        return {"note": "no book to price against"}
    fair = spline_fair(q, float(leg["instrument"].split("-")[2]), leg["instrument"].split("-")[3], smile)
    o = ThresholdOrder(0, leg["instrument"], leg["side"], leg["qty"], 0, now, now + 12 * 3600, start_vp, start_vp,
                       start_vp, leg["qty"], venue=leg.get("venue", "deribit"))   # its venue's fee
    depth = BookDepth(leg["instrument"], [tuple(x) for x in book.get("bids") or []],
                      [tuple(x) for x in book.get("asks") or []])
    d = decide(o, now, fair, book["estimated_delivery_price"], depth)
    from .rfq import _fwd_delta  # rfq imports this module: import here, not at the top
    vg = fair["vega"]
    K, cp = float(leg["instrument"].split("-")[2]), leg["instrument"].split("-")[3]
    return {"fair_usd": round(fair["fair"], 2), "iv": round(fair["iv"] * 100, 1), "vega": round(vg, 2),
            "delta": round(_fwd_delta(q["F"], K, q["T"], fair["iv"], cp), 4), "F": q["F"],
            "best_cost_usd": None if d.best_cost is None else round(d.best_cost, 2),
            "best_cost_vp": None if d.best_cost is None or not vg else round(d.best_cost / vg, 2),
            "now_qty": d.qty, "note": "" if fair["inside"] else "outside the spline's strikes: the bot will not trade it"}
