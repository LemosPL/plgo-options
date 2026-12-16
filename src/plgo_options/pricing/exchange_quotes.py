"""Live exchange quotes for the "exchange_book" pricing model (Deribit, OKX).

A calibrated OTC counterparty is priced off a model fitted to past trades
(pricing.cpty_pricing). An exchange needs no fitting: its bid and ask are on
screen. ``load`` pulls the whole option book in one call
(public/get_book_summary_by_currency) and turns each bid and ask into an
implied vol at the exchange's own underlying; ``lookup`` hands those vols to
cpty_pricing.resolve_price, which reprices them at the optimizer's spot, so a
hypothetical-spot run moves the exchange's prices with it (sticky strike).

Quotes are keyed by (expiry date, strike, C/P) and dated by the (local) day
they were loaded: a run whose ``today`` is another day (a replay) finds
nothing and falls back to the mid vol surface. Only instruments quoted on BOTH sides are
kept, since the optimizer treats a leg with a buy price as fully priced and
would otherwise sell into a missing bid at mid for free.

OKX (ETH-USD options, coin-margined like Deribit's: quoted in ETH, 1 ETH a contract,
08:00 UTC expiries) comes from two public calls: market/tickers for the touch and
public/opt-summary for each expiry's forward (fwdPx), which plays the part of
Deribit's underlying_price.

Each load also keeps the venue's listing, every option it has (quoted or not), so the
optimizer offers a venue only the expiries and strikes it lists (``listed``): OKX's grid is
coarser than Deribit's, whose vol surface the candidate strikes come from, and the strikes it
lists that the surface lacks are added for it alone (``listed_strikes``).
"""

from __future__ import annotations

import logging
import math
from datetime import date, datetime, timezone
from typing import Any

from scipy.optimize import brentq

from ..optimization.math_utils import bs_price

logger = logging.getLogger(__name__)

# (venue, asset) -> {(expiry_date, strike, opt): (bid_iv_pct, ask_iv_pct)}
_QUOTES: dict[tuple[str, str], dict[tuple[date, float, str], tuple[float, float]]] = {}
_LOADED_ON: dict[tuple[str, str], date] = {}
# (venue, asset) -> {(expiry_date, strike, opt)}: every option listed, two-sided or not
_LISTED: dict[tuple[str, str], set[tuple[date, float, str]]] = {}

_EXPIRY_HOUR_UTC = 8  # Deribit options expire at 08:00 UTC


def _implied_vol(price: float, S: float, K: float, T: float, opt: str) -> float | None:
    intrinsic = max(S - K, 0.0) if opt == "C" else max(K - S, 0.0)
    if T <= 0 or price <= intrinsic + 1e-12 or price >= (S if opt == "C" else K):
        return None
    try:
        return brentq(lambda v: bs_price(S, K, T, 0.0, v, opt) - price, 1e-4, 10.0, xtol=1e-7)
    except ValueError:
        return None


def parse(summaries: list[dict[str, Any]], now: datetime) -> dict:
    """Book-summary rows -> {(expiry, strike, opt): (bid_iv_pct, ask_iv_pct)}."""
    out: dict[tuple[date, float, str], tuple[float, float]] = {}
    for s in summaries:
        parts = str(s.get("instrument_name", "")).split("-")
        bid, ask, und = s.get("bid_price"), s.get("ask_price"), s.get("underlying_price")
        if len(parts) != 4 or not bid or not ask or not und or bid <= 0 or ask < bid:
            continue
        try:
            expiry = datetime.strptime(parts[1], "%d%b%y").replace(
                hour=_EXPIRY_HOUR_UTC, tzinfo=timezone.utc)
            strike, opt = float(parts[2]), parts[3]
        except ValueError:
            continue
        T = (expiry - now).total_seconds() / (365.25 * 86400)
        # Deribit quotes options in the underlying (ETH); the model prices in USD.
        bid_iv = _implied_vol(bid * und, und, strike, T, opt)
        ask_iv = _implied_vol(ask * und, und, strike, T, opt)
        if bid_iv is None or ask_iv is None:
            continue
        out[(expiry.date(), strike, opt)] = (bid_iv * 100.0, ask_iv * 100.0)
    return out


