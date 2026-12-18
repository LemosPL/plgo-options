"""Execution bot endpoints (execution/bot.py, execution/threshold.py).

Scheduler-facing (guarded by X-Signals-Token):
    POST /api/execution-bot/tick                 work the open parent orders every 5 s for 55 s

People-facing:
    GET  /api/execution-bot/status               kill switch, last tick, order counts, modes available
    GET  /api/execution-bot/orders               parent orders, open ones first
    GET  /api/execution-bot/instruments          Deribit's listed ETH options: expiries, strikes per type, the index (New order pickers)
    POST /api/execution-bot/orders               create one (testnet and live: confirmed, within the rails)
    POST /api/execution-bot/preview              an optimizer solution's Deribit legs, priced now
    POST /api/execution-bot/rfq-preview          the same solution as Block RFQ structures (nothing sent)
    POST /api/execution-bot/rfq/send             open a previewed structure as a Block RFQ (testnet only)
    GET  /api/execution-bot/rfq/{id}             its state and the quotes on our side, as what we pay
    POST /api/execution-bot/rfq/{id}/{action}    accept (whole amount at our limit, fill-or-kill) | cancel
    POST /api/execution-bot/orders/batch         create several (the reviewed preview)
    GET  /api/execution-bot/routing              routed legs' fills against the other exchange's price
    GET  /api/execution-bot/shadow               Deribit fills not routed against OKX's price at each
    GET  /api/execution-bot/orders/{id}          the order, its ticks and fills
    GET  /api/execution-bot/markouts             how the market moved 5 s to 1 h after the fills (vol points)
    GET  /api/execution-bot/costs                each leg's fill cost vs the spline, the mark and the mid
    POST /api/execution-bot/orders/{id}/{action} pause | resume | cancel
    POST /api/execution-bot/halt/{mode}/clear    lift a halt left by a failed position check (rails.py)
"""

from __future__ import annotations

import re
import time
from typing import Literal

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field

from plgo_options.agents.store import kill_switch_on
from plgo_options.config import SIGNALS_TOKEN
from plgo_options.execution import bot, from_optimizer, leftovers, markouts, okx_market, perp, rails, rfq, rfq_desk
from plgo_options.execution.deribit import ConnectorError, testnet_configured
from plgo_options.execution.okx import demo_configured as okx_demo_configured
from plgo_options.execution.okx import demo_connector as okx_demo_connector
from plgo_options.execution.threshold import venue_step
from plgo_options.execution import store
from plgo_options.market_data.smile_recorder import RateLimited
from plgo_options.pricing.smile_fit import parse_exp
from plgo_options.web.auth import current_user

router = APIRouter()
RATE_LIMITED = ("Deribit is rate-limiting this server (too many requests from its IP, e.g. recorders running "
                "on the same machine): try again in a few seconds")
INSTRUMENT = re.compile(r"ETH-\d{1,2}[A-Z]{3}\d{2}-\d+-[CP]")
API = "https://www.deribit.com/api/v2/public"
HEDGE_MIN = 1.0  # ETH: a perp hedge under this, once the refused legs are out of it, is not sent


def _require_token(token: str | None) -> None:
    if not SIGNALS_TOKEN:
        return
    if (token or "") != SIGNALS_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid or missing X-Signals-Token")


