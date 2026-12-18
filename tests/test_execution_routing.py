"""Routing (execution/bot.py): one leg worked on Deribit and OKX at once, taken on whichever is cheaper once
fees and the hedge on that venue's perp are counted, the two orders sharing the leg's quantity."""

from __future__ import annotations

import pytest
from starlette.requests import Request
from test_execution_bot import EXPIRY, H, NAME, NOW, _books, _db, _FakeVenue
from test_execution_okx import _okx_book, _room

from plgo_options.execution import bot, perp, store
from plgo_options.execution.threshold import ThresholdOrder
from plgo_options.web.routes import execution_bot as routes

OTHER = f"ETH-{EXPIRY}-2300-C"   # listed on Deribit, not on OKX in these tests


async def _off():
    return False


def _perp(mid: float) -> dict:
    return {"best_bid_price": mid - 0.05, "best_ask_price": mid + 0.05, "best_bid_amount": 1e6,
            "best_ask_amount": 1e6, "mark_price": mid, "index_price": mid}


def _perps(monkeypatch, dbt: float, okx: float):
    async def d():
        return _perp(dbt)

    async def o():
        return _perp(okx)
    monkeypatch.setattr(bot, "OKX_PERP_FN", o)
    return d


async def _pair(qty: float = 40, cap: float = 100) -> tuple[int, int]:
    dbt = await store.create_order(NAME, "buy", qty, NOW + 12 * H, 0.5, 0.7, 0.9, cap, now=NOW)
    okx = await store.create_order(NAME, "buy", qty, NOW + 12 * H, 0.5, 0.7, 0.9, cap, now=NOW, venue="okx")
    await store.route([dbt, okx])
    return dbt, okx


def test_the_cheaper_venue_takes_and_the_pair_shares_the_legs_quantity(tmp_path, monkeypatch):
    run = _db(tmp_path, "route.db")
    perp_fn = _perps(monkeypatch, 2300.0, 2300.0)   # no gap between the perps: no hedge correction

    async def books(expiries, instruments):
        return {EXPIRY: _books(-2.0)}                # Deribit: $1.58 a contract over the spline, fee in ($1.71 limit)

    async def okx_books(names):
        return {NAME: _okx_book(1.0)}               # OKX: $0.58, $1 under Deribit

    async def body():
        dbt, okx = await _pair()
        out = await bot.run_tick(NOW + 60, books, _off, perp_fn=perp_fn, okx_books_fn=okx_books)
        acts = {r["id"]: r for r in out["orders"]}
        assert acts[okx]["action"] == "take" and acts[okx]["qty"] == 12      # OKX's touch, all of it
        assert acts[dbt]["action"] == "wait"
        d = await store.order_detail(dbt)
        assert "routed to OKX" in d["ticks"][-1]["detail"]
        assert "routed here" in (await store.order_detail(okx))["ticks"][-1]["detail"]
        # OKX rests after its fill: Deribit works alone, on what the pair has left (40 - 12), not its own 40
        w = {o.id: o for o in await store.working_orders()}
        assert w[dbt].group_filled == 12 and w[dbt].remaining == 28
        out = await bot.run_tick(NOW + 70, books, _off, perp_fn=perp_fn, okx_books_fn=okx_books)
        r = next(x for x in out["orders"] if x["id"] == dbt)
        assert r["action"] == "take" and r["qty"] == 28
        rows = {x["id"]: x for x in await store.orders_by_id([dbt, okx])}
        assert rows[dbt]["status"] == rows[okx]["status"] == "filled"         # the leg is done on both venues
        assert rows[dbt]["filled"] + rows[okx]["filled"] == 40
    run(body)


def test_the_hedge_on_okxs_perp_counts_in_the_choice(tmp_path, monkeypatch):
    run = _db(tmp_path, "route_hedge.db")

    async def books(expiries, instruments):
        return {EXPIRY: _books(-2.0)}                # the first test's books: Deribit $1.58, OKX $0.58 ($1.71 limit)

    async def okx_books(names):
        return {NAME: _okx_book(1.0)}

    async def body():
        # OKX's perp $2.30 under Deribit's: buying the call there means selling its delta on OKX's perp $2.30
        # lower, $1.04 a contract worse at delta 0.45: OKX $1.62, still under the limit, Deribit now the cheaper
        perp_fn = _perps(monkeypatch, 2300.0, 2297.7)
        dbt, okx = await _pair()
        out = await bot.run_tick(NOW + 60, books, _off, perp_fn=perp_fn, okx_books_fn=okx_books)
        acts = {r["id"]: r["action"] for r in out["orders"]}
        assert acts == {dbt: "take", okx: "wait"}
        assert "routed to Deribit" in (await store.order_detail(okx))["ticks"][-1]["detail"]
    run(body)