def listing(names: list[str]) -> set[tuple[date, float, str]]:
    """Deribit-style option names (ETH-25DEC26-1600-C) -> {(expiry, strike, opt)}."""
    out = set()
    for n in names:
        parts = str(n).split("-")
        if len(parts) != 4 or parts[3] not in ("C", "P"):
            continue
        try:
            out.add((datetime.strptime(parts[1], "%d%b%y").date(), float(parts[2]), parts[3]))
        except ValueError:
            continue
    return out


def okx_names(tickers: list[dict[str, Any]]) -> list[str]:
    """OKX option ids (ETH-USD-261225-1600-C) as Deribit-style names (ETH-25DEC26-1600-C)."""
    out = []
    for t in tickers:
        parts = str(t.get("instId", "")).split("-")
        if len(parts) != 5:
            continue
        try:
            out.append(f"{parts[0]}-{datetime.strptime(parts[2], '%y%m%d'):%d%b%y}-{parts[3]}-{parts[4]}".upper())
        except ValueError:
            continue
    return out


def listed(venue: str, asset: str, expiry: date, strike: float, opt: str, today: date) -> bool | None:
    """Whether ``venue`` lists the option, from its listing loaded on ``today``; None when no
    listing of that day is held (not loaded, or a replay of another day): then nothing is known."""
    key = (str(venue).strip().lower(), asset.upper())
    names = _LISTED.get(key)
    if not names or _LOADED_ON.get(key) != today:
        return None
    return (expiry, float(strike), opt) in names


def listed_strikes(venue: str, asset: str, expiry: date, today: date) -> set[float] | None:
    """Every strike ``venue`` lists at ``expiry`` (calls or puts), from its listing loaded on
    ``today``; None when no listing of that day is held."""
    key = (str(venue).strip().lower(), asset.upper())
    names = _LISTED.get(key)
    if not names or _LOADED_ON.get(key) != today:
        return None
    return {k for e, k, _ in names if e == expiry}


OKX_API = "https://www.okx.com/api/v5"


def parse_okx(tickers: list[dict[str, Any]], summary: list[dict[str, Any]], now: datetime) -> dict:
    """OKX tickers + option summary (one instrument family) -> the same mapping as ``parse``.
    Each instrument's bid and ask (in ETH) become vols at its expiry's forward (fwdPx)."""
    fwd = {s.get("instId"): s.get("fwdPx") for s in summary}
    rows = []
    for t in tickers:
        name = okx_names([t])   # ETH-USD-261225-1600-C -> ETH-25DEC26-1600-C
        if not name:
            continue
        try:
            rows.append({"instrument_name": name[0],
                         "bid_price": float(t.get("bidPx") or 0), "ask_price": float(t.get("askPx") or 0),
                         "underlying_price": float(fwd.get(t.get("instId")) or 0)})
        except ValueError:
            continue
    return parse(rows, now)


async def _okx_summaries(asset: str) -> tuple[list[dict], list[dict]]:
    import httpx
    family = f"{asset.upper()}-USD"
    async with httpx.AsyncClient(timeout=20, headers={"User-Agent": "Mozilla/5.0"}) as c:
        out = []
        for path, params in (("market/tickers", {"instType": "OPTION", "instFamily": family}),
                             ("public/opt-summary", {"instFamily": family})):
            r = await c.get(f"{OKX_API}/{path}", params=params)
            r.raise_for_status()
            body = r.json()
            if body.get("code") != "0":
                raise RuntimeError(f"OKX {path}: {body.get('msg')}")
            out.append(body["data"])
    return out[0], out[1]