class OrderCreate(BaseModel):
    instrument: str = Field(description="Deribit option, e.g. ETH-25DEC26-2500-C, or ETH-PERPETUAL (the hedge)")
    side: Literal["buy", "sell"]
    qty: float = Field(gt=0, description="contracts (ETH); the perp in ETH too")
    hours: float = Field(gt=1, le=7 * 24, description="deadline, hours from now (more than the final hour)")
    start_vp: float = Field(0.5, ge=0, description="threshold at the start, vol points")
    end_vp: float = Field(0.7, ge=0, description="threshold one hour before the deadline, vol points")
    hard_vp: float = Field(0.9, ge=0, description="threshold in the final hour; never exceeded")
    cap: float = Field(500, ge=1, description="max contracts per take (the option then rests 2 minutes)")
    mode: Literal["paper", "testnet", "live"] = "paper"
    confirmed: bool = Field(False, description="testnet and live orders: the person confirmed sending them")
    note: str = ""
    leftover_rfq: bool = Field(False, description="at the deadline, send the remainder as a Block RFQ the bot "
                                                 "accepts within the hard limit (testnet)")
    venue: Literal["deribit", "okx"] = Field("deribit", description="the exchange an option order trades on; "
                                             "OKX: testnet is OKX demo trading, live OKX production (its own "
                                             "switch, rails.okx_live_blocker); its perp is OKX's ETH-USD-SWAP")


async def _listed(instrument: str) -> bool:
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(f"{API}/get_instrument", params={"instrument_name": instrument})
    return r.status_code == 200 and bool((r.json().get("result") or {}).get("is_active"))


@router.post("/tick")
async def tick(x_signals_token: str | None = Header(default=None)):
    _require_token(x_signals_token)
    try:
        return await bot.run_minute()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"execution bot: {type(e).__name__}: {e}")


_chain: tuple[float, dict] | None = None


@router.get("/instruments")
async def instruments():
    """The New order pickers: each listed expiry (soonest first) with its call and put strikes, and the ETH
    index to start the strike at the money. Read from Deribit at most once a minute."""
    global _chain
    if _chain and time.time() - _chain[0] < 60:
        return _chain[1]
    async with httpx.AsyncClient(timeout=15) as c:
        r, ix = await c.get(f"{API}/get_instruments", params={"currency": "ETH", "kind": "option", "expired": "false"}), \
            await c.get(f"{API}/get_index_price", params={"index_name": "eth_usd"})
    if r.status_code != 200:
        raise HTTPException(502, f"Deribit instruments: HTTP {r.status_code}")
    by: dict[str, dict[str, set[int]]] = {}
    for i in r.json()["result"]:
        if INSTRUMENT.fullmatch(i["instrument_name"]):
            _, code, k, cp = i["instrument_name"].split("-")
            by.setdefault(code, {"C": set(), "P": set()})[cp].add(int(k))
    now = time.time()
    exps = sorted(((parse_exp(code).timestamp(), code) for code in by), key=lambda x: x[0])
    out = {"asset": "ETH", "index": (ix.json().get("result") or {}).get("index_price") if ix.status_code == 200 else None,
           "expiries": [{"code": code, "expires_ts": ts, "days": round((ts - now) / 86400, 2),
                         "C": sorted(by[code]["C"]), "P": sorted(by[code]["P"])} for ts, code in exps if ts > now]}
    _chain = (now, out)
    return out


@router.get("/status")
async def status():
    orders = await store.list_orders(limit=500)
    counts: dict[str, int] = {}
    for o in orders:
        counts[o["status"]] = counts.get(o["status"], 0) + 1
    now = time.time()
    day = {}
    for s in rails.SCOPES:   # each venue account's own day: "testnet", "live" (Deribit), "okx_testnet", "okx_live"
        mode, venue = rails.split_scope(s)
        q, p = await store.day_totals(mode, rails.day_start(now), venue)
        day[s] = {"contracts": q, "premium_usd": p}
    live_off, okx_off = rails.live_blocker(), rails.okx_live_blocker()
    return {"kill_switch": await kill_switch_on(), "last_tick": await store.last_run(bot.LOCK),
            "counts": counts, "modes": {"paper": True, "testnet": testnet_configured(), "live": live_off is None,
                                        "okx_testnet": okx_demo_configured(), "okx_live": okx_off is None},
            "live_note": live_off or "production on", "okx_live_note": okx_off or "OKX production on", "caps": rails.caps(), "today": day,
            "halts": await store.halts(), "leftover_rfq": list(leftovers.modes())}


