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


def test_legs_by_venue_and_okx_perp_hedged_on_deribit():
    from plgo_options.execution.from_optimizer import deribit_legs, exchange_legs
    trades = [
        {"counterparty": "Deribit", "opt": "C", "strike": 2400, "expiry": "2026-12-25", "qty": 100, "side": "Buy"},
        {"counterparty": "OKX", "opt": "C", "strike": 2400, "expiry": "2026-12-25", "qty": 60, "side": "Buy"},
        {"counterparty": "OKX", "opt": "P", "strike": 2000, "expiry": "2026-12-25", "qty": 40, "side": "Sell"},
        {"counterparty": "OKX", "opt": "F", "strike": 1443.58, "qty": 10, "side": "Sell"},
        {"counterparty": "Flowdesk", "opt": "C", "strike": 3000, "expiry": "2026-12-25", "qty": 5, "side": "Buy"},
    ]
    legs, skipped = exchange_legs(trades)
    assert [(x["venue"], x["instrument"], x["side"], x["qty"]) for x in legs] == [
        ("deribit", NAME, "buy", 100), ("okx", NAME, "buy", 60), ("okx", "ETH-25DEC26-2000-P", "sell", 40),
        ("deribit", "ETH-PERPETUAL", "sell", 10)]
    assert legs[-1]["kind"] == "perp" and legs[-1]["sources"][0].endswith("(hedged on Deribit)")
    assert [s["reason"] for s in skipped] == ["booked with Flowdesk, not Deribit or OKX"]
    only, sk = deribit_legs(trades)                              # the Block RFQ's view: Deribit alone, as before
    assert [x["instrument"] for x in only] == [NAME] and all("venue" not in x for x in only)
    assert sum("not Deribit" in s["reason"] for s in sk) == 4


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
        assert "OKX production is not enabled" in (await store.order_detail(live))["ticks"][-1]["detail"]
    run(body)


async def _room(mode, qty, price_usd, now):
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


def test_routes_check_okx_orders_and_leave_them_out_of_deribits_margin(tmp_path, monkeypatch):
    run = _db(tmp_path, "okx_routes.db")

    async def listed(_):
        return {NAME}
    monkeypatch.setattr(routes.okx_market, "listed", listed)

    def no_margin_check(mode):
        raise AssertionError("OKX orders do not go through Deribit's margin check")
    monkeypatch.setattr("plgo_options.execution.rails.venue", no_margin_check)
    req = Request({"type": "http", "headers": [], "session": {}})
    mk = lambda **kw: routes.OrderCreate(**({"instrument": NAME, "side": "buy", "qty": 10, "hours": 12,  # noqa: E731
                                             "venue": "okx", "mode": "testnet", "confirmed": True} | kw))

    async def body():
        monkeypatch.setattr(routes, "okx_demo_configured", lambda: False)
        with pytest.raises(HTTPException, match="no OKX demo key"):
            await routes.create(mk(), req)
        monkeypatch.setattr(routes, "okx_demo_configured", lambda: True)
        with pytest.raises(HTTPException, match="OKX production is not enabled"):
            await routes.create(mk(mode="live"), req)
        with pytest.raises(HTTPException, match="Block RFQ is Deribit's"):
            await routes.create(mk(leftover_rfq=True), req)
        with pytest.raises(HTTPException, match="not listed on OKX"):
            await routes.create(mk(instrument="ETH-25DEC26-2450-C"), req)
        with pytest.raises(HTTPException, match="perp hedge trades on Deribit"):
            await routes.create(mk(instrument="ETH-PERPETUAL"), req)
        made = await routes.create(mk(), req)
        assert made["order"]["venue"] == "okx" and made["order"]["mode"] == "testnet"
        paper = await routes.create(mk(mode="paper", confirmed=False), req)
        assert paper["order"]["venue"] == "okx"
        assert (await routes.status())["modes"]["okx_testnet"] is True
    run(body)


def test_connector_for_never_sends_okx_live():
    from plgo_options.execution.threshold import ThresholdOrder
    o = ThresholdOrder(1, NAME, "buy", 1, 0, NOW, NOW + H, 0.5, 0.7, 0.9, 1, mode="live", venue="okx")
    with pytest.raises(ConnectorError, match="OKX production"):
        bot.connector_for(o)
