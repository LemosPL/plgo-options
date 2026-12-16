"""The execution bot's OKX venue: optimizer legs by venue, the review priced on OKX's book against
Deribit's spline, the bot taking OKX's touch through the OKX demo connector, and the routes' checks."""

from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException
from starlette.requests import Request
from test_execution_bot import EXPIRY, H, NAME, NOW, S, _books, _db, _FakeVenue

from plgo_options.execution import bot, store
from plgo_options.execution.deribit import ConnectorError
from plgo_options.web.routes import execution_bot as routes


def _okx_book(ask_shift: float) -> dict:
    """OKX's book for NAME as okx_market.books gives it: Deribit's quote with the ask moved by ask_shift USD."""
    d = next(b for b in _books() if b["instrument_name"] == NAME)
    ask = d["best_ask_price"] + (ask_shift - 4.0) / S      # _books quotes the ask $4 over fair
    return {"instrument_name": NAME, "bids": [[d["best_bid_price"], 15.0]], "asks": [[ask, 12.0], [ask + 0.001, 40.0]],
            "best_bid_price": d["best_bid_price"], "best_bid_amount": 15.0, "best_ask_price": ask,
            "best_ask_amount": 12.0, "mark_price": d["mark_price"], "timestamp": 0, "venue": "okx"}


async def _off():
    return False


def test_legs_by_venue_and_each_venues_perp_on_its_own_exchange():
    from plgo_options.execution.from_optimizer import deribit_legs, exchange_legs
    trades = [
        {"counterparty": "Deribit", "opt": "C", "strike": 2400, "expiry": "2026-12-25", "qty": 100, "side": "Buy"},
        {"counterparty": "OKX", "opt": "C", "strike": 2400, "expiry": "2026-12-25", "qty": 60, "side": "Buy"},
        {"counterparty": "OKX", "opt": "P", "strike": 2000, "expiry": "2026-12-25", "qty": 40, "side": "Sell"},
        {"counterparty": "OKX", "opt": "F", "strike": 1443.58, "qty": 10, "side": "Sell"},
        {"counterparty": "Deribit", "opt": "F", "strike": 1443.58, "qty": 4, "side": "Buy"},
        {"counterparty": "Flowdesk", "opt": "C", "strike": 3000, "expiry": "2026-12-25", "qty": 5, "side": "Buy"},
    ]
    legs, skipped = exchange_legs(trades)
    assert [(x["venue"], x["instrument"], x["side"], x["qty"]) for x in legs] == [
        ("deribit", NAME, "buy", 100), ("okx", NAME, "buy", 60), ("okx", "ETH-25DEC26-2000-P", "sell", 40),
        ("okx", "ETH-PERPETUAL", "sell", 10), ("deribit", "ETH-PERPETUAL", "buy", 4)]
    assert legs[-1]["kind"] == legs[-2]["kind"] == "perp"   # OKX's perp is OKX's ETH-USD-SWAP (okx.to_okx)
    assert [s["reason"] for s in skipped] == ["booked with Flowdesk, not Deribit or OKX"]
    only, sk = deribit_legs(trades)                              # the Block RFQ's view: Deribit alone, as before
    assert [x["instrument"] for x in only] == [NAME, "ETH-PERPETUAL"] and all("venue" not in x for x in only)
    assert sum("not Deribit" in s["reason"] for s in sk) == 4   # the OKX perp too: the Block RFQ is Deribit's


def test_review_prices_an_okx_leg_on_okx_book_against_deribits_spline(monkeypatch):
    from plgo_options.execution import from_optimizer
    monkeypatch.setattr(from_optimizer.time, "time", lambda: NOW)
    trades = [{"counterparty": "OKX", "opt": "C", "strike": 2400, "expiry": "2026-12-25", "qty": 40, "side": "Buy"},
              {"counterparty": "OKX", "opt": "C", "strike": 2450, "expiry": "2026-12-25", "qty": 5, "side": "Buy"}]

    async def deribit_listed(_):
        return set()                                              # OKX legs need no Deribit listing

    async def okx_listed(_):
        return {NAME}

    async def books(expiries, instruments):
        return {EXPIRY: _books(4.0)}                              # Deribit's ask: $4 over fair

    async def okx_books(names):
        assert names == [NAME]
        return {NAME: _okx_book(-3.0)}                            # OKX's: $3 under

    out = asyncio.run(from_optimizer.preview(trades, listed_fn=deribit_listed, books_fn=books,
                                             okx_listed_fn=okx_listed, okx_books_fn=okx_books))
    (leg,) = out["legs"]
    assert leg["venue"] == "okx" and leg["now_qty"] == 12                       # OKX's top level, in ETH
    assert leg["best_cost_usd"] < 0                                             # under the spline, fee included
    assert "not listed on OKX" in out["skipped"][0]["reason"]