def test_when_the_cheaper_venue_cannot_trade_the_other_takes_in_the_same_pass(tmp_path, monkeypatch):
    run = _db(tmp_path, "route_down.db")
    perp_fn = _perps(monkeypatch, 2300.0, 2300.0)
    okx, dbt_venue = _FakeVenue(), _FakeVenue()
    okx.ok = False                                   # OKX demo's connector down
    dbt_venue.fill = 30.0

    async def rate():
        return 0.0003
    okx.taker_rate = rate
    monkeypatch.setattr(bot, "okx_demo_connector", lambda: okx)
    monkeypatch.setitem(bot.CONNECTORS, "testnet", lambda: dbt_venue)
    monkeypatch.setattr("plgo_options.execution.rails.room", _room)

    async def books(expiries, instruments):
        return {EXPIRY: _books(-2.0)}

    async def okx_books(names):
        return {NAME: _okx_book(1.0)}               # OKX the cheaper, as in the first test

    async def body():
        dbt = await store.create_order(NAME, "buy", 40, NOW + 12 * H, 0.5, 0.7, 0.9, 100, mode="testnet", now=NOW)
        okx_id = await store.create_order(NAME, "buy", 40, NOW + 12 * H, 0.5, 0.7, 0.9, 100, mode="testnet",
                                          now=NOW, venue="okx")
        await store.route([dbt, okx_id])
        out = await bot.run_tick(NOW + 60, books, _off, perp_fn=perp_fn, okx_books_fn=okx_books)
        acts = {r["id"]: r["action"] for r in out["orders"]}
        assert acts == {okx_id: "connector_down", dbt: "take"} and okx.sent == [] and len(dbt_venue.sent) == 1
    run(body)


def test_without_a_perp_book_the_pair_compares_unhedged_and_says_so(tmp_path, monkeypatch):
    run = _db(tmp_path, "route_noperp.db")

    async def d():
        return _perp(2300.0)

    async def down():
        raise OSError("OKX unreachable")
    monkeypatch.setattr(bot, "OKX_PERP_FN", down)

    async def books(expiries, instruments):
        return {EXPIRY: _books(-2.0)}

    async def okx_books(names):
        return {NAME: _okx_book(1.0)}

    async def body():
        dbt, okx = await _pair()
        out = await bot.run_tick(NOW + 60, books, _off, perp_fn=d, okx_books_fn=okx_books)
        assert {r["id"]: r["action"] for r in out["orders"]} == {dbt: "wait", okx: "take"}
        assert "without the hedge correction: OKX's perp book is out" in \
            (await store.order_detail(okx))["ticks"][-1]["detail"]
    run(body)


def test_hedge_correction_signs():
    o = lambda side, venue="okx": ThresholdOrder(1, NAME, side, 10, 0, NOW, NOW + H, 0.5, 0.7, 0.9, 10,  # noqa: E731
                                                 venue=venue, route_group=1)
    mids = {"deribit": 2300.0, "okx": 2301.0}       # OKX's perp $1 over Deribit's
    put, call = {"delta": -0.6}, {"delta": 0.4}
    # buying a put: its hedge buys 0.6 perp, $1 dearer on OKX; selling it: sells 0.6 perp, $1 richer on OKX
    assert bot.hedge_adj_usd(o("buy"), put, mids) == pytest.approx(0.6)
    assert bot.hedge_adj_usd(o("sell"), put, mids) == pytest.approx(-0.6)
    assert bot.hedge_adj_usd(o("buy"), call, mids) == pytest.approx(-0.4)
    assert bot.hedge_adj_usd(o("buy", "deribit"), put, mids) == 0.0         # Deribit is the reference
    assert bot.hedge_adj_usd(o("buy"), put, {"deribit": 2300.0}) == 0.0     # OKX's perp book out: no correction