async def load(venue: str = "Deribit", asset: str = "ETH", client: Any = None) -> int:
    """Refresh one venue's quotes. Returns how many instruments are two-sided."""
    now = datetime.now(timezone.utc)
    key = (venue.lower(), asset.upper())
    if key[0] == "okx":
        tickers, summary = await _okx_summaries(asset)
        _QUOTES[key] = parse_okx(tickers, summary, now)
        _LISTED[key] = listing(okx_names(tickers))
        _LOADED_ON[key] = date.today()
        logger.info("exchange quotes: %s %s, %d two-sided", venue, asset, len(_QUOTES[key]))
        return len(_QUOTES[key])
    if client is None:
        from ..market_data.deribit_client import DeribitClient
        client = DeribitClient()
    summaries = await client._get("get_book_summary_by_currency",
                                  {"currency": asset.upper(), "kind": "option"})
    _QUOTES[key] = parse(summaries, now)
    _LISTED[key] = listing([s.get("instrument_name", "") for s in summaries])
    _LOADED_ON[key] = date.today()  # local, like the optimizer's datetime.today()
    logger.info("exchange quotes: %s %s, %d two-sided", venue, asset, len(_QUOTES[key]))
    return len(_QUOTES[key])


def lookup(venue: str, asset: str, strike: float, T: float, opt: str) -> tuple[float, float] | None:
    """(bid_iv_pct, ask_iv_pct) for the instrument expiring ``T`` years from the load day.

    ``T`` is dte / 365.25 with the optimizer's dte = (expiry midnight -
    datetime.today()).days, which floors: during the day it is one short of
    the calendar-day gap, hence the + 1.
    """
    key = (str(venue).strip().lower(), asset.upper())
    quotes, loaded_on = _QUOTES.get(key), _LOADED_ON.get(key)
    if not quotes or loaded_on is None:
        return None
    expiry = date.fromordinal(loaded_on.toordinal() + round(T * 365.25) + 1)
    return quotes.get((expiry, float(strike), opt))


def deribit_option_fee_usd(S: float, price_usd: float) -> float:
    """Deribit's option taker fee per 1-ETH contract: 0.03% of the underlying,
    capped at 12.5% of the option price. Check against the current fee schedule."""
    return min(0.0003 * S, 0.125 * price_usd) if math.isfinite(price_usd) else 0.0


# Exchanges whose option legs pay a taker fee on top of their price (cpty_pricing's
# exchange_book model, optimizer_v3.exchange_fee_usd).
FEE_VENUES = ("deribit", "okx")


# OKX's option taker fee, a rate on the underlying (per 1-ETH-equivalent: 0.03% x S), capped at a share of
# the option's price. OKX_OPTION_TAKER is its regular-user (Lv1) rate as we know it; on a venue the bot reads
# the account's own rate (okx.OKXConnector.taker_rate, GET /api/v5/account/trade-fee), which replaces it.
# OKX_OPTION_FEE_CAP assumes OKX caps like Deribit: neither is confirmed against OKX's published schedule.
OKX_OPTION_TAKER = 0.0003
OKX_OPTION_FEE_CAP = 0.125


def okx_option_fee_usd(S: float, price_usd: float, rate: float | None = None) -> float:
    """OKX's option taker fee per 1-ETH contract equivalent (ten 0.1-ETH contracts): ``rate`` (the
    account's, else OKX_OPTION_TAKER) of the underlying, capped at OKX_OPTION_FEE_CAP of the price."""
    r = OKX_OPTION_TAKER if rate is None else rate
    return min(r * S, OKX_OPTION_FEE_CAP * price_usd) if math.isfinite(price_usd) else 0.0


def option_fee_usd(venue: str, S: float, price_usd: float, rate: float | None = None) -> float:
    """An exchange's option taker fee per 1-ETH contract: Deribit's, or OKX's (okx_option_fee_usd, at
    ``rate`` when the account's is known); 0 for a venue with no taker fee."""
    v = str(venue).strip().lower()
    if v == "okx":
        return okx_option_fee_usd(S, price_usd, rate)
    return deribit_option_fee_usd(S, price_usd) if v in FEE_VENUES else 0.0
