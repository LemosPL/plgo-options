"""OKXConnector: the Connector protocol against OKX's REST v5 API, for ETH options.

Speaks the same units as the Deribit connector, so the trading logic does not
know which venue it talks to: Deribit instrument names (``ETH-25DEC26-1600-C``,
mapped to OKX's ``ETH-USD-261225-1600-C``), quantities in ETH (an OKX option
contract is ctVal x ctMult = 0.1 ETH; the connector converts), prices in ETH.
Errors are the Deribit connector's ConnectorError / TransportError.

Demo trading unless ``OKX_DEMO=0`` and ``OKX_CONNECTOR_PRODUCTION=1``. A key
that can withdraw is refused (``_check_config``).

What OKX's API changes against Deribit:

    The client order id (``clOrdId``, 32 alphanumerics) is ours and is how an
    order is found again: ``submit`` asks for it before placing. OKX refuses a
    duplicate clOrdId only while the first order is live, so the lookup is
    still needed. OKX keeps a cancelled order with no fills for about two
    hours; past that the lookup cannot see it, and a resend places a new
    order. That order is the first one's twin, which had no fills.

    A timeout says nothing about the order, so every order carries the
    ``expTime`` header: OKX won't process it after a few seconds. ``submit``
    waits that out and looks the clOrdId up. It adopts the order if found and
    raises if not, never resends. ``healthy`` is False meanwhile.

    ``market`` goes out as an IOC limit at the worst price allowed by
    ``max_slippage_bps``, as on Deribit.

The perp: ``ETH-PERPETUAL`` maps to OKX's ``ETH-USD-SWAP``, inverse and coin-margined like
Deribit's, in USD as on Deribit: qty in USD (a contract is ctVal 10 USD, so whole tens), prices
in USD, positions in USD. Only in net position mode (``posMode`` net_mode): in long/short mode an
order would need a ``posSide`` the bot does not track, so it is refused.

Margin and fees for the bot: ``margin_state``, ``order_margin`` and
``simulate_margin`` are what rails.margin_check calls on Deribit's connector,
here in ETH from OKX's balance, max-size and position builder; ``taker_rate`` is
the account's option taker rate (pricing.exchange_quotes.okx_option_fee_usd).

The order id this connector returns is ``<instId>:<ordId>``, because every
OKX order call needs the instrument as well as the id.

One connector per account in one process, for the reason the Deribit connector
gives. Details marked UNVERIFIED in this file come from OKX's documentation
and have not been checked against the demo yet. tests/test_okx_demo.py does
that.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import math
import re
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

import httpx

from plgo_options.config import (
    OKX_API_KEY,
    OKX_API_PASSPHRASE,
    OKX_API_SECRET,
    OKX_API_URL,
    OKX_CONNECTOR_PRODUCTION,
    OKX_DEMO,
    OKX_DEMO_API_KEY,
    OKX_DEMO_API_PASSPHRASE,
    OKX_DEMO_API_SECRET,
    REQUEST_TIMEOUT,
)

from .deribit import ConnectorError, TransportError, _market_limit
from .models import (
    AccountState,
    BookTop,
    Fill,
    OrderIntent,
    OrderState,
    OrderStatus,
    Position,
)

logger = logging.getLogger(__name__)

_ORD_TYPE = {"GTC": "limit", "IOC": "ioc"}  # good_til_day: OKX has no such order type
_STATUS = {
    "live": OrderStatus.OPEN,
    "partially_filled": OrderStatus.OPEN,
    "filled": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELLED,
    "mmp_canceled": OrderStatus.CANCELLED,
}

# OKX error codes (docs: "Error Code", REST). UNVERIFIED on demo except 50103 and 51001.
_RATE_LIMITED = {"50011", "50061"}
# The connector, the key or the venue is the problem, and nothing was placed: raise, not REJECTED.
_NOT_PLACED = _RATE_LIMITED | {
    "50100",  # API frozen
    "50101",  # key does not match the environment (demo key on live, or the reverse)
    "50102",  # timestamp expired: our clock
    "50103", "50104", "50105", "50106", "50107", "50111", "50113", "50114",  # auth headers / sign
    "50110",  # IP not whitelisted
    "50112",  # invalid timestamp
}
# The server failed mid-request, so the order may or may not exist.
_OUTCOME_UNKNOWN = {"50001", "50004", "50013", "50026"}  # unavailable, timeout, busy, system error
_ORDER_NOT_FOUND = "51603"
_ALREADY_CLOSED = {"51400", "51401", "51402"}  # cancel of a filled / cancelled / finished order
_DUPLICATE_CLORDID = "51016"
_NO_INSTRUMENT = "51001"  # checked live, 8 Dec 2026
# GET /api/v5/account/config acctLv -> rails.margin_check's margin model ("pm" last: portfolio margin)
_MARGIN_MODELS = {"2": "okx_futures", "3": "okx_multi_currency", "4": "okx_pm"}

_FILL_EPSILON = 1e-9
_PAGE = 100
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
_DERIBIT_NAME = re.compile(r"([A-Z]+)-(\d{1,2})([A-Z]{3})(\d{2})-([\d.]+)-([CP])")
_OKX_NAME = re.compile(r"([A-Z]+)-USD-(\d{2})(\d{2})(\d{2})-([\d.]+)-([CP])")
_SWAP_NAME = re.compile(r"([A-Z]+)-USD-SWAP")
_PERP_NAME = re.compile(r"([A-Z]+)-PERPETUAL")


class OKXError(ConnectorError):
    """An error code from OKX: a top-level ``code`` or an order's ``sCode``."""

    def __init__(self, code: str, message: str) -> None:
        self.code = str(code)
        self.reason = message or "error"
        super().__init__(f"OKX error {self.code}: {self.reason}")


