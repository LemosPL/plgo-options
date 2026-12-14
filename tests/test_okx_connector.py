"""OKXConnector against a simulated OKX, no network.

``FakeOKX`` answers REST v5 through an httpx mock transport. It checks each
private request's signature and keeps the behaviours that matter: sizes in 0.1
ETH contracts, order rejections as code "1" with the reason in ``sCode``, fees
negative when charged, a duplicate clOrdId refused only while the first order
is live, and an ``expTime`` past which an order is not taken.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import math
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from plgo_options.execution.deribit import ConnectorError
from plgo_options.execution.models import OrderIntent, OrderStatus
from plgo_options.execution.okx import OKXConnector, client_order_id, from_okx, to_okx

NAME = "ETH-25DEC26-1600-C"
INST = "ETH-USD-261225-1600-C"
KEY, SECRET, PASS = "k", "s3cret", "pp"
META = {"instId": INST, "ctVal": "1", "ctMult": "0.1", "lotSz": "1", "minSz": "1", "tickSz": "0.0001"}
SWAP = "ETH-USD-SWAP"   # OKX's coin-margined perp, as public/instruments gives it (checked 14 Dec 2026)
SWAP_META = {"instId": SWAP, "instType": "SWAP", "ctVal": "10", "ctMult": "1", "ctValCcy": "USD", "lotSz": "1",
             "minSz": "1", "tickSz": "0.01"}


class FakeOKX:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0
        self.bid, self.ask = (0.0260, 500.0), (0.0265, 200.0)  # px ETH, size contracts
        self.orders: list[dict] = []
        self.fills: list[dict] = []
        self.calls: list[tuple[str, str, dict]] = []
        self.perm = "read_only,trade"
        self.fail_next: dict[str, Exception | tuple[str, str]] = {}  # "METHOD path" -> failure
        self.lose_response_of: set[str] = set()  # the order lands, the answer doesn't arrive
        self.drop_order = False  # with lose_response_of: the order never landed
        self.rest = False  # limit orders don't cross: they rest
        self.acct_lv = "2"
        self.max_sell = "100"  # contracts
        self.pos = "-25"  # contracts held in INST
        self.swap_pos: str | None = None  # contracts of 10 USD held in the perp
        self.pos_mode = "net_mode"

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds

    # -- transport --------------------------------------------------------------

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = urlsplit(str(request.url))
        path, params = url.path, dict(parse_qsl(url.query))
        body = json.loads(request.content) if request.content else {}
        self.calls.append((request.method, path, params | body))
        assert request.headers.get("x-simulated-trading") == "1"
        if "/public/" not in path and "/market/" not in path:
            self._check_sign(request, path + (f"?{url.query}" if url.query else ""))

        key = f"{request.method} {path}"
        failure = self.fail_next.pop(key, None)
        if isinstance(failure, Exception):
            raise failure
        if failure:
            return self._ok(failure[0], [], failure[1])
        response = getattr(self, path.replace("/api/v5/", "").replace("/", "_").replace("-", "_"))(
            request, params, body)
        if key in self.lose_response_of:
            self.lose_response_of.remove(key)
            raise httpx.ReadTimeout("response lost", request=request)
        return response

    def _check_sign(self, request: httpx.Request, request_path: str) -> None:
        h = request.headers
        assert h["OK-ACCESS-KEY"] == KEY and h["OK-ACCESS-PASSPHRASE"] == PASS
        pre = h["OK-ACCESS-TIMESTAMP"] + request.method + request_path + request.content.decode()
        want = base64.b64encode(hmac.new(SECRET.encode(), pre.encode(), hashlib.sha256).digest()).decode()
        assert h["OK-ACCESS-SIGN"] == want

    @staticmethod
    def _ok(code: str, data: list, msg: str = "") -> httpx.Response:
        return httpx.Response(200 if code == "0" else 400, json={"code": code, "msg": msg, "data": data})

    # -- public -------------------------------------------------------------------

    def public_time(self, *_):
        return self._ok("0", [{"ts": str(int(self.now * 1000))}])

    def public_instruments(self, _r, params, _b):
        if params["instId"] == SWAP:
            assert params["instType"] == "SWAP" and params["instFamily"] == "ETH-USD"
            return self._ok("0", [SWAP_META])
        if params["instId"] != INST:
            return self._ok("51001", [], "Instrument ID doesn't exist.")
        return self._ok("0", [META])

    def market_books(self, *_):
        return self._ok("0", [{"bids": [[str(self.bid[0]), str(self.bid[1]), "0", "3"]],
                               "asks": [[str(self.ask[0]), str(self.ask[1]), "0", "2"]],
                               "ts": str(int(self.now * 1000))}])

    def public_mark_price(self, *_):
        return self._ok("0", [{"instId": INST, "markPx": "0.0262"}])

    # -- private ------------------------------------------------------------------

    def account_config(self, *_):
        return self._ok("0", [{"perm": self.perm, "acctLv": self.acct_lv, "posMode": self.pos_mode}])

    def account_balance(self, *_):
        if self.acct_lv != "2":   # multi-currency / portfolio margin: margins at account level, USD
            return self._ok("0", [{"totalEq": "5200", "adjEq": "5000", "imr": "1000", "mmr": "700", "details": [
                {"ccy": "ETH", "eq": "2", "imr": "", "mmr": "", "availEq": ""}]}])
        return self._ok("0", [{"totalEq": "5000", "imr": "", "mmr": "", "details": [
            {"ccy": "ETH", "eq": "3.5", "imr": "0.4", "mmr": "0.3", "availEq": "3.1"}]}])

    def account_positions(self, _r, params, _b):
        if params.get("instType") == "SWAP":   # OKX's perp, in 10 USD contracts; another swap is left out
            return self._ok("0", [{"instId": "ETH-USD-SWAP", "pos": self.swap_pos, "avgPx": "2300"},
                                  {"instId": "ETH-USDT-SWAP", "pos": "7", "avgPx": "2300"}] if self.swap_pos else [])
        return self._ok("0", [{"instId": INST, "pos": self.pos, "avgPx": "0.03", "deltaBS": "-0.8"},
                              {"instId": INST, "pos": "0", "avgPx": "", "deltaBS": ""}])

    def account_trade_fee(self, _r, params, _b):
        assert params == {"instType": "OPTION", "instFamily": "ETH-USD"}
        return self._ok("0", [{"instType": "OPTION", "level": "Lv1", "taker": "", "maker": "",
                               "feeGroup": [{"taker": "-0.0003", "maker": "-0.0002", "groupId": "1"}]}])

    def account_max_size(self, _r, params, _b):
        assert params["instId"] in (INST, SWAP) and params["tdMode"] == "cross" and float(params["px"]) > 0
        if params["instId"] == SWAP:   # contracts of 10 USD
            return self._ok("0", [{"instId": SWAP, "ccy": "ETH", "maxBuy": "3100", "maxSell": "1000"}])
        return self._ok("0", [{"instId": INST, "ccy": "ETH", "maxBuy": "500", "maxSell": self.max_sell}])

    def account_position_builder(self, _r, _p, body):
        assert body["acctLv"] == "4" and body["inclRealPosAndEq"] is True
        assert body["simPos"] == [{"instId": INST, "pos": "-20", "avgPx": "0.0262"}]
        return self._ok("0", [{"eq": "5000", "totalImr": "1500", "totalMmr": "1000"}])

    def market_index_tickers(self, _r, params, _b):
        assert params == {"instId": "ETH-USD"}
        return self._ok("0", [{"instId": "ETH-USD", "idxPx": "2500"}])

    def trade_order(self, request, params, body):
        if request.method == "POST":
            return self._place(request, body)
        for o in self.orders:
            if o["instId"] == params["instId"] and (o["ordId"] == params.get("ordId")
                                                    or o["clOrdId"] == params.get("clOrdId")):
                return self._ok("0", [o])
        return self._ok("51603", [], "Order does not exist")

    def _place(self, request, body):
        if int(request.headers["expTime"]) < self.now * 1000:
            return self._ok("1", [{"sCode": "50102", "sMsg": "expired", "ordId": ""}])
        if any(o["clOrdId"] == body["clOrdId"] and o["state"] == "live" for o in self.orders):
            return self._ok("1", [{"sCode": "51016", "sMsg": "Duplicated clOrdId", "ordId": ""}])
        if float(body["sz"]) > 1000:
            return self._ok("1", [{"sCode": "51008", "sMsg": "Insufficient margin", "ordId": ""}])
        ord_id = str(700 + len(self.orders))
        o = {"instId": body["instId"], "ordId": ord_id, "clOrdId": body["clOrdId"], "side": body["side"],
             "ordType": body["ordType"], "px": body["px"], "sz": body["sz"], "accFillSz": "0",
             "state": "live", "reduceOnly": str(body.get("reduceOnly", False)).lower()}
        if self.drop_order:
            self.drop_order = False
        else:
            self.orders.append(o)
            self._match(o)
        return self._ok("0", [{"ordId": ord_id, "clOrdId": body["clOrdId"], "sCode": "0", "sMsg": ""}])

    def _match(self, o: dict) -> None:
        px, sz = float(o["px"]), float(o["sz"])
        touch, avail = self.ask if o["side"] == "buy" else self.bid
        crosses = px >= touch if o["side"] == "buy" else px <= touch
        if crosses and not self.rest and o["ordType"] != "post_only":
            qty = min(sz, avail)
            o["accFillSz"] = str(qty)
            self.fills.append({"tradeId": f"t{len(self.fills)}", "billId": f"b{len(self.fills)}",
                               "ordId": o["ordId"], "fillPx": str(touch), "fillSz": str(qty),
                               "fee": str(-0.0003 * qty * 0.1), "execType": "T",
                               "ts": str(int(self.now * 1000))})
        filled = float(o["accFillSz"])
        if filled >= sz:
            o["state"] = "filled"
        elif o["ordType"] in ("ioc", "fok") or (o["ordType"] == "post_only" and crosses):
            o["state"] = "canceled"
        elif filled:
            o["state"] = "partially_filled"

    def trade_cancel_order(self, _r, _p, body):
        for o in self.orders:
            if o["ordId"] == body["ordId"]:
                if o["state"] not in ("live", "partially_filled"):
                    return self._ok("1", [{"sCode": "51402", "sMsg": "Order completed"}])
                o["state"] = "canceled"
                return self._ok("0", [{"ordId": o["ordId"], "sCode": "0"}])
        return self._ok("1", [{"sCode": "51400", "sMsg": "Cancellation failed"}])

    def trade_fills(self, _r, params, _b):
        return self._ok("0", [f for f in self.fills if f["ordId"] == params["ordId"]])

    trade_fills_history = trade_fills


@pytest.fixture
def fake() -> FakeOKX:
    return FakeOKX()


def connector(fake: FakeOKX, **kw) -> OKXConnector:
    return OKXConnector(KEY, SECRET, PASS, demo=True, base_url="https://okx.test",
                        transport=httpx.MockTransport(fake.handler),
                        clock=fake.clock, sleep=fake.sleep, **kw)


def intent(iid="i1", **kw) -> OrderIntent:
    args = dict(intent_id=iid, proposal_id="p", instrument=NAME, side="buy", qty=2.0,
                limit_price=0.0265, time_in_force="IOC") | kw
    return OrderIntent(**args)


def placements(fake: FakeOKX) -> list[dict]:
    return [p for m, path, p in fake.calls if m == "POST" and path == "/api/v5/trade/order"]


def test_names_round_trip():
    assert to_okx(NAME) == INST and from_okx(INST) == NAME
    assert to_okx("ETH-5JAN27-1600-P") == "ETH-USD-270105-1600-P"
    assert from_okx("ETH-USD-270105-1600-P") == "ETH-5JAN27-1600-P"
    assert to_okx("ETH-PERPETUAL") == "ETH-USD-SWAP" and from_okx("ETH-USD-SWAP") == "ETH-PERPETUAL"
    with pytest.raises(ConnectorError):
        to_okx("ETH-25DEC26-FUT")


def test_client_order_id_fits_okx():
    assert client_order_id("thr12abc") == "thr12abc"
    long = client_order_id("req-1234-step-7")
    assert len(long) == 32 and long.isalnum() and long == client_order_id("req-1234-step-7")


@pytest.mark.asyncio
async def test_ioc_buy_fills_in_eth_units(fake):
    async with connector(fake) as c:
        state = await c.submit(intent())
    sent = placements(fake)[0]
    assert sent["sz"] == "20" and sent["px"] == "0.0265" and sent["ordType"] == "ioc"
    assert sent["tdMode"] == "cross" and sent["clOrdId"] == "i1"
    assert state.status is OrderStatus.FILLED and state.order_id == f"{INST}:700"
    assert state.filled_qty == pytest.approx(2.0) and state.avg_price == pytest.approx(0.0265)
    assert state.fees == pytest.approx(0.0003 * 2.0)  # OKX's negative fee is a cost we paid


@pytest.mark.asyncio
async def test_resend_is_idempotent_also_across_restarts(fake):
    async with connector(fake) as c:
        first = await c.submit(intent())
        again = await c.submit(intent())
    async with connector(fake) as c2:  # a fresh process finds it by clOrdId
        after_restart = await c2.submit(intent())
    assert len(placements(fake)) == 1
    assert first.order_id == again.order_id == after_restart.order_id
    assert after_restart.filled_qty == pytest.approx(2.0)


@pytest.mark.asyncio
async def test_lost_answer_is_resolved_by_lookup_not_resend(fake):
    fake.lose_response_of.add("POST /api/v5/trade/order")
    async with connector(fake) as c:
        state = await c.submit(intent())
    assert len(placements(fake)) == 1 and state.status is OrderStatus.FILLED


@pytest.mark.asyncio
async def test_lost_order_raises_and_is_not_resent(fake):
    fake.lose_response_of.add("POST /api/v5/trade/order")
    fake.drop_order = True
    async with connector(fake) as c:
        with pytest.raises(ConnectorError, match="no order landed"):
            await c.submit(intent())
        assert len(placements(fake)) == 1
        assert not await c.healthy()  # cooling down after the failure


@pytest.mark.asyncio
async def test_outcome_unknown_code_goes_to_lookup(fake):
    fake.fail_next["POST /api/v5/trade/order"] = ("50004", "endpoint timeout")
    async with connector(fake) as c:
        with pytest.raises(ConnectorError, match="no order landed"):
            await c.submit(intent())
    assert placements(fake)  # the one send, then lookups only
    assert [p for m, path, p in fake.calls if path == "/api/v5/trade/order" and m == "GET"]


@pytest.mark.asyncio
async def test_exchange_rejection_is_a_state_and_sticks(fake):
    async with connector(fake) as c:
        state = await c.submit(intent(qty=200.0))  # 2000 contracts: margin refused
        again = await c.submit(intent(qty=200.0))
    assert state.status is OrderStatus.REJECTED and "Insufficient margin" in state.reject_reason
    assert again is state and len(placements(fake)) == 1


@pytest.mark.asyncio
async def test_size_off_the_lot_grid_is_rejected_unsent(fake):
    async with connector(fake) as c:
        state = await c.submit(intent(qty=0.25))
    assert state.status is OrderStatus.REJECTED and not placements(fake)


@pytest.mark.asyncio
async def test_unlisted_instrument_is_rejected(fake):
    async with connector(fake) as c:
        state = await c.submit(intent(instrument="ETH-25DEC26-99999-C"))
    assert state.status is OrderStatus.REJECTED and not placements(fake)


@pytest.mark.asyncio
async def test_rate_limit_raises_rather_than_rejects(fake):
    fake.fail_next["POST /api/v5/trade/order"] = ("50011", "Too Many Requests")
    async with connector(fake) as c:
        with pytest.raises(ConnectorError):
            await c.submit(intent())
        assert not await c.healthy()


@pytest.mark.asyncio
async def test_resting_order_cancels_and_cancel_after_fill_reports_fill(fake):
    fake.rest = True
    async with connector(fake) as c:
        resting = await c.submit(intent(limit_price=0.0250, time_in_force="GTC"))
        assert resting.status is OrderStatus.OPEN and placements(fake)[0]["ordType"] == "limit"
        cancelled = await c.cancel(resting.order_id)
        assert cancelled.status is OrderStatus.CANCELLED
        fake.rest = False
        filled = await c.submit(intent("i2"))
        assert (await c.cancel(filled.order_id)).status is OrderStatus.FILLED


@pytest.mark.asyncio
async def test_market_goes_as_ioc_inside_slippage(fake):
    async with connector(fake) as c:
        state = await c.submit(intent(order_type="market", limit_price=None, max_slippage_bps=500))
        wide = await c.submit(intent("i2", order_type="market", limit_price=None, max_slippage_bps=1))
    sent = placements(fake)[0]
    assert sent["ordType"] == "ioc" and float(sent["px"]) >= 0.0265
    assert state.status is OrderStatus.FILLED
    assert wide.status is OrderStatus.REJECTED and len(placements(fake)) == 1


@pytest.mark.asyncio
async def test_book_positions_account_in_contract_units(fake):
    async with connector(fake) as c:
        book = await c.book(NAME)
        positions = await c.positions()
        account = await c.account()
    assert book.best_bid == 0.026 and book.ask_size == pytest.approx(20.0) and book.mark == 0.0262
    assert len(positions) == 1 and positions[0].instrument == NAME
    assert positions[0].size == pytest.approx(-2.5)
    assert account.currency == "ETH" and account.initial_margin == 0.4 and account.available_funds == 3.1


@pytest.mark.asyncio
async def test_refuses_withdraw_keys_and_production(fake):
    fake.perm = "read_only,trade,withdraw"
    async with connector(fake) as c:
        with pytest.raises(ConnectorError, match="withdraw"):
            await c.submit(intent())
        assert not await c.healthy()
    assert not placements(fake)
    with pytest.raises(ConnectorError, match="production"):
        OKXConnector(KEY, SECRET, PASS, demo=False)


def test_taker_rate_is_the_accounts_read_hourly(fake):
    c = connector(fake)
    assert asyncio.run(c.taker_rate()) == pytest.approx(0.0003)      # OKX's -0.0003: a fee charged
    asyncio.run(c.taker_rate())
    assert sum(p == "/api/v5/account/trade-fee" for _, p, _ in fake.calls) == 1
    fake.now += 3601
    asyncio.run(c.taker_rate())
    assert sum(p == "/api/v5/account/trade-fee" for _, p, _ in fake.calls) == 2


def test_margin_state_in_eth_per_account_mode(fake):
    c = connector(fake)
    assert asyncio.run(c.margin_state()) == {"margin_model": "okx_futures", "available_funds": 3.1,
                                             "initial_margin": 0.4, "equity": 3.5}
    fake.acct_lv = "4"
    c = connector(fake)
    m = asyncio.run(c.margin_state())                                   # USD at account level, over the index
    assert m["margin_model"] == "okx_pm"
    assert (m["available_funds"], m["initial_margin"], m["equity"]) == pytest.approx((1.6, 0.4, 2.0))


def test_order_margin_buy_pays_premium_sell_from_max_size(fake):
    c = connector(fake)
    assert asyncio.run(c.order_margin(NAME, "buy", 2.0, 0.03)) == pytest.approx(0.06)
    # 3.1 ETH available over 100 contracts (10 ETH) to open: 0.31 ETH per ETH sold; we hold a short
    assert asyncio.run(c.order_margin(NAME, "sell", 2.0, 0.03)) == pytest.approx(0.62)
    fake.pos = "40"                                                     # a long: the first 40 contracts close it
    assert asyncio.run(c.order_margin(NAME, "sell", 2.0, 0.03)) == pytest.approx(2 * 3.1 / 6.0)
    fake.max_sell = "30"
    assert asyncio.run(c.order_margin(NAME, "sell", 2.0, 0.03)) == math.inf


def test_simulate_margin_through_the_position_builder(fake):
    fake.acct_lv = "4"
    c = connector(fake)
    r = asyncio.run(c.simulate_margin({NAME: -2.0}))
    assert r == {"projected_initial_margin": pytest.approx(0.6)}       # $1,500 at $2,500


def test_rails_margin_check_on_okx(fake, monkeypatch):
    from plgo_options.execution import rails

    async def no_sleep(_):
        pass
    monkeypatch.setattr(rails, "SLEEP", no_sleep)
    c = connector(fake)
    ok = asyncio.run(rails.margin_check("testnet", [{"instrument": NAME, "side": "sell", "qty": 5.0}], [], conn=c))
    # held -2.5 ETH: the 5 sold all open, at 0.31 ETH each
    assert ok["ok"] and ok["need"] == pytest.approx(1.55) and ok["available"] == pytest.approx(3.1)
    big = asyncio.run(rails.margin_check("testnet", [{"instrument": NAME, "side": "sell", "qty": 10.0}], [], conn=c))
    assert not big["ok"] and "3.1 ETH available" in big["detail"]
    gone = asyncio.run(rails.margin_check("testnet", [{"instrument": "ETH-25DEC26-9999-C", "side": "buy",
                                                       "qty": 1.0}], [], conn=c))
    assert gone["ok"] and gone["unlisted"] == ["ETH-25DEC26-9999-C"]


def test_the_perp_is_okxs_swap_in_usd_as_on_deribit(fake):
    """ETH-PERPETUAL is OKX's ETH-USD-SWAP: qty, positions and margin in USD, its 10 USD contracts whole."""
    fake.bid, fake.ask = (2299.9, 500.0), (2300.1, 500.0)                # USD, contracts of 10 USD
    fake.swap_pos = "-30"
    c = connector(fake)
    perp = lambda iid, qty, **kw: intent(iid, instrument="ETH-PERPETUAL", qty=qty, order_type="market",  # noqa: E731
                                         limit_price=None, max_slippage_bps=10, **kw)

    async def body():
        book = await c.book("ETH-PERPETUAL")
        assert book.best_ask == 2300.1 and book.ask_size == 5000.0         # 500 contracts = $5,000
        pos = await c.positions()
        assert [(p.instrument, p.size) for p in pos] == [(NAME, pytest.approx(-2.5)), ("ETH-PERPETUAL", -300.0)]
        odd = await c.submit(perp("p1", 23009.0))
        assert odd.status is OrderStatus.REJECTED and "whole number of 10 USD lots" in odd.reject_reason
        st = await c.submit(perp("p2", 2300.0))
        sent = placements(fake)[-1]
        assert sent["instId"] == SWAP and sent["sz"] == "230" and sent["ordType"] == "ioc"
        assert st.status is OrderStatus.FILLED and st.fills[0].qty == 2300.0 and st.fills[0].price == 2300.1
        # 3.1 ETH available over the 3,100 contracts ($31,000) it could buy, less the $300 short a buy closes first
        assert await c.order_margin("ETH-PERPETUAL", "buy", 1000.0, 2300.0) == pytest.approx(1000 * 3.1 / 30700)
        assert await c.order_margin(NAME, "buy", 2.0, 0.03) == pytest.approx(0.06)   # an option: its premium
        fake.pos_mode = "long_short_mode"
        c2 = connector(fake)
        ls = await c2.submit(perp("p3", 2300.0))
        assert ls.status is OrderStatus.REJECTED and "net mode" in ls.reject_reason
        await c2.close()
        await c.close()
    asyncio.run(body())