@router.get("/orders")
async def orders(limit: int = 100):
    return {"orders": await store.list_orders(limit)}


async def _okx_listed(instrument: str) -> bool:
    try:
        return instrument in await okx_market.listed("ETH")
    except httpx.HTTPError:
        return False


async def _check(req: OrderCreate, now: float, twin: bool = False) -> str | None:
    """Why the order cannot be created, or None. ``twin``: a routed leg's order on the other venue, whose qty
    is its leg's and need not be whole contracts there (that venue takes what its step allows)."""
    if req.venue == "okx":
        if req.mode == "live" and (why := rails.okx_live_blocker()):
            return why
        if req.mode == "testnet" and not okx_demo_configured():
            return ("no OKX demo key on this server: set OKX_DEMO_API_KEY, OKX_DEMO_API_SECRET and "
                    "OKX_DEMO_API_PASSPHRASE")
        if req.leftover_rfq:
            return "the remainder's Block RFQ is Deribit's: untick it for an OKX order"
    elif req.mode == "testnet" and not testnet_configured():
        return "no testnet key on this server: set DERIBIT_TESTNET_CLIENT_ID and DERIBIT_TESTNET_CLIENT_SECRET"
    if req.instrument == perp.INSTRUMENT:  # the hedge: no option checks, no contract cap
        if req.mode != "paper" and not req.confirmed:
            return rails.check_create(req.mode, False, req.venue)
        return rails.blocker(req.mode, req.venue)
    if err := rails.check_create(req.mode, req.confirmed, req.venue):
        return err
    if not INSTRUMENT.fullmatch(req.instrument):
        return "instrument must look like ETH-25DEC26-2500-C"
    if not req.start_vp <= req.end_vp <= req.hard_vp:
        return "thresholds must satisfy start_vp <= end_vp <= hard_vp"
    step = venue_step(req.venue)
    if not twin and abs(req.qty / step - round(req.qty / step)) > 1e-6:
        return f"qty must be a whole number of contracts: {step:g} ETH on {from_optimizer.VENUES[req.venue]}"
    if parse_exp(req.instrument.split("-")[1]).timestamp() <= now + req.hours * 3600:
        return "the option expires before the deadline"
    if req.venue == "okx":
        if not await _okx_listed(req.instrument):
            return f"{req.instrument} is not listed on OKX"
    elif not await _listed(req.instrument):
        return f"{req.instrument} is not an active Deribit instrument"
    return None


async def _create(req: OrderCreate, by: str, now: float, hedge_of: list[int] | None = None) -> int:
    if req.instrument == perp.INSTRUMENT:  # keeps pace with its options, a little past their deadline (perp.py)
        return await store.create_order(req.instrument, req.side, req.qty, now + req.hours * 3600 + perp.GRACE,
                                        0, 0, 0, req.qty, req.mode, by, req.note, now, hedge_of=hedge_of or [],
                                        venue=req.venue)
    return await store.create_order(req.instrument, req.side, req.qty, now + req.hours * 3600, req.start_vp,
                                    req.end_vp, req.hard_vp, req.cap, req.mode, by, req.note, now,
                                    leftover_rfq=req.leftover_rfq, venue=req.venue)