def test_bot_takes_okx_touch_on_paper_while_deribit_would_wait(tmp_path):
    run = _db(tmp_path, "okx_paper.db")
    seen = []

    async def books(expiries, instruments):
        return {EXPIRY: _books(4.0)}

    async def okx_books(names):
        seen.append(names)
        return {NAME: _okx_book(-3.0)}

    async def body():
        dbt = await store.create_order(NAME, "buy", 50, NOW + 12 * H, 0.5, 0.7, 0.9, 25, now=NOW)
        okx = await store.create_order(NAME, "buy", 50, NOW + 12 * H, 0.5, 0.7, 0.9, 25, now=NOW, venue="okx")
        out = await bot.run_tick(NOW + 60, books, _off, okx_books_fn=okx_books)
        acts = {r["id"]: r["action"] for r in out["orders"]}
        assert acts == {dbt: "wait", okx: "take"} and seen == [[NAME]]
        d = await store.order_detail(okx)
        (f,) = d["fills"]
        assert f["qty"] == 12 and f["price_eth"] == pytest.approx(_okx_book(-3.0)["best_ask_price"])
        assert f["price_usd"] == pytest.approx(f["price_eth"] * S)              # Deribit's index prices it
        assert (await store.working_orders())[1].venue == "okx"
    run(body)


def test_bot_sends_okx_testnet_orders_to_okx_demo_and_refuses_okx_live(tmp_path, monkeypatch):
    run = _db(tmp_path, "okx_testnet.db")
    okx = _FakeVenue()
    okx.fill = 12.0

    async def taker_rate():
        return 0.0003
    okx.taker_rate = taker_rate
    monkeypatch.setattr(bot, "okx_demo_connector", lambda: okx)

    def deribit():
        raise AssertionError("an OKX order never goes to Deribit")
    monkeypatch.setitem(bot.CONNECTORS, "testnet", deribit)
    monkeypatch.setitem(bot.CONNECTORS, "live", deribit)

    async def books(expiries, instruments):
        return {EXPIRY: _books(4.0)}

    async def okx_books(names):
        return {NAME: _okx_book(-3.0)}

    async def body():
        oid = await store.create_order(NAME, "buy", 50, NOW + 12 * H, 0.5, 0.7, 0.9, 25, mode="testnet",
                                       now=NOW, venue="okx")
        out = await bot.run_tick(NOW + 60, books, _off, okx_books_fn=okx_books)
        assert out["orders"][0]["action"] == "take" and len(okx.sent) == 1
        assert okx.sent[0].instrument == NAME and okx.sent[0].qty == 12 and okx.sent[0].time_in_force == "IOC"
        assert (await store.order_detail(oid))["fills"][0]["mode"] == "testnet"
        await store.set_status(oid, "cancelled")
        live = await store.create_order(NAME, "buy", 50, NOW + 12 * H, 0.5, 0.7, 0.9, 25, mode="live",
                                        now=NOW, venue="okx")
        monkeypatch.setattr("plgo_options.execution.rails.room", _room)
        out = await bot.run_tick(NOW + 300, books, _off, okx_books_fn=okx_books)
        (r,) = out["orders"]
        assert r == {"id": live, "action": "connector_down"} and len(okx.sent) == 1
        assert "OKX production is off" in (await store.order_detail(live))["ticks"][-1]["detail"]
    run(body)


async def _room(mode, qty, price_usd, now, venue="deribit"):
    return qty, ""


