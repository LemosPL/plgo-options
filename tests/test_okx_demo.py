"""OKXConnector against OKX demo trading: the details test_okx_connector.py assumes.

Needs a demo key (OKX > Demo trading > API), trade permission only:

    OKX_DEMO_API_KEY=... OKX_DEMO_API_SECRET=... OKX_DEMO_API_PASSPHRASE=... \\
        python -m pytest tests/test_okx_demo.py -v

Skipped without them. Trades 0.1 ETH (one contract) of an ETH call two
quarterlies out and sells it back.
"""

from __future__ import annotations

import os
import uuid

import pytest

from plgo_options.execution.models import OrderIntent, OrderStatus
from plgo_options.execution.okx import OKXConnector, demo_configured, okx_keys, from_okx

pytestmark = pytest.mark.skipif(not demo_configured(), reason=(
    "set OKX_DEMO_API_KEY, OKX_DEMO_API_SECRET and OKX_DEMO_API_PASSPHRASE"))

QTY = 0.1


def _connector() -> OKXConnector:
    return OKXConnector(*okx_keys(True), demo=True)


async def _liquid_call(c: OKXConnector) -> str:
    """The call with both sides quoted nearest 0.02 ETH, in the second-nearest quarterly."""
    rows = await c._request("GET", "/api/v5/market/tickers", private=False,
                            params={"instType": "OPTION", "instFamily": "ETH-USD"})
    expiries = sorted({r["instId"].split("-")[2] for r in rows})
    quarterly = [e for e in expiries if e[2:4] in ("03", "06", "09", "12") and int(e[4:]) >= 24][1]
    calls = [r for r in rows if r["instId"].split("-")[2] == quarterly and r["instId"].endswith("-C")
             and r.get("bidPx") and r.get("askPx")]
    best = min(calls, key=lambda r: abs(float(r["askPx"]) - 0.02))
    return from_okx(best["instId"])


def _intent(name: str, side: str, price: float, tif: str = "IOC") -> OrderIntent:
    return OrderIntent(intent_id=f"demo{uuid.uuid4().hex[:12]}", proposal_id="okx-demo",
                       instrument=name, side=side, qty=QTY, limit_price=price, time_in_force=tif)


@pytest.mark.asyncio
async def test_key_and_account_pass_the_checks():
    async with _connector() as c:
        diag = await c.diagnostics()
        assert diag["authenticated"] and diag["healthy"], diag
        account = await c.account()
        assert account.equity > 0


@pytest.mark.asyncio
async def test_round_trip_fills_and_resend_is_idempotent():
    async with _connector() as c:
        name = await _liquid_call(c)
        book = await c.book(name)
        buy = _intent(name, "buy", book.best_ask)
        bought = await c.submit(buy)
        assert bought.status is OrderStatus.FILLED, bought
        assert bought.filled_qty == pytest.approx(QTY) and bought.fees > 0
        assert (await c.submit(buy)).order_id == bought.order_id
        positions = {p.instrument: p.size for p in await c.positions()}
        assert positions.get(name, 0) >= QTY - 1e-9

        book = await c.book(name)
        sold = await c.submit(_intent(name, "sell", book.best_bid))
        assert sold.status is OrderStatus.FILLED, sold


@pytest.mark.asyncio
async def test_resting_order_cancels():
    async with _connector() as c:
        name = await _liquid_call(c)
        book = await c.book(name)
        resting = await c.submit(_intent(name, "buy", round(book.best_bid / 2, 4), tif="GTC"))
        assert resting.status is OrderStatus.OPEN, resting
        assert (await c.cancel(resting.order_id)).status is OrderStatus.CANCELLED
