"""Execution bot: threshold schedule and decision, paper fills across book levels,
whole ticks against a synthetic smile (wait, take, cap, fill, kill switch, deadline,
lock), and the routes."""

from __future__ import annotations

import asyncio
import datetime as dt

import numpy as np
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from plgo_options.agents import store as agent_store
from plgo_options.data import database
from plgo_options.execution import bot, store
from plgo_options.execution.models import BookDepth, BookTop, OrderIntent
from plgo_options.execution.paper import PaperConnector, deribit_option_fee
from plgo_options.execution.threshold import ThresholdOrder, decide, level_cost, threshold_vp
from plgo_options.pricing.smile_fit import black, parse_exp, svi_iv
from plgo_options.web.routes import execution_bot as routes

NOW = dt.datetime(2026, 11, 3, 15, 0, tzinfo=dt.timezone.utc).timestamp()
H = 3600.0
EXPIRY, F, S = "25DEC26", 2300.0, 2290.0
SVI = np.array([0.03, 0.05, -0.3, 0.02, 0.2])
STRIKES = [1400, 1600, 1800, 1900, 2000, 2100, 2200, 2300, 2400, 2500, 2600, 2800, 3000, 3200, 3500]
NAME = f"ETH-{EXPIRY}-2400-C"


def _order(**kw) -> ThresholdOrder:
    base = dict(id=1, instrument=NAME, side="buy", qty=50, filled=0, created_ts=NOW, deadline_ts=NOW + 12 * H,
                start_vp=0.5, end_vp=0.7, hard_vp=0.9, cap=40)
    return ThresholdOrder(**{**base, **kw})


def test_threshold_ramps_to_the_end_an_hour_early_then_holds_the_hard_limit():
    o = _order()
    assert threshold_vp(o, NOW) == pytest.approx(0.5)
    assert threshold_vp(o, NOW + 5.5 * H) == pytest.approx(0.6)
    assert threshold_vp(o, NOW + 11 * H - 1) == pytest.approx(0.7, abs=1e-4)
    assert threshold_vp(o, NOW + 11 * H) == threshold_vp(o, NOW + 13 * H) == 0.9   # never above hard_vp


def test_threshold_follows_the_market_up_to_the_hard_limit(monkeypatch):
    from plgo_options.execution import threshold
    o = _order()
    assert threshold.market_vp([1.0] * 19) is None                        # too few ticks yet
    wide = [0.8 + 0.01 * k for k in range(60)]                           # a wide day: 0.80-1.39 vp
    m = threshold.market_vp(wide)
    assert m == pytest.approx(0.859, abs=1e-3)                           # its cheapest 10%
    assert threshold_vp(o, NOW, m) == pytest.approx(m)                   # raised from 0.5
    assert threshold_vp(o, NOW, 0.3) == pytest.approx(0.5)               # a calm day: the ramp as before
    assert threshold_vp(o, NOW, 2.0) == 0.9                              # never over hard_vp
    fair = dict(fair=100.0, iv=0.5, vega=4.0, inside=True)
    book = BookDepth(NAME, bids=[], asks=[(102.5 / S, 10)])              # costs 2.5 + the fee = 0.80 vp
    assert decide(o, NOW, fair, S, book).action == "wait"
    assert decide(o, NOW, fair, S, book, market=0.85).action == "take"
    monkeypatch.setattr(threshold, "MARKET_Q", 0.0)
    assert threshold.market_vp(wide) is None                             # off


def test_final_stretch_is_a_share_of_the_order_capped_at_the_hour(monkeypatch):
    from plgo_options.execution import threshold
    assert threshold.final_stretch(NOW, NOW + 2 * H) == H                 # the default: the final hour
    monkeypatch.setattr(threshold, "FINAL_SHARE", 0.25)
    assert threshold.final_stretch(NOW, NOW + 2 * H) == pytest.approx(0.5 * H)
    assert threshold.final_stretch(NOW, NOW + 24 * H) == H                # never longer than FINAL_HOUR
    o = _order(deadline_ts=NOW + 2 * H)
    assert threshold_vp(o, NOW + 1.5 * H - 1) == pytest.approx(0.7, abs=1e-3)
    assert threshold_vp(o, NOW + 1.5 * H) == 0.9


def test_decide_takes_the_top_of_book_only_up_to_its_size_and_the_cap():
    fair = dict(fair=100.0, iv=0.5, vega=4.0, inside=True)        # threshold 0.5 vp = $2.00
    px = lambda usd: usd / S                                       # noqa: E731
    book = BookDepth(NAME, bids=[(px(97), 100)], asks=[(px(100.5), 25), (px(101), 30), (px(103), 99)])
    d = decide(_order(), NOW, fair, S, book)
    # levels cost 0.5 / 1.0 / 3.0 + fee 0.69: the second is cheap enough too, but only the top is taken
    assert d.action == "take" and d.qty == 25 and d.limit_price == pytest.approx(px(100.5))
    assert d.est_cost == d.best_cost
    big = BookDepth(NAME, bids=[], asks=[(px(100.5), 99)])
    assert decide(_order(), NOW, fair, S, big).qty == 40                       # the cap
    assert d.best_cost == pytest.approx(level_cost("buy", px(100.5), S, 100.0)) == pytest.approx(0.5 + 0.687)
    assert decide(_order(filled=45), NOW, fair, S, book).qty == 5             # the remainder, not the cap
    sell = decide(_order(side="sell"), NOW, fair, S, book)                      # bid 97: costs 3.69 > 2.00
    assert sell.action == "wait" and sell.qty == 0
    assert decide(_order(), NOW, {**fair, "inside": False}, S, book).action == "outside"
    assert decide(_order(), NOW, fair, S, BookDepth(NAME, [], [])).action == "no_book"


def test_the_threshold_never_drops_under_the_fee_plus_one_tick(monkeypatch):
    from plgo_options.execution import threshold
    # a cheap wing: 0.5 vol points x vega 0.3 = $0.15, under the fee alone
    p0 = 0.002
    fair = dict(fair=(p0 - 0.0001) * S, iv=0.7, vega=0.3, inside=True)          # the ask is one tick over fair
    one = BookDepth(NAME, bids=[], asks=[(p0, 50)])
    final = NOW + 11.5 * H                                                      # in the final hour
    d = decide(_order(), final, fair, S, one)
    assert d.action == "take" and d.theta_usd == pytest.approx(d.best_cost)     # floor = fee + one tick = the cost
    assert decide(_order(), NOW, fair, S, one).action == "wait"                 # not during the ramp
    two = BookDepth(NAME, bids=[], asks=[(p0 + 0.0001, 50)])                    # two ticks over: still waits
    assert decide(_order(), final, fair, S, two).action == "wait"
    assert threshold.tick_eth(0.002) == 0.0001 and threshold.tick_eth(0.02) == 0.0005
    monkeypatch.setattr(threshold, "TICK_FLOOR", "always")
    assert decide(_order(), NOW, fair, S, one).action == "take"
    monkeypatch.setattr(threshold, "TICK_FLOOR", "")
    assert decide(_order(), final, fair, S, one).action == "wait"                # without it, never


def test_paper_ioc_walks_the_levels_each_at_its_own_price():
    book = BookDepth(NAME, bids=[], asks=[(0.040, 25), (0.041, 30), (0.045, 99)])

    async def top(_):
        return BookTop(NAME, None, 0.040, None, 25)

    async def depth(_):
        return book

    async def go():
        pc = PaperConnector(top, fee_fn=deribit_option_fee, depth=depth)
        st = await pc.submit(OrderIntent("t1", "p", NAME, "buy", 40, limit_price=0.041, time_in_force="IOC"))
        assert [(f.price, f.qty) for f in st.fills] == [(0.040, 25), (0.041, 15)]
        assert st.fills[0].fee == pytest.approx(25 * 0.0003)
        assert st.done and st.filled_qty == 40
        assert (await pc.book_depth(NAME, 2)).asks == book.asks[:2]
    asyncio.run(go())


def _books(ask_shift: float = 0.0) -> list[dict]:
    """A clean SVI smile quoted +/- $4 around fair; the 2400C's ask moved by ask_shift
    USD, with a second level $1 above it."""
    T = (parse_exp(EXPIRY).timestamp() - NOW) / (365 * 86400)
    out = []
    for K in STRIKES:
        v = float(svi_iv(SVI, [K], F, T)[0])
        for cp in ("C", "P"):
            fair = black(F, K, T, v, cp)
            bid, ask = fair - 4, fair + 4
            asks = [[ask / S, 30.0]]
            if (K, cp) == (2400, "C"):
                ask = fair + ask_shift
                asks = [[ask / S, 30.0], [(ask + 1) / S, 50.0]]
            out.append({"instrument_name": f"ETH-{EXPIRY}-{K}-{cp}", "bids": [[bid / S, 20.0]], "asks": asks,
                        "best_bid_price": bid / S, "best_ask_price": ask / S, "best_bid_amount": 20.0,
                        "best_ask_amount": 30.0, "mark_price": fair / S, "mark_iv": v * 100,
                        "underlying_price": F, "index_price": S, "estimated_delivery_price": S,
                        "open_interest": 0.0, "stats": {"volume": 0.0}})
    return out


def _db(tmp_path, name: str):
    database._db = None
    database.DB_PATH = tmp_path / name

    def run(body):
        async def go():
            try:
                await agent_store.init_agent_tables()
                await store.init_exec_tables()
                await body()
            finally:
                await database.close_db()
        asyncio.run(go())
    return run