def test_okx_book_missing_or_okx_down_leaves_deribit_orders_trading(tmp_path):
    run = _db(tmp_path, "okx_down.db")

    async def books(expiries, instruments):
        return {EXPIRY: _books(-3.0)}

    async def none(names):
        return {}

    async def down(names):
        raise ConnectionError("okx unreachable")

    async def body():
        okx = await store.create_order(NAME, "buy", 50, NOW + 12 * H, 0.5, 0.7, 0.9, 25, now=NOW, venue="okx")
        out = await bot.run_tick(NOW + 60, books, _off, okx_books_fn=none)
        assert out["orders"][0] == {"id": okx, "action": "no_book", "detail": f"{NAME}: no OKX order book"}
        dbt = await store.create_order(NAME, "buy", 50, NOW + 12 * H, 0.5, 0.7, 0.9, 25, now=NOW)
        out = await bot.run_tick(NOW + 120, books, _off, okx_books_fn=down)
        acts = {r["id"]: r["action"] for r in out["orders"]}
        assert acts == {okx: "no_book", dbt: "take"} and "okx unreachable" in out["okx_error"]
    run(body)


class _OkxMargin:
    """The OKX demo account as rails.margin_check reads it: 2 ETH available, a buy's margin its premium."""

    async def margin_state(self):
        return {"margin_model": "okx_futures", "available_funds": 2.0, "initial_margin": 0.0}

    async def positions(self):
        return []

    async def book(self, name):
        from plgo_options.execution.models import BookTop
        if name != NAME:
            raise ConnectorError(f"{name}: not listed on OKX")
        return BookTop(name, 0.029, 0.031, 10.0, 10.0, 0.03, NOW)

    async def order_margin(self, name, side, amount, price):
        return amount * price if side == "buy" else amount * 0.1


def test_routes_check_okx_orders_and_margin_them_on_the_okx_account(tmp_path, monkeypatch):
    run = _db(tmp_path, "okx_routes.db")

    async def listed(_):
        return {NAME}
    monkeypatch.setattr(routes.okx_market, "listed", listed)

    def no_margin_check(mode):
        raise AssertionError("OKX orders do not go through Deribit's margin check")
    monkeypatch.setattr("plgo_options.execution.rails.venue", no_margin_check)
    monkeypatch.setattr(routes, "okx_demo_connector", _OkxMargin)

    async def no_sleep(_):
        pass
    monkeypatch.setattr("plgo_options.execution.rails.SLEEP", no_sleep)
    req = Request({"type": "http", "headers": [], "session": {}})
    mk = lambda **kw: routes.OrderCreate(**({"instrument": NAME, "side": "buy", "qty": 10, "hours": 12,  # noqa: E731
                                             "venue": "okx", "mode": "testnet", "confirmed": True} | kw))

    async def body():
        monkeypatch.setattr(routes, "okx_demo_configured", lambda: False)
        with pytest.raises(HTTPException, match="no OKX demo key"):
            await routes.create(mk(), req)
        monkeypatch.setattr(routes, "okx_demo_configured", lambda: True)
        with pytest.raises(HTTPException, match="OKX production is off"):
            await routes.create(mk(mode="live"), req)
        with pytest.raises(HTTPException, match="Block RFQ is Deribit's"):
            await routes.create(mk(leftover_rfq=True), req)
        with pytest.raises(HTTPException, match="not listed on OKX"):
            await routes.create(mk(instrument="ETH-25DEC26-2450-C"), req)
        made = await routes.create(mk(), req)                       # 10 x 0.03 = 0.3 ETH of 1.8 usable
        assert made["order"]["venue"] == "okx" and made["order"]["mode"] == "testnet"
        with pytest.raises(HTTPException, match=r"not enough margin on OKX demo.*1 open testnet order"):
            await routes.create(mk(qty=55), req)                    # 1.65 + the open order's 0.3 > 1.8
        out = await routes.create_batch(routes.Batch(orders=[mk(qty=40)]), req)
        assert out.get("error") is None and len(out["created"]) == 1  # 1.2 + 0.3 fits
        paper = await routes.create(mk(mode="paper", confirmed=False, qty=1000), req)
        assert paper["order"]["venue"] == "okx"                     # paper: no margin check
        assert (await routes.status())["modes"]["okx_testnet"] is True
    run(body)