async def _margin(orders: list[OrderCreate]) -> tuple[list[OrderCreate], list[dict], str | None]:
    """(the orders the venue lists, the ones it does not with their reason, why none can go or None): the
    margin check of rails.margin_check for a testnet or live batch, all of one mode; paper passes. Each venue's
    orders are checked against its own account with its own open orders: Deribit's, and OKX's on the OKX demo
    or production account (okx.OKXConnector's margin methods). Either one short and nothing is created."""
    mode = orders[0].mode if orders else "paper"
    if mode == "paper" or not orders:
        return orders, [], None
    open_ = [o for o in await store.list_orders(1000) if o["mode"] == mode
             and o["status"] in (store.WORKING, store.PAUSED)]
    okx_name = "OKX demo" if mode == "testnet" else "OKX production"
    keep, refused = [], []
    for v in ("deribit", "okx"):
        mine = [o for o in orders if o.venue == v]
        if not mine:
            continue
        name = okx_name if v == "okx" else f"Deribit {mode}"
        try:
            conn = None   # Deribit's: rails.venue(mode)
            if v == "okx":
                conn = okx_demo_connector() if mode == "testnet" else rails.okx_live_connector()
            m = await rails.margin_check(mode, [o.model_dump() for o in mine],
                                         [o for o in open_ if o.get("venue", "deribit") == v], conn=conn)
        except ConnectorError as e:
            return [], [], f"could not check the {name} account's margin, nothing created: {e}"
        keep += [o for o in mine if o.instrument not in m["unlisted"]]
        refused += [{"instrument": o.instrument, "reason": f"{o.instrument} is not listed on {name}"}
                    for o in mine if o.instrument in m["unlisted"]]
        if not m["ok"]:
            return [], refused, (f"not enough margin on {name}, nothing created: the batch {m['detail']}. "
                                 f"Shrink it, or free margin (close or reduce a position, cancel an open order)")
    return keep, refused, None


@router.post("/orders")
async def create(req: OrderCreate, request: Request):
    now = time.time()
    if err := await _check(req, now):
        raise HTTPException(400, err)
    ok, refused, err = await _margin([req])
    if err or refused:
        raise HTTPException(409, err or refused[0]["reason"])
    oid = await _create(req, (current_user(request) or {}).get("email", ""), now)
    return {"id": oid, "order": await store.get_order(oid)}


class Batch(BaseModel):
    orders: list[OrderCreate]
    route: bool = Field(False, description="work each option leg on Deribit and OKX at once, taking on whichever "
                                           "is cheaper (bot.py, Routing); a leg one venue cannot take stays on "
                                           "its own venue")


OTHER_VENUE = {"deribit": "okx", "okx": "deribit"}


@router.post("/orders/batch")
async def create_batch(req: Batch, request: Request):
    """Every valid order is created; the others come back with their reason. A perp hedge in the batch
    is created last, keeping pace with the option orders created with it on its venue (perp.py). A testnet or live
    batch the account cannot margin is created not at all (rails.margin_check): ``error`` says why. Option
    legs refused take their delta out of the perp hedge (_resize_hedge): ``hedge`` says how."""
    now, by = time.time(), (current_user(request) or {}).get("email", "")
    created, refused, valid = [], [], []
    for o in sorted(req.orders, key=lambda o: o.instrument == perp.INSTRUMENT):
        if err := await _check(o, now):
            refused.append({"instrument": o.instrument, "reason": err})
        else:
            valid.append(o)
    if len({o.mode for o in valid}) > 1:
        raise HTTPException(400, "one mode per batch")
    twins, not_routed = [], []   # (leg, its order on the other venue)
    if req.route:
        for o in valid:
            if o.instrument == perp.INSTRUMENT:
                continue
            t = o.model_copy(update={"venue": OTHER_VENUE[o.venue], "leftover_rfq": False})
            if err := await _check(t, now, twin=True):
                not_routed.append({"instrument": o.instrument, "reason": err})
            else:
                twins.append((o, t))
    kept, unlisted, err = await _margin(valid + [t for _, t in twins])
    if err:
        return {"created": [], "refused": refused + unlisted, "error": err, "margin": err}
    ids = {id(x) for x in kept}
    refused += [{"instrument": o.instrument, "reason": f"{o.instrument} is not listed on "
                 f"{from_optimizer.VENUES[o.venue]} {o.mode}"} for o in valid if id(o) not in ids]
    not_routed += [{"instrument": t.instrument, "reason": f"not listed on {from_optimizer.VENUES[t.venue]} {t.mode}"}
                   for _, t in twins if id(t) not in ids]
    valid = [o for o in valid if id(o) in ids]
    twin_of = {id(o): t for o, t in twins if id(o) in ids and id(t) in ids}
    if twin_of:
        return await _create_routed(valid, twin_of, req.orders, by, now, refused, not_routed)
    valid, hedge = await _resize_hedge(req.orders, valid)
    if hedge.get("refused"):
        gone = hedge.pop("refused")
        refused += gone if isinstance(gone, list) else [gone]
    venue_of: dict[int, str] = {}
    for o in valid:   # the options first (sorted above), then each venue's perp with that venue's options
        oid = await _create(o, by, now, hedge_of=[i for i in created if venue_of[i] == o.venue])
        venue_of[oid] = o.venue
        created.append(oid)
    return {"created": created, "refused": refused} | ({"hedge": hedge} if hedge else {})