def test_ticks_wait_take_up_to_the_cap_then_fill(tmp_path):
    run = _db(tmp_path, "bot.db")
    shift = {"v": 4.0}

    async def books(expiries, instruments):
        assert expiries == [EXPIRY] and instruments == [NAME]
        return {EXPIRY: _books(shift["v"])}

    async def off():
        return False

    async def body():
        oid = await store.create_order(NAME, "buy", 50, NOW + 12 * H, 0.5, 0.7, 0.9, 25, now=NOW)
        out = await bot.run_tick(NOW + 60, books, off)                 # ask $4 over the curve: wait
        assert out["orders"][0]["action"] == "wait"
        shift["v"] = -3.0          # ask $3 under: its own quote pulls the spline down, but not all the way
        out = await bot.run_tick(NOW + 120, books, off)
        assert out["orders"][0]["action"] == "take" and out["orders"][0]["qty"] == 25   # the cap
        o = await store.get_order(oid)
        assert o["filled"] == 25 and o["status"] == "working"
        out = await bot.run_tick(NOW + 180, books, off)                # the option rests 2 minutes
        assert out["orders"][0]["action"] == "cooldown"
        await bot.run_tick(NOW + 241, books, off)                      # 2 minutes on: the last 25
        d = await store.order_detail(oid)
        assert d["order"]["filled"] == 50 and d["order"]["status"] == "filled"
        assert [f["qty"] for f in d["fills"]] == [25, 25]
        first = d["fills"][0]
        assert first["cost_usd"] == pytest.approx(first["price_usd"] - first["fair_usd"] + 0.687, abs=0.01)
        # the books' mark is the true smile; the spline leans toward the strike's $3-cheap ask
        assert 0 < first["mark_usd"] - first["fair_usd"] < 4.0
        assert [t["action"] for t in d["ticks"]] == ["wait", "take", "cooldown", "take"]
        assert d["ticks"][0]["best_cost"] > d["ticks"][0]["theta_usd"] > d["ticks"][1]["best_cost"]
        assert first["price_usd"] > first["mid_usd"]                   # a buy crosses to the ask
        (leg,) = await store.leg_costs()
        fills = d["fills"]
        assert leg["id"] == oid and leg["filled"] == 50 and leg["fee_usd"] == pytest.approx(sum(f["fee_usd"] for f in fills))
        assert leg["spline_usd"] == pytest.approx(sum(f["qty"] * (f["price_usd"] - f["fair_usd"]) for f in fills))
        assert leg["mid_qty"] == leg["mark_qty"] == 50
        vega = sum(f["qty"] * t["vega"] for f in fills for t in d["ticks"] if t["ts"] == f["ts"])
        assert leg["mid_vp"] == pytest.approx(sum(f["qty"] * (f["price_usd"] - f["mid_usd"]) for f in fills) / vega)
        assert leg["mid_vp"] > leg["spline_vp"]                         # the ask is cheap against the spline
        assert (await bot.run_tick(NOW + 480, books, off))["orders"] == []   # nothing left to work
    run(body)


def test_kill_switch_deadline_and_lock(tmp_path):
    run = _db(tmp_path, "bot2.db")

    async def books(expiries, instruments):
        raise AssertionError("no books are read while halted")

    async def on():
        return True

    async def body():
        a = await store.create_order(NAME, "buy", 50, NOW + 12 * H, 0.5, 0.7, 0.9, 40, now=NOW)
        b = await store.create_order(NAME, "sell", 50, NOW + 2 * H, 0.5, 0.7, 0.9, 40, now=NOW)
        out = await bot.run_tick(NOW + 60, books, on)
        assert out["halted"] and {x["action"] for x in out["orders"]} == {"halted"}
        out = await bot.run_tick(NOW + 3 * H, books, on)               # b's deadline passed
        assert {"id": b, "action": "expired", "detail": "deadline passed with 50 of 50 unfilled"} in out["orders"]
        assert (await store.get_order(b))["status"] == "expired"
        assert (await store.get_order(a))["status"] == "working"
        assert await store.acquire_lock(bot.LOCK, 120, NOW)
        assert not await store.acquire_lock(bot.LOCK, 120, NOW + 1)    # a second tick is turned away
        assert (await bot.run_tick(NOW + 2, books, on))["skipped"]
        assert await store.acquire_lock(bot.LOCK, 120, NOW + 200)      # an expired lease is taken over
    run(body)


def test_routes_create_act_and_refuse_live(tmp_path, monkeypatch):
    run = _db(tmp_path, "bot3.db")

    async def listed(_):
        return True
    monkeypatch.setattr(routes, "_listed", listed)
    req = Request({"type": "http", "session": {}, "headers": []})

    async def body():
        with pytest.raises(HTTPException) as e:
            await routes.create(routes.OrderCreate(instrument=NAME, side="buy", qty=10, hours=12, mode="live"), req)
        assert e.value.status_code == 400 and "EXEC_BOT_LIVE" in e.value.detail
        with pytest.raises(HTTPException):
            await routes.create(routes.OrderCreate(instrument=NAME, side="buy", qty=10, hours=12, start_vp=0.8), req)
        oid = (await routes.create(routes.OrderCreate(instrument=NAME, side="buy", qty=10, hours=12), req))["id"]
        assert (await routes.act(oid, "pause"))["order"]["status"] == "paused"
        await agent_store.set_flag("kill_switch", "on")
        with pytest.raises(HTTPException) as e:
            await routes.act(oid, "resume")
        assert e.value.status_code == 409
        await agent_store.set_flag("kill_switch", "off")
        assert (await routes.act(oid, "resume"))["order"]["status"] == "working"
        assert (await routes.act(oid, "cancel"))["order"]["status"] == "cancelled"
        with pytest.raises(HTTPException) as e:
            await routes.act(oid, "resume")
        assert e.value.status_code == 409
        st = await routes.status()
        assert st["counts"] == {"cancelled": 1} and st["modes"] == {"paper": True, "testnet": routes.testnet_configured(), "live": False, "okx_testnet": routes.okx_demo_configured(), "okx_live": False}
        assert (await routes.detail(oid))["order"]["id"] == oid
    run(body)


def test_optimizer_legs_kept_named_netted_and_skipped_with_reasons():
    from plgo_options.execution.from_optimizer import deribit_legs
    trades = [
        {"counterparty": "Deribit", "opt": "C", "strike": 2500, "expiry": "2026-12-25", "qty": 300, "side": "Buy"},
        {"counterparty": "Deribit", "opt": "C", "strike": 2500, "instrument": "ETH-25DEC26-2500-C", "qty": -100,
         "side": "Sell", "is_unwind": True},                                       # nets with the first: buy 200
        {"counterparty": "deribit", "opt": "P", "strike": 2000.0, "expiry": "2027-03-26", "qty": -50.4, "side": "Sell"},
        {"counterparty": "Deribit", "opt": "P", "strike": 1800, "expiry": "2026-12-25", "qty": 10, "side": "Buy"},
        {"counterparty": "Deribit", "opt": "P", "strike": 1800, "expiry": "2026-12-25", "qty": 10, "side": "Sell"},
        {"counterparty": "Flowdesk", "opt": "C", "strike": 3000, "expiry": "2026-12-25", "qty": 5, "side": "Buy"},
        {"counterparty": "Deribit", "opt": "F", "strike": 1700.63, "instrument": "ETH-PERPETUAL", "qty": 34,
         "side": "Buy"},
        {"counterparty": "Deribit", "opt": "C", "strike": 2512.5, "expiry": "2026-12-25", "qty": 5, "side": "Buy"},
    ]
    trades.append({"counterparty": "Deribit", "opt": "F", "instrument": "ETH-25DEC26", "qty": 3, "side": "Buy"})
    legs, skipped = deribit_legs(trades)
    assert [(x["instrument"], x["side"], x["qty"]) for x in legs] == [
        ("ETH-25DEC26-2500-C", "buy", 200), ("ETH-26MAR27-2000-P", "sell", 50), ("ETH-PERPETUAL", "buy", 34)]
    assert legs[-1]["kind"] == "perp" and legs[-1]["sources"] == ["Buy 34 ETH-PERPETUAL @ Deribit"]
    reasons = sorted(s["reason"] for s in skipped)
    assert reasons == ["booked with Flowdesk, not Deribit", "nets to zero",
                       "no expiry code or whole strike", "not an option or the perp: put it on by hand"]


def test_preview_prices_listed_legs_and_drops_the_rest(monkeypatch):
    from plgo_options.execution import from_optimizer
    monkeypatch.setattr(from_optimizer.time, "time", lambda: NOW)
    trades = [{"counterparty": "Deribit", "opt": "C", "strike": 2400, "expiry": "2026-12-25", "qty": 40, "side": "Buy"},
              {"counterparty": "Deribit", "opt": "C", "strike": 2450, "expiry": "2026-12-25", "qty": 5, "side": "Buy"}]

    async def listed(_):
        return {NAME}

    async def books(expiries, instruments):
        assert expiries == [EXPIRY] and instruments == [NAME]
        return {EXPIRY: _books(-3.0)}

    out = asyncio.run(from_optimizer.preview(trades, listed_fn=listed, books_fn=books))
    (leg,) = out["legs"]
    assert leg["instrument"] == NAME and leg["qty"] == 40 and leg["now_qty"] == 30   # the first level
    assert 0.687 < leg["best_cost_usd"] < 0.5 * leg["vega"] and leg["best_cost_vp"] < 0.5
    assert "not listed" in out["skipped"][0]["reason"]
    assert 0 < leg["delta"] < 1 and out["warnings"] == []      # 40 calls: well inside the delta band