def test_okx_orders_cost_okx_fee_at_the_accounts_rate():
    from plgo_options.execution.threshold import ThresholdOrder, decide
    from plgo_options.execution.models import BookDepth
    from plgo_options.pricing.exchange_quotes import okx_option_fee_usd, option_fee_usd
    assert okx_option_fee_usd(3000, 100) == pytest.approx(0.9)               # 0.03% x S
    assert okx_option_fee_usd(3000, 4) == pytest.approx(0.5)                 # capped at 12.5% of the price
    assert okx_option_fee_usd(3000, 100, rate=0.0002) == pytest.approx(0.6)  # the account's rate
    assert option_fee_usd("okx", 3000, 100, 0.0005) == pytest.approx(1.5)
    assert option_fee_usd("deribit", 3000, 100, 0.0005) == pytest.approx(0.9)  # Deribit ignores an OKX rate
    fair = {"fair": 90.0, "vega": 5.0, "iv": 0.6, "inside": True}
    depth = BookDepth(NAME, [(0.029, 10.0)], [(0.03, 10.0)])
    mk = lambda venue: ThresholdOrder(1, NAME, "buy", 5, 0, NOW, NOW + H, 0.5, 0.7, 0.9, 5, venue=venue)  # noqa: E731
    base = decide(mk("deribit"), NOW, fair, 3000, depth).best_cost
    assert decide(mk("okx"), NOW, fair, 3000, depth).best_cost == pytest.approx(base)
    assert decide(mk("okx"), NOW, fair, 3000, depth, fee_rate=0.0005).best_cost == pytest.approx(base + 0.6)


def _okx_live_env(monkeypatch, *, on=True, demo=False, production=True, keys=True):
    from plgo_options import config
    from plgo_options.execution import okx
    monkeypatch.setenv("EXEC_BOT_OKX_LIVE", "1" if on else "0")
    monkeypatch.setattr(config, "OKX_DEMO", demo)
    monkeypatch.setattr(config, "OKX_CONNECTOR_PRODUCTION", production)
    monkeypatch.setattr(okx, "OKX_CONNECTOR_PRODUCTION", production)
    monkeypatch.setattr(okx, "okx_keys", lambda demo: ("k", "s", "p") if keys and not demo else ("", "", ""))
    monkeypatch.setattr(okx, "_live", None)


def test_okx_production_has_its_own_switch_and_never_falls_back_to_demo(monkeypatch):
    from plgo_options.execution import okx, rails
    from plgo_options.execution.threshold import ThresholdOrder
    o = ThresholdOrder(1, NAME, "buy", 1, 0, NOW, NOW + H, 0.5, 0.7, 0.9, 1, mode="live", venue="okx")
    monkeypatch.setenv("EXEC_BOT_LIVE", "1")                                # Deribit's switch does not open OKX
    _okx_live_env(monkeypatch, on=False)
    with pytest.raises(ConnectorError, match="OKX production is off.*EXEC_BOT_OKX_LIVE"):
        bot.connector_for(o)
    _okx_live_env(monkeypatch, demo=True)
    assert "OKX_DEMO=0" in rails.okx_live_blocker()
    _okx_live_env(monkeypatch, production=False)
    assert "OKX_CONNECTOR_PRODUCTION=1" in rails.okx_live_blocker()
    _okx_live_env(monkeypatch, keys=False)
    assert "no OKX production key" in rails.okx_live_blocker()
    assert rails.check_create("live", True, "okx") == rails.okx_live_blocker()
    _okx_live_env(monkeypatch)
    assert rails.okx_live_blocker() is None and rails.blocker("live", "okx") is None
    conn = bot.connector_for(o)
    assert conn is okx.live_connector() and conn.demo is False             # production, one per process
    assert "OKX production: confirm it first" in rails.check_create("live", False, "okx")
    assert "Deribit testnet: confirm it first" in rails.check_create("testnet", False)
    demo = ThresholdOrder(2, NAME, "buy", 1, 0, NOW, NOW + H, 0.5, 0.7, 0.9, 1, mode="testnet", venue="okx")
    monkeypatch.setattr(bot, "okx_demo_connector", lambda: "demo")
    assert bot.connector_for(demo) == "demo"                               # testnet stays on demo
    monkeypatch.setattr(okx, "_live", type("Demo", (), {"demo": True})())
    with pytest.raises(ConnectorError, match="on demo trading: refusing"):
        rails.okx_live_connector()


