"""Deribit's measured costs fill in for ETH wherever a caller leaves Deribit out."""

from __future__ import annotations

import numpy as np
import pytest

from plgo_options.optimization.collateral_optimization import CollateralOptimization
from plgo_options.optimization.models import Candidate
from plgo_options.optimization.optimizer_v3 import (DEFAULT_BID_ASK_VOL_PTS_BY_ASSET, _structure_leg_costs_usd,
                                                    _with_exchange_costs, exchange_fee_usd)

R = CollateralOptimization._resolve


def test_defaults_give_deribit_its_cost_and_everyone_else_theirs():
    vp = _with_exchange_costs(None, DEFAULT_BID_ASK_VOL_PTS_BY_ASSET["ETH"], "bid_ask_vol_pts", "ETH")
    assert R(vp, "Deribit", 0.75) == 0.3 and R(vp, "Flowdesk", 0.75) == 5.0
    assert R(_with_exchange_costs(None, {"KeyRock": 1.0}, "netting_pct", "ETH"), "Deribit", 1.0) == 0.0
    assert R(_with_exchange_costs(None, {}, "box_fee_bps", "ETH"), "Deribit", 0.0) == 40.0


def test_the_page_values_win_and_fil_has_no_deribit():
    ui = {"Flowdesk": 3.0}                                                # Deribit not on the page
    assert _with_exchange_costs(ui, 5.0, "bid_ask_vol_pts", "ETH") == {"Deribit": 0.3, "OKX": 0.3, "Flowdesk": 3.0}
    assert _with_exchange_costs({"Deribit": 1.0}, 5.0, "bid_ask_vol_pts", "ETH") == {"Deribit": 1.0, "OKX": 0.3}
    assert _with_exchange_costs(2.0, 5.0, "bid_ask_vol_pts", "ETH") == 2.0     # a scalar: everyone
    assert _with_exchange_costs(None, 40.0, "bid_ask_vol_pts", "FIL") == 40.0


def test_a_deribit_spread_pays_each_leg_in_full():
    class Leg:
        def __init__(self, vega):
            self.vega, self.counterparty, self.opt = vega, "Deribit", "C"
    legs = [(Leg(3.0), 100), (Leg(2.5), -100)]                           # a call spread: net vega 50
    netting = _with_exchange_costs(None, {"KeyRock": 1.0}, "netting_pct", "ETH")
    vp = _with_exchange_costs(None, 5.0, "bid_ask_vol_pts", "ETH")
    assert sum(_structure_leg_costs_usd(legs, vp, netting_pct=netting)) == pytest.approx(0.3 * (300 + 250))


def test_a_deribit_roll_unwind_still_pays_the_screen_not_the_rfq_box_price():
    from types import SimpleNamespace
    from plgo_options.optimization.optimizer_v3 import EXCHANGE_COSTS_BY_ASSET, OptimizerV3
    p = SimpleNamespace(net_qty=-10.0, opt="C", strike=1700.0, expiry_date="2026-12-25", counterparty="Deribit",
                        mark_price_usd=470.0, vega=0.0)
    box = _with_exchange_costs(None, {}, "box_fee_bps", "ETH")
    (t,) = OptimizerV3._build_roll_unwind_trades(SimpleNamespace(), "ETH", [p], bid_ask_vol_pts=0.0, box_fee_bps=box)
    roll = EXCHANGE_COSTS_BY_ASSET["ETH"]["Deribit"]["roll_fee_bps"]
    assert roll > box["Deribit"]
    assert t["cost_usd"] == round(10 * 470.0 * roll / 1e4, 2)


S = 1665.0


def _opt(strike, price, vega, cp="Deribit", opt="C"):
    return Candidate(expiry_code="25DEC26", expiry_date="2026-12-25", dte=21, strike=strike, opt=opt,
                     counterparty=cp, iv_pct=70.0, delta=0.3, gamma=0.0, theta=0.0, vega=vega, bs_price_usd=price)


def test_deribits_fee_is_its_own_by_strike_and_nobody_elses():
    assert exchange_fee_usd(_opt(1700, 90.0, 1.6), S) == pytest.approx(0.0003 * S)       # near the money: 0.03%
    assert exchange_fee_usd(_opt(2100, 3.0, 0.4), S) == pytest.approx(0.125 * 3.0)       # a cheap wing: 12.5% cap
    assert exchange_fee_usd(_opt(1700, 90.0, 1.6, cp="KeyRock"), S) == 0.0               # in their price
    assert exchange_fee_usd(_opt(1700, 90.0, 1.6, opt="F"), S) == 0.0                    # a perp: bps of notional
    from dataclasses import replace
    live = replace(_opt(1700, 90.0, 1.6), buy_price_usd=95.0, sell_price_usd=85.0)
    assert exchange_fee_usd(live, S) == 0.0                                              # the live ask has it
    # in vol points, the wing's fee is twice the near-the-money one's
    assert exchange_fee_usd(_opt(2100, 3.0, 0.4), S) / 0.4 > 2 * exchange_fee_usd(_opt(1700, 90.0, 1.6), S) / 1.6


def test_a_deribit_structure_reports_each_legs_fee_on_top_of_the_spread():
    legs = [(_opt(1700, 90.0, 1.6), 100), (_opt(2100, 3.0, 0.4), -100)]
    without = sum(_structure_leg_costs_usd(legs, 0.3, netting_pct=0.0))
    with_fee = sum(_structure_leg_costs_usd(legs, 0.3, netting_pct=0.0, spot=S))
    assert with_fee - without == pytest.approx(100 * (0.0003 * S + 0.125 * 3.0))


def test_the_lp_takes_the_leg_whose_fee_is_lower_when_both_hedge_alike():
    ladder = np.array([1200.0, 1500.0, 1700.0, 1900.0, 2200.0])
    pay = np.maximum(ladder - 1700.0, 0.0) - 90.0
    a, b = _opt(1700, 90.0, 1.6), _opt(1700, 90.0, 1.6)
    lp = CollateralOptimization("ETH", ["Deribit"])
    common = dict(min_trade_delta=0.0, bid_ask_vol_pts=0.0, max_qty=1000)
    r = lp.optimize(ladder, np.ones(len(ladder)), -100.0 * pay, [a, b], [pay, pay], c_fee_usd=[5.0, 0.5], **common)
    assert r["net_qty"][0] == pytest.approx(0.0, abs=1e-6)
    assert r["net_qty"][1] == pytest.approx(-100.0, abs=1e-6)        # the residual is offset by 100 short
    # a fee above what the hedge is worth: nothing trades
    r = lp.optimize(ladder, np.ones(len(ladder)), -100.0 * pay, [a], [pay], c_fee_usd=[1e6], **common)
    assert r["net_qty"][0] == pytest.approx(0.0, abs=1e-6)