async def _create_routed(valid: list[OrderCreate], twin_of: dict[int, OrderCreate], asked: list[OrderCreate],
                         by: str, now: float, refused: list[dict], not_routed: list[dict]) -> dict:
    """A routed batch: each leg with a twin created as a pair (the Deribit order first: its id is the group's),
    the others alone; then the batch's perp hedge, all venues' summed, once on each venue, each keeping pace
    with its venue's fills (perp.target)."""
    valid, hedge = await _resize_hedge(asked, valid)
    if hedge.get("refused"):
        gone = hedge.pop("refused")
        refused += gone if isinstance(gone, list) else [gone]
    created, pairs, options = [], [], []
    for o in (x for x in valid if x.instrument != perp.INSTRUMENT):
        oid = await _create(o, by, now)
        created.append(oid)
        options.append(oid)
        if (t := twin_of.get(id(o))) is not None:
            tid = await _create(t, by, now)
            created.append(tid)
            options.append(tid)
            pair = [oid, tid] if o.venue == "deribit" else [tid, oid]
            await store.route(pair)
            pairs.append(pair)
    hedges = [x for x in valid if x.instrument == perp.INSTRUMENT]
    net = round(sum((1.0 if h.side == "buy" else -1.0) * h.qty for h in hedges), 1)
    if hedges and abs(net) >= HEDGE_MIN:
        for v in ("deribit", "okx"):
            h = hedges[0].model_copy(update={"venue": v, "side": "buy" if net > 0 else "sell", "qty": abs(net)})
            if err := await _check(h, now):
                refused.append({"instrument": f"{h.instrument} ({from_optimizer.VENUES[v]})", "reason": err})
            else:
                created.append(await _create(h, by, now, hedge_of=options))
    out = {"created": created, "refused": refused, "routed": pairs, "not_routed": not_routed}
    return out | ({"hedge": hedge} if hedge else {})


async def _delta(instrument: str) -> float | None:
    """An option's delta on Deribit production (contract = 1 ETH), or None."""
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(f"{API}/get_order_book", params={"instrument_name": instrument, "depth": 1})
        return float(((r.json().get("result") or {}).get("greeks") or {})["delta"]) if r.status_code == 200 else None
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        return None


async def _resize_hedge(asked: list[OrderCreate], valid: list[OrderCreate]) -> tuple[list[OrderCreate], dict]:
    """The batch's perp hedge cut by the delta of the option legs refused (not listed, expiring...), which
    will not trade: (the orders to create, what was done to the perp, empty if nothing). A hedge left at
    under HEDGE_MIN ETH is dropped; one that crosses zero changes side."""
    hedges = [o for o in valid if o.instrument == perp.INSTRUMENT]
    gone = [o for o in asked if o.instrument != perp.INSTRUMENT and o not in valid]
    out, notes = valid, []
    for h in hedges:   # each venue's perp hedges that venue's options only
        mine = [o for o in gone if o.venue == h.venue]
        if mine:
            out, note = await _resize_one(out, h, mine)
            notes.append(note)
    if len(notes) < 2:
        return out, (notes[0] if notes else {})
    return out, {"note": "; ".join(n.get("note") or n["refused"]["reason"] for n in notes),
                 "refused": [n["refused"] for n in notes if "refused" in n]}