def test_each_venue_has_its_own_halt_rest_and_day_caps(tmp_path, monkeypatch):
    """A Deribit testnet halt leaves OKX demo trading; an OKX fill rests OKX's book, not Deribit's; each
    account's day counts its own fills."""
    from plgo_options.execution import rails
    run = _db(tmp_path, "okx_scopes.db")
    okx, drb = _FakeVenue(), _FakeVenue()
    okx.fill, drb.fill = 12.0, 10.0

    async def taker_rate():
        return 0.0003
    okx.taker_rate = taker_rate
    monkeypatch.setattr(bot, "okx_demo_connector", lambda: okx)
    monkeypatch.setitem(bot.CONNECTORS, "testnet", lambda: drb)

    async def books(expiries, instruments):
        return {EXPIRY: _books(-3.0)}                           # cheap on Deribit too: both take

    async def okx_books(names):
        return {NAME: _okx_book(-3.0)}

    async def body():
        o = await store.create_order(NAME, "buy", 50, NOW + 12 * H, 0.5, 0.7, 0.9, 25, mode="testnet",
                                     now=NOW, venue="okx")
        d = await store.create_order(NAME, "buy", 50, NOW + 12 * H, 0.5, 0.7, 0.9, 25, mode="testnet", now=NOW)
        await store.set_halt("testnet", "Deribit position off", NOW)
        out = await bot.run_tick(NOW + 60, books, _off, okx_books_fn=okx_books)
        acts = {r["id"]: r["action"] for r in out["orders"]}
        assert acts == {o: "take", d: "halted"} and len(okx.sent) == 1 and not drb.sent
        await store.clear_halt("testnet")
        out = await bot.run_tick(NOW + 90, books, _off, okx_books_fn=okx_books)
        acts = {r["id"]: r["action"] for r in out["orders"]}
        assert acts == {o: "cooldown", d: "take"}                # OKX's fill rests OKX's book only
        assert await store.day_totals("testnet", 0, "okx") == (12, pytest.approx(12 * _okx_book(-3.0)["best_ask_price"] * S, rel=0.05))
        assert (await store.day_totals("testnet", 0))[0] == 10   # Deribit's day: its own fill alone
        assert rails.scope("testnet", "okx") == "okx_testnet" and rails.split_scope("okx_testnet") == ("testnet", "okx")
        await store.set_halt("okx_testnet", "OKX position off", NOW)
        monkeypatch.setattr(routes.time, "time", lambda: NOW + 100)   # "today" is the fills' day
        st = await routes.status()
        assert set(st["halts"]) == {"okx_testnet"} and st["today"]["okx_testnet"]["contracts"] == 12
        assert (await routes.clear_halt("okx_testnet"))["halts"] == {}
    run(body)


def test_okx_sizes_in_tenths_of_an_eth(tmp_path, monkeypatch):
    """An OKX contract is 0.1 ETH: legs, takes, caps and orders go in 0.1 ETH steps there, whole ETH on Deribit."""
    from plgo_options.execution import rails
    from plgo_options.execution.from_optimizer import exchange_legs
    from plgo_options.execution.models import BookDepth
    from plgo_options.execution.threshold import ThresholdOrder, decide
    trades = [
        {"counterparty": "OKX", "opt": "C", "strike": 2400, "expiry": "2026-12-25", "qty": 12.34, "side": "Buy"},
        {"counterparty": "OKX", "opt": "P", "strike": 2000, "expiry": "2026-12-25", "qty": 0.04, "side": "Sell"},
        {"counterparty": "Deribit", "opt": "C", "strike": 2400, "expiry": "2026-12-25", "qty": 12.34, "side": "Buy"},
    ]
    legs, skipped = exchange_legs(trades)
    assert [(x["venue"], x["qty"]) for x in legs] == [("okx", 12.3), ("deribit", 12)]
    assert isinstance(legs[1]["qty"], int)                       # the Block RFQ's ratios take ints
    assert [s["reason"] for s in skipped] == ["nets to 0.04, under 1 contract (0.1 ETH on OKX)"]

    fair = {"fair": 90.0, "vega": 5.0, "iv": 0.6, "inside": True}
    mk = lambda venue, qty: ThresholdOrder(1, NAME, "buy", qty, 0, NOW, NOW + H, 0.5, 0.7, 0.9, 25, venue=venue)  # noqa: E731
    deep = BookDepth(NAME, [(0.029, 10.0)], [(0.03, 10.0)])
    assert decide(mk("okx", 0.35), NOW, fair, 3000, deep).qty == pytest.approx(0.3)
    d = decide(mk("deribit", 0.35), NOW, fair, 3000, deep)
    assert d.action == "wait" and "under one contract (1 ETH)" in d.detail
    thin = BookDepth(NAME, [(0.029, 10.0)], [(0.03, 0.25)])
    assert decide(mk("okx", 5), NOW, fair, 3000, thin).qty == pytest.approx(0.2)

    monkeypatch.setenv("EXEC_MAX_TAKE_CONTRACTS", "7.77")
    monkeypatch.setenv("EXEC_MAX_DAY_CONTRACTS", "1000")
    monkeypatch.setenv("EXEC_MAX_DAY_PREMIUM_USD", "1000000")
    assert rails.take_size("testnet", 9, 0.1)[0] == pytest.approx(7.7)
    assert rails.take_size("testnet", 9)[0] == 7

    async def used(mode, since, venue="deribit"):
        return 1000 - 2.37, 0.0                                  # 2.37 contracts left of the day's 1,000
    monkeypatch.setattr(rails.store, "day_totals", used)
    assert asyncio.run(rails.room("testnet", 5, 100, NOW, "okx"))[0] == pytest.approx(2.3)
    assert asyncio.run(rails.room("testnet", 5, 100, NOW))[0] == 2


