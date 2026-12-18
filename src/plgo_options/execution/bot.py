"""The execution bot (Cloud Scheduler: POST /api/execution-bot/tick, every minute).

Each scheduler call holds the lease and runs a pass every 5 seconds for 55 seconds
(run_minute). A pass, for every working parent order (execution/store.py):
    1) past its deadline: expired, the unfilled remainder reported, nothing crossed; with
       leftover_rfq, the remainder then goes out as a Block RFQ the bot accepts within the
       order's hard limit (leftovers.py, a step of every pass)
    2) the kill switch on: nothing sent, the pass recorded as halted
    3) a fill on the same option on the same venue in the last 2 minutes: it rests (cooldown),
       so that book can refill and our taking does not chase it
    4) otherwise: the expiry's smile, every strike's top of book with its size from a
       WebSocket quote feed (market_data/deribit_quotes.py, one per scheduler call) and
       the forward, index and marks from one book summary call; the spline's fair value
       (smile_fit: one spline per expiry through every strike, the traded one included,
       weighted by spread and the thinner side's size), the
       threshold decision (threshold.decide), and for a take, one IOC limit order
       at the top of the book through the connector, its fills recorded

Without the feed (it failed to start, or dropped), a pass reads the worked options' own
books over HTTP and the summary's prices for the rest, which have no sizes, so the
spline falls back to spread-only weights.

A perp hedge sent with the options (perp.py) is worked after them on each pass, keeping pace
with their fills.

Venues. An option order trades on Deribit or on OKX (``ThresholdOrder.venue``). An OKX order
is priced like a Deribit one, off Deribit's spline and index, which are the reference market,
but decides on and takes OKX's own book (okx_market.py), net of OKX's taker fee (the demo
account's own rate on testnet, OKX's regular one in paper), and is margin-checked on creation
against the OKX account (rails.margin_check through okx.py). Its "testnet" mode is OKX demo
trading (okx.py); its "live" mode OKX production, behind its own switch (rails.okx_live_blocker:
EXEC_BOT_OKX_LIVE=1, OKX_DEMO=0, OKX_CONNECTOR_PRODUCTION=1 and the production key), apart from
Deribit's. An OKX batch's perp hedge trades OKX's perp (perp.py). Each venue's account has its own
halt and daily caps (rails.scope: "testnet", "live" for Deribit, "okx_testnet", "okx_live"), and
the 2-minute rest after a fill is per venue and option: a halt on Deribit testnet does not stop
OKX demo, nor an OKX fill rest the Deribit book.

Routing. A leg sent "to the cheaper exchange" is two orders, one on Deribit and one on OKX, sharing its
quantity (``route_group``: each takes only what the pair has not filled). On each pass both go through the
threshold decision on their own book; when both would take, the cheaper one does (cost per contract against
the spline, fee included), and when it cannot (its connector down, a halt, an IOC that met nothing) the other
one gets its turn. The OKX order's cost carries its hedge (hedge_adj_usd): the batch's perp hedges each
venue's fills on that venue's perp, and OKX's perp sits a few bps over Deribit's (6 bps median on
December, 7-14 Dec 2026), which makes OKX's puts look cheaper and its calls dearer by delta x the gap, given
back on the hedge. Each order keeps its own venue's rails, halt, caps, cooldown and position checks.

After a fill the bot keeps coming back, working orders or not, until its markouts are taken
(markouts.py: the market 5 s to 1 h after each fill, recorded at the start of each pass).

Takes, fills, errors and expiries are recorded on the pass they happen; the routine
outcomes (wait, cooldown, halted, ...) once a minute, on its first pass, so the DB
(on GCS FUSE on Cloud Run) is not written every 5 seconds.

Modes. "paper": the PaperConnector fills against the same book the decision saw.
"testnet": the same decision (production books and spline), then the IOC goes to
Deribit testnet through the connector, checked healthy first; it fills only if
testnet's own book has something at our limit, so it proves the order path (labels,
fills, fees, recording), not our costs. An IOC that meets nothing is recorded as
no_fill and starts no rest. "live": the same on Deribit production, off unless Lucas
switches it on. Both venue modes go through the rails (rails.py): a cap on each IOC's size,
daily caps on contracts and premium, and a position check around each IOC that halts the
mode on a mismatch.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import functools
import random
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from plgo_options.agents.store import kill_switch_on
from plgo_options.market_data.deribit_quotes import QuoteFeed
from plgo_options.pricing.exchange_quotes import option_fee_usd
from plgo_options.pricing.smile_fit import fit_error, otm_quotes, spline_fair, spline_smile

from . import leftovers, markouts, okx_market, perp, rails, store
from .models import BookDepth, BookTop, OrderIntent, OrderStatus
from .deribit import ConnectorError, testnet_connector
from .okx import demo_connector as okx_demo_connector
from .paper import PaperConnector, deribit_option_fee, okx_option_fee
from .threshold import (MARKET_LOOKBACK, MAX_FIT_ERROR, QTY_STEPS, Decision, ThresholdOrder, decide, market_vp,
                        venue_step)

LOCK, LOCK_TTL = "exec_tick", 120.0
PERIOD, SPAN = 5.0, 55.0   # a pass every 5 s, for 55 s of each scheduler minute
# After a fill the option rests 2 minutes. Replayed on 7-9 Nov 2026 quotes
# (scripts/execution_replay.py --grid), 120 s against 300 s finished ~1.5 h sooner and
# ~0.01 vol points cheaper; shorter rests gain little more, and live makers may requote
# worse after being hit, which no replay shows.
COOLDOWN = 120.0
ROUTINE = {"wait", "outside", "no_book", "cooldown", "halted", "no_fill", "connector_down", "day_cap"}  # recorded once a minute
API = "https://www.deribit.com/api/v2/public"
# The venue for each non-paper mode; the live one refuses unless production is switched on (rails.py).
CONNECTORS: dict[str, Callable[[], Any]] = {"testnet": testnet_connector, "live": rails.live_connector}
# books_fn(expiries, instruments) -> {expiry: books}: every option of the expiries, and
# the instruments' own books with their levels
BooksFn = Callable[[list[str], list[str]], Awaitable[dict[str, list[dict]]]]
# okx_books_fn(instruments) -> {instrument: book}: OKX's books in Deribit's shape (okx_market.books)
OkxBooksFn = Callable[[list[str]], Awaitable[dict[str, dict]]]
VENUE_NAMES = {"deribit": "Deribit", "okx": "OKX"}
OKX_PERP_FN: perp.PerpFn = okx_market.perp_book   # OKX's ETH-USD-SWAP book, for its perp hedges
# Deribit orders not routed get OKX's price at each fill (_shadow), read with okx_market.books when no okx_books_fn
# is given; off, they get it only when one is (tests without OKX books turn it off: tests/conftest.py)
OKX_SHADOW = True


def connector_for(o: ThresholdOrder) -> Any:
    """The connector an order's venue and mode send to, or ConnectorError."""
    if o.venue == "okx":   # demo for testnet; production only once rails.okx_live_blocker clears
        return okx_demo_connector() if o.mode == "testnet" else rails.okx_live_connector()
    return CONNECTORS[o.mode]()


