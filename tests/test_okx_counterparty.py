"""OKX as a counterparty: its live book priced like Deribit's (exchange_book), its taker
fee, and its own margin limit in the LP, separate from Deribit's."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import numpy as np
import pytest

from plgo_options.optimization.collateral_optimization import CollateralOptimization
from plgo_options.optimization.math_utils import bs_price
from plgo_options.optimization.models import Candidate
from plgo_options.optimization.optimizer_v3 import (EXCHANGE_COSTS_BY_ASSET, deribit_short_im_usd,
                                                    exchange_fee_usd)
from plgo_options.pricing import cpty_pricing, exchange_quotes

F = 2500.0


def _okx_rows(expiry: datetime, now: datetime):
    T = (expiry - now).total_seconds() / (365.25 * 86400)
    code = expiry.strftime("%y%m%d")
    eth = lambda K, opt, v: f"{bs_price(F, K, T, 0.0, v, opt) / F:.10f}"  # noqa: E731
    tickers = [{"instId": f"ETH-USD-{code}-2800-C", "bidPx": eth(2800, "C", 0.60), "askPx": eth(2800, "C", 0.62)},
               {"instId": f"ETH-USD-{code}-2200-P", "bidPx": "", "askPx": eth(2200, "P", 0.70)},  # one-sided
               {"instId": "ETH-USD-261225-1500-C-X", "bidPx": "0.1", "askPx": "0.2"}]             # not an option name
    summary = [{"instId": f"ETH-USD-{code}-2800-C", "fwdPx": str(F)},
               {"instId": f"ETH-USD-{code}-2200-P", "fwdPx": str(F)}]
    return tickers, summary


@pytest.fixture
def loaded(monkeypatch):
    now = datetime.now(timezone.utc)
    d = date.today() + timedelta(days=30)
    expiry = datetime(d.year, d.month, d.day, 8, tzinfo=timezone.utc)
    quotes = exchange_quotes.parse_okx(*_okx_rows(expiry, now), now)
    monkeypatch.setitem(exchange_quotes._QUOTES, ("okx", "ETH"), quotes)
    monkeypatch.setitem(exchange_quotes._LOADED_ON, ("okx", "ETH"), date.today())
    return quotes, 29 / 365.25   # the optimizer's flooring dte, as in test_exchange_pricing


def test_okx_tickers_become_bid_and_ask_vols_at_its_forward(loaded):
    quotes, T = loaded
    assert len(quotes) == 1                          # the one-sided put and the bad name are dropped
    bid, ask = exchange_quotes.lookup("OKX", "ETH", 2800, T, "C")
    assert bid == pytest.approx(60.0, abs=0.05) and ask == pytest.approx(62.0, abs=0.05)
    assert exchange_quotes.lookup("OKX", "ETH", 2200, T, "P") is None


def test_an_okx_leg_is_priced_off_its_book_plus_the_fee(loaded):
    _, T = loaded
    price, iv = cpty_pricing.resolve_price("OKX", "ETH", F, 2800, T, "C", "buy")
    raw = bs_price(F, 2800, T, 0.0, iv / 100.0, "C")
    assert iv == pytest.approx(62.0, abs=0.05)
    assert price == pytest.approx(raw + exchange_quotes.option_fee_usd("OKX", F, raw))
    assert exchange_quotes.option_fee_usd("OKX", F, raw) == exchange_quotes.deribit_option_fee_usd(F, raw)
    assert exchange_quotes.option_fee_usd("KeyRock", F, raw) == 0.0


def _put(cp="OKX", price=60.0):
    return Candidate(expiry_code="25DEC26", expiry_date="2026-12-25", dte=26, strike=2800.0, opt="P",
                     counterparty=cp, iv_pct=60.0, delta=-0.3, gamma=0.0, theta=0.0, vega=2.0,
                     bs_price_usd=price, existing_qty=0.0)


def test_an_okx_leg_on_the_mid_surface_pays_the_fee_and_has_its_costs():
    assert exchange_fee_usd(_put(), 3000.0) == pytest.approx(0.0003 * 3000.0)       # 0.03% of spot
    assert exchange_fee_usd(_put(price=3.0), 3000.0) == pytest.approx(0.125 * 3.0)  # a cheap wing: the cap
    assert set(EXCHANGE_COSTS_BY_ASSET["ETH"]) == {"Deribit", "OKX"}


def _solve(candidates, margins):
    ladder = np.array([2000.0, 2500.0, 2800.0, 3000.0, 3500.0])
    pay = [np.maximum(2800.0 - ladder, 0.0) - 60.0 for _ in candidates]
    lp = CollateralOptimization("ETH", sorted({c.counterparty for c in candidates}))
    return lp.optimize(ladder, np.ones(len(ladder)), -100.0 * pay[0], candidates, pay, min_trade_delta=0.0,
                       bid_ask_vol_pts=0.0, max_qty=1000, exchange_margins=margins)


def test_each_exchange_has_its_own_margin_limit():
    im = deribit_short_im_usd("P", 2800, 3000.0, 60.0)
    leg = lambda j: {"members": [(j, 1.0)], "existing": 0.0, "perp": False, "im": im, "premium": 60.0}  # noqa: E731
    # The same put at Deribit and OKX; the fit wants 100 short. Deribit has room for 30,
    # OKX for 50: each account takes no more than its own limit, 80 in all.
    r = _solve([_put("Deribit"), _put("OKX")],
               [{"venue": "deribit", "limit_usd": 30 * im, "legs": {"D": leg(0)}},
                {"venue": "okx", "limit_usd": 50 * im, "legs": {"O": leg(1)}}])
    assert r["net_qty"][0] >= -30.0 - 1e-6 and r["net_qty"][1] >= -50.0 - 1e-6
    assert r["net_qty"][0] + r["net_qty"][1] == pytest.approx(-80.0, abs=1e-6)


def test_okx_short_margin_is_okxs_formula_at_its_margin_factor():
    from plgo_options.optimization.optimizer_v3 import okx_short_im_usd
    S = 3000.0
    for opt, k, mark in (("C", 3000, 200), ("P", 2700, 50), ("C", 3150, 80), ("P", 3300, 400)):
        assert okx_short_im_usd(opt, k, S, mark, factor=1.0) == pytest.approx(deribit_short_im_usd(opt, k, S, mark))
    assert okx_short_im_usd("C", 3150, S, 80, factor=1.5) == pytest.approx(1.5 * 300 + 80)   # the tier scales the risk part
    assert okx_short_im_usd("C", 3150, S, 80, factor=1.0, forward=3100) == pytest.approx(
        (0.15 - 50 / 3100) * S + 80)                                                         # OTM against the forward


def test_an_okx_perp_is_margined_on_okx_where_the_bot_hedges_it(monkeypatch):
    from plgo_options.optimization import optimizer_v3 as o3
    from plgo_options.optimization.optimizer_v3 import DERIBIT, OKX, OptimizerV3, margin_venue
    assert margin_venue("OKX", "P") == OKX and margin_venue(" okx ", "F") == OKX
    assert margin_venue("Deribit", "F") == DERIBIT and margin_venue("Flowdesk", "C") is None
    monkeypatch.setitem(o3.PERP_IM_PCT, OKX, 2.0)   # 50x on OKX's account (OKX_PERP_IM_PCT)
    opt = object.__new__(OptimizerV3)
    opt.asset, opt.asset_precision, opt.spot = "ETH", 0, 3000.0
    perp = Candidate(expiry_code="PERP", expiry_date="", dte=0, strike=3000.0, opt="F", counterparty="OKX",
                     iv_pct=0.0, delta=1.0, gamma=0.0, theta=0.0, vega=0.0, bs_price_usd=3000.0, existing_qty=0.0)
    cands = [_put("OKX"), perp]
    okx, dbt = opt._deribit_margin_legs(cands, venue=OKX), opt._deribit_margin_legs(cands, venue=DERIBIT)
    put = opt._leg_instrument(cands[0])
    assert list(okx) == [put, "ETH-PERPETUAL"] and dbt == {}
    assert okx["ETH-PERPETUAL"]["perp"] and okx["ETH-PERPETUAL"]["members"] == [(1, 1.0)]
    trades = [{"counterparty": "OKX", "opt": "F", "instrument": "ETH-PERPETUAL", "qty": -10.0, "bs_price_usd": 3000.0},
              {"counterparty": "OKX", "opt": "P", "strike": 2800.0, "instrument": put, "qty": -5.0,
               "bs_price_usd": 60.0},
              {"counterparty": "Deribit", "opt": "F", "instrument": "ETH-PERPETUAL", "qty": 4.0,
               "bs_price_usd": 3000.0}]
    rep_okx, _ = opt._final_margin_report(OKX, 1e9, okx, trades, None, None)
    rep_dbt, _ = opt._final_margin_report(DERIBIT, 1e9, dbt, trades, None, None)
    assert rep_okx["perp_usd"] == pytest.approx(10 * 0.02 * 3000.0) and rep_okx["perp_im_pct"] == 2.0
    assert rep_okx["short_usd"] == pytest.approx(5 * okx_im(2800, 60.0))
    assert rep_okx["margin_factor"] == 1.0 and rep_dbt["margin_factor"] is None
    assert rep_dbt["perp_usd"] == pytest.approx(4 * 0.04 * 3000.0) and rep_dbt["short_usd"] == 0
    assert rep_dbt["perp_im_pct"] == 4.0


def okx_im(strike, mark):
    from plgo_options.optimization.optimizer_v3 import okx_short_im_usd
    return okx_short_im_usd("P", strike, 3000.0, mark)