def test_the_review_warns_when_the_batch_leaves_delta_unhedged():
    from plgo_options.execution.from_optimizer import delta_warning
    put = dict(instrument="ETH-25DEC26-1700-P", side="sell", qty=500, delta=-0.45, F=1712.0)
    call = dict(instrument="ETH-25DEC26-1800-C", side="buy", qty=500, delta=0.39, F=1712.0)
    w = delta_warning([put, call], [])                         # +225 +195 = +420 ETH, ~$719k
    assert w["delta_eth"] == pytest.approx(420.0) and "sell ~420 ETH" in w["message"]
    perp = dict(instrument="ETH-PERPETUAL", side="sell", qty=400)
    assert delta_warning([put, call], [perp]) is None           # 20 ETH left: inside the $150k band
    rehedge = dict(perp, qty=651)                               # the optimizer's rehedge of the whole book
    n = delta_warning([put, call], [rehedge])                   # +420 - 651: -231 ETH of delta already held
    assert n["level"] == "info" and n["title"] == "Perp hedges the book too" and n["delta_eth"] == pytest.approx(-231)
    assert "already held" in n["message"]
    w = delta_warning([put, call, dict(call, instrument="ETH-25DEC26-1900-C", delta=None)], [])
    assert "ETH-25DEC26-1900-C" in w["message"]                 # a leg it could not price is named
    assert delta_warning([dict(put, delta=None)], []) is None


def test_batch_creates_the_valid_orders_and_lists_them_with_their_last_tick(tmp_path, monkeypatch):
    run = _db(tmp_path, "bot4.db")

    async def listed(name):
        return name == NAME
    monkeypatch.setattr(routes, "_listed", listed)
    req = Request({"type": "http", "session": {}, "headers": []})

    async def body():
        mk = lambda inst, **kw: routes.OrderCreate(instrument=inst, side="buy", qty=10, hours=12, **kw)  # noqa: E731
        r = await routes.create_batch(routes.Batch(orders=[mk(NAME), mk("ETH-25DEC26-9999-C"), mk(NAME, mode="live")]), req)
        assert len(r["created"]) == 1 and len(r["refused"]) == 2
        await store.add_tick(r["created"][0], NOW, "wait", best_cost=2.5, theta_usd=1.75, detail="best $2.50 > $1.75")
        (o,) = (await routes.orders())["orders"]
        assert (o["last_action"], o["last_best_cost"], o["last_theta_usd"]) == ("wait", 2.5, 1.75)
    run(body)


def test_fair_value_includes_the_strikes_own_quote_unless_left_out():
    from plgo_options.pricing.smile_fit import otm_quotes, spline_fair, spline_smile
    T = (parse_exp(EXPIRY).timestamp() - NOW) / (365 * 86400)
    true = black(F, 2400, T, float(svi_iv(SVI, [2400], F, T)[0]), "C")
    q = otm_quotes(EXPIRY, _books(-3.0), dt.datetime.fromtimestamp(NOW, dt.timezone.utc))
    fair = spline_fair(q, 2400, "C")
    assert fair == spline_fair(q, 2400, "C", spline_smile(q))       # one spline shared across strikes
    assert fair["fair"] < true - 2                                  # pulled towards its own (lower) mid
    assert spline_fair(q, 2400, "C", loo=True)["fair"] == pytest.approx(true, abs=0.3)


def test_a_minute_runs_a_pass_every_5_seconds_and_records_routine_passes_once(tmp_path):
    run = _db(tmp_path, "bot5.db")
    clock = {"t": NOW}
    shift = {"v": 4.0}
    seen = []

    async def books(expiries, instruments):
        seen.append(clock["t"])
        if clock["t"] >= NOW + 20:                                     # cheap from the 5th pass on
            shift["v"] = -3.0
        return {EXPIRY: _books(shift["v"])}

    async def sleep(s):
        clock["t"] += s

    async def off():
        return False

    async def body():
        oid = await store.create_order(NAME, "buy", 500, NOW + 12 * H, 0.5, 0.7, 0.9, 25, now=NOW)
        out = await bot.run_minute(books, off, clock=lambda: clock["t"], sleep=sleep)
        # resting after the take, the books read only for the fill's 5 s and 30 s markouts
        assert out["passes"] == 12 and [t - NOW for t in seen] == [0, 5, 10, 15, 20, 25, 50]
        assert [r["qty"] for r in out["takes"]] == [25]
        d = await store.order_detail(oid)
        # the first pass's wait, the take; the waits and rests in between are not written
        assert [(t["ts"] - NOW, t["action"]) for t in d["ticks"]] == [(0, "wait"), (20, "take")]
        assert (await store.last_run(bot.LOCK))["passes"] == 12
        clock["t"] = NOW + 60                                          # the next minute: rests, recorded once
        out = await bot.run_minute(books, off, clock=lambda: clock["t"], sleep=sleep)
        assert {r["action"] for r in out["orders"]} == {"cooldown"} and out["passes"] == 12
        assert [t["action"] for t in (await store.order_detail(oid))["ticks"]][-1] == "cooldown"
        assert len((await store.order_detail(oid))["ticks"]) == 3
    run(body)


def test_a_failed_pass_costs_that_pass_only(tmp_path):
    run = _db(tmp_path, "bot5b.db")
    clock = {"t": NOW}

    async def books(expiries, instruments):
        if clock["t"] in (NOW, NOW + 5):                               # Deribit 525 on the first two passes
            raise RuntimeError("Server error '525 <none>'")
        return {EXPIRY: _books(-3.0)}

    async def sleep(s):
        clock["t"] += s

    async def off():
        return False

    async def body():
        oid = await store.create_order(NAME, "buy", 500, NOW + 12 * H, 0.5, 0.7, 0.9, 25, now=NOW)
        out = await bot.run_minute(books, off, clock=lambda: clock["t"], sleep=sleep)
        assert out["passes"] == 12 and out["failed"] == 2 and "525" in out["error"]
        assert [r["qty"] for r in out["takes"]] == [25]                # the third pass trades
        d = await store.order_detail(oid)
        assert [(t["ts"] - NOW, t["action"]) for t in d["ticks"]] == [(0, "no_book"), (10, "take")]
        assert "525" in d["ticks"][0]["detail"]
        assert (await store.last_run(bot.LOCK))["failed"] == 2
    run(body)