def to_okx(name: str) -> str:
    """``ETH-25DEC26-1600-C`` -> ``ETH-USD-261225-1600-C``, ``ETH-PERPETUAL`` -> ``ETH-USD-SWAP``. An OKX
    name passes through."""
    if _OKX_NAME.fullmatch(name) or _SWAP_NAME.fullmatch(name):
        return name
    if p := _PERP_NAME.fullmatch(name):
        return f"{p.group(1)}-USD-SWAP"
    m = _DERIBIT_NAME.fullmatch(name)
    if m is None or m.group(3) not in _MONTHS:
        raise ConnectorError(f"{name}: not an option name this connector can map to OKX")
    cur, day, mon, yy, strike, cp = m.groups()
    return f"{cur}-USD-{yy}{_MONTHS.index(mon) + 1:02d}{int(day):02d}-{strike}-{cp}"


def from_okx(inst_id: str) -> str:
    """``ETH-USD-261225-1600-C`` -> ``ETH-25DEC26-1600-C``, ``ETH-USD-SWAP`` -> ``ETH-PERPETUAL``; anything
    else is returned unchanged."""
    if p := _SWAP_NAME.fullmatch(inst_id):
        return f"{p.group(1)}-PERPETUAL"
    m = _OKX_NAME.fullmatch(inst_id)
    if m is None:
        return inst_id
    cur, yy, mm, dd, strike, cp = m.groups()
    return f"{cur}-{int(dd)}{_MONTHS[int(mm) - 1]}{yy}-{strike}-{cp}"


def client_order_id(intent_id: str) -> str:
    """The intent id if OKX takes it as is (1-32 alphanumerics), else a stable hash of it."""
    if re.fullmatch(r"[A-Za-z0-9]{1,32}", intent_id):
        return intent_id
    return "h" + hashlib.sha256(intent_id.encode()).hexdigest()[:31]


