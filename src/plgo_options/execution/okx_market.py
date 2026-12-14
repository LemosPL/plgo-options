"""OKX's public ETH option market in the shape the execution bot reads Deribit's.

Books come back keyed by Deribit instrument name (ETH-25DEC26-1600-C), with
Deribit's field names, prices in ETH and sizes in ETH (an OKX contract is 0.1
ETH): the bot's threshold decision then runs on OKX's levels unchanged. No
forward or index: the bot keeps Deribit's spline and index for the fair value,
and takes only the touch from here.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from plgo_options.config import OKX_API_URL

from .okx import from_okx, to_okx

DEPTH = 5
_HEADERS = {"User-Agent": "Mozilla/5.0"}  # OKX answers 403 to some default client agents


async def _get(c: httpx.AsyncClient, path: str, **params: str) -> list[dict[str, Any]]:
    r = await c.get(f"{OKX_API_URL}{path}", params=params, headers=_HEADERS)
    r.raise_for_status()
    body = r.json()
    if str(body.get("code")) != "0":
        raise httpx.HTTPError(f"OKX {path}: {body.get('code')} {body.get('msg')}")
    return body.get("data") or []


async def listed(asset: str = "ETH") -> set[str]:
    """Every live OKX option of the asset, by Deribit name."""
    async with httpx.AsyncClient(timeout=15) as c:
        rows = await _get(c, "/api/v5/public/instruments", instType="OPTION", instFamily=f"{asset}-USD")
    return {from_okx(r["instId"]) for r in rows if r.get("state") == "live"}


def _levels(rows: list[list[str]], ct: float) -> list[list[float]]:
    return [[float(x[0]), float(x[1]) * ct] for x in rows if float(x[1]) > 0]


async def books(instruments: list[str], asset: str = "ETH", ct: float = 0.1) -> dict[str, dict[str, Any]]:
    """{Deribit name: book} for the instruments OKX lists; one it does not is left out."""
    if not instruments:
        return {}
    async with httpx.AsyncClient(timeout=10) as c:
        async def one(name: str) -> tuple[str, dict[str, Any] | None]:
            try:
                rows = await _get(c, "/api/v5/market/books", instId=to_okx(name), sz=str(DEPTH))
            except httpx.HTTPError:
                return name, None
            return name, rows[0] if rows else None

        marks, *raw = await asyncio.gather(
            _get(c, "/api/v5/public/mark-price", instType="OPTION", instFamily=f"{asset}-USD"),
            *(one(n) for n in instruments))
    mark = {from_okx(m["instId"]): float(m["markPx"]) for m in marks if m.get("markPx")}
    out = {}
    for name, b in raw:
        if b is None:
            continue
        bids, asks = _levels(b.get("bids") or [], ct), _levels(b.get("asks") or [], ct)
        out[name] = {"instrument_name": name, "bids": bids, "asks": asks,
                     "best_bid_price": bids[0][0] if bids else None, "best_bid_amount": bids[0][1] if bids else None,
                     "best_ask_price": asks[0][0] if asks else None, "best_ask_amount": asks[0][1] if asks else None,
                     "mark_price": mark.get(name), "timestamp": int(b.get("ts") or 0), "venue": "okx"}
    return out


SWAP_CONTRACT_USD = 10.0  # ETH-USD-SWAP: ctVal 10 USD


async def perp_book(asset: str = "ETH") -> dict[str, Any]:
    """OKX's coin-margined perp (ETH-USD-SWAP) top of book as perp.production_book gives Deribit's: prices
    in USD, amounts in USD, mark_price and index_price."""
    inst = to_okx(f"{asset}-PERPETUAL")
    async with httpx.AsyncClient(timeout=10) as c:
        book, mark, index = await asyncio.gather(
            _get(c, "/api/v5/market/books", instId=inst, sz="1"),
            _get(c, "/api/v5/public/mark-price", instType="SWAP", instId=inst),
            _get(c, "/api/v5/market/index-tickers", instId=f"{asset}-USD"))
    b = book[0] if book else {}
    bid = _levels(b.get("bids") or [], SWAP_CONTRACT_USD)[:1] or [[None, None]]
    ask = _levels(b.get("asks") or [], SWAP_CONTRACT_USD)[:1] or [[None, None]]
    num = lambda rows, k: float(rows[0][k]) if rows and rows[0].get(k) else None  # noqa: E731
    return {"instrument_name": f"{asset}-PERPETUAL", "best_bid_price": bid[0][0], "best_bid_amount": bid[0][1],
            "best_ask_price": ask[0][0], "best_ask_amount": ask[0][1], "mark_price": num(mark, "markPx"),
            "index_price": num(index, "idxPx"), "timestamp": int(b.get("ts") or 0), "venue": "okx"}
