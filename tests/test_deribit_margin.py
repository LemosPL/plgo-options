"""Deribit margin limit in the optimizer (optimizer_v3.deribit_margin_used, the LP's
"deribit_margin" constraint): standard margin, each instrument on its own."""

from __future__ import annotations

import numpy as np
import pytest

from plgo_options.optimization.collateral_optimization import CollateralOptimization
from plgo_options.optimization.models import Candidate
from plgo_options.optimization.optimizer_v3 import deribit_margin_used, deribit_short_im_usd

S = 3000.0


def test_short_option_margin_is_deribits_standard_formula():
    # At the money: 15% of spot + mark.
    assert deribit_short_im_usd("C", 3000, S, 200) == pytest.approx(0.15 * S + 200)
    # 300 out of the money: 15% - 10% = 5% left, floor 10%.
    assert deribit_short_im_usd("P", 2700, S, 50) == pytest.approx(0.10 * S + 50)
    # 150 out of the money: 450 - 150 = 300 = 10% exactly; in the money gets no relief.
    assert deribit_short_im_usd("C", 3150, S, 80) == pytest.approx(300 + 80)
    assert deribit_short_im_usd("P", 3300, S, 400) == pytest.approx(0.15 * S + 400)


def test_buying_back_a_short_frees_margin_and_selling_a_long_frees_nothing():
    legs = {"P": {"existing": -100.0, "perp": False, "im": 500.0, "premium": 60.0},
            "C": {"existing": 40.0, "perp": False, "im": 600.0, "premium": 90.0},
            "F": {"existing": -10.0, "perp": True, "im": 120.0, "premium": 0.0}}
    # Buy back 30 of the short puts: -30 x 500. Sell 60 calls: 40 longs go (nothing), 20 short.
    used = deribit_margin_used(legs, {"P": 30.0, "C": -60.0, "F": 25.0})
    assert used["short_usd"] == pytest.approx(-30 * 500 + 20 * 600)
    assert used["premium_usd"] == 0.0
    assert used["perp_usd"] == pytest.approx(120.0 * (15 - 10))
    # Buying through the short into a long pays premium on the long part only.
    assert deribit_margin_used(legs, {"P": 130.0})["premium_usd"] == pytest.approx(30 * 60.0)


def _put(cp="Deribit", existing=0.0):
    return Candidate(expiry_code="25DEC26", expiry_date="2026-12-25", dte=26, strike=2800.0, opt="P",
                     counterparty=cp, iv_pct=60.0, delta=-0.3, gamma=0.0, theta=0.0, vega=2.0,
                     bs_price_usd=60.0, existing_qty=existing)


def _solve(candidates, limit, legs):
    ladder = np.array([2000.0, 2500.0, 2800.0, 3000.0, 3500.0])
    pay = [np.maximum(2800.0 - ladder, 0.0) - 60.0 for _ in candidates]
    target = -100.0 * pay[0]                  # the fit wants 100 short puts
    lp = CollateralOptimization("ETH", sorted({c.counterparty for c in candidates}))
    return lp.optimize(ladder, np.ones(len(ladder)), target, candidates, pay, min_trade_delta=0.0,
                       bid_ask_vol_pts=0.0, max_qty=1000,
                       deribit_margin=None if limit is None else {"limit_usd": limit, "legs": legs})


def test_the_lp_sells_only_what_the_limit_margins():
    im = deribit_short_im_usd("P", 2800, S, 60.0)          # 300 + 60
    legs = {"ETH-25DEC26-2800-P": {"members": [(0, 1.0)], "existing": 0.0, "perp": False,
                                   "im": im, "premium": 60.0}}
    assert _solve([_put()], None, legs)["net_qty"][0] == pytest.approx(-100.0, abs=1e-6)
    r = _solve([_put()], 40 * im, legs)
    assert r["net_qty"][0] == pytest.approx(-40.0, abs=1e-6)


def test_an_existing_short_can_be_added_to_only_within_the_limit():
    im = deribit_short_im_usd("P", 2800, S, 60.0)
    legs = {"ETH-25DEC26-2800-P": {"members": [(0, 1.0)], "existing": -50.0, "perp": False,
                                   "im": im, "premium": 60.0}}
    # 50 held short; the fit wants 100: with room for 10 more, it ends at 60.
    r = _solve([_put(existing=-50.0)], 10 * im, legs)
    assert r["net_qty"][0] == pytest.approx(-10.0, abs=1e-6)


def test_other_counterparties_are_not_limited():
    im = deribit_short_im_usd("P", 2800, S, 60.0)
    legs = {"ETH-25DEC26-2800-P": {"members": [(0, 1.0)], "existing": 0.0, "perp": False,
                                   "im": im, "premium": 60.0}}
    # Same put at Deribit (limited to 0) and at KeyRock: KeyRock takes the whole trade.
    r = _solve([_put(), _put("KeyRock")], 0.0, legs)
    assert r["net_qty"][0] == pytest.approx(0.0, abs=1e-6)
    assert r["net_qty"][1] == pytest.approx(-100.0, abs=1e-6)