def _summary_book(s: dict) -> dict:
    """A get_book_summary_by_currency row in the shape of an order book (top only)."""
    S = s["estimated_delivery_price"]
    return {"instrument_name": s["instrument_name"], "bids": None, "asks": None,
            "best_bid_price": s.get("bid_price"), "best_ask_price": s.get("ask_price"),
            "best_bid_amount": None, "best_ask_amount": None, "mark_price": s["mark_price"],
            "mark_iv": s["mark_iv"], "underlying_price": s["underlying_price"], "index_price": S,
            "estimated_delivery_price": S, "open_interest": s.get("open_interest"),
            "stats": {"volume": s.get("volume")}}


def _with_quote(b: dict, q: dict) -> dict:
    """A book with its top of book (prices and sizes) from the quote feed."""
    bid, ask = q.get("best_bid_price") or None, q.get("best_ask_price") or None
    ba, aa = q.get("best_bid_amount") or 0.0, q.get("best_ask_amount") or 0.0
    return {**b, "best_bid_price": bid, "best_ask_price": ask, "best_bid_amount": ba, "best_ask_amount": aa,
            "bids": [[bid, ba]] if bid and ba else [], "asks": [[ask, aa]] if ask and aa else []}


async def _get(c: httpx.AsyncClient, method: str, **params) -> Any:
    r = await c.get(f"{API}/{method}", params=params)
    r.raise_for_status()
    return r.json()["result"]


async def _names(expiries: list[str]) -> list[str]:
    """Every listed option of the expiries."""
    async with httpx.AsyncClient(timeout=10) as c:
        summary = await _get(c, "get_book_summary_by_currency", currency="ETH", kind="option")
    return [s["instrument_name"] for s in summary if s["instrument_name"].split("-")[1] in expiries]


OWN_BOOK_READS = 3  # own books read at once, the summary read beside them: under Deribit's ~5
OWN_BOOK_WAITS = (0.5, 1.0, 2.0)  # before each retry of a 429, times 1-2 (jitter): Deribit refills ~1 read/s