def test_okx_orders_take_tenths_of_an_eth_on_the_page_and_in_the_bot(tmp_path, monkeypatch):
    run = _db(tmp_path, "okx_tenths.db")

    async def listed(_):
        return {NAME}
    monkeypatch.setattr(routes.okx_market, "listed", listed)
    req = Request({"type": "http", "headers": [], "session": {}})
    mk = lambda **kw: routes.OrderCreate(**({"instrument": NAME, "side": "buy", "qty": 2.5, "hours": 12,  # noqa: E731
                                             "venue": "okx"} | kw))

    async def books(expiries, instruments):
        return {EXPIRY: _books(4.0)}

    async def okx_books(names):
        return {NAME: _okx_book(-3.0)}

    async def body():
        with pytest.raises(HTTPException, match=r"whole number of contracts: 0.1 ETH on OKX"):
            await routes.create(mk(qty=2.55), req)
        with pytest.raises(HTTPException, match=r"whole number of contracts: 1 ETH on Deribit"):
            await routes.create(mk(venue="deribit"), req)
        oid = (await routes.create(mk(), req))["order"]["id"]
        out = await bot.run_tick(NOW + 60, books, _off, okx_books_fn=okx_books)
        assert out["orders"] == [{"id": oid, "action": "take", "qty": 2.5, "cost": pytest.approx(out["orders"][0]["cost"])}]
        d = await store.order_detail(oid)
        assert [f["qty"] for f in d["fills"]] == [2.5] and d["order"]["status"] == "filled"
    run(body)


OKX_PERP = {"best_bid_price": 2299.9, "best_ask_price": 2300.1, "best_bid_amount": 1e6, "best_ask_amount": 1e6,
            "mark_price": 2300.0, "index_price": 2290.0, "venue": "okx"}


def test_a_batch_hedges_each_venues_options_on_that_venues_perp(tmp_path, monkeypatch):
    run = _db(tmp_path, "okx_perp_batch.db")

    async def listed(_):
        return {NAME}
    monkeypatch.setattr(routes.okx_market, "listed", listed)

    async def dlisted(name):
        return name == NAME
    monkeypatch.setattr(routes, "_listed", dlisted)
    req = Request({"type": "http", "headers": [], "session": {}})
    mk = lambda inst, side, qty, venue: routes.OrderCreate(instrument=inst, side=side, qty=qty, hours=2,  # noqa: E731
                                                           venue=venue)

    async def body():
        r = await routes.create_batch(routes.Batch(orders=[
            mk("ETH-PERPETUAL", "sell", 6, "okx"), mk(NAME, "buy", 20, "okx"),
            mk("ETH-PERPETUAL", "sell", 9, "deribit"), mk(NAME, "buy", 30, "deribit")]), req)
        assert r["refused"] == [] and len(r["created"]) == 4
        rows = {x["id"]: x for x in await store.list_orders()}
        opt = {rows[i]["venue"]: i for i in r["created"] if rows[i]["instrument"] == NAME}
        for i in r["created"]:
            if rows[i]["instrument"] == "ETH-PERPETUAL":   # each perp keeps pace with its own venue's options
                assert rows[i]["hedge_of"] == f"[{opt[rows[i]['venue']]}]"
        assert sorted((rows[i]["venue"], rows[i]["qty"]) for i in r["created"] if rows[i]["instrument"] == "ETH-PERPETUAL") \
            == [("deribit", 9), ("okx", 6)]
    run(body)


