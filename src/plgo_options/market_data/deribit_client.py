"""Async Deribit public API client for ETH market data."""

from __future__ import annotations

import asyncio
import math
import time
from typing import Any

import httpx
import numpy as np

from plgo_options.config import DERIBIT_BASE_URL, DEFAULT_CURRENCY, REQUEST_TIMEOUT
from plgo_options.market_data.schemas import OptionTicker, PerpetualTicker

# ---------------------------------------------------------------------------
# Simple TTL cache for expensive Deribit calls
# ---------------------------------------------------------------------------
_cache: dict[str, tuple[float, Any]] = {}  # key → (expiry_ts, data)
# Instruments Deribit answered 400 for (not listed: OTC strikes / dates) → until.
_unlisted: dict[str, float] = {}
UNLISTED_TTL_SECONDS = 1800
_cache_lock = asyncio.Lock() if hasattr(asyncio, "Lock") else None

CACHE_TTL_SECONDS = 10  # cache responses for 10 seconds

# ETH / BTC spot (_spot_with_fallbacks): sanity bounds, last good quote, and
# the external venues used when Deribit can't answer.
_SPOT_BOUNDS = {"ETH": (50.0, 100_000.0), "BTC": (1_000.0, 2_000_000.0)}
SPOT_STALE_OK_SECONDS = 600
_last_good_spot: dict[str, tuple[float, float]] = {}


def _external_spot_sources(asset: str):
    a = asset.upper()
    return [
        ("coinbase", f"https://api.coinbase.com/v2/prices/{a}-USD/spot", lambda r: r.json()["data"]["amount"]),
        ("kraken", f"https://api.kraken.com/0/public/Ticker?pair={'XETHZUSD' if a == 'ETH' else 'XXBTZUSD'}",
         lambda r: next(iter(r.json()["result"].values()))["c"][0]),
    ]

# ---------------------------------------------------------------------------
# FIL spot sources (see DeribitClient.get_fil_spot_price)
# ---------------------------------------------------------------------------
# Ordered by preference; the first venue returning a plausible quote wins.
# Coinbase and Kraken lead because they are reachable from Cloud Run
# us-central1 (Binance answers 451 to US IPs, so it is not in the list).
# cryptoprices.cc is last: it is the source that froze at 0.950905.
_FIL_SPOT_SOURCES: tuple[tuple[str, str, Any], ...] = (
    ("coinbase", "https://api.coinbase.com/v2/prices/FIL-USD/spot",
     lambda r: r.json()["data"]["amount"]),
    ("kraken", "https://api.kraken.com/0/public/Ticker?pair=FILUSD",
     lambda r: r.json()["result"]["FILUSD"]["c"][0]),
    ("okx", "https://www.okx.com/api/v5/market/ticker?instId=FIL-USDT",
     lambda r: r.json()["data"][0]["last"]),
    ("coingecko", "https://api.coingecko.com/api/v3/simple/price?ids=filecoin&vs_currencies=usd",
     lambda r: r.json()["filecoin"]["usd"]),
    ("cryptoprices.cc", "https://cryptoprices.cc/FIL/",
     lambda r: r.text.strip()),
)

# Sanity band for a FIL quote. Wide on purpose — this rejects a source that
# returns 0, an error page, or a quote denominated in the wrong unit, and must
# never reject a real move.
FIL_SPOT_MIN = 0.01
FIL_SPOT_MAX = 1000.0


def _cache_key(method: str, params: dict | None) -> str:
    """Build a hashable cache key from method + sorted params."""
    p = tuple(sorted((params or {}).items()))
    return f"{method}|{p}"


# Last FIL/ETH realised-vol ratio fetched, served when CoinGecko fails.
_last_vol_ratio: float | None = None