class OKXConnector:
    def __init__(
            self,
            api_key: str,
            secret: str,
            passphrase: str,
            *,
            demo: bool = True,
            allow_production: bool = False,
            base_url: str = OKX_API_URL,
            currency: str = "ETH",
            order_window_seconds: float = 5.0,
            rate_limit_cooldown_seconds: float = 5.0,
            timeout: float = REQUEST_TIMEOUT,
            transport: httpx.AsyncBaseTransport | None = None,
            clock: Callable[[], float] = time.time,
            sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if not demo and not allow_production:
            raise ConnectorError("refusing production without allow_production=True: run demo first")
        self.url = base_url.rstrip("/")
        self.demo = demo
        self.currency = currency
        self._key = api_key
        self._secret = secret
        self._passphrase = passphrase
        self._window = order_window_seconds
        self._rate_cooldown = rate_limit_cooldown_seconds
        self._clock = clock
        self._sleep = sleep
        self._http = httpx.AsyncClient(timeout=timeout, transport=transport)

        self._config: dict[str, Any] | None = None
        self._config_lock = asyncio.Lock()
        self._server_offset = 0.0  # server clock minus ours, for expTime
        self._down_until = 0.0
        self._instruments: dict[str, dict[str, Any]] = {}

        self._orders: dict[str, OrderState] = {}
        self._by_intent: dict[str, str] = {}
        self._intent_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._doubts: dict[str, tuple[OrderIntent, float]] = {}
        self._taker: tuple[float | None] | None = None   # the account's taker rate, read hourly
        self._taker_until = 0.0

    @classmethod
    def from_env(cls, **kwargs: Any) -> "OKXConnector":
        """Keys and network from config.py. Demo unless ``OKX_DEMO=0`` and
        ``OKX_CONNECTOR_PRODUCTION=1`` are both set."""
        return cls(*okx_keys(OKX_DEMO), demo=OKX_DEMO,
                   allow_production=OKX_CONNECTOR_PRODUCTION, **kwargs)

    async def close(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "OKXConnector":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    # -- Connector protocol ---------------------------------------------------

    async def submit(self, intent: OrderIntent) -> OrderState:
        async with self._intent_locks[intent.intent_id]:
            known = self._by_intent.get(intent.intent_id)
            if known is not None:
                return await self.order(known)
            try:
                meta = await self._instrument(intent.instrument)
            except OKXError as exc:
                if exc.code in _NOT_PLACED or exc.code in _OUTCOME_UNKNOWN:
                    raise
                return self._reject(intent, exc.reason)
            if meta is None:
                return self._reject(intent, f"{intent.instrument}: not listed on OKX")

            await self._check_config()
            existing = await self._find(intent, meta)
            if existing is not None:
                self._doubts.pop(intent.intent_id, None)
                return await self._adopt(intent, existing)
            if intent.intent_id in self._doubts:
                _, deadline = self._doubts[intent.intent_id]
                if self._clock() < deadline:
                    raise ConnectorError(
                        f"{intent.intent_id}: an earlier send may still land, not resending")
                self._doubts.pop(intent.intent_id, None)
            return await self._place(intent, meta)

    async def cancel(self, order_id: str) -> OrderState:
        state = await self.order(order_id)
        if state.done:
            return state
        inst_id, ord_id = _split(order_id)
        try:
            await self._request("POST", "/api/v5/trade/cancel-order",
                                body={"instId": inst_id, "ordId": ord_id})
        except OKXError as exc:
            if exc.code not in _ALREADY_CLOSED and exc.code != _ORDER_NOT_FOUND:
                raise
        # The cancel's answer carries no state: read it, so a fill that came first shows.
        return await self.order(order_id)

    async def order(self, order_id: str) -> OrderState:
        state = self._orders.get(order_id)
        if state is not None and state.done:
            return state
        inst_id, ord_id = _split(order_id)
        rows = await self._request("GET", "/api/v5/trade/order",
                                   params={"instId": inst_id, "ordId": ord_id})
        if not rows:
            raise ConnectorError(f"{order_id}: OKX returned no order")
        raw = rows[0]
        if state is None:
            meta = await self._instrument(from_okx(inst_id))
            if meta is None:
                raise ConnectorError(f"{inst_id}: not listed on OKX")
            return await self._adopt(_intent_from_order(raw, meta), raw)
        return await self._apply(state, raw)

    async def book(self, instrument: str) -> BookTop:
        inst_id = to_okx(instrument)
        meta = await self._instrument(instrument)
        if meta is None:
            raise ConnectorError(f"{instrument}: not listed on OKX")
        ct = _contract_eth(meta)
        rows = await self._request("GET", "/api/v5/market/books", params={"instId": inst_id, "sz": "1"},
                                   private=False)
        book = rows[0] if rows else {}
        bid = (book.get("bids") or [[None, None]])[0]
        ask = (book.get("asks") or [[None, None]])[0]
        marks = await self._request("GET", "/api/v5/public/mark-price",
                                    params={"instType": _inst_type(inst_id), "instId": inst_id}, private=False)
        return BookTop(instrument=instrument, best_bid=_num(bid[0]), best_ask=_num(ask[0]),
                       bid_size=_eth(bid[1], ct), ask_size=_eth(ask[1], ct),
                       mark=_num(marks[0].get("markPx")) if marks else None,
                       ts=float(book.get("ts") or 0) / 1000)

    async def positions(self) -> list[Position]:
        swap = to_okx(f"{self.currency}-PERPETUAL")   # the perp the bot trades; other swaps are not its
        rows = (await self._request("GET", "/api/v5/account/positions", params={"instType": "OPTION"})
                + [r for r in await self._request("GET", "/api/v5/account/positions", params={"instType": "SWAP"})
                   if r.get("instId") == swap])
        out = []
        for r in rows:
            contracts = _num(r.get("pos"))
            if not contracts:
                continue
            meta = await self._instrument(from_okx(r["instId"]))
            ct = _contract_eth(meta) if meta else 0.0
            if not ct:
                raise ConnectorError(f"{r['instId']}: cannot size the position, instrument unknown")
            delta = _num(r.get("deltaBS"))
            out.append(Position(instrument=from_okx(r["instId"]), size=contracts * ct,
                                avg_price=_num(r.get("avgPx")) or 0.0, delta=delta))
        return out

    async def account(self) -> AccountState:
        """The ETH balance's equity and margins. Under multi-currency or portfolio margin OKX
        keeps margins at account level in USD, and then the state is in USD."""
        rows = await self._request("GET", "/api/v5/account/balance", params={"ccy": self.currency})
        top = rows[0] if rows else {}
        detail = next((d for d in top.get("details") or [] if d.get("ccy") == self.currency), {})
        if _num(detail.get("imr")) is not None:
            return AccountState(currency=self.currency, equity=_num(detail.get("eq")) or 0.0,
                                initial_margin=_num(detail.get("imr")) or 0.0,
                                maintenance_margin=_num(detail.get("mmr")) or 0.0,
                                available_funds=_num(detail.get("availEq")) or _num(detail.get("availBal")) or 0.0)
        imr = _num(top.get("imr")) or 0.0
        equity = _num(top.get("adjEq")) or _num(top.get("totalEq")) or 0.0
        return AccountState(currency="USD", equity=equity, initial_margin=imr,
                            maintenance_margin=_num(top.get("mmr")) or 0.0,
                            available_funds=max(equity - imr, 0.0))

    async def healthy(self) -> bool:
        """False unless a private round trip works right now and nothing is in doubt."""
        if self._clock() < self._down_until:
            return False
        try:
            self._config = None  # re-read: permissions and account level can change
            await self._check_config()
            await self._settle_doubts()
        except ConnectorError as exc:
            logger.warning("OKX connector unhealthy: %s", exc)
            return False
        return not self._doubts

    async def diagnostics(self) -> dict[str, Any]:
        """What a status screen shows. Read-only, and never includes the secret."""
        out: dict[str, Any] = {
            "network": "demo" if self.demo else "production",
            "configured": bool(self._key and self._secret and self._passphrase),
            "authenticated": False, "perm": None, "acct_lv": None,
            "healthy": False, "unreachable": False, "error": None,
        }
        try:
            config = await self._check_config()
            out |= {"authenticated": True, "perm": config.get("perm"), "acct_lv": config.get("acctLv")}
            out["healthy"] = await self.healthy()
        except ConnectorError as exc:
            out["error"] = str(exc)
            out["unreachable"] = isinstance(exc, TransportError)
        return out

    # -- fees and margin (pre-trade) ---------------------------------------

    async def taker_rate(self) -> float | None:
        """The account's option taker rate on the underlying (e.g. 0.0003), from GET /api/v5/account/trade-fee,
        re-read hourly; None if OKX does not give one. OKX sends a fee charged as a negative rate."""
        if self._taker is not None and self._clock() < self._taker_until:
            return self._taker[0]
        rows = await self._request("GET", "/api/v5/account/trade-fee",
                                   params={"instType": "OPTION", "instFamily": f"{self.currency}-USD"})
        row = rows[0] if rows else {}
        taker = _num(row.get("taker"))
        if taker is None:   # the top-level rates are deprecated in favour of feeGroup
            taker = next((_num(g.get("taker")) for g in row.get("feeGroup") or [] if _num(g.get("taker")) is not None), None)
        rate = -taker if taker is not None and taker < 0 else None if taker is None else 0.0
        self._taker, self._taker_until = (rate,), self._clock() + 3600
        return rate

    async def margin_state(self) -> dict[str, Any]:
        """rails.margin_check's view of the account, in ETH: its margin model (okx_futures, okx_multi_currency,
        okx_pm), funds available and initial margin in use. Under multi-currency or portfolio margin OKX keeps
        margin at account level in USD: converted at OKX's ETH-USD index."""
        config = await self._check_config()
        lv = str(config.get("acctLv"))
        rows = await self._request("GET", "/api/v5/account/balance", params={"ccy": self.currency})
        top = rows[0] if rows else {}
        detail = next((d for d in top.get("details") or [] if d.get("ccy") == self.currency), {})
        model = _MARGIN_MODELS.get(lv, f"okx_{lv}")
        if lv == "2":   # futures mode: each currency margins its own positions
            return {"margin_model": model, "available_funds": _num(detail.get("availEq")) or _num(detail.get("availBal")) or 0.0,
                    "initial_margin": _num(detail.get("imr")) or 0.0, "equity": _num(detail.get("eq")) or 0.0}
        S = await self._index()
        equity = _num(top.get("adjEq")) or _num(top.get("totalEq")) or 0.0
        imr = _num(top.get("imr")) or 0.0
        return {"margin_model": model, "available_funds": max(equity - imr, 0.0) / S,
                "initial_margin": imr / S, "equity": equity / S}

    async def order_margin(self, instrument: str, side: str, amount: float, price: float) -> float:
        """The initial margin (ETH) of opening ``amount`` of ``instrument`` at ``price`` (an option: ETH at ETH; the
        perp: USD at USD). An option bought pays its premium. A sell, or the perp either way, is read off GET
        /api/v5/account/max-size: what the account has available over the most it could open that way, a
        position we hold the other way (which the order closes first) taken out; inf when it can open none."""
        perp = bool(_PERP_NAME.fullmatch(instrument))
        if side == "buy" and not perp:
            return amount * price
        meta = await self._instrument(instrument)
        if meta is None:
            raise ConnectorError(f"{instrument}: not listed on OKX")
        ct = _contract_eth(meta)
        rows = await self._request("GET", "/api/v5/account/max-size",
                                   params={"instId": to_okx(instrument), "tdMode": "cross", "px": _fmt(price)})
        most = (_num(rows[0].get("maxBuy" if side == "buy" else "maxSell")) if rows else None) or 0.0
        held = sum(p.size for p in await self.positions() if p.instrument == instrument)
        against = max(-held, 0.0) if side == "buy" else max(held, 0.0)
        opening = most - against / ct
        if opening <= 0:
            return math.inf
        return amount * (await self.margin_state())["available_funds"] / (opening * ct)

    async def simulate_margin(self, positions: dict[str, float]) -> dict[str, Any]:
        """Portfolio margin with ``positions`` (ETH, signed) added to the account's own, from OKX's position
        builder (POST /api/v5/account/position-builder, at the marks): {"projected_initial_margin": ETH}.
        UNVERIFIED on demo: rails.margin_check falls back to its sum if this fails."""
        sim = []
        for name, eth in positions.items():
            meta = await self._instrument(name)
            if meta is None:
                raise ConnectorError(f"{name}: not listed on OKX")
            mark = (await self.book(name)).mark
            sim.append({"instId": to_okx(name), "pos": _fmt(eth / _contract_eth(meta)), "avgPx": _fmt(mark or 0.0)})
        rows = await self._request("POST", "/api/v5/account/position-builder",
                                   body={"acctLv": "4", "inclRealPosAndEq": True, "simPos": sim})
        return {"projected_initial_margin": float(rows[0]["totalImr"]) / await self._index()}

    async def _index(self) -> float:
        rows = await self._request("GET", "/api/v5/market/index-tickers",
                                   params={"instId": f"{self.currency}-USD"}, private=False)
        S = _num(rows[0].get("idxPx")) if rows else None
        if not S:
            raise ConnectorError(f"no OKX {self.currency}-USD index price")
        return S

    # -- placing --------------------------------------------------------------

    async def _place(self, intent: OrderIntent, meta: dict[str, Any]) -> OrderState:
        contracts = _contracts(intent.qty, meta)
        unit = "USD" if meta.get("instType") == "SWAP" else "ETH"
        if contracts is None:
            return self._reject(intent, f"qty {intent.qty:g} {unit} is not a whole number of "
                                        f"{_contract_eth(meta) * float(meta['lotSz']):g} {unit} lots")
        if meta.get("instType") == "SWAP" and (await self._check_config()).get("posMode") != "net_mode":
            return self._reject(intent, "the OKX account is in long/short position mode: set it to net mode "
                                        "(Settings > Position mode) to trade the perp")
        price = intent.limit_price
        if intent.order_type == "market":
            book = await self.book(intent.instrument)
            price = _market_limit(intent, book, {"tick_size": float(meta["tickSz"]), "tick_size_steps": []})
            if price is None:
                return self._reject(intent, "no liquidity inside max_slippage_bps")
            ord_type = "ioc"
        elif intent.order_type == "post_only":
            ord_type = "post_only"
        elif intent.time_in_force in _ORD_TYPE:
            ord_type = _ORD_TYPE[intent.time_in_force]
        else:
            return self._reject(intent, f"OKX has no {intent.time_in_force} order")

        body: dict[str, Any] = {
            "instId": meta["instId"], "tdMode": "cross", "side": intent.side, "ordType": ord_type,
            "sz": _fmt(contracts), "px": _fmt(price), "clOrdId": client_order_id(intent.intent_id),
        }
        if intent.reduce_only:
            body["reduceOnly"] = True
        lands_by = self._clock() + self._window
        exp_ms = int((lands_by + self._server_offset) * 1000)
        try:
            rows = await self._request("POST", "/api/v5/trade/order", body=body,
                                       headers={"expTime": str(exp_ms)})
        except TransportError as exc:
            if exc.maybe_sent:
                return await self._resolve_unknown(intent, meta, lands_by, str(exc))
            raise
        except OKXError as exc:
            if exc.code in _OUTCOME_UNKNOWN:
                return await self._resolve_unknown(intent, meta, lands_by, str(exc))
            if exc.code == _DUPLICATE_CLORDID:  # a live order has it: that order is this intent
                found = await self._find(intent, meta)
                if found is not None:
                    return await self._adopt(intent, found)
            if exc.code in _NOT_PLACED:
                raise
            return self._reject(intent, exc.reason)
        # The answer carries only ids: read the state, which IOC orders reach at once.
        found = await self._lookup(meta["instId"], ord_id=rows[0]["ordId"])
        if found is None:
            raise ConnectorError(f"{intent.intent_id}: OKX acknowledged order {rows[0]['ordId']} "
                                 "but does not find it")
        return await self._adopt(intent, found)

    async def _resolve_unknown(self, intent: OrderIntent, meta: dict[str, Any],
                               lands_by: float, why: str) -> OrderState:
        """Wait out ``expTime``, then the clOrdId says whether the order exists."""
        deadline = lands_by + 2.0
        self._doubts[intent.intent_id] = (intent, deadline)
        logger.error("%s: outcome unknown (%s); checking by clOrdId", intent.intent_id, why)
        await self._sleep(max(deadline - self._clock(), 0.0))
        found = await self._find(intent, meta)  # on failure the doubt stays: healthy is False
        self._doubts.pop(intent.intent_id, None)
        if found is not None:
            return await self._adopt(intent, found)
        self._mark_down()
        raise ConnectorError(f"{intent.intent_id}: send failed and no order landed ({why})")

    async def _settle_doubts(self) -> None:
        for intent_id, (intent, deadline) in list(self._doubts.items()):
            meta = await self._instrument(intent.instrument)
            found = await self._find(intent, meta) if meta else None
            if found is not None:
                self._doubts.pop(intent_id, None)
                await self._adopt(intent, found)
            elif self._clock() >= deadline:
                self._doubts.pop(intent_id, None)

    async def _find(self, intent: OrderIntent, meta: dict[str, Any]) -> dict[str, Any] | None:
        """The order placed under this intent's clOrdId, or None if OKX has none."""
        return await self._lookup(meta["instId"], cl_ord_id=client_order_id(intent.intent_id))

    async def _lookup(self, inst_id: str, *, ord_id: str | None = None,
                      cl_ord_id: str | None = None) -> dict[str, Any] | None:
        params = {"instId": inst_id} | ({"ordId": ord_id} if ord_id else {"clOrdId": cl_ord_id})
        try:
            rows = await self._request("GET", "/api/v5/trade/order", params=params)
        except OKXError as exc:
            if exc.code != _ORDER_NOT_FOUND:
                raise
            return None
        return rows[0] if rows else None

    # -- order state ----------------------------------------------------------

    async def _adopt(self, intent: OrderIntent, raw: dict[str, Any]) -> OrderState:
        order_id = f"{raw['instId']}:{raw['ordId']}"
        state = self._orders.get(order_id)
        if state is None:
            state = OrderState(order_id=order_id, intent=intent, status=OrderStatus.OPEN)
            self._orders[order_id] = state
            self._by_intent[intent.intent_id] = order_id
        return await self._apply(state, raw)

    async def _apply(self, state: OrderState, raw: dict[str, Any]) -> OrderState:
        status = _STATUS.get(raw.get("state", ""))
        if status is None:
            raise ConnectorError(f"{state.order_id}: unknown state {raw.get('state')!r}")
        # Before the status changes, as on Deribit: the algo sizes the next child from filled_qty.
        state.fills = await self._fills(state, raw)
        state.status = status
        return state

    async def _fills(self, state: OrderState, raw: dict[str, Any]) -> list[Fill]:
        filled = _num(raw.get("accFillSz")) or 0.0  # contracts
        if filled <= 0:
            return []
        inst_id, ord_id = _split(state.order_id)
        meta = await self._instrument(state.intent.instrument)
        ct = _contract_eth(meta) if meta else 0.0
        rows: dict[str, dict[str, Any]] = {}
        # /trade/fills covers three days, fills-history three months; a fresh fill can lag the order.
        for path in ("/api/v5/trade/fills", "/api/v5/trade/fills", "/api/v5/trade/fills-history"):
            rows |= await self._fill_rows(path, inst_id, ord_id)
            if _covers(rows, filled):
                break
            await self._sleep(0.2)
        if not _covers(rows, filled):
            raise ConnectorError(f"{state.order_id}: order shows {filled} contracts filled, "
                                 "fills do not add up to it")
        intent = state.intent
        # OKX reports a fee charged as negative; Fill.fee is what we paid.
        return [Fill(intent_id=intent.intent_id, order_id=state.order_id,
                     instrument=intent.instrument, side=intent.side,
                     qty=float(t["fillSz"]) * ct, price=float(t["fillPx"]),
                     fee=-float(t.get("fee") or 0.0), maker=t.get("execType") == "M",
                     trade_id=trade_id, ts=float(t.get("ts") or 0) / 1000)
                for trade_id, t in rows.items()]

    async def _fill_rows(self, path: str, inst_id: str, ord_id: str) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        after: str | None = None
        while True:
            params = {"instType": _inst_type(inst_id), "instId": inst_id, "ordId": ord_id, "limit": str(_PAGE)}
            if after:
                params["after"] = after
            page = await self._request("GET", path, params=params)
            out |= {str(t["tradeId"]): t for t in page if t.get("ordId") == ord_id}
            if len(page) < _PAGE:
                return out
            after = page[-1]["billId"]

    def _reject(self, intent: OrderIntent, reason: str) -> OrderState:
        """Nothing exists on OKX, so the id is ours. A resend returns this rejection."""
        state = OrderState(order_id=f"rejected-{intent.intent_id}", intent=intent,
                           status=OrderStatus.REJECTED, reject_reason=reason)
        self._orders[state.order_id] = state
        self._by_intent[intent.intent_id] = state.order_id
        return state

    # -- transport ------------------------------------------------------------

    async def _instrument(self, name: str) -> dict[str, Any] | None:
        """OKX's instrument record (lotSz, tickSz, ctVal, ctMult), or None if it is not listed."""
        inst_id = to_okx(name)
        if inst_id not in self._instruments:
            family = f"{inst_id.split('-')[0]}-USD"
            try:
                rows = await self._request("GET", "/api/v5/public/instruments", private=False,
                                           params={"instType": _inst_type(inst_id), "instFamily": family,
                                                   "instId": inst_id})
            except OKXError as exc:
                if exc.code != _NO_INSTRUMENT:
                    raise
                rows = []
            if not rows:
                return None
            self._instruments[inst_id] = rows[0]
        return self._instruments[inst_id]

    async def _check_config(self) -> dict[str, Any]:
        """The key must trade, must not withdraw, and the account must be able to hold options."""
        async with self._config_lock:
            if self._config is not None:
                return self._config
            if not (self._key and self._secret and self._passphrase):
                raise ConnectorError("OKX API credentials are not configured")
            await self._sync_clock()
            rows = await self._request("GET", "/api/v5/account/config")
            config = rows[0] if rows else {}
            perms = {p.strip() for p in str(config.get("perm", "")).split(",")}
            if "withdraw" in perms:
                raise ConnectorError("refusing an OKX API key that can withdraw")
            if "trade" not in perms:
                raise ConnectorError(f"OKX API key lacks trade permission (perm: {config.get('perm')!r})")
            if str(config.get("acctLv")) == "1":
                raise ConnectorError("OKX account is in simple mode (acctLv 1), which cannot trade options")
            self._config = config
            return config

    async def _sync_clock(self) -> None:
        rows = await self._request("GET", "/api/v5/public/time", private=False)
        self._server_offset = float(rows[0]["ts"]) / 1000 - self._clock()

    async def _request(self, method: str, path: str, *, params: dict[str, str] | None = None,
                       body: dict[str, Any] | None = None, headers: dict[str, str] | None = None,
                       private: bool = True) -> list[dict[str, Any]]:
        query = f"?{urlencode(params)}" if params else ""
        payload = json.dumps(body, separators=(",", ":")) if body is not None else ""
        sent = {"Content-Type": "application/json", "User-Agent": "plgo-options"} | (headers or {})
        if self.demo:
            sent["x-simulated-trading"] = "1"
        if private:
            sent |= self._sign(method, path + query, payload)
        try:
            resp = await self._http.request(method, f"{self.url}{path}{query}",
                                            content=payload or None, headers=sent)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise TransportError(f"{path}: cannot reach OKX ({exc!r})", False) from exc
        except httpx.HTTPError as exc:
            raise TransportError(f"{path}: no response ({exc!r})", True) from exc

        if resp.status_code == 429:
            self._mark_down()
            raise OKXError("50011", "rate limited (HTTP 429)")
        try:
            data = resp.json()  # OKX errors arrive with a JSON body, also on HTTP 4xx
        except ValueError as exc:
            raise TransportError(f"{path}: HTTP {resp.status_code}, not JSON", True) from exc
        code = str(data.get("code", ""))
        rows = data.get("data") or []
        if code == "0":
            return rows
        # Order endpoints answer code "1" (or "2") with the real reason in each row's sCode.
        first = rows[0] if rows and isinstance(rows[0], dict) else {}
        if first.get("sCode") not in (None, "", "0"):
            code, msg = str(first["sCode"]), first.get("sMsg") or data.get("msg", "")
        else:
            msg = data.get("msg", "")
        if code in _RATE_LIMITED:
            self._mark_down()
        if not code:
            raise TransportError(f"{path}: HTTP {resp.status_code}, no code", True)
        raise OKXError(code, msg)

    def _sign(self, method: str, request_path: str, body: str) -> dict[str, str]:
        now = datetime.fromtimestamp(self._clock() + self._server_offset, tz=timezone.utc)
        ts = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
        mac = hmac.new(self._secret.encode(), f"{ts}{method}{request_path}{body}".encode(), hashlib.sha256)
        return {"OK-ACCESS-KEY": self._key, "OK-ACCESS-SIGN": base64.b64encode(mac.digest()).decode(),
                "OK-ACCESS-TIMESTAMP": ts, "OK-ACCESS-PASSPHRASE": self._passphrase}

    def _mark_down(self) -> None:
        self._down_until = self._clock() + self._rate_cooldown


def okx_keys(demo: bool) -> tuple[str, str, str]:
    """The key for a network. Demo and live keys live in separate variables, so a live key
    is never sent with the demo header or the reverse."""
    if demo:
        return OKX_DEMO_API_KEY, OKX_DEMO_API_SECRET, OKX_DEMO_API_PASSPHRASE
    return OKX_API_KEY, OKX_API_SECRET, OKX_API_PASSPHRASE


_demo: OKXConnector | None = None
_live: OKXConnector | None = None


def live_connector() -> OKXConnector:
    """The one production connector for this process. Callers go through rails.okx_live_connector, which
    first checks that production is switched on (EXEC_BOT_OKX_LIVE, OKX_DEMO=0, OKX_CONNECTOR_PRODUCTION=1)."""
    global _live
    if _live is None:
        keys = okx_keys(False)
        if not all(keys):
            raise ConnectorError("no OKX production key: set OKX_API_KEY, OKX_API_SECRET and OKX_API_PASSPHRASE")
        _live = OKXConnector(*keys, demo=False, allow_production=OKX_CONNECTOR_PRODUCTION)
    return _live


def demo_connector() -> OKXConnector:
    """The one demo connector for this process, whatever OKX_DEMO says."""
    global _demo
    if _demo is None:
        keys = okx_keys(True)
        if not all(keys):
            raise ConnectorError("no OKX demo key: set OKX_DEMO_API_KEY, OKX_DEMO_API_SECRET "
                                 "and OKX_DEMO_API_PASSPHRASE")
        _demo = OKXConnector(*keys, demo=True)
    return _demo


def demo_configured() -> bool:
    return all(okx_keys(True))


def _split(order_id: str) -> tuple[str, str]:
    inst_id, sep, ord_id = order_id.rpartition(":")
    if not sep:
        raise ConnectorError(f"{order_id}: not an OKX order id (<instId>:<ordId>)")
    return inst_id, ord_id


def _num(value: Any) -> float | None:
    """OKX sends numbers as strings, and "" for none."""
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _inst_type(inst_id: str) -> str:
    return "SWAP" if _SWAP_NAME.fullmatch(inst_id) else "OPTION"


def _contract_eth(meta: dict[str, Any]) -> float:
    """One contract in the connector's units: ETH for an option (0.1), USD for the perp (10)."""
    return float(meta["ctVal"]) * float(meta["ctMult"])


def _eth(contracts: Any, ct: float) -> float | None:
    n = _num(contracts)
    return n * ct if n else None


def _contracts(qty_eth: float, meta: dict[str, Any]) -> float | None:
    """ETH to contracts, or None unless it is a whole number of lots at least minSz."""
    lot = float(meta["lotSz"])
    lots = qty_eth / _contract_eth(meta) / lot
    if abs(lots - round(lots)) > 1e-6:
        return None
    contracts = round(lots) * lot
    return contracts if contracts >= float(meta["minSz"]) else None


def _fmt(x: float) -> str:
    return f"{x:.10f}".rstrip("0").rstrip(".")


def _covers(fills: dict[str, dict[str, Any]], filled: float) -> bool:
    return sum(float(t["fillSz"]) for t in fills.values()) >= filled * (1 - _FILL_EPSILON)


def _intent_from_order(raw: dict[str, Any], meta: dict[str, Any]) -> OrderIntent:
    """Rebuild an intent for an order this process did not place, e.g. after a restart. The
    clOrdId stands in for the intent id (it is the intent id unless that needed hashing)."""
    ord_type = raw.get("ordType", "limit")
    return OrderIntent(
        intent_id=raw.get("clOrdId") or str(raw["ordId"]), proposal_id="",
        instrument=from_okx(raw["instId"]), side=raw["side"],
        qty=float(raw["sz"]) * _contract_eth(meta),
        order_type="post_only" if ord_type == "post_only" else "limit",
        limit_price=float(raw["px"]), time_in_force="IOC" if ord_type in ("ioc", "fok") else "GTC",
        reduce_only=str(raw.get("reduceOnly")).lower() == "true")