async def _books(expiries: list[str], instruments: list[str], feed: QuoteFeed | None = None) -> dict[str, list[dict]]:
    """Every option of the expiries from one book summary call (forward, index, marks,
    and top of book prices fresh to the second, but no sizes), each with its live top
    of book and sizes from the feed when it is alive. Instruments the feed does not
    cover are read over HTTP, top of book with its size."""
    live = feed.quotes if feed is not None and feed.alive else {}
    need = [n for n in instruments if n not in live]
    async with httpx.AsyncClient(timeout=10) as c:
        gate = asyncio.Semaphore(OWN_BOOK_READS)

        async def book(name: str) -> dict | None:
            # Deribit's public limit lets about 5 reads through at once and answers the rest with a 429
            # (18 Dec 2026: 7 of 12 at once refused, a single read fine again after ~1 s). A refused own
            # book fell back to the summary's book without sizes, so the leg had no cost to route on nor
            # to record against the other exchange. Read OWN_BOOK_READS at a time, a 429 retried after
            # OWN_BOOK_WAITS with jitter so the retries do not meet again. Only the review and a bot
            # without its quote feed read own books over HTTP: a few seconds more is fine for both.
            async with gate:
                for wait in (*OWN_BOOK_WAITS, None):
                    try:
                        return await _get(c, "get_order_book", instrument_name=name, depth=1)
                    except httpx.HTTPStatusError as e:
                        if e.response.status_code != 429 or wait is None:
                            return None
                    await asyncio.sleep(wait * (1 + random.random()))
            return None

        summary, *own = await asyncio.gather(_get(c, "get_book_summary_by_currency", currency="ETH", kind="option"),
                                             *(book(n) for n in need))
    own_by = {b["instrument_name"]: b for b in own if b}
    out: dict[str, list[dict]] = {e: [] for e in expiries}
    for s in summary:
        name = s["instrument_name"]
        e = name.split("-")[1]
        if e in out:
            b = _summary_book(s)
            out[e].append(_with_quote(b, live[name]) if name in live else own_by.get(name) or b)
    return out


def _depth(b: dict) -> BookDepth:
    return BookDepth(b["instrument_name"], [tuple(x) for x in b.get("bids") or []],
                     [tuple(x) for x in b.get("asks") or []], b.get("mark_price"), time.time())


def _price(expiry: str, books: list[dict], orders: list[ThresholdOrder], now: float,
           okx: dict[str, dict] | None = None) -> dict[int, tuple | str]:
    """{order id: (fair, book) or why there is none}: one spline for the expiry, from Deribit's books. An OKX
    order's book is OKX's (``okx``), carrying Deribit's index to turn its ETH prices into USD. CPU only."""
    by_name = {b["instrument_name"]: b for b in books}
    index = next((b["estimated_delivery_price"] for b in books if b.get("estimated_delivery_price")), None)
    q = otm_quotes(expiry, books, dt.datetime.fromtimestamp(now, dt.timezone.utc))
    smile = spline_smile(q) if q is not None else None
    bad = None
    if smile is not None:
        rms, worst = fit_error(q, smile)
        if rms > MAX_FIT_ERROR:
            bad = (f"{expiry}: the spline is off its quotes ({rms:.2f} half-spreads, worst strike {worst:.1f}): "
                   f"thin books, waiting for them to refill")
    out: dict[int, tuple | str] = {}
    for o in orders:
        book = by_name.get(o.instrument)
        if o.venue == "okx":
            theirs = (okx or {}).get(o.instrument)
            S = (book or {}).get("estimated_delivery_price") or index
            book = theirs | {"estimated_delivery_price": S} if theirs and S else None
        if book is None or book.get("bids") is None:
            out[o.id] = f"{o.instrument}: no {VENUE_NAMES.get(o.venue, o.venue)} order book"
        elif q is None:
            out[o.id] = f"{expiry}: too few two-sided strikes to fit"
        elif bad:
            out[o.id] = bad
        else:
            out[o.id] = (spline_fair(q, o.strike, o.cp, smile), book)
    return out


async def _tick(o: ThresholdOrder, now: float, action: str, record: bool, **kw) -> None:
    if record or action not in ROUTINE:
        await store.add_tick(o.id, now, action, **kw)


async def _okx_rate(o: ThresholdOrder) -> float | None:
    """The OKX account's option taker rate for an OKX testnet or live order (the connector reads it hourly); None
    (OKX's regular rate, exchange_quotes.OKX_OPTION_TAKER) in paper, for a Deribit order, or if it cannot be read."""
    if o.venue != "okx" or o.mode == "paper":
        return None
    try:
        return await connector_for(o).taker_rate()
    except ConnectorError:
        return None


def hedge_adj_usd(o: ThresholdOrder, fair: dict, mids: dict[str, float] | None) -> float:
    """What a routed OKX order's hedge costs over the same hedge on Deribit, USD per contract (Routing): the
    option's hedge is -delta of perp bought for a buy, on OKX's perp at its mid against Deribit's."""
    if o.venue != "okx" or not mids or "okx" not in mids or "deribit" not in mids:
        return 0.0
    gap = mids["okx"] - mids["deribit"]
    delta = float(fair.get("delta") or 0.0)
    return -delta * gap if o.side == "buy" else delta * gap


Plan = tuple  # (Decision, ctx, fair, book, S, depth, fee rate): _decide's


async def _decide(o: ThresholdOrder, priced: tuple | str, now: float, market: float | None = None,
                  adj_usd: float = 0.0) -> Plan | str:
    """The threshold decision on the order's book, or why there is no price."""
    if isinstance(priced, str):
        return priced
    fair, book = priced
    S = book["estimated_delivery_price"]
    depth = _depth(book)
    rate = await _okx_rate(o)
    d = decide(o, now, fair, S, depth, market=market, fee_rate=rate, adj_usd=adj_usd)
    ctx = dict(theta_vp=d.theta_vp, theta_usd=d.theta_usd, best_cost=d.best_cost, fair_usd=fair["fair"],
               iv=fair["iv"], vega=fair["vega"], S=S)
    return d, ctx, fair, book, S, depth, rate