def test_each_venues_perp_hedges_that_venues_fills_of_the_routed_legs():
    rows = [{"id": 1, "qty": 40, "filled": 30, "venue": "deribit", "route_group": 1, "status": "working"},
            {"id": 2, "qty": 40, "filled": 10, "venue": "okx", "route_group": 1, "status": "filled"},
            {"id": 3, "qty": 60, "filled": 20, "venue": "deribit", "route_group": None, "status": "working"}]
    mk = lambda venue: ThresholdOrder(9, "ETH-PERPETUAL", "sell", 50, 0, NOW, NOW + H, 0, 0, 0, 50,  # noqa: E731
                                      venue=venue, hedge_of=(1, 2, 3))
    want, done, pace = perp.target(mk("deribit"), rows)
    assert want == pytest.approx(50 * (30 + 20) / 100) and not done and "Deribit's fills" in pace
    want, _, _ = perp.target(mk("okx"), rows)
    assert want == pytest.approx(50 * 10 / 100)     # the legs counted once: 40 + 60, not 40 + 40 + 60


def test_a_routed_batch_pairs_each_leg_both_venues_list_and_hedges_on_both_perps(tmp_path, monkeypatch):
    run = _db(tmp_path, "route_batch.db")

    async def listed(_):
        return {NAME}
    monkeypatch.setattr(routes.okx_market, "listed", listed)

    async def dlisted(name):
        return name in (NAME, OTHER)
    monkeypatch.setattr(routes, "_listed", dlisted)
    req = Request({"type": "http", "headers": [], "session": {}})
    mk = lambda inst, side, qty, venue="deribit": routes.OrderCreate(instrument=inst, side=side, qty=qty,  # noqa: E731
                                                                     hours=2, venue=venue)

    async def body():
        r = await routes.create_batch(routes.Batch(route=True, orders=[
            mk(NAME, "buy", 20.5, "okx"), mk(OTHER, "sell", 30), mk("ETH-PERPETUAL", "sell", 6, "okx"),
            mk("ETH-PERPETUAL", "sell", 3)]), req)
        assert r["refused"] == []
        assert [x["instrument"] for x in r["not_routed"]] == [OTHER] and "not listed on OKX" in r["not_routed"][0]["reason"]
        rows = {x["id"]: x for x in await store.list_orders()}
        (pair,) = r["routed"]
        assert [rows[i]["venue"] for i in pair] == ["deribit", "okx"]          # the Deribit order is the group
        assert {rows[i]["route_group"] for i in pair} == {pair[0]}
        assert all(rows[i]["qty"] == 20.5 for i in pair)                       # Deribit takes whole contracts of it
        options = [i for i in r["created"] if rows[i]["instrument"] != "ETH-PERPETUAL"]
        assert len(options) == 3 and rows[next(i for i in options if rows[i]["instrument"] == OTHER)]["route_group"] is None
        perps = sorted((rows[i]["venue"], rows[i]["side"], rows[i]["qty"], rows[i]["hedge_of"])
                       for i in r["created"] if rows[i]["instrument"] == "ETH-PERPETUAL")
        assert perps == [("deribit", "sell", 9, str(options)), ("okx", "sell", 9, str(options))]   # 6 + 3, on both
        # pausing or cancelling one order of the pair does the other too
        await routes.act(pair[1], "cancel")
        assert {x["status"] for x in await store.orders_by_id(pair)} == {"cancelled"}
    run(body)


def test_each_routed_fill_keeps_the_other_venues_price_and_the_summary_adds_them(tmp_path, monkeypatch):
    run = _db(tmp_path, "route_saving.db")

    async def books(expiries, instruments):
        return {EXPIRY: _books(-2.0)}                # Deribit $1.58 a contract, OKX $0.58 before the hedge

    async def okx_books(names):
        return {NAME: _okx_book(1.0)}

    async def body():
        perp_fn = _perps(monkeypatch, 2300.0, 2300.5)  # OKX's perp $0.50 over: buying on OKX hedges better there
        dbt, okx = await _pair()
        await bot.run_tick(NOW + 60, books, _off, perp_fn=perp_fn, okx_books_fn=okx_books)
        (f,) = (await store.order_detail(okx))["fills"]
        fill = await _fill_row(f["id"])
        assert fill["alt_venue"] == "deribit" and fill["alt_cost_usd"] == pytest.approx(1.58, abs=0.02)
        assert fill["adj_usd"] < 0                                              # -delta x $0.50
        s = await store.routing_summary()
        (leg,) = s["legs"]
        own = fill["cost_usd"] + fill["adj_usd"]
        assert leg["group"] == dbt and leg["filled"] == {"deribit": 0.0, "okx": 12.0} and leg["compared_qty"] == 12
        assert leg["saving_usd"] == pytest.approx(12 * (fill["alt_cost_usd"] - own), abs=0.01) and leg["saving_usd"] > 12
        t = s["total"]
        assert t["legs"] == 1 and t["saving_usd"] == leg["saving_usd"] and t["filled"]["okx"] == 12
        assert t["saving_pct"] == pytest.approx(100 * t["saving_usd"] / t["alt_cost_usd"], abs=0.1)
        assert (await store.routing_summary("testnet"))["total"]["legs"] == 0   # by mode: this one is paper
        assert (await routes.routing(None))["total"]["legs"] == 1
    run(body)