async def _resize_one(valid: list[OrderCreate], h: OrderCreate, gone: list[OrderCreate]) -> tuple[list[OrderCreate], dict]:
    deltas = {o.instrument: await _delta(o.instrument) for o in gone}
    if missing := [i for i, d in deltas.items() if d is None]:
        return valid, {"note": f"perp hedge left at {h.side} {h.qty:g}: no delta for {', '.join(missing)}, "
                               f"which was refused; resize it by hand"}
    sign = lambda o: 1.0 if o.side == "buy" else -1.0  # noqa: E731
    # the hedge was -(sum of the legs' delta): the refused legs' share comes back out of it
    new = round(sign(h) * h.qty + sum(sign(o) * o.qty * deltas[o.instrument] for o in gone), 1)
    was = f"{h.side} {h.qty:g}"
    why = "the delta of " + ", ".join(f"{o.side} {o.qty:g} {o.instrument} ({deltas[o.instrument]:+.2f})" for o in gone)
    rest = [o for o in valid if o is not h]
    if abs(new) < HEDGE_MIN:
        return rest, {"from": was, "to": None, "refused": {"instrument": h.instrument,
                      "reason": f"perp hedge {was} dropped: ~{new:g} ETH left without {why}"}}
    h2 = h.model_copy(update={"side": "buy" if new > 0 else "sell", "qty": abs(new)})
    return rest + [h2], {"from": was, "to": f"{h2.side} {h2.qty:g}", "note": f"perp hedge {was} -> {h2.side} "
                                                                           f"{h2.qty:g}, without {why}"}


class PreviewReq(BaseModel):
    trades: list[dict]
    asset: str = "ETH"
    start_vp: float = 0.5
    hours: float = 6.0
    route: bool = False   # "Cheaper exchange": each leg priced on both exchanges


@router.post("/preview")
async def preview(req: PreviewReq):
    if req.asset != "ETH":
        raise HTTPException(400, f"the execution bot trades Deribit ETH options only, not {req.asset}")
    try:
        return await from_optimizer.preview(req.trades, req.asset, req.start_vp, req.hours, route=req.route)
    except RateLimited:
        raise HTTPException(503, RATE_LIMITED)
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Deribit: {type(e).__name__}: {e}")


@router.post("/halt/{mode}/clear")
async def clear_halt(mode: Literal["testnet", "live", "okx_testnet", "okx_live"]):
    """After someone has checked the account against the page: that account (rails.scope) sends orders again."""
    await store.clear_halt(mode)
    return {"halts": await store.halts()}


@router.get("/costs")
async def costs(limit: int = 50):
    return {"legs": await store.leg_costs(limit)}


@router.get("/routing")
async def routing(mode: Literal["paper", "testnet", "live"] | None = None):
    """What routing saved on routed legs' fills, against the other exchange's best price at each fill."""
    return await store.routing_summary(mode)


@router.get("/shadow")
async def shadow(mode: Literal["paper", "testnet", "live"] | None = None):
    """What OKX would have saved on Deribit orders it was not offered, against its best price at each fill."""
    return await store.shadow_summary(mode)


@router.get("/markouts")
async def markouts_view(mode: Literal["paper", "testnet", "live"] | None = None, days: float = 7.0):
    rows = await store.markout_rows(time.time() - days * 86400, mode)
    return markouts.summary(rows) | {"mode": mode, "days": days}