async def _work(o: ThresholdOrder, priced: tuple | str, now: float, record: bool,
                market: float | None = None, plan: Plan | str | None = None, adj_usd: float = 0.0,
                routed: dict[str, Any] | None = None) -> dict[str, Any]:
    """``routed``: a routed order's comparison when it takes (_route), kept on each fill: alt_venue, alt_cost_usd
    (the other exchange's cost at the touch per contract, its hedge correction in), adj_usd (this order's)."""
    plan = plan if plan is not None else await _decide(o, priced, now, market, adj_usd)
    if isinstance(plan, str):
        await _tick(o, now, "no_book", record, detail=plan)
        return {"id": o.id, "action": "no_book", "detail": plan}
    d, ctx, fair, book, S, depth, rate = plan
    if d.action != "take":
        await _tick(o, now, d.action, record, detail=d.detail, **ctx)
        return {"id": o.id, "action": d.action, "detail": d.detail}

    if o.mode == "paper":
        async def top(_: str) -> BookTop:
            return BookTop(o.instrument, book.get("best_bid_price"), book.get("best_ask_price"),
                           book.get("best_bid_amount"), book.get("best_ask_amount"), book.get("mark_price"), now)

        async def levels(_: str) -> BookDepth:
            return depth

        fee_fn = okx_option_fee(rate) if o.venue == "okx" else deribit_option_fee
        conn = PaperConnector(top, fee_fn=fee_fn, clock=lambda: now, depth=levels)
        qty, cut = d.qty, ""
    else:  # a venue: the rails first (rails.py)
        acct = rails.scope(o.mode, o.venue)   # the account: its own halt and daily caps
        if halt := (await store.halts()).get(acct):
            detail = f"{acct} halted by a failed position check: {halt['reason']}; clear it on the page"
            await _tick(o, now, "halted", record, detail=detail, **ctx)
            return {"id": o.id, "action": "halted", "detail": detail}
        qty, cut = rails.take_size(o.mode, d.qty, venue_step(o.venue))
        qty, why = await rails.room(o.mode, qty, d.limit_price * S, now, o.venue)
        if qty < venue_step(o.venue):
            await _tick(o, now, "day_cap", record, detail=why + ": nothing sent", **ctx)
            return {"id": o.id, "action": "day_cap", "detail": why}
        cut = why or cut
        try:
            conn = connector_for(o)
            ok = await conn.healthy()  # auth, rate limit, ETH locked, or an earlier send still in doubt
            before = await rails.position(conn, o.instrument) if ok else 0.0
        except ConnectorError as ex:
            ok, why = False, str(ex)
        else:
            why = "unhealthy"
        if not ok:
            await _tick(o, now, "connector_down", record,
                        detail=f"{VENUE_NAMES.get(o.venue, o.venue)} {o.mode} connector {why}: nothing sent", **ctx)
            return {"id": o.id, "action": "connector_down"}
    intent = OrderIntent(intent_id=f"thr{o.id}-{int(now * 1000)}", proposal_id=f"exec-{o.id}",
                         instrument=o.instrument, side=o.side, qty=qty, limit_price=d.limit_price,
                         time_in_force="IOC")
    st = await conn.submit(intent)
    if st.status is OrderStatus.REJECTED:
        if why := _blocking(o, st.reject_reason or ""):  # retrying cannot help: stop and say so on the page
            detail = f"{why}; paused, nothing more sent: fix it, then resume ({VENUE_NAMES.get(o.venue, o.venue)}: {st.reject_reason})"
            await store.add_tick(o.id, now, "blocked", detail=detail, **ctx)
            await store.set_status(o.id, store.PAUSED, detail)
            return {"id": o.id, "action": "blocked", "detail": detail}
        await _tick(o, now, "rejected", record, detail=st.reject_reason or "", **ctx)
        return {"id": o.id, "action": "rejected", "detail": st.reject_reason}
    if not st.fills:  # an IOC that met nothing at our limit on that venue's book: no rest, the next pass decides again
        detail = f"IOC {o.side} {qty:g} at {d.limit_price} on {VENUE_NAMES.get(o.venue, o.venue)} {o.mode}: nothing there at that price"
        if o.mode != "paper" and (bad := await rails.reconcile(conn, o.instrument, before, 0.0)):  # a fill we were not told of
            await store.set_halt(acct, bad, now)
            await store.add_tick(o.id, now, "mismatch", detail=f"{bad}: {acct} halted")
            return {"id": o.id, "action": "mismatch", "detail": bad}
        await _tick(o, now, "no_fill", record, detail=detail, **ctx)
        return {"id": o.id, "action": "no_fill", "detail": detail}
    fills = []
    mark = book.get("mark_price")
    bid, ask = book.get("best_bid_price"), book.get("best_ask_price")
    mid = (bid + ask) / 2 if bid and ask else None
    for f in st.fills:
        usd = f.price * S
        # The fee per contract, which the cost per contract carries: paper, the venue's schedule; on a venue,
        # what it charged for the whole fill (ETH) over the fill's contracts. fee_usd stays the fill's total.
        fee_per = option_fee_usd(o.venue, S, usd, rate) if o.mode == "paper" else f.fee * S / f.qty
        # a fresh paper connector each pass restarts its ids: key paper fills by the intent too
        fills.append(dict(ts=now if o.mode == "paper" else (f.ts or now), intent_id=f.intent_id,
                          trade_id=f"{f.intent_id}/{f.trade_id}" if o.mode == "paper" else f.trade_id,
                          price_eth=f.price, price_usd=usd,
                          qty=f.qty, fee_usd=f.fee * S, mode=o.mode,
                          fair_usd=fair["fair"],
                          mark_usd=mark * S if mark is not None else None,
                          mid_usd=mid * S if mid is not None else None,
                          cost_usd=(usd - fair["fair"] if o.side == "buy" else fair["fair"] - usd) + fee_per,
                          S=S, iv=fair["iv"], vega=fair["vega"])   # the market at the fill: its markouts start here
                     | (routed or {}))
    await store.add_fills(o.id, fills)
    await _tick(o, now, "take", record, qty=st.filled_qty, detail=d.detail if qty == d.qty else f"{d.detail}; cut to {qty:g} by the {cut}", **ctx)
    if o.mode != "paper":  # the account must show what we just recorded, or nothing more is sent in this mode
        if bad := await rails.reconcile(conn, o.instrument, before, st.filled_qty if o.side == "buy" else -st.filled_qty,
                                        step=venue_step(o.venue)):
            await store.set_halt(acct, bad, now)
            await store.add_tick(o.id, now + 0.001, "mismatch", detail=f"{bad}: {acct} halted")
    left = o.remaining - st.filled_qty
    if o.route_group is not None:   # the pair is done when no venue can take what is left
        if left < min(QTY_STEPS.values()) - 1e-9:
            for i in await store.group_ids(o.id):
                await store.set_status(i, "filled")
    elif left < venue_step(o.venue) - 1e-9:
        await store.set_status(o.id, "filled")
    return {"id": o.id, "action": "take", "qty": st.filled_qty, "cost": d.est_cost}