def test_an_okx_perp_hedge_trades_okx_swap_in_tens_of_usd_on_okx_demo(tmp_path, monkeypatch):
    run = _db(tmp_path, "okx_perp.db")
    okx = _FakeVenue()
    okx.fill = 23000.0                                                 # USD, as the connector sizes the perp
    monkeypatch.setattr(bot, "okx_demo_connector", lambda: okx)

    def deribit():
        raise AssertionError("an OKX perp never goes to Deribit")
    monkeypatch.setitem(bot.CONNECTORS, "testnet", deribit)
    seen = []

    async def okx_perp():
        seen.append("okx")
        return OKX_PERP
    monkeypatch.setattr(bot, "OKX_PERP_FN", okx_perp)

    async def deribit_perp():
        raise AssertionError("an OKX perp is priced off OKX's book")

    async def books(expiries, instruments):
        raise AssertionError("no option to price")

    from plgo_options.execution.models import Position

    async def positions():
        return [Position("ETH-PERPETUAL", okx.pos, 0.0)] if okx.pos else []
    okx.positions = positions
    orig = okx.submit

    async def submit(intent):
        st = await orig(intent)
        st.fills = [type(x)(**{**x.__dict__, "price": 2300.1}) for x in st.fills]
        return st
    okx.submit = submit

    async def body():
        oid = await store.create_order("ETH-PERPETUAL", "buy", 10.004, NOW + 2 * H, 0, 0, 0, 10.004, mode="testnet",
                                       now=NOW, hedge_of=[], venue="okx")
        out = await bot.run_tick(NOW + 60, books, _off, deribit_perp)
        assert out["orders"][0]["action"] == "take" and seen == ["okx"]
        (i,) = okx.sent
        assert i.instrument == "ETH-PERPETUAL" and i.qty == 23000      # 10.004 ETH x $2,300 = $23,009: whole tens
        o = await store.get_order(oid)
        assert o["filled"] == pytest.approx(23000 / 2300.1)
        okx.hide = True                                                # a fill the OKX account never shows
        await store.set_status(oid, "working")
        oid2 = await store.create_order("ETH-PERPETUAL", "buy", 5, NOW + 2 * H, 0, 0, 0, 5, mode="testnet",
                                        now=NOW, hedge_of=[], venue="okx")
        await bot.run_tick(NOW + 120, books, _off, deribit_perp)
        halts = await store.halts()
        assert "okx_testnet" in halts and "testnet" not in halts       # OKX's account halts, Deribit's trades on
        assert oid2
    run(body)


def test_okx_live_orders_create_on_the_okx_production_account_once_switched_on(tmp_path, monkeypatch):
    from plgo_options.execution import rails
    run = _db(tmp_path, "okx_live.db")

    async def listed(_):
        return {NAME}
    monkeypatch.setattr(routes.okx_market, "listed", listed)
    monkeypatch.setenv("EXEC_BOT_LIVE", "0")                                # Deribit production stays off

    async def no_sleep(_):
        pass
    monkeypatch.setattr(rails, "SLEEP", no_sleep)
    req = Request({"type": "http", "headers": [], "session": {}})
    mk = lambda **kw: routes.OrderCreate(**({"instrument": NAME, "side": "buy", "qty": 10, "hours": 12,  # noqa: E731
                                             "venue": "okx", "mode": "live"} | kw))

    def demo():
        raise AssertionError("a live OKX batch is margined on the production account, not demo")
    monkeypatch.setattr(routes, "okx_demo_connector", demo)

    async def body():
        _okx_live_env(monkeypatch, on=False)
        with pytest.raises(HTTPException, match="OKX production is off"):
            await routes.create(mk(confirmed=True), req)
        assert (await routes.status())["modes"]["okx_live"] is False
        _okx_live_env(monkeypatch)
        monkeypatch.setattr(rails, "okx_live_connector", _OkxMargin)
        with pytest.raises(HTTPException, match="OKX production: confirm it first"):
            await routes.create(mk(), req)
        with pytest.raises(HTTPException, match="production is off: Lucas sets EXEC_BOT_LIVE"):
            await routes.create(mk(venue="deribit", confirmed=True), req)   # OKX's switch does not open Deribit
        made = await routes.create(mk(confirmed=True), req)
        assert made["order"]["venue"] == "okx" and made["order"]["mode"] == "live"
        with pytest.raises(HTTPException, match=r"not enough margin on OKX production"):
            await routes.create(mk(qty=60, confirmed=True), req)
        st = await routes.status()
        assert st["modes"]["okx_live"] is True and "okx_live" in st["today"]
        await store.set_halt("okx_live", "test", NOW)
        assert "okx_live" not in (await routes.clear_halt("okx_live"))["halts"]
    run(body)


