"""OKX vs Deribit report (market_data/okx_report.py) on made-up recorder rows."""

import numpy as np
import pandas as pd
import pytest

from plgo_options.market_data import okx_report as R


def row(venue, tick, bid, bid_amt, ask, ask_amt, fwd, strike=2000.0, cp="C", iv=60.0):
    return {"venue": venue, "tick": tick, "expiry": "2026-12-25", "strike": strike, "cp": cp,
            "bid": bid, "bid_amount": bid_amt, "ask": ask, "ask_amount": ask_amt,
            "mark_iv": iv, "forward": fwd, "ts_ms": 0, "recv_ms": 0}


def test_leg_names_parse():
    assert R.leg_of("ETH-25DEC26-1500-C") == ("2026-12-25", 1500.0, "C")
    assert R.leg_of("ETH-26MAR27-1600-P") == ("2027-03-26", 1600.0, "P")
    assert R.leg_of("ETH-PERPETUAL") is None


def test_okx_first_saves_on_its_touch_and_a_one_sided_book_is_no_price():
    df = pd.DataFrame([
        row("deribit", "2026-12-10T120000", 0.045, 10, 0.050, 10, 2000.0),
        row("okx", "2026-12-10T120000", 0.046, 4, 0.049, 3, 2000.0),
        # Deribit's 08:00 book: a stray bid, no ask -- neither a buy nor a sale there
        row("deribit", "2026-12-11T080000", 0.0095, 1, np.nan, np.nan, 2000.0),
        row("okx", "2026-12-11T080000", 0.046, 4, 0.049, 3, 2000.0),
    ])
    r = R.report(df, [{"instrument": "ETH-25DEC26-2000-C", "side": "buy", "qty": 5}])
    (leg,) = r["legs"]
    fee = 0.0003 * 2000                                   # both venues: 0.03% of the underlying, under the cap
    assert leg["ticks"] == 1                              # the one-sided tick is left out
    assert leg["saving_usd_mean"] == pytest.approx(3 * (100.0 - 98.0))   # OKX's 3 ETH, $2 cheaper each
    assert leg["dbt_cost_usd_mean"] == pytest.approx(5 * (100.0 + fee - 95.0))
    assert leg["touch_fill_dbt_pct"] == 100 and leg["okx_better_pct"] == 100
    assert r["legs_saving_pct"] == pytest.approx(100 * 6 / (5 * 5.6), abs=0.1)
    assert r["coverage"][0]["both_two_sided"] == 0.5     # median over two ticks: 1 then 0


def test_okx_prices_are_moved_to_deribits_forward_by_delta():
    # same ETH quotes, OKX's forward 20 bps higher: its call looks dearer in USD at its own forward,
    # but its delta x the gap comes back on the hedge
    df = pd.DataFrame([row("deribit", "2026-12-10T120000", 0.045, 10, 0.050, 10, 2000.0),
                       row("okx", "2026-12-10T120000", 0.045, 10, 0.050, 10, 2004.0)])
    m = R.net_quotes(df)
    years = (pd.Timestamp("2026-12-25 08:00") - pd.Timestamp("2026-12-10 12:00")).total_seconds() / (365 * 86400)
    delta = float(R.forward_delta("C", 2000.0, 2000.0, 60.0, years))
    assert 0.5 < delta < 0.55
    assert m.ask_usd_okx[0] == pytest.approx(0.050 * 2004.0 + delta * (2000.0 - 2004.0))
    assert m.ask_usd_dbt[0] == pytest.approx(0.050 * 2000.0)
    assert R.basis(m)[0]["fwd_gap_bps_median"] == pytest.approx(20.0)
    assert float(R.forward_delta("P", 2000.0, 2000.0, 60.0, years)) == pytest.approx(delta - 1.0)


def test_markdown_renders_every_section():
    df = pd.DataFrame([row("deribit", "2026-12-10T120000", 0.045, 10, 0.050, 10, 2000.0),
                       row("okx", "2026-12-10T120000", 0.046, 4, 0.049, 3, 2000.0)])
    md = R.markdown(R.report(df, [{"instrument": "ETH-25DEC26-2000-C", "side": "buy", "qty": 5}]))
    for h in ("Coverage", "Basis", "Touch", "edge after fees", "bot's legs", "Per day", "Crossed pairs"):
        assert h in md
    assert R.markdown({}) == "No recorded data.\n"


def test_daily_adds_the_legs_up_per_utc_day():
    df = pd.DataFrame([
        row("deribit", "2026-12-10T120000", 0.045, 10, 0.050, 10, 2000.0),
        row("okx", "2026-12-10T120000", 0.046, 4, 0.049, 3, 2000.0),     # OKX $2 cheaper on 3 ETH: $6
        row("deribit", "2026-12-10T130000", 0.045, 10, 0.050, 10, 2000.0),
        row("okx", "2026-12-10T130000", 0.046, 4, 0.051, 3, 2000.0),     # dearer: nothing saved
        row("deribit", "2026-12-11T120000", 0.045, 10, 0.050, 10, 2000.0),
        row("okx", "2026-12-11T120000", 0.046, 4, 0.049, 3, 2000.0),
    ])
    r = R.report(df, [{"instrument": "ETH-25DEC26-2000-C", "side": "buy", "qty": 5}])
    d10, d11 = r["daily"]
    assert (d10["day"], d10["ticks"], d11["day"], d11["ticks"]) == ("2026-12-10", 2, "2026-12-11", 1)
    assert d10["saving_usd"] == pytest.approx(3.0) and d11["saving_usd"] == pytest.approx(6.0)
    assert d10["dbt_cost_usd"] == d11["dbt_cost_usd"] == pytest.approx(5 * 5.6)