def _blocking(o: ThresholdOrder, reason: str) -> str | None:
    """A rejection no retry will get past, in words for the page; None for one the next pass may clear (a
    price that moved, a book that changed). On 23 Nov 2026 testnet orders were refused ~240 times an hour each
    for three hours, the account out of margin (not_enough_funds), one on a strike testnet does not list."""
    r = reason.lower()
    venue = VENUE_NAMES.get(o.venue, o.venue)
    if "not_enough_funds" in r or "not enough funds" in r or "insufficient" in r:   # OKX: "Insufficient ... margin"
        return f"not enough margin on the {venue} {o.mode} account: free some (close or shrink a position) or top it up"
    if "instrument not found" in r or "not listed on okx" in r:
        return f"{o.instrument} is not listed on {venue} {o.mode}"
    if "has no good_til_day" in r:
        return f"{venue} has no such order type"
    return None


async def _busy(now: float) -> bool:
    """Work to do: an order working, a remainder on its way to an RFQ, or a markout due within the next minute."""
    if await store.working_orders() or await store.open_leftovers():
        return True
    return bool(await store.due_markouts(now + SPAN + PERIOD, markouts.HORIZONS, markouts.LATE))


async def _expiries(now: float) -> list[str]:
    """The expiries the quote feed covers: the working orders' and those of fills awaiting markouts."""
    due = await store.due_markouts(now + SPAN + PERIOD, markouts.HORIZONS, markouts.LATE)
    return sorted({o.expiry for o in await store.working_orders() if not o.is_perp} | {d["instrument"].split("-")[1] for d in due})