def _routed_preview(monkeypatch, okx_shift: float, okx_perp_mid: float, okx_lists=True):
    from plgo_options.execution import from_optimizer
    monkeypatch.setattr(from_optimizer.time, "time", lambda: NOW)
    trades = [{"counterparty": "Deribit", "opt": "C", "strike": 2400, "expiry": "2026-12-25", "qty": 40, "side": "Buy"}]

    async def listed(_):
        return {NAME}

    async def okx_listed(_):
        return {NAME} if okx_lists else set()

    async def books(expiries, instruments):
        return {EXPIRY: _books(4.0)}                              # Deribit's ask: $4 over fair

    async def okx_books(names):
        return {NAME: _okx_book(okx_shift)}

    def perp_book(mid):
        async def f():
            return {"best_bid_price": mid - 0.25, "best_ask_price": mid + 0.25}
        return f

    return asyncio.run(from_optimizer.preview(trades, listed_fn=listed, books_fn=books, okx_listed_fn=okx_listed,
                                              okx_books_fn=okx_books, perp_fn=perp_book(2300.0),
                                              okx_perp_fn=perp_book(okx_perp_mid), route=True))


def test_routed_review_prices_each_leg_on_both_exchanges_with_the_hedge(monkeypatch):
    out = _routed_preview(monkeypatch, okx_shift=-3.0, okx_perp_mid=2300.0)    # perps level: no correction
    (leg,) = out["legs"]
    r = leg["route"]
    assert leg["venue"] == "deribit" and r["deribit"] == leg["best_cost_usd"]
    assert r["okx_hedge_adj_usd"] == 0 and r["cheaper"] == "okx"
    assert r["saving_usd"] == pytest.approx(40 * (r["deribit"] - r["okx"]), abs=0.01) and r["saving_usd"] > 0
    assert out["routing"] == {"to": {"deribit": 0, "okx": 1}, "compared": 1, "one_venue": 0,
                              "saving_usd": r["saving_usd"], "perp_gap_usd": 0.0}


def test_routed_review_the_hedge_can_send_a_leg_back_to_deribit(monkeypatch):
    raw = _routed_preview(monkeypatch, okx_shift=7.0, okx_perp_mid=2300.0)["legs"][0]["route"]
    assert raw["cheaper"] == "okx" and 0 < raw["deribit"] - raw["okx"] < 2   # OKX $1 cheaper at the touch
    out = _routed_preview(monkeypatch, okx_shift=7.0, okx_perp_mid=2290.0)    # OKX's perp $10 lower
    leg = out["legs"][0]
    r = leg["route"]
    assert r["okx_hedge_adj_usd"] == pytest.approx(10 * leg["delta"], abs=0.01)  # a call bought, its hedge sold lower
    assert r["cheaper"] == "deribit" and r["saving_usd"] == 0
    assert out["routing"]["perp_gap_usd"] == -10.0


def test_routed_review_a_leg_okx_does_not_list_stays_on_deribit(monkeypatch):
    out = _routed_preview(monkeypatch, okx_shift=-3.0, okx_perp_mid=2300.0, okx_lists=False)
    r = out["legs"][0]["route"]
    assert r["cheaper"] == "deribit" and r["only"] and "not listed on OKX" in r["note"]
    assert out["routing"]["one_venue"] == 1 and out["routing"]["compared"] == 0


def test_deribits_perp_book_is_retried_after_a_rate_limit(monkeypatch):
    import httpx

    from plgo_options.execution import perp
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if len(calls) < 3:
            return httpx.Response(429, json={"error": "too many requests"})
        return httpx.Response(200, json={"result": {"best_bid_price": 2300.0, "best_ask_price": 2300.5}})

    real = httpx.AsyncClient
    monkeypatch.setattr(perp.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(perp, "RATE_LIMIT_WAITS", (0.0, 0.0))
    assert asyncio.run(perp.production_book())["best_ask_price"] == 2300.5 and len(calls) == 3
    calls.clear()
    monkeypatch.setattr(perp, "RATE_LIMIT_WAITS", (0.0,))
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(perp.production_book())                     # still limited after its retries: the caller decides