def test_the_bot_reads_the_smile_from_the_book_summary_and_its_options_books(monkeypatch):
    import httpx
    summ = [{"instrument_name": b["instrument_name"], "bid_price": b["best_bid_price"],
             "ask_price": b["best_ask_price"], "mark_price": b["mark_price"], "mark_iv": b["mark_iv"],
             "underlying_price": F, "estimated_delivery_price": S, "open_interest": 0.0, "volume": 0.0}
            for b in _books()] + [{"instrument_name": "ETH-26MAR27-2400-C", "bid_price": 0.1}]
    full = {b["instrument_name"]: b for b in _books(-3.0)}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("get_book_summary_by_currency"):
            return httpx.Response(200, json={"result": summ})
        return httpx.Response(200, json={"result": full[req.url.params["instrument_name"]]})

    real = httpx.AsyncClient
    monkeypatch.setattr(bot.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    books = asyncio.run(bot._books([EXPIRY], [NAME]))[EXPIRY]
    assert len(books) == 2 * len(STRIKES)
    own = next(b for b in books if b["instrument_name"] == NAME)
    assert own["asks"] == full[NAME]["asks"]                         # its own book, levels and all
    other = next(b for b in books if b["instrument_name"] != NAME)
    assert other["bids"] is None and other["best_bid_price"] > 0     # the summary's top of book


def test_an_own_book_rate_limited_once_is_read_again_and_keeps_its_sizes(monkeypatch):
    import httpx
    summ = [{"instrument_name": b["instrument_name"], "bid_price": b["best_bid_price"],
             "ask_price": b["best_ask_price"], "mark_price": b["mark_price"], "mark_iv": b["mark_iv"],
             "underlying_price": F, "estimated_delivery_price": S, "open_interest": 0.0, "volume": 0.0}
            for b in _books()]
    full = {b["instrument_name"]: b for b in _books(-3.0)}
    calls = {"own": 0, "always": False}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("get_book_summary_by_currency"):
            return httpx.Response(200, json={"result": summ})
        calls["own"] += 1
        if calls["own"] == 1 or calls["always"]:
            return httpx.Response(429, json={"error": {"code": 10028}})
        return httpx.Response(200, json={"result": full[req.url.params["instrument_name"]]})

    real = httpx.AsyncClient
    monkeypatch.setattr(bot.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(bot, "OWN_BOOK_WAITS", (0.0, 0.0, 0.0))
    own = next(b for b in asyncio.run(bot._books([EXPIRY], [NAME]))[EXPIRY] if b["instrument_name"] == NAME)
    assert calls["own"] == 2
    assert own["asks"] == full[NAME]["asks"]                         # sizes kept, not the summary's book

    calls.update(own=0, always=True)                                 # rate limited every time: the summary's book
    own = next(b for b in asyncio.run(bot._books([EXPIRY], [NAME]))[EXPIRY] if b["instrument_name"] == NAME)
    assert own["bids"] is None and calls["own"] == 4                 # four reads, then it gives up


def test_quote_feed_keeps_every_instruments_top_of_book_and_notices_a_drop():
    import json

    import websockets

    from plgo_options.market_data.deribit_quotes import QuoteFeed
    names = [f"ETH-{EXPIRY}-{K}-C" for K in (2400, 2500)]
    go_on = asyncio.Event()

    async def server(ws):
        sub = json.loads(await ws.recv())
        chans = sub["params"]["channels"]
        await ws.send(json.dumps({"jsonrpc": "2.0", "id": sub["id"], "result": chans}))
        for c in chans:                                  # the current quote on subscribe
            n = c.split(".", 1)[1]
            await ws.send(json.dumps({"method": "subscription", "params": {"channel": c, "data": {
                "instrument_name": n, "best_bid_price": 0.04, "best_bid_amount": 10.0,
                "best_ask_price": 0.045, "best_ask_amount": 20.0, "timestamp": 1}}}))
        await go_on.wait()
        await ws.send(json.dumps({"method": "subscription", "params": {"channel": chans[0], "data": {
            "instrument_name": names[0], "best_bid_price": 0.041, "best_bid_amount": 3.0,
            "best_ask_price": 0.0, "best_ask_amount": 0.0, "timestamp": 2}}}))
        await asyncio.sleep(0.05)

    async def go():
        async with websockets.serve(server, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            feed = QuoteFeed(f"ws://127.0.0.1:{port}")
            assert await feed.start(names, timeout=2)
            assert set(feed.quotes) == set(names) and feed.alive
            go_on.set()
            for _ in range(100):
                if feed.quotes[names[0]]["timestamp"] == 2:
                    break
                await asyncio.sleep(0.01)
            assert feed.quotes[names[0]]["best_bid_amount"] == 3.0
            for _ in range(100):                         # the server hangs up
                if not feed.alive:
                    break
                await asyncio.sleep(0.01)
            assert not feed.alive and feed.error
            await feed.close()
        dead = QuoteFeed("ws://127.0.0.1:9")             # nothing listening
        assert not await dead.start(names, timeout=1) and dead.error
    asyncio.run(go())


class _Feed:
    def __init__(self, quotes, alive=True):
        self.quotes, self.alive, self.error, self.started, self.closed = quotes, alive, None, None, False

    async def start(self, names, timeout=5.0):
        self.started = names
        return self.alive

    async def close(self):
        self.closed = True


def _summary_rows():
    return [{"instrument_name": b["instrument_name"], "bid_price": b["best_bid_price"],
             "ask_price": b["best_ask_price"], "mark_price": b["mark_price"], "mark_iv": b["mark_iv"],
             "underlying_price": F, "estimated_delivery_price": S, "open_interest": 0.0, "volume": 0.0}
            for b in _books()]


def _mock_http(monkeypatch, calls):
    import httpx
    full = {b["instrument_name"]: b for b in _books(-3.0)}

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path.rsplit("/", 1)[1])
        if req.url.path.endswith("get_book_summary_by_currency"):
            return httpx.Response(200, json={"result": _summary_rows()})
        return httpx.Response(200, json={"result": full[req.url.params["instrument_name"]]})
    real = httpx.AsyncClient
    monkeypatch.setattr(bot.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def test_books_take_prices_and_sizes_from_a_live_feed_and_fall_back_without_it(monkeypatch):
    calls = []
    _mock_http(monkeypatch, calls)
    quotes = {b["instrument_name"]: {"best_bid_price": b["best_bid_price"], "best_bid_amount": 7.0,
                                     "best_ask_price": b["best_ask_price"], "best_ask_amount": 9.0}
              for b in _books(-3.0)}
    books = asyncio.run(bot._books([EXPIRY], [NAME], feed=_Feed(quotes)))[EXPIRY]
    assert calls == ["get_book_summary_by_currency"]                  # no per-instrument reads
    own = next(b for b in books if b["instrument_name"] == NAME)
    assert own["asks"] == [[quotes[NAME]["best_ask_price"], 9.0]] and own["mark_iv"] > 0
    q = bot.otm_quotes(EXPIRY, books, dt.datetime.fromtimestamp(NOW, dt.timezone.utc))
    assert (q["size"] == 7.0).all()                                   # sizes reach the fit
    calls.clear()
    books = asyncio.run(bot._books([EXPIRY], [NAME], feed=_Feed(quotes, alive=False)))[EXPIRY]
    assert sorted(calls) == ["get_book_summary_by_currency", "get_order_book"]
    assert bot.otm_quotes(EXPIRY, books, dt.datetime.fromtimestamp(NOW, dt.timezone.utc))["size"] is None


def test_the_review_reads_its_legs_sizes_from_a_feed_opened_for_the_call(monkeypatch):
    from plgo_options.execution.from_optimizer import preview_books
    calls = []
    _mock_http(monkeypatch, calls)
    quotes = {NAME: {"best_bid_price": 0.05, "best_bid_amount": 7.0, "best_ask_price": 0.06, "best_ask_amount": 9.0}}
    feeds = []
    books = asyncio.run(preview_books([EXPIRY], [NAME], feed_fn=lambda: feeds.append(_Feed(quotes)) or feeds[-1]))
    assert feeds[0].started == [NAME] and feeds[0].closed                # opened for the legs, closed after
    assert calls == ["get_book_summary_by_currency"]                     # no per-leg HTTP read
    own = next(b for b in books[EXPIRY] if b["instrument_name"] == NAME)
    assert own["asks"] == [[0.06, 9.0]]
    calls.clear()                                                        # feed down: the leg read over HTTP
    feeds.clear()
    books = asyncio.run(preview_books([EXPIRY], [NAME], feed_fn=lambda: feeds.append(_Feed({}, alive=False)) or feeds[-1]))
    assert sorted(calls) == ["get_book_summary_by_currency", "get_order_book"] and feeds[0].closed


def test_a_minute_holds_one_feed_over_the_working_expiries_and_reports_it(tmp_path, monkeypatch):
    run = _db(tmp_path, "bot6.db")
    calls = []
    _mock_http(monkeypatch, calls)
    clock = {"t": NOW}
    feeds = []

    def feed_fn():
        quotes = {b["instrument_name"]: {"best_bid_price": b["best_bid_price"], "best_bid_amount": 50.0,
                                         "best_ask_price": b["best_ask_price"], "best_ask_amount": 60.0}
                  for b in _books(4.0)}
        feeds.append(_Feed(quotes))
        return feeds[-1]

    async def names(expiries):
        assert expiries == [EXPIRY]
        return [f"ETH-{EXPIRY}-{K}-{cp}" for K in STRIKES for cp in "CP"]

    async def sleep(s):
        clock["t"] += s

    async def off():
        return False

    async def body():
        await store.create_order(NAME, "buy", 50, NOW + 12 * H, 0.5, 0.7, 0.9, 25, now=NOW)
        out = await bot.run_minute(None, off, clock=lambda: clock["t"], sleep=sleep, feed_fn=feed_fn, names_fn=names)
        (feed,) = feeds
        assert len(feed.started) == 2 * len(STRIKES) and feed.closed
        assert out["quotes"] == "live" and (await store.last_run(bot.LOCK))["quotes"] == "live"
        assert "get_order_book" not in calls and out["passes"] == 12
        feeds.clear()

        def broken():
            f = _Feed({}, alive=False)
            f.error = "ConnectionRefusedError: refused"
            feeds.append(f)
            return f
        clock["t"] = NOW + 60
        out = await bot.run_minute(None, off, clock=lambda: clock["t"], sleep=sleep, feed_fn=broken, names_fn=names)
        assert out["quotes"] == "HTTP (ConnectionRefusedError: refused)" and "get_order_book" in calls
    run(body)


def test_rfq_structures_a_box_apart_the_rest_in_units_with_a_delta_hedge(monkeypatch):
    from plgo_options.execution import rfq
    monkeypatch.setattr(rfq.time, "time", lambda: NOW)
    d = "2026-12-25"
    box = [{"counterparty": "Deribit", "opt": o, "strike": k, "expiry": d, "qty": 821, "side": s,
            "strategy": "BOX_NEUTRALIZER", "strategy_instrument": "BOX 1800/2800"}
           for o, k, s in (("C", 1800, "Sell"), ("P", 1800, "Buy"), ("C", 2800, "Buy"), ("P", 2800, "Sell"))]
    rest = [{"counterparty": "Deribit", "opt": "P", "strike": 2000, "expiry": d, "qty": 5000, "side": "Buy"},
            {"counterparty": "Deribit", "opt": "P", "strike": 2200, "expiry": d, "qty": 2573, "side": "Sell"},
            {"counterparty": "Deribit", "opt": "C", "strike": 2500, "expiry": d, "qty": 3406, "side": "Buy"},
            {"counterparty": "Deribit", "opt": "C", "strike": 2800, "expiry": d, "qty": 40, "side": "Buy"}]

    async def listed(_):
        return {f"ETH-{EXPIRY}-{k}-{c}" for k in STRIKES for c in "CP"}

    async def books(expiries, instruments):
        assert expiries == [EXPIRY]
        return {EXPIRY: _books()}

    assert rfq.ratios([5000, 2573, 3406, 40], 100) == ([50, 25, 34, 0], 100, [0, 73, 6, 40])
    assert rfq.ratios([800, 400], 100) == ([2, 1], 400, [0, 0])
    out = asyncio.run(rfq.preview_rfq(box + rest, unit=100, allowance_vp=0.2, box_bps=40, hedge=True,
                                      listed_fn=listed, books_fn=books))
    b, s = out["structures"]
    assert b["kind"] == "box" and b["amount"] == 821 and [x["ratio"] for x in b["legs"]] == [1, 1, 1, 1]
    assert b["hedge"] is None and abs(b["delta_eth"]) < 0.01                  # a box has no delta
    assert -b["fair_usd"] == pytest.approx(1000, abs=1)       # we sell the box: receive its width (the fixture's DF is 1)
    assert b["allowance_usd"] == pytest.approx(0.004 * 1000)                  # 40 bps of the 1000 strike width
    assert s["kind"] == "directional" and s["amount"] == 100
    assert [(x["instrument"][12:], x["ratio"]) for x in s["legs"]] == [("2000-P", 50), ("2200-P", 25), ("2500-C", 34)]
    assert s["allowance_usd"] == pytest.approx(0.2 * sum(x["ratio"] * x["vega"] for x in s["legs"]), rel=1e-3)
    assert s["limit_usd"] == pytest.approx(s["fair_usd"] + s["allowance_usd"], abs=0.02)
    # crossing each leg at the touch against its fair value, plus the fee; the book is +/- $4 around the true smile
    touch = lambda x: x["ask_usd"] - x["fair_usd"] if x["side"] == "buy" else x["fair_usd"] - x["bid_usd"]  # noqa: E731
    fees = sum(x["ratio"] * min(0.0003 * S, 0.125 * (x["ask_usd"] if x["side"] == "buy" else x["bid_usd"])) for x in s["legs"])
    assert s["screen_cost_usd"] == pytest.approx(sum(x["ratio"] * touch(x) for x in s["legs"]) + fees, abs=1)   # legs rounded to cents
    assert all(abs(touch(x) - 4) < 1 for x in s["legs"])
    assert s["rfq_fee_usd"] < s["screen_fee_usd"]                             # the combo discount waives one side
    assert s["hedge"]["instrument_name"] == "ETH-25DEC26"
    assert s["hedge"]["direction"] == ("sell" if s["delta_eth"] > 0 else "buy")
    assert s["hedge"]["amount"] == pytest.approx(abs(s["delta_eth"]) * 100 * F, rel=0.01)
    plain = asyncio.run(rfq.preview_rfq(rest, listed_fn=listed, books_fn=books))["structures"][0]
    assert plain["hedge"] is None and plain["delta_total_eth"] == pytest.approx(s["delta_eth"] * 100, abs=0.1)
    assert sorted((x["instrument"][12:], x["qty"]) for x in out["leftovers"]) == [("2200-P", 73), ("2500-C", 6), ("2800-C", 40)]
    # under Deribit's 250-contract minimum: a 60-unit box (240 contracts) and a 200-contract spread go to the bot whole
    small = [x | {"qty": 60} for x in box] + [{"counterparty": "Deribit", "opt": "P", "strike": 2000, "expiry": d, "qty": 150, "side": "Buy"},
                                              {"counterparty": "Deribit", "opt": "P", "strike": 2200, "expiry": d, "qty": 50, "side": "Sell"}]
    out = asyncio.run(rfq.preview_rfq(small, unit=50, listed_fn=listed, books_fn=books))
    assert out["structures"] == []
    left = sorted((x["instrument"][12:], x["side"], x["qty"]) for x in out["leftovers"])
    assert left == [("1800-C", "sell", 60), ("1800-P", "buy", 60), ("2000-P", "buy", 150), ("2200-P", "sell", 50),
                    ("2800-C", "buy", 60), ("2800-P", "sell", 60)]
    assert all("250-contract RFQ minimum" in x["why"] for x in out["leftovers"])


def test_fit_error_is_small_on_a_clean_smile_and_measures_a_curve_off_its_quotes():
    from plgo_options.pricing.smile_fit import fit_error, otm_quotes, spline_smile, vega
    q = otm_quotes(EXPIRY, _books(), dt.datetime.fromtimestamp(NOW, dt.timezone.utc))
    smile = spline_smile(q)
    rms, worst = fit_error(q, smile)
    assert rms < 0.2 and worst < 0.5
    # the same spline 2 vol points too high: each strike off by 2 / its half-spread in vol points
    half_vp = q["half"] / np.array([vega(q["F"], k, q["T"], v, q["DF"]) for k, v in zip(q["K"], q["iv_mid"])])
    up = (lambda k: smile[0](k) + 2.0, *smile[1:])
    rms_up, worst_up = fit_error(q, up)
    assert worst_up == pytest.approx((2.0 / half_vp).max(), rel=0.15)
    assert rms_up > bot.MAX_FIT_ERROR


def test_an_expiry_whose_spline_is_off_its_quotes_waits(monkeypatch):
    orders = [_order()]
    priced = bot._price(EXPIRY, _books(), orders, NOW)
    assert isinstance(priced[1], tuple)                            # a clean book is priced
    monkeypatch.setattr(bot, "fit_error", lambda q, smile: (bot.MAX_FIT_ERROR + 0.5, 6.0))
    why = bot._price(EXPIRY, _books(), orders, NOW)[1]
    assert isinstance(why, str) and "off its quotes" in why        # _work records it as no_book: no trade


def test_both_previews_warn_when_the_spline_is_off_its_quotes(monkeypatch):
    from plgo_options.execution import from_optimizer, rfq
    monkeypatch.setattr(from_optimizer.time, "time", lambda: NOW)
    monkeypatch.setattr(rfq.time, "time", lambda: NOW)
    trades = [{"counterparty": "Deribit", "opt": "C", "strike": 2400, "expiry": "2026-12-25", "qty": 400, "side": "Buy"}]

    async def listed(_):
        return {NAME}

    async def books(expiries, instruments):
        return {EXPIRY: _books(-3.0)}

    clean = asyncio.run(from_optimizer.preview(trades, listed_fn=listed, books_fn=books))
    spline = lambda out: [w for w in out["warnings"] if "expiry" in w]   # noqa: E731  (400 calls: the delta one too)
    assert spline(clean) == [] and "off its quotes" not in clean["legs"][0]["note"]
    monkeypatch.setattr(from_optimizer, "fit_error", lambda q, smile: (2.0, 9.0))
    off = asyncio.run(from_optimizer.preview(trades, listed_fn=listed, books_fn=books))
    (w,) = spline(off)
    assert w["expiry"] == EXPIRY and w["rms"] == 2.0 and "not reliable" in w["message"]
    assert off["legs"][0]["note"].startswith("spline off its quotes")
    r = asyncio.run(rfq.preview_rfq(trades, listed_fn=listed, books_fn=books))
    assert r["warnings"] == spline(off) and r["structures"][0]["fit_warning"] == w["message"]


class _FakeVenue:
    """The connector a testnet order sees: health, and what an IOC finds on that venue's book."""

    def __init__(self):
        self.ok, self.sent, self.fill = True, [], None
        self.pos, self.hide = 0.0, False       # the account's position; hide: a fill the account never shows
        self.reject = None                     # a rejection reason, as Deribit gives it

    async def healthy(self):
        return self.ok

    async def positions(self):
        from plgo_options.execution.models import Position
        return [Position(NAME, self.pos, 0.0)] if self.pos else []

    async def submit(self, intent):
        from plgo_options.execution.models import Fill, OrderState, OrderStatus
        self.sent.append(intent)
        if self.fill is not None and not self.hide:
            self.pos += self.fill if intent.side == "buy" else -self.fill
        fills = [] if self.fill is None else [Fill(intent.intent_id, "ord1", intent.instrument, intent.side,
                                                   self.fill, intent.limit_price, 0.0003, False, f"T{len(self.sent)}",
                                                   int(intent.intent_id.split("-")[1]) / 1000 + 1)]  # a second after sending
        if self.reject:
            return OrderState(f"rejected-{intent.intent_id}", intent, OrderStatus.REJECTED, reject_reason=self.reject)
        return OrderState("ord1", intent, OrderStatus.FILLED if fills else OrderStatus.CANCELLED, fills)


def test_testnet_orders_go_through_the_connector_with_the_venues_fill_and_fee(tmp_path, monkeypatch):
    run = _db(tmp_path, "testnet.db")
    venue = _FakeVenue()
    monkeypatch.setitem(bot.CONNECTORS, "testnet", lambda: venue)

    async def books(expiries, instruments):
        return {EXPIRY: _books(-3.0)}               # cheap: the bot takes

    async def off():
        return False

    async def body():
        oid = await store.create_order(NAME, "buy", 50, NOW + 12 * H, 0.5, 0.7, 0.9, 25, mode="testnet", now=NOW)
        venue.ok = False
        assert (await bot.run_tick(NOW + 60, books, off))["orders"][0]["action"] == "connector_down"
        assert venue.sent == []                                         # unhealthy: nothing sent
        venue.ok = True
        out = await bot.run_tick(NOW + 90, books, off)                  # testnet's book had nothing there
        assert out["orders"][0]["action"] == "no_fill" and len(venue.sent) == 1
        assert venue.sent[0].time_in_force == "IOC" and venue.sent[0].qty == 25
        venue.fill = 20.0
        out = await bot.run_tick(NOW + 120, books, off)                 # no rest after a no_fill: it tries again
        assert out["orders"][0]["action"] == "take" and out["orders"][0]["qty"] == 20
        d = await store.order_detail(oid)
        (f,) = d["fills"]
        S = _books()[0]["estimated_delivery_price"]
        assert f["mode"] == "testnet" and f["trade_id"] == "T2" and f["ts"] == NOW + 121
        assert f["fee_usd"] == pytest.approx(0.0003 * S)               # the fee the venue charged for the fill
        assert f["cost_usd"] == pytest.approx(f["price_usd"] - f["fair_usd"] + 0.0003 * S / 20)   # per contract
        assert d["order"]["cost_usd"] == pytest.approx(20 * (f["price_usd"] - f["fair_usd"]) + 0.0003 * S)
        assert d["order"]["filled"] == 20 and d["order"]["status"] == "working"
    run(body)


def test_testnet_orders_need_a_testnet_key_and_production_stays_refused(tmp_path, monkeypatch):
    run = _db(tmp_path, "modes.db")

    async def listed(_):
        return True
    monkeypatch.setattr(routes, "_listed", listed)
    req = Request({"type": "http", "headers": [], "session": {}})

    async def body():
        mk = lambda mode, **kw: routes.OrderCreate(instrument=NAME, side="buy", hours=12, mode=mode,  # noqa: E731
                                                   **({"confirmed": True, "qty": 10} | kw))
        monkeypatch.setattr(routes, "testnet_configured", lambda: False)
        with pytest.raises(HTTPException, match="no testnet key"):
            await routes.create(mk("testnet"), req)
        monkeypatch.setattr(routes, "testnet_configured", lambda: True)
        _margin_venue(monkeypatch)
        with pytest.raises(HTTPException, match="confirm it first"):
            await routes.create(mk("testnet", confirmed=False), req)
        monkeypatch.setenv("EXEC_MAX_TAKE_CONTRACTS", "250")    # caps each IOC, not the order: a leg goes whole
        assert (await routes.create(mk("testnet", qty=1000), req))["order"]["qty"] == 1000
        assert (await routes.create(mk("testnet"), req))["order"]["mode"] == "testnet"
        with pytest.raises(HTTPException, match="EXEC_BOT_LIVE"):
            await routes.create(mk("live"), req)
    run(body)


def _books_vol(dv: float, ask_shift: float = 0.0) -> list[dict]:
    """_books with every vol dv vol points higher (marks and quotes alike)."""
    T = (parse_exp(EXPIRY).timestamp() - NOW) / (365 * 86400)
    out = _books(ask_shift)
    for b in out:
        _, _, K, cp = b["instrument_name"].split("-")
        v = float(svi_iv(SVI, [float(K)], F, T)[0])
        up = black(F, float(K), T, v + dv / 100, cp) - black(F, float(K), T, v, cp)
        for k in ("best_bid_price", "best_ask_price", "mark_price"):
            b[k] += up / S
        b["bids"] = [[p + up / S, q] for p, q in b["bids"]]
        b["asks"] = [[p + up / S, q] for p, q in b["asks"]]
    return out


def test_markouts_follow_each_fill_after_its_order_finished(tmp_path):
    from plgo_options.execution import markouts
    run = _db(tmp_path, "markouts.db")
    state = {"books": _books(-3.0)}

    async def books(expiries, instruments):
        return {EXPIRY: state["books"]}

    async def off():
        return False

    async def body():
        oid = await store.create_order(NAME, "buy", 25, NOW + 12 * H, 0.5, 0.7, 0.9, 25, now=NOW)
        t0 = NOW + 60
        await bot.run_tick(t0, books, off)                                  # bought 25: the order is filled
        assert (await store.get_order(oid))["status"] == "filled"
        state["books"] = _books_vol(1.0)                                    # then vols rise 1 point
        for h in (5, 30, 60, 120, 300):
            out = await bot.run_tick(t0 + h + 2, books, off)                # the bot comes back with no order working
            assert out.get("markouts") == 1
        assert (await bot.run_tick(t0 + 900 + 100, books, off)).get("markouts") == 1   # 100 s late: recorded empty
        assert await store.due_markouts(t0 + 1000, markouts.HORIZONS, markouts.LATE) == []
        m = markouts.summary(await store.markout_rows(NOW))
        (leg,) = m["legs"]
        assert leg["id"] == oid and leg["fills"] == 1 and leg["qty"] == 25
        c = m["all"]
        # a buy, vols up 1 point: the fair value moved our way by about a vol point (the index did not move)
        assert 0.6 < c["5"]["spline"] < 1.6 and c["300"]["spline"] == pytest.approx(c["5"]["spline"])
        assert c["5"]["mid"] > c["5"]["spline"] - 1.0                      # we paid above the old mid, below the new
        assert c["900"]["n"] == 0 and c["900"]["spline"] is None and c["3600"]["n"] == 0
        assert not await bot._busy(t0 + 3700)                               # an hour on: nothing left to observe
    run(body)


def test_an_accepted_rfq_goes_into_the_cost_table_as_rfq_legs_and_starts_no_rest(tmp_path):
    from plgo_options.execution import markouts, rfq_desk
    run = _db(tmp_path, "rfqcost.db")
    put = f"ETH-{EXPIRY}-2000-P"

    async def books(expiries, instruments):
        return {EXPIRY: _books()}

    by = {b["instrument_name"]: b for b in _books()}
    trades = [{"instrument_name": NAME, "direction": "buy", "amount": 30, "price": by[NAME]["mark_price"] + 1 / S,
               "fee": 0.0002, "trade_id": "B1", "timestamp": NOW * 1000},
              {"instrument_name": put, "direction": "sell", "amount": 15, "price": by[put]["mark_price"] - 0.5 / S,
               "fee": 0.0001, "trade_id": "B2", "timestamp": NOW * 1000},
              {"instrument_name": f"ETH-{EXPIRY}", "direction": "sell", "amount": 50000, "price": F,
               "fee": 0, "trade_id": "B3", "timestamp": NOW * 1000}]   # the hedge future: left out

    async def body():
        ids = await rfq_desk.record(77, trades, "desk@x", books_fn=books)
        assert len(ids) == 2
        legs = {g["instrument"]: g for g in await store.leg_costs()}
        c, p = legs[NAME], legs[put]
        assert c["via"] == p["via"] == "rfq" and c["status"] == "filled" and c["filled"] == 30 and p["side"] == "sell"
        assert c["mode"] == "testnet" and c["fee_usd"] == pytest.approx(0.0002 * S)
        # the call bought $1 over its mark, the put sold $0.50 under: both cost that against the mark
        assert c["mark_usd"] == pytest.approx(30 * 1.0) and p["mark_usd"] == pytest.approx(15 * 0.5)
        assert (await store.get_order(ids[0]))["note"] == "Block RFQ #77"
        (f,) = (await store.order_detail(ids[0]))["fills"]                 # the trade's fee, spread over its 30 contracts
        assert f["cost_usd"] == pytest.approx(f["price_usd"] - f["fair_usd"] + 0.0002 * S / 30)
        assert await store.last_fill_ts([NAME, put]) == {}                 # no rest for the bot after an RFQ
        due = await store.due_markouts(NOW + 6, markouts.HORIZONS, markouts.LATE)
        assert {d["instrument"] for d in due} == {NAME, put}                # and its markouts follow
    run(body)


def test_a_refused_leg_takes_its_delta_out_of_the_perp_hedge(monkeypatch):
    mk = lambda inst, side, qty: routes.OrderCreate(instrument=inst, side=side, qty=qty, hours=6,  # noqa: E731
                                                    mode="testnet", confirmed=True)
    deltas = {"ETH-25DEC26-1670-C": 0.6, "ETH-25DEC26-2000-P": -0.3}

    async def delta(instrument):
        return deltas.get(instrument)
    monkeypatch.setattr(routes, "_delta", delta)
    call, put, other = mk("ETH-25DEC26-1670-C", "buy", 50), mk("ETH-25DEC26-2000-P", "sell", 20), mk(NAME, "buy", 10)

    async def body():
        # buy 50 calls (+30) and sell 20 puts (+6) hedged by selling 36 + the kept leg's 4: the calls refused
        valid, h = await routes._resize_hedge([call, put, other, mk("ETH-PERPETUAL", "sell", 40)],
                                              [put, other, mk("ETH-PERPETUAL", "sell", 40)])
        assert h["to"] == "sell 10" and valid[-1].qty == 10 and valid[-1].side == "sell" and len(valid) == 3
        # the hedge goes to ~0: not sent, said why
        valid, h = await routes._resize_hedge([call, other, mk("ETH-PERPETUAL", "sell", 30.4)],
                                              [other, mk("ETH-PERPETUAL", "sell", 30.4)])
        assert valid == [other] and h["to"] is None and "dropped" in h["refused"]["reason"]
        # past zero: the side flips
        valid, h = await routes._resize_hedge([call, other, mk("ETH-PERPETUAL", "sell", 20)],
                                              [other, mk("ETH-PERPETUAL", "sell", 20)])
        assert h["to"] == "buy 10"
        # no delta to go by: the hedge stays, the page says so
        valid, h = await routes._resize_hedge([other, other.model_copy(update={"instrument": "ETH-25DEC26-1500-C"}),
                                               mk("ETH-PERPETUAL", "sell", 20)], [other, mk("ETH-PERPETUAL", "sell", 20)])
        assert valid[-1].qty == 20 and "by hand" in h["note"]
        # nothing refused: untouched
        assert (await routes._resize_hedge([other, mk("ETH-PERPETUAL", "sell", 20)],
                                           [other, mk("ETH-PERPETUAL", "sell", 20)]))[1] == {}
    asyncio.run(body())


def test_rails_cut_each_take_to_the_per_take_cap(tmp_path, monkeypatch):
    from plgo_options.execution import rails
    run = _db(tmp_path, "take.db")
    venue = _FakeVenue()
    monkeypatch.setitem(bot.CONNECTORS, "testnet", lambda: venue)
    monkeypatch.setattr(rails, "SLEEP", lambda _s: asyncio.sleep(0))
    monkeypatch.setenv("EXEC_MAX_TAKE_CONTRACTS", "10")
    monkeypatch.setenv("EXEC_MAX_DAY_CONTRACTS", "1000")

    async def books(expiries, instruments):
        return {EXPIRY: _books(-3.0)}

    async def off():
        return False

    async def body():
        await store.create_order(NAME, "buy", 100, NOW + 12 * H, 0.5, 0.7, 0.9, 25, mode="testnet", now=NOW)
        venue.fill = 10.0
        out = await bot.run_tick(NOW + 60, books, off)
        assert out["orders"][0]["action"] == "take" and venue.sent[-1].qty == 10
        assert "per-take cap" in (await store.order_detail(out["orders"][0]["id"]))["ticks"][-1]["detail"]
        monkeypatch.delenv("EXEC_MAX_TAKE_CONTRACTS")
        monkeypatch.setenv("EXEC_MAX_ORDER_CONTRACTS", "7")             # the old name still works
        assert rails.caps()["take_contracts"] == 7
    run(body)


def test_rails_cut_a_take_to_the_daily_cap_and_halt_the_mode_on_a_position_mismatch(tmp_path, monkeypatch):
    from plgo_options.execution import rails
    run = _db(tmp_path, "rails.db")
    venue = _FakeVenue()
    monkeypatch.setitem(bot.CONNECTORS, "testnet", lambda: venue)
    monkeypatch.setattr(rails, "SLEEP", lambda _s: asyncio.sleep(0))
    monkeypatch.setenv("EXEC_MAX_DAY_CONTRACTS", "30")

    async def books(expiries, instruments):
        return {EXPIRY: _books(-3.0)}

    async def off():
        return False

    async def body():
        oid = await store.create_order(NAME, "buy", 100, NOW + 12 * H, 0.5, 0.7, 0.9, 25, mode="testnet", now=NOW)
        venue.fill = 25.0
        out = await bot.run_tick(NOW + 60, books, off)
        assert out["orders"][0]["action"] == "take" and venue.pos == 25
        venue.fill = 5.0                                                # 5 of the day's 30 left
        out = await bot.run_tick(NOW + 300, books, off)                 # after the 2-minute rest
        assert venue.sent[-1].qty == 5 and out["orders"][0]["qty"] == 5
        n = len(venue.sent)
        out = await bot.run_tick(NOW + 600, books, off)                 # cap reached: nothing sent
        assert out["orders"][0]["action"] == "day_cap" and len(venue.sent) == n
        assert (await bot.run_tick(NOW + 86400 - 15 * H + 60, books, off))["orders"][0]["action"] == "take"  # a new UTC day

        await store.clear_halt("testnet")
        monkeypatch.setenv("EXEC_MAX_DAY_CONTRACTS", "1000")
        venue.hide = True                                               # the account does not show the next fill
        t = NOW + 86400 - 15 * H + 300
        await bot.run_tick(t, books, off)
        assert "expected" in (await store.halts())["testnet"]["reason"]
        d = await store.order_detail(oid)
        assert d["ticks"][-1]["action"] == "mismatch"
        n = len(venue.sent)
        out = await bot.run_tick(t + 300, books, off)                   # halted: nothing more sent
        assert out["orders"][0]["action"] == "halted" and len(venue.sent) == n
        await routes.clear_halt("testnet")
        venue.hide, venue.fill = False, None
        venue.pos += 5                                                  # someone squared the account by hand
        out = await bot.run_tick(t + 600, books, off)
        assert out["orders"][0]["action"] == "no_fill" and not await store.halts()
    run(body)


def test_live_needs_the_flag_production_settings_and_a_production_connector(monkeypatch):
    from plgo_options import config
    from plgo_options.execution import rails
    from plgo_options.execution.deribit import ConnectorError
    monkeypatch.delenv("EXEC_BOT_LIVE", raising=False)
    assert "EXEC_BOT_LIVE" in rails.live_blocker()
    with pytest.raises(ConnectorError):
        rails.live_connector()
    monkeypatch.setenv("EXEC_BOT_LIVE", "1")
    monkeypatch.setattr(config, "DERIBIT_TESTNET", True)
    assert "DERIBIT_TESTNET=0" in rails.live_blocker()
    monkeypatch.setattr(config, "DERIBIT_TESTNET", False)
    monkeypatch.setattr(config, "DERIBIT_CONNECTOR_PRODUCTION", True)
    monkeypatch.setattr(rails, "deribit_keys", lambda testnet: ("id", "secret"))
    assert rails.live_blocker() is None
    monkeypatch.setattr(rails, "get_connector", lambda: type("C", (), {"testnet": True})())
    with pytest.raises(ConnectorError, match="on testnet"):
        rails.live_connector()
    assert rails.check_create("live", False) and rails.check_create("live", True) is None
    assert rails.check_create("paper", False) is None



def test_preview_says_so_when_deribit_rate_limits(monkeypatch):
    from fastapi import HTTPException
    from plgo_options.market_data.smile_recorder import RateLimited
    from plgo_options.web.routes import execution_bot as routes

    async def limited(*a, **k):
        raise RateLimited("get_order_book: rate limited")
    monkeypatch.setattr(routes.from_optimizer, "preview", limited)
    monkeypatch.setattr(routes.rfq, "preview_rfq", limited)

    async def body():
        for call in (routes.preview(routes.PreviewReq(trades=[])), routes.rfq_preview(routes.RfqPreviewReq(trades=[]))):
            with pytest.raises(HTTPException) as ex:
                await call
            assert ex.value.status_code == 503 and "rate-limiting" in ex.value.detail
    asyncio.run(body())


def test_the_cost_table_prices_what_an_expired_order_left_at_its_last_priced_tick(tmp_path):
    run = _db(tmp_path, "left_cost.db")

    async def body():
        def fill(ts):
            return dict(ts=ts, intent_id=f"i{ts}", trade_id=f"t{ts}", price_eth=0.05, price_usd=150.0, qty=100.0,
                        fee_usd=0.9, cost_usd=3.0, fair_usd=147.0, mode="paper", mark_usd=147.5, mid_usd=148.0)
        a = await store.create_order(NAME, "buy", 300, NOW + 60, 0.5, 0.7, 0.9, 500, "paper", now=NOW)
        await store.add_tick(a, NOW, "take", best_cost=3.9, vega=5.0, qty=100)
        await store.add_fills(a, [fill(NOW)])
        await store.add_tick(a, NOW + 30, "wait", best_cost=6.0, vega=5.0)   # the last priced tick
        await store.add_tick(a, NOW + 60, "expired", detail="deadline")      # no price on the expiry tick
        await store.set_status(a, "expired")
        b = await store.create_order(NAME, "buy", 300, NOW + 60, 0.5, 0.7, 0.9, 500, "paper", now=NOW)
        await store.add_fills(b, [fill(NOW + 1)])
        await store.set_status(b, "cancelled")                               # a choice: no remainder counted
        c = await store.create_order(NAME, "buy", 300, NOW + 60, 0.5, 0.7, 0.9, 500, "testnet", now=NOW,
                                     leftover_rfq=True)
        await store.add_fills(c, [fill(NOW + 2)])
        await store.set_status(c, "expired")
        await store.set_leftover(c, {"status": "filled", "unsent": {f"{NAME} buy": 5}})  # the RFQ took all but 5
        legs = {g["id"]: g for g in await store.leg_costs()}
        assert legs[a]["left_qty"] == 200 and legs[a]["left_usd"] == 200 * 6.0 and legs[a]["left_vega"] == 200 * 5.0
        assert "left_qty" not in legs[b]
        assert legs[c]["left_qty"] == 5 and legs[c]["left_usd"] is None    # never priced: shown, not counted
    run(body)


def test_a_rejection_no_retry_gets_past_pauses_the_order_and_says_why(tmp_path, monkeypatch):
    run = _db(tmp_path, "blocked.db")
    venue = _FakeVenue()
    monkeypatch.setitem(bot.CONNECTORS, "testnet", lambda: venue)

    async def books(expiries, instruments):
        return {EXPIRY: _books(-3.0)}               # cheap: the bot takes

    async def off():
        return False

    async def body():
        oid = await store.create_order(NAME, "buy", 50, NOW + 12 * H, 0.5, 0.7, 0.9, 25, mode="testnet", now=NOW)
        venue.reject = "price_too_high"                                 # a price that moved: the next pass tries again
        assert (await bot.run_tick(NOW + 60, books, off))["orders"][0]["action"] == "rejected"
        assert (await store.get_order(oid))["status"] == "working"
        venue.reject = "not_enough_funds"
        out = await bot.run_tick(NOW + 90, books, off)
        assert out["orders"][0]["action"] == "blocked" and "not enough margin" in out["orders"][0]["detail"]
        o = await store.get_order(oid)
        assert o["status"] == "paused" and "not enough margin on the Deribit testnet account" in o["note"]
        (row,) = [r for r in await store.list_orders() if r["id"] == oid]
        assert row["last_action"] == "blocked" and "not_enough_funds" in row["last_detail"]
        n = len(venue.sent)
        await bot.run_tick(NOW + 120, books, off)
        assert len(venue.sent) == n                                     # paused: nothing more sent
        venue.reject = "Invalid params: {'reason': 'instrument not found', 'param': 'instrument_name'}"
        await store.set_status(oid, store.WORKING)                      # resumed
        out = await bot.run_tick(NOW + 150, books, off)
        assert out["orders"][0]["action"] == "blocked" and "is not listed on Deribit testnet" in out["orders"][0]["detail"]
    run(body)


PERP_BOOK = {"best_bid_price": 2299.9, "best_ask_price": 2300.1, "best_bid_amount": 1e6, "best_ask_amount": 1e6,
             "mark_price": 2300.0, "index_price": 2290.0}


def test_a_perp_hedge_keeps_pace_with_its_options_and_stops_at_their_share(tmp_path, monkeypatch):
    run = _db(tmp_path, "perp.db")

    async def listed(name):
        return name == NAME
    monkeypatch.setattr(routes, "_listed", listed)
    monkeypatch.setattr(routes.time, "time", lambda: NOW)   # the books are priced as of NOW, not the wall clock
    req = Request({"type": "http", "session": {}, "headers": []})
    shift = {"v": -3.0}

    async def books(expiries, instruments):
        assert "PERPETUAL" not in expiries and "ETH-PERPETUAL" not in instruments
        return {EXPIRY: _books(shift["v"])}

    async def perp_book():
        return PERP_BOOK

    async def off():
        return False

    async def body():
        mk = lambda inst, side, qty: routes.OrderCreate(instrument=inst, side=side, qty=qty, hours=2, cap=25)  # noqa: E731
        r = await routes.create_batch(routes.Batch(orders=[mk("ETH-PERPETUAL", "sell", 10), mk(NAME, "buy", 100)]), req)
        assert r["refused"] == [] and len(r["created"]) == 2
        opt, hedge = r["created"]                                       # the options first, the hedge after them
        h = await store.get_order(hedge)
        assert h["hedge_of"] == f"[{opt}]" and h["deadline_ts"] > (await store.get_order(opt))["deadline_ts"]
        now = h["created_ts"]
        out = await bot.run_tick(now + 60, books, off, perp_book)       # 25 of 100 options: a quarter of the hedge
        acts = {x["id"]: x for x in out["orders"]}
        assert acts[opt]["action"] == "take" and acts[hedge]["action"] == "take"
        d = await store.order_detail(hedge)
        assert d["order"]["filled"] == pytest.approx(2.5, abs=0.01)
        (f,) = d["fills"]
        assert f["price_usd"] == 2299.9 and f["mid_usd"] == 2300.0       # a sell hits the bid
        assert f["cost_usd"] == pytest.approx(0.1 + 0.0005 * 2299.9, abs=1e-6)   # per ETH: half the spread and the fee
        out = await bot.run_tick(now + 120, books, off, perp_book)       # the options rest: so does the hedge
        assert {x["id"]: x["action"] for x in out["orders"]}[hedge] == "wait"
        assert (await store.markout_rows(0)) and all(r["instrument"] != "ETH-PERPETUAL" for r in await store.markout_rows(0))
        assert [g["instrument"] for g in await store.leg_costs()] == [NAME]   # the option cost table only
        assert (await store.day_totals("paper", 0))[0] == 25
        shift["v"] = 6.0                                                 # dear: the options stop filling
        await bot.run_tick(now + 2 * H + 1, books, off, perp_book)      # the options' deadline: they expire
        assert (await store.get_order(opt))["status"] == "expired"
        out = await bot.run_tick(now + 2 * H + 6, books, off, perp_book)
        h = await store.get_order(hedge)
        assert h["status"] == "expired" and "25% filled" in h["note"] and h["filled"] == pytest.approx(2.5, abs=0.01)
    run(body)


def test_a_perp_hedge_alone_goes_at_once_and_on_testnet_in_usd_with_the_position_check(tmp_path, monkeypatch):
    run = _db(tmp_path, "perp2.db")
    venue = _FakeVenue()
    monkeypatch.setitem(bot.CONNECTORS, "testnet", lambda: venue)

    async def perp_book():
        return PERP_BOOK

    async def books(expiries, instruments):
        raise AssertionError("no option to price")

    async def off():
        return False

    async def body():
        oid = await store.create_order("ETH-PERPETUAL", "buy", 10, NOW + 2 * H, 0, 0, 0, 10, mode="testnet", now=NOW,
                                       hedge_of=[])
        venue.fill = 23001.0                                            # USD, as Deribit sizes the perp
        from plgo_options.execution.models import Position

        async def positions():
            return [Position("ETH-PERPETUAL", venue.pos, 0.0)] if venue.pos else []
        venue.positions = positions
        orig = venue.submit

        async def submit(intent):
            st = await orig(intent)
            st.fills = [type(x)(**{**x.__dict__, "price": 2300.1}) for x in st.fills]
            return st
        venue.submit = submit
        out = await bot.run_tick(NOW + 60, books, off, perp_book)
        assert out["orders"][0]["action"] == "take"
        (i,) = venue.sent
        assert i.instrument == "ETH-PERPETUAL" and i.order_type == "market" and i.time_in_force == "IOC"
        assert i.qty == 23000 and i.max_slippage_bps == 10                # 10 ETH at the $2,300 mid
        o = await store.get_order(oid)
        assert o["filled"] == pytest.approx(23001 / 2300.1) and o["status"] == "filled"
        assert await store.halts() == {}                                # the account moved by what was filled
    run(body)


def test_preview_lists_the_perp_hedge_priced_on_its_book(monkeypatch):
    from plgo_options.execution import from_optimizer

    async def perp_book():
        return PERP_BOOK

    async def listed(_):
        return set()
    trades = [{"counterparty": "Deribit", "opt": "F", "instrument": "ETH-PERPETUAL", "qty": 34, "side": "Buy"}]
    out = asyncio.run(from_optimizer.preview(trades, listed_fn=listed, perp_fn=perp_book))
    (leg,) = out["legs"]
    assert leg["kind"] == "perp" and leg["fair_usd"] == 2300.0 and leg["notional_usd"] == 78200
    assert leg["best_cost_bps"] == pytest.approx(1e4 * (0.1 + 0.0005 * 2300.1) / 2300, abs=0.05)
    assert "all at once" in leg["note"]


class _MarginVenue:
    """The account the margin check reads: funds, positions, marks, and Deribit's margin per order."""

    def __init__(self, available=100.0, model="segregated_sm", held=None, unlisted=()):
        self.available, self.model, self.held, self.unlisted = available, model, held or {}, set(unlisted)
        self.asked, self.simulated = [], None

    async def margin_state(self):
        return {"margin_model": self.model, "available_funds": self.available, "initial_margin": 5.0}

    async def positions(self):
        from plgo_options.execution.models import Position
        return [Position(k, v, 0.0) for k, v in self.held.items()]

    async def book(self, name):
        from plgo_options.execution.deribit import DeribitError
        if name in self.unlisted:
            raise DeribitError(-32602, "Invalid params: instrument not found")
        return BookTop(name, None, None, mark=2000.0 if name == "ETH-PERPETUAL" else 0.05)

    async def order_margin(self, name, side, amount, price):
        self.asked.append((name, side, amount))
        return 0.00001 * amount if name == "ETH-PERPETUAL" else (0.05 if side == "buy" else 0.2) * amount

    async def simulate_margin(self, positions):
        self.simulated = positions
        return {"projected_initial_margin": 25.0}


def _margin_venue(monkeypatch, **kw) -> _MarginVenue:
    from plgo_options.execution import rails
    v = _MarginVenue(**kw)
    monkeypatch.setattr(rails, "venue", lambda mode: v)
    monkeypatch.setattr(rails, "PACE", 0.0)
    return v


def test_a_venue_batch_the_account_cannot_margin_is_not_created_at_all(tmp_path, monkeypatch):
    run = _db(tmp_path, "margin.db")

    async def listed(_):
        return True
    monkeypatch.setattr(routes, "_listed", listed)
    monkeypatch.setattr(routes, "testnet_configured", lambda: True)
    monkeypatch.setenv("EXEC_MAX_ORDER_CONTRACTS", "1000")
    monkeypatch.setenv("EXEC_MARGIN_USE", "0.9")
    req = Request({"type": "http", "session": {}, "headers": []})
    put = "ETH-25DEC26-2000-P"
    mk = lambda inst, side, qty, mode="testnet": routes.OrderCreate(instrument=inst, side=side, qty=qty, hours=6,  # noqa: E731
                                                                    mode=mode, confirmed=True)

    async def delta(instrument):
        return -0.1
    monkeypatch.setattr(routes, "_delta", delta)

    async def body():
        v = _margin_venue(monkeypatch, available=90.0)
        # sell 400 puts at 0.2 ETH each = 80 ETH, buy 100 calls at 0.05 = 5, the perp ~0.7: 85.7 > 90% of 90
        r = await routes.create_batch(routes.Batch(orders=[mk(put, "sell", 400), mk(NAME, "buy", 100),
                                                           mk("ETH-PERPETUAL", "buy", 34)]), req)
        assert r["created"] == [] and "not enough margin" in r["error"] and "85.7 ETH" in r["error"]
        assert ("ETH-PERPETUAL", "buy", 68000) in v.asked                       # the perp in USD, at the mark
        assert await store.list_orders() == []
        # the account holds 300 short calls: buying 100 back closes, free; 350 puts = 70 + 0.7 <= 90
        v = _margin_venue(monkeypatch, available=100.0, held={NAME: -300.0}, unlisted={"ETH-25DEC26-1670-P"})
        r = await routes.create_batch(routes.Batch(orders=[mk(put, "sell", 350), mk(NAME, "buy", 100),
                                                           mk("ETH-25DEC26-1670-P", "sell", 10),
                                                           mk("ETH-PERPETUAL", "buy", 34)]), req)
        assert len(r["created"]) == 3 and "error" not in r
        assert r["refused"] == [{"instrument": "ETH-25DEC26-1670-P", "reason": "ETH-25DEC26-1670-P is not listed on Deribit testnet"}]
        assert r["hedge"]["to"] == "buy 35"                           # the 10 short puts' +1 ETH no longer hedged
        assert (NAME, "buy", 100) not in v.asked
        # the open orders' remainders count too: 350 more puts no longer fit
        v = _margin_venue(monkeypatch, available=100.0)
        with pytest.raises(HTTPException, match="not enough margin.*3 open testnet order"):
            await routes.create(mk(put, "sell", 100), req)
        # paper is never checked
        assert (await routes.create(mk(put, "sell", 5000, mode="paper"), req))["order"]["mode"] == "paper"
        # portfolio margin: Deribit's simulation of the whole account, here 25 - 5 = 20 ETH
        v = _margin_venue(monkeypatch, available=30.0, model="cross_pm")
        r = await routes.create_batch(routes.Batch(orders=[mk(put, "buy", 10)]), req)
        assert len(r["created"]) == 1 and v.simulated[put] == -340    # the open orders in it too
    run(body)