def _hms(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%H:%M:%S")


async def _pass(now: float, books_fn: BooksFn, halted: Callable[[], Awaitable[bool]],
                record: bool, perp_fn: perp.PerpFn = perp.production_book,
                okx_books_fn: OkxBooksFn | None = None) -> dict[str, Any]:
    """One pass over the working orders; the caller holds the lease."""
    out: dict[str, Any] = {"ts": now, "orders": []}
    try:
        out["markouts"] = await markouts.observe(now, books_fn)
    except Exception as ex:  # a markout is a measurement: never let it stop the trading
        out["markout_error"] = f"{type(ex).__name__}: {ex}"
    live = []
    for o in await store.working_orders():
        if now >= o.deadline_ts:
            note = f"deadline passed with {o.remaining:g} of {o.qty:g} unfilled"
            await store.add_tick(o.id, now, "expired", detail=note)
            await store.set_status(o.id, "expired", note)
            if o.leftover_rfq and o.remaining >= venue_step(o.venue):
                await store.set_leftover(o.id, leftovers.initial(o, now))
            out["orders"].append({"id": o.id, "action": "expired", "detail": note})
        else:
            live.append(o)
    try:
        if done := await leftovers.step(now, books_fn, halted):
            out["leftovers"] = done
    except Exception as ex:  # the remainders' RFQs must never stop the working orders
        out["leftover_error"] = f"{type(ex).__name__}: {ex}"
    if live and await halted():
        for o in live:
            await _tick(o, now, "halted", record, detail="kill switch on")
        out["halted"] = True
        out["orders"] += [{"id": o.id, "action": "halted"} for o in live]
        return out
    hedges = [o for o in live if o.is_perp]
    live = [o for o in live if not o.is_perp]
    try:
        await _options(now, live, books_fn, record, out, okx_books_fn, perp_fn)
    finally:  # the hedges after the options, so they see this pass's fills
        for o in hedges:
            try:
                r = await perp.work(o, now, record, {"deribit": perp_fn, "okx": OKX_PERP_FN}, connector_for,
                                    _tick, _blocking)
            except Exception as ex:
                await store.add_tick(o.id, now, "error", detail=f"{type(ex).__name__}: {ex}")
                r = {"id": o.id, "action": "error", "detail": str(ex)}
            out["orders"].append(r)
    return out


async def _perp_mids(perp_fn: perp.PerpFn) -> dict[str, float]:
    """Each venue's perp mid, USD, for the routed orders' hedge (hedge_adj_usd), both read at once; a venue whose
    book is out is left out, and its routed orders then compare without the hedge, which their ticks say."""
    venues = ("deribit", "okx")
    books = await asyncio.gather(perp_fn(), OKX_PERP_FN(), return_exceptions=True)
    return {v: (b["best_bid_price"] + b["best_ask_price"]) / 2 for v, b in zip(venues, books)
            if isinstance(b, dict) and b.get("best_bid_price") and b.get("best_ask_price")}


async def _route(group: list[ThresholdOrder], priced: dict[int, tuple | str], now: float, record: bool,
                 seen: dict[int, list[float]], mids: dict[str, float], rested: dict) -> list[dict[str, Any]]:
    """One routed leg's orders (Routing): each decides on its own book; of those that would take, the cheapest
    goes first, and the next only if it took nothing. One result per order."""
    plans, adjs = {}, {}
    for o in group:
        p = priced[o.id]
        adj = adjs[o.id] = hedge_adj_usd(o, p[0], mids) if not isinstance(p, str) else 0.0
        plan = await _decide(o, p, now, market_vp(seen.get(o.id, [])), adj)
        if o.venue == "okx" and not isinstance(plan, str) and not {"deribit", "okx"} <= set(mids):
            missing = " and ".join(VENUE_NAMES[v] for v in ("deribit", "okx") if v not in mids)
            plan = (dataclasses.replace(plan[0], detail=f"{plan[0].detail}; without the hedge correction: "
                                                        f"{missing}'s perp book is out"), *plan[1:])
        plans[o.id] = plan
    takes = sorted((o for o in group if not isinstance(plans[o.id], str) and plans[o.id][0].action == "take"),
                   key=lambda o: plans[o.id][0].best_cost)
    name = lambda o: VENUE_NAMES.get(o.venue, o.venue)  # noqa: E731
    results, took = {}, None
    for o in takes:
        d = plans[o.id][0]
        if took is None:
            others = [x for x in takes if x is not o]
            if others:
                d = dataclasses.replace(d, detail=f"{d.detail}; routed here, ${d.best_cost:.2f} against "
                                                  f"{name(others[0])}'s ${plans[others[0].id][0].best_cost:.2f}")
            r = await _work(o, priced[o.id], now, record, plan=(d, *plans[o.id][1:]), routed=_compared(o, group, plans, adjs))
            results[o.id] = r
            if r["action"] == "take" and r["qty"] > 0:
                rested[(o.venue, o.instrument)] = now
                took = o
            continue
        wait = Decision("wait", d.theta_vp, d.theta_usd, d.best_cost,
                        detail=f"routed to {name(took)}: ${plans[took.id][0].best_cost:.2f} there against "
                               f"${d.best_cost:.2f} here")
        results[o.id] = await _work(o, priced[o.id], now, record, plan=(wait, *plans[o.id][1:]))
    for o in group:
        if o.id not in results:
            results[o.id] = await _work(o, priced[o.id], now, record, plan=plans[o.id])
    return [results[o.id] for o in group]


def _compared(o: ThresholdOrder, group: list[ThresholdOrder], plans: dict[int, Plan | str],
              adjs: dict[int, float]) -> dict[str, Any]:
    """What a routed order's fills are measured against (store.routing_summary): the other exchange's cost at the
    touch this pass, per contract with its hedge correction, whether it would have taken or waited; none when it
    had no price. ``adj_usd`` is this order's own correction, which its fills' cost does not carry."""
    other = next((x for x in group if x is not o), None)
    plan = plans.get(other.id) if other else None
    alt = None if plan is None or isinstance(plan, str) else plan[0].best_cost
    return {"adj_usd": round(adjs.get(o.id, 0.0), 4)} | (
        {"alt_venue": other.venue, "alt_cost_usd": round(alt, 4)} if alt is not None else {})


async def _shadow(twin: ThresholdOrder | None, priced: dict[int, tuple | str], now: float,
                  mids: dict[str, float]) -> dict[str, Any] | None:
    """OKX's cost for a Deribit order it was not offered, kept on the order's fills as a routed order's
    other exchange is (store.shadow_summary): the same order's decision on OKX's book (``twin``, paper, so
    OKX's regular fee), per contract at the touch with its hedge correction. None without an OKX book
    or without both perps' mids (no hedge correction, no fair comparison). A measurement only: never
    let it stop the order."""
    if twin is None or not {"deribit", "okx"} <= set(mids):
        return None
    p = priced.get(twin.id)
    if p is None or isinstance(p, str):
        return None
    try:
        plan = await _decide(twin, p, now, adj_usd=hedge_adj_usd(twin, p[0], mids))
    except Exception:
        return None
    if isinstance(plan, str) or plan[0].best_cost is None:
        return None
    return {"alt_venue": "okx", "alt_cost_usd": round(plan[0].best_cost, 4), "adj_usd": 0.0}


async def _options(now: float, live: list[ThresholdOrder], books_fn: BooksFn, record: bool,
                   out: dict[str, Any], okx_books_fn: OkxBooksFn | None = None,
                   perp_fn: perp.PerpFn = perp.production_book) -> None:
    rested = await store.last_fill_ts([o.instrument for o in live])
    active = []
    for o in live:
        t = rested.get((o.venue, o.instrument))
        if t is not None and now - t < COOLDOWN:
            detail = f"resting after the fill at {_hms(t)} UTC, until {_hms(t + COOLDOWN)}"
            await _tick(o, now, "cooldown", record, detail=detail)
            out["orders"].append({"id": o.id, "action": "cooldown", "detail": detail})
        else:
            active.append(o)
    if not active:
        return
    by_exp: dict[str, list[ThresholdOrder]] = defaultdict(list)
    for o in active:
        by_exp[o.expiry].append(o)
    t0 = time.time()
    try:
        books = await books_fn(sorted(by_exp), sorted({o.instrument for o in active}))
    except Exception as ex:  # Deribit hiccup (a 5xx, a timeout): this pass trades nothing, the next tries again
        out["error"] = detail = f"Deribit: {type(ex).__name__}: {ex}"
        for o in active:
            await _tick(o, now, "no_book", record, detail=detail)
            out["orders"].append({"id": o.id, "action": "no_book", "detail": detail})
        return
    okx_books: dict[str, dict] = {}
    # Deribit orders OKX was not offered: OKX's price is read beside them, each fill keeps it (_shadow)
    twins = {o.id: dataclasses.replace(o, id=-o.id, venue="okx", mode="paper")
             for o in active if o.venue == "deribit" and o.route_group is None
             } if okx_books_fn is not None or OKX_SHADOW else {}
    okx_books_fn = okx_books_fn or okx_market.books
    if on_okx := sorted({o.instrument for o in active if o.venue == "okx"} | {o.instrument for o in twins.values()}):
        try:
            okx_books = await okx_books_fn(on_okx)
        except Exception as ex:  # OKX's books are out: its orders wait (no book), Deribit's go on unmeasured
            if any(o.venue == "okx" for o in active):
                out["okx_error"] = f"OKX: {type(ex).__name__}: {ex}"
    out["books_secs"] = round(time.time() - t0, 2)
    seen = await store.recent_costs([o.id for o in active], now - MARKET_LOOKBACK)  # threshold.market_vp
    twins = {i: t for i, t in twins.items() if t.instrument in okx_books}   # OKX lists it and its book came back
    mids = (await _perp_mids(perp_fn) if twins or any(o.route_group is not None and o.venue == "okx" for o in active)
            else {})
    for e, orders in by_exp.items():
        try:
            priced = await asyncio.to_thread(_price, e, books.get(e, []),
                                             orders + [twins[o.id] for o in orders if o.id in twins], now, okx_books)
        except Exception as ex:  # the expiry cannot be priced: say so on each order, go on
            priced = {o.id: f"{e}: {type(ex).__name__}: {ex}" for o in orders}
        groups: dict[int, list[ThresholdOrder]] = defaultdict(list)
        for o in orders:
            if o.route_group is not None:
                groups[o.route_group].append(o)
        for g in groups.values():
            if len(g) < 2:   # its pair is resting or done: it works alone
                continue
            try:
                out["orders"] += await _route(g, priced, now, record, seen, mids, rested)
            except Exception as ex:
                for o in g:
                    await store.add_tick(o.id, now, "error", detail=f"{type(ex).__name__}: {ex}")
                    out["orders"].append({"id": o.id, "action": "error", "detail": str(ex)})
        routed = {o.id for g in groups.values() if len(g) > 1 for o in g}
        for o in orders:
            if o.id in routed:
                continue
            if now - rested.get((o.venue, o.instrument), -COOLDOWN) < COOLDOWN:  # another order took it this pass
                await _tick(o, now, "cooldown", record, detail="resting after a fill on the same option")
                out["orders"].append({"id": o.id, "action": "cooldown"})
                continue
            try:
                p = priced[o.id]   # a routed OKX order working alone still hedges on OKX's perp
                adj = hedge_adj_usd(o, p[0], mids) if o.route_group is not None and not isinstance(p, str) else 0.0
                shadow = await _shadow(twins.get(o.id), priced, now, mids)
                r = await _work(o, p, now, record, market_vp(seen.get(o.id, [])), adj_usd=adj, routed=shadow)
            except Exception as ex:  # one bad order must not stop the others
                await store.add_tick(o.id, now, "error", detail=f"{type(ex).__name__}: {ex}")
                r = {"id": o.id, "action": "error", "detail": str(ex)}
            if r["action"] == "take" and r["qty"] > 0:
                rested[(o.venue, o.instrument)] = now
            out["orders"].append(r)


async def run_tick(now: float | None = None, books_fn: BooksFn = _books,
                   halted: Callable[[], Awaitable[bool]] = kill_switch_on,
                   perp_fn: perp.PerpFn = perp.production_book,
                   okx_books_fn: OkxBooksFn | None = None) -> dict[str, Any]:
    """A single pass under the lease, everything recorded."""
    now = now or time.time()
    if not await _busy(now):  # idle: write nothing (on Cloud Run the DB sits on GCS FUSE)
        return {"ts": now, "orders": []}
    if not await store.acquire_lock(LOCK, LOCK_TTL, now):
        return {"ts": now, "skipped": "another tick is running"}
    out: dict[str, Any] = {"ts": now, "orders": []}
    try:
        out = await _pass(now, books_fn, halted, record=True, perp_fn=perp_fn, okx_books_fn=okx_books_fn)
        return out
    finally:
        await store.release_lock(LOCK, {"ts": now, "passes": 1, "n": len(out["orders"]),
                                        "halted": out.get("halted", False)})


async def run_minute(books_fn: BooksFn | None = None, halted: Callable[[], Awaitable[bool]] = kill_switch_on,
                     period: float = PERIOD, span: float = SPAN, clock: Callable[[], float] = time.time,
                     sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
                     feed_fn: Callable[[], QuoteFeed] = QuoteFeed,
                     names_fn: Callable[[list[str]], Awaitable[list[str]]] = _names,
                     perp_fn: perp.PerpFn = perp.production_book,
                     okx_books_fn: OkxBooksFn | None = None) -> dict[str, Any]:
    """What one scheduler call does: a pass every ``period`` seconds for ``span``
    seconds under one lease, stopping early when no order is left working. Unless
    ``books_fn`` is given, the passes read a quote feed held for the call over every
    option of the working orders' expiries."""
    start = clock()
    if not await _busy(start):
        return {"ts": start, "passes": 0, "orders": []}
    while not await store.acquire_lock(LOCK, LOCK_TTL, clock()):
        if clock() - start > 2 * period:  # the previous call should have finished by now
            return {"ts": start, "skipped": "another tick is running"}
        await sleep(1.0)  # the previous call's last pass is finishing
    start = clock()
    passes, takes, last, feed, errors = 0, [], {"orders": []}, None, []
    try:
        if books_fn is None:
            feed = feed_fn()
            try:
                await feed.start(await names_fn(await _expiries(start)))
            except Exception as e:  # no feed: the passes read over HTTP
                feed.error = feed.error or f"{type(e).__name__}: {e}"
            books_fn = functools.partial(_books, feed=feed)
        while True:
            try:
                last = await _pass(clock(), books_fn, halted, record=passes == 0, perp_fn=perp_fn,
                                   okx_books_fn=okx_books_fn)
            except Exception as ex:  # one failed pass must not cost the rest of the minute
                last = {"orders": [], "error": f"{type(ex).__name__}: {ex}"}
            if last.get("error"):
                errors.append(last["error"])
            passes += 1
            takes += [r for r in last["orders"] if r["action"] == "take"]
            nxt = start + passes * period
            if nxt > start + span or not await _busy(clock()):
                break
            await sleep(max(0.0, nxt - clock()))
        return {"ts": start, "passes": passes, "takes": takes, "orders": last["orders"],
                "halted": last.get("halted", False), "quotes": _feed_state(feed),
                "failed": len(errors), "error": errors[-1] if errors else None}
    finally:
        state = _feed_state(feed)
        if feed is not None:
            await feed.close()
        await store.release_lock(LOCK, {"ts": start, "passes": passes, "takes": len(takes),
                                        "n": len(last["orders"]), "halted": last.get("halted", False),
                                        "quotes": state, "failed": len(errors),
                                        "error": errors[-1] if errors else None})


def _feed_state(feed: QuoteFeed | None) -> str | None:
    if feed is None:
        return None
    return "live" if feed.alive else f"HTTP ({feed.error or 'feed not started'})"