async def _fill_row(fid: int) -> dict:
    db = await store.get_db()
    cur = await db.execute("SELECT cost_usd, alt_venue, alt_cost_usd, adj_usd FROM exec_fills WHERE id = ?", (fid,))
    cost, venue, alt, adj = await cur.fetchone()
    return {"cost_usd": cost, "alt_venue": venue, "alt_cost_usd": alt, "adj_usd": adj}


def test_a_deribit_order_not_routed_keeps_okxs_price_at_each_fill(tmp_path, monkeypatch):
    run = _db(tmp_path, "shadow.db")

    async def books(expiries, instruments):
        return {EXPIRY: _books(-2.0)}                # Deribit $1.58 a contract, OKX $0.58: OKX $1 cheaper

    async def okx_books(names):
        return {NAME: _okx_book(1.0)}               # OKX lists NAME only, not OTHER

    async def body():
        perp_fn = _perps(monkeypatch, 2300.0, 2300.0)   # no perp gap: no hedge correction
        oid = await store.create_order(NAME, "buy", 40, NOW + 12 * H, 0.5, 0.7, 0.9, 100, now=NOW)
        other = await store.create_order(OTHER, "buy", 40, NOW + 12 * H, 0.5, 0.7, 0.9, 100, now=NOW)
        out = await bot.run_tick(NOW + 60, books, _off, perp_fn=perp_fn, okx_books_fn=okx_books)
        assert {r["id"]: r["action"] for r in out["orders"]}[oid] == "take"
        (f,) = (await store.order_detail(oid))["fills"]
        fill = await _fill_row(f["id"])
        assert fill["alt_venue"] == "okx" and fill["alt_cost_usd"] == pytest.approx(0.58, abs=0.02)
        assert fill["cost_usd"] == pytest.approx(1.58, abs=0.02) and fill["adj_usd"] == 0.0
        for g in (await store.order_detail(other))["fills"]:   # OKX does not list it: nothing to compare
            assert (await _fill_row(g["id"]))["alt_cost_usd"] is None
        assert (await store.routing_summary())["total"]["legs"] == 0           # not routed: kept apart
        s = await store.shadow_summary()
        (leg,) = s["legs"]
        assert leg["group"] == oid and leg["compared_qty"] == f["qty"]
        assert leg["okx_saving_usd"] == pytest.approx(f["qty"] * 1.0, abs=0.3) and leg["saving_usd"] < 0
        t = s["total"]
        assert t["okx_saving_usd"] == leg["okx_saving_usd"]
        assert t["okx_saving_pct"] == pytest.approx(100 * t["okx_saving_usd"] / t["cost_usd"], abs=0.1)
        assert (await routes.shadow(None))["total"]["legs"] == 1
    run(body)


def test_no_okx_price_without_both_perps_the_order_still_works(tmp_path, monkeypatch):
    run = _db(tmp_path, "shadow_noperp.db")

    async def books(expiries, instruments):
        return {EXPIRY: _books(-2.0)}

    async def okx_books(names):
        return {NAME: _okx_book(1.0)}

    async def gone():
        raise RuntimeError("OKX perp book out")

    async def body():
        perp_fn = _perps(monkeypatch, 2300.0, 2300.0)
        monkeypatch.setattr(bot, "OKX_PERP_FN", gone)
        oid = await store.create_order(NAME, "buy", 40, NOW + 12 * H, 0.5, 0.7, 0.9, 100, now=NOW)
        out = await bot.run_tick(NOW + 60, books, _off, perp_fn=perp_fn, okx_books_fn=okx_books)
        assert {r["id"]: r["action"] for r in out["orders"]}[oid] == "take"
        (f,) = (await store.order_detail(oid))["fills"]
        assert (await _fill_row(f["id"]))["alt_cost_usd"] is None              # no hedge correction: not compared
        assert (await store.shadow_summary())["total"]["legs"] == 0
    run(body)