class DeribitClient:
    """Thin async wrapper around Deribit public JSON-RPC endpoints."""

    def __init__(self, base_url: str = DERIBIT_BASE_URL) -> None:
        self.base_url = base_url

    # -- low-level --------------------------------------------------------

    async def _get(self, method: str, params: dict[str, Any] | None = None) -> Any:
        # Check cache first
        key = _cache_key(method, params)
        now = time.monotonic()
        if key in _cache:
            expiry_ts, cached_data = _cache[key]
            if now < expiry_ts:
                return cached_data

        url = f"{self.base_url}/public/{method}"

        # Retry with exponential backoff on 429 (rate limit)
        max_retries = 3
        for attempt in range(max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
                    resp = await client.get(url, params=params)
                    if resp.status_code == 429:
                        if attempt < max_retries:
                            wait = 1.0 * (2 ** attempt)  # 1s, 2s, 4s
                            await asyncio.sleep(wait)
                            continue
                    resp.raise_for_status()
                    data = resp.json()
                    if "error" in data:
                        raise RuntimeError(f"Deribit API error: {data['error']}")
                    result = data["result"]

                    # Cache the result
                    _cache[key] = (now + CACHE_TTL_SECONDS, result)
                    return result
            except httpx.HTTPStatusError:
                raise
            except httpx.TimeoutException:
                if attempt < max_retries:
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                raise

        # Should not reach here, but just in case
        raise RuntimeError(f"Deribit API request failed after {max_retries} retries")

    # -- instruments ------------------------------------------------------

    async def get_eth_spot_price(self) -> float:
        """ETH spot: Deribit's eth_usd index (see _spot_with_fallbacks)."""
        return await self._spot_with_fallbacks("ETH")

    async def get_btc_spot_price(self) -> float:
        """BTC spot: Deribit's btc_usd index (see _spot_with_fallbacks)."""
        return await self._spot_with_fallbacks("BTC")

    async def _spot_with_fallbacks(self, asset: str) -> float:
        """Spot for ETH / BTC, in this order:

        1. Deribit's index (eth_usd / btc_usd): the composite spot.
        2. The perpetual's MARK price, only while the perp is trading.
        3. Coinbase, then Kraken spot.
        4. The last good price, if under SPOT_STALE_OK_SECONDS old.

        It used to be the perpetual's LAST TRADED price, which went badly
        wrong on 20 Nov 2026: after Deribit's maintenance the perp stayed
        `locked` and its last trade was from before the outage (ETH read
        1,963 against an index of 1,639), and Deribit's 429s right after
        failed every ETH screen. Every quote is bounds-checked.
        """
        a = asset.upper()
        key = f"spot:{a}"
        now = time.monotonic()
        cached = _cache.get(key)
        if cached and now < cached[0]:
            return cached[1]
        lo, hi = _SPOT_BOUNDS[a]
        errors: list[str] = []

        def ok(price) -> float:
            price = float(price)
            if not (lo <= price <= hi):
                raise ValueError(f"implausible {a} price {price}")
            _cache[key] = (now + CACHE_TTL_SECONDS, price)
            _last_good_spot[a] = (now, price)
            return price

        try:
            idx = await self._get("get_index_price", {"index_name": f"{a.lower()}_usd"})
            return ok(idx["index_price"])
        except Exception as exc:  # noqa: BLE001 - try the next source
            errors.append(f"deribit index: {type(exc).__name__}: {exc}")
        try:
            t = await self._get("ticker", {"instrument_name": f"{a}-PERPETUAL"})
            if str(t.get("state") or "open") != "open":
                raise RuntimeError(f"perp {t.get('state')}")
            return ok(t.get("mark_price") or t["last_price"])
        except Exception as exc:  # noqa: BLE001
            errors.append(f"deribit perp: {type(exc).__name__}: {exc}")
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as http_client:
            for name, url, extract in _external_spot_sources(a):
                try:
                    resp = await http_client.get(url, headers={"Cache-Control": "no-cache"})
                    resp.raise_for_status()
                    return ok(extract(resp))
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{name}: {type(exc).__name__}: {exc}")
        last = _last_good_spot.get(a)
        if last and now - last[0] <= SPOT_STALE_OK_SECONDS:
            return last[1]
        raise RuntimeError(f"{a} spot unavailable from all sources - " + "; ".join(errors))

    async def get_fil_spot_price(self) -> float:
        """Return FIL spot price, trying each venue in _FIL_SPOT_SOURCES order.

        FIL is not listed on Deribit, so unlike ETH/BTC its spot has to come
        from outside. It used to come from cryptoprices.cc alone, which froze:
        it served 0.950905 on every request for hours -- straight from origin,
        not just from its 30-minute Cloudflare cache -- while Kraken, OKX,
        Coinbase and CoinGecko all printed 0.98-1.03. A single unmonitored
        source with no cross-check makes that indistinguishable from a quiet
        market, which is why FIL prices silently stopped updating.

        So: real exchanges first, cryptoprices.cc demoted to last resort, and
        every quote bounds-checked before it is accepted. Ordering is
        deliberate -- Coinbase and Kraken are US-reachable, and prod runs on
        Cloud Run us-central1 where Binance returns 451.
        """
        key = "fil_spot"
        now = time.monotonic()
        cached = _cache.get(key)
        if cached and now < cached[0]:
            return cached[1]

        errors: list[str] = []
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as http_client:
            for name, url, extract in _FIL_SPOT_SOURCES:
                try:
                    resp = await http_client.get(url, headers={"Cache-Control": "no-cache"})
                    resp.raise_for_status()
                    price = float(extract(resp))
                    # Catches a source returning 0, a placeholder, or a quote in
                    # the wrong unit -- not normal volatility.
                    if not (FIL_SPOT_MIN <= price <= FIL_SPOT_MAX):
                        raise ValueError(f"implausible price {price}")
                    _cache[key] = (now + CACHE_TTL_SECONDS, price)
                    return price
                except Exception as exc:  # noqa: BLE001 - try the next venue
                    errors.append(f"{name}: {type(exc).__name__}: {exc}")

        raise RuntimeError("FIL spot unavailable from all sources - " + "; ".join(errors))

    async def get_historical_vol_ratio(self, days: int = 30) -> float:
        """Return annualised HV(FIL) / HV(ETH) using CoinGecko daily closes.

        On a failed fetch, returns the last ratio computed in this process, and
        only 1.5 (FIL is typically ~1.5x ETH vol) when there is none. Falling
        straight to 1.5 made every FIL mark jump whenever CoinGecko rate-limited
        a call (3.09 vs 1.5 on 19 Oct 2026).
        """
        global _last_vol_ratio
        cg_url = "https://api.coingecko.com/api/v3/coins/{coin}/market_chart"
        params = {"vs_currency": "usd", "days": days, "interval": "daily"}

        async def _fetch_prices(coin: str) -> list[float]:
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as c:
                resp = await c.get(cg_url.format(coin=coin), params=params)
                resp.raise_for_status()
                return [p[1] for p in resp.json()["prices"]]

        try:
            fil_prices, eth_prices = await asyncio.gather(
                _fetch_prices("filecoin"), _fetch_prices("ethereum"),
            )
        except Exception:
            return _last_vol_ratio or 1.5

        def _ann_vol(prices: list[float]) -> float:
            if len(prices) < 3:
                return 0.0
            log_ret = [math.log(prices[i] / prices[i - 1])
                       for i in range(1, len(prices)) if prices[i - 1] > 0]
            return float(np.std(log_ret) * math.sqrt(365))

        hv_fil = _ann_vol(fil_prices)
        hv_eth = _ann_vol(eth_prices)
        if hv_eth <= 0:
            return _last_vol_ratio or 1.5
        _last_vol_ratio = max(hv_fil / hv_eth, 0.5)  # floor at 0.5x to avoid absurd ratios
        return _last_vol_ratio

    async def get_perpetual_ticker(self) -> PerpetualTicker:
        raw = await self._get("ticker", {"instrument_name": "ETH-PERPETUAL"})
        return PerpetualTicker(
            instrument_name="ETH-PERPETUAL",
            last_price=raw["last_price"],
            mark_price=raw["mark_price"],
            best_bid=raw.get("best_bid_price"),
            best_ask=raw.get("best_ask_price"),
        )

    async def get_option_instruments(
        self,
        expiry_dates: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        instruments = await self._get(
            "get_instruments",
            {"currency": DEFAULT_CURRENCY, "kind": "option"},
        )
        if expiry_dates is None:
            return instruments
        return [
            inst for inst in instruments
            if any(d in inst["instrument_name"] for d in expiry_dates)
        ]

    async def get_option_ticker(self, instrument_name: str) -> OptionTicker:
        raw = await self._get("ticker", {"instrument_name": instrument_name})
        greeks = raw.get("greeks", {})
        return OptionTicker(
            instrument_name=instrument_name,
            mark_price=raw.get("mark_price"),
            mark_iv=raw.get("mark_iv"),
            underlying_price=raw.get("underlying_price"),
            best_bid=raw.get("best_bid_price"),
            best_ask=raw.get("best_ask_price"),
            delta=greeks.get("delta"),
            gamma=greeks.get("gamma"),
            theta=greeks.get("theta"),
            vega=greeks.get("vega"),
            rho=greeks.get("rho"),
        )

    async def get_option_tickers_batch(
        self,
        instrument_names: list[str],
        concurrency: int = 10,
    ) -> dict[str, OptionTicker | None]:
        """Fetch tickers for multiple instruments concurrently.

        Returns a dict mapping instrument_name → OptionTicker (or None if
        the instrument is expired / errored).
        """
        sem = asyncio.Semaphore(concurrency)
        results: dict[str, OptionTicker | None] = {}
        now = time.monotonic()

        async def _fetch_one(name: str) -> None:
            # An OTC strike/expiry Deribit doesn't list answers 400 every time:
            # remember it for a while rather than asking again on every load.
            if _unlisted.get(name, 0.0) > now:
                results[name] = None
                return
            async with sem:
                try:
                    results[name] = await self.get_option_ticker(name)
                except httpx.HTTPStatusError as e:
                    if e.response.status_code == 400:
                        _unlisted[name] = time.monotonic() + UNLISTED_TTL_SECONDS
                    results[name] = None
                except Exception:
                    results[name] = None

        await asyncio.gather(*[_fetch_one(n) for n in instrument_names])
        return results

    async def get_all_option_tickers(
        self,
        expiry_dates: set[str] | None = None,
    ) -> list[OptionTicker]:
        instruments = await self.get_option_instruments(expiry_dates)
        tickers: list[OptionTicker] = []
        for inst in instruments:
            try:
                tk = await self.get_option_ticker(inst["instrument_name"])
                tickers.append(tk)
            except Exception:
                continue  # skip illiquid / errored instruments
        return tickers