class RfqPreviewReq(BaseModel):
    trades: list[dict]
    asset: str = "ETH"
    unit: int = Field(100, ge=1, description="contracts per unit of the directional structure")
    allowance_vp: float = Field(0.2, ge=0, description="worst price over fair, vol points x the structure's vega")
    box_bps: float = Field(40.0, ge=0, description="a box's worst price over fair, bps of its strike width")
    hedge: bool = Field(False, description="add a future hedge leg for the directional structure's delta")


@router.post("/rfq-preview")
async def rfq_preview(req: RfqPreviewReq):
    if req.asset != "ETH":
        raise HTTPException(400, f"Block RFQ is for Deribit ETH options only, not {req.asset}")
    try:
        return await rfq.preview_rfq(req.trades, req.asset, req.unit, req.allowance_vp, req.box_bps, req.hedge)
    except RateLimited:
        raise HTTPException(503, RATE_LIMITED)
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Deribit: {type(e).__name__}: {e}")


class RfqLeg(BaseModel):
    instrument: str
    side: Literal["buy", "sell"]
    qty: float = Field(gt=0)


class RfqSend(BaseModel):
    kind: Literal["box", "directional"]
    legs: list[RfqLeg] = Field(min_length=1, max_length=20)
    amount: float = Field(gt=0, description="the preview's amount: limit_eth is per unit of it")
    limit_eth: float = Field(description="the preview's limit per unit, ETH (negative: receive at least)")
    spot: float = Field(gt=0, description="the preview's USD per ETH, to show quotes in dollars")


async def _desk(call):
    try:
        return await call
    except KeyError as e:
        raise HTTPException(404, str(e.args[0]))
    except ConnectorError as e:
        raise HTTPException(409, str(e))


@router.post("/rfq/send")
async def rfq_send(req: RfqSend, request: Request):
    for x in req.legs:
        if not INSTRUMENT.fullmatch(x.instrument):
            raise HTTPException(400, f"{x.instrument} is not a Deribit ETH option")
    by = (current_user(request) or {}).get("email", "")
    return await _desk(rfq_desk.send([x.model_dump() for x in req.legs], req.kind, req.limit_eth,
                                     req.amount, req.spot, by))


@router.get("/rfq/{rid}")
async def rfq_read(rid: int):
    return await _desk(rfq_desk.read(rid))


@router.post("/rfq/{rid}/{action}")
async def rfq_act(rid: int, action: Literal["accept", "cancel"]):
    if action == "accept" and await kill_switch_on():
        raise HTTPException(409, "the kill switch is on")
    return await _desk(rfq_desk.accept(rid) if action == "accept" else rfq_desk.cancel(rid))


@router.get("/orders/{oid}")
async def detail(oid: int, ticks: int = 2000):
    d = await store.order_detail(oid, ticks)
    if d is None:
        raise HTTPException(404, f"no order {oid}")
    return d


@router.post("/orders/{oid}/{action}")
async def act(oid: int, action: Literal["pause", "resume", "cancel"]):
    o = await store.get_order(oid)
    if o is None:
        raise HTTPException(404, f"no order {oid}")
    if o["status"] in store.FINISHED:
        raise HTTPException(409, f"order {oid} is already {o['status']}")
    group = [x for x in await store.orders_by_id(await store.group_ids(oid)) if x["status"] not in store.FINISHED]
    left = o["qty"] - sum(x["filled"] for x in await store.orders_by_id(await store.group_ids(oid)))
    for x in group:   # a routed leg's two orders move together (bot.py, Routing)
        if action == "pause":
            await store.set_status(x["id"], store.PAUSED)
        elif action == "resume":
            if await kill_switch_on():
                raise HTTPException(409, "the kill switch is on: turn it off before resuming")
            if time.time() >= o["deadline_ts"]:
                raise HTTPException(409, "past the deadline: create a new order instead")
            await store.set_status(x["id"], store.WORKING)
        else:
            await store.set_status(x["id"], "cancelled", f"cancelled with {left:g} unfilled")
    return {"order": await store.get_order(oid)}
