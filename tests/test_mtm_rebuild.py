"""MTM history rebuilt from trades + stored prices (web.mtm_rebuild)."""
from __future__ import annotations

import asyncio
from datetime import date, timedelta

import aiosqlite
import numpy as np
import pytest

from plgo_options.data import price_history as ph
from plgo_options.web import mtm_rebuild as mr

D0 = date(2026, 1, 1)


def _days(n):
    return [D0 + timedelta(days=i) for i in range(n)]


def _flat(px, n=60):
    return {d.isoformat(): px for d in _days(n)}


def _trade(id, **kw):
    t = dict(id=id, trade_id=f"T{id}", counterparty="Wave", trade_date="2026-01-05", side="Sell",
             option_type="Put", expiry="2026-01-20", strike=2000.0, qty=100.0, premium_per=0.0,
             premium_usd=10_000.0, status="expired", ref_spot=2000.0, created_at="2026-01-05 10:00:00")
    t.update(kw)
    return t


def _run(trades, prices, asset="ETH", fwd_rows=(), closes=None, iv=60.0, n=40, eth_prices=None):
    seen = {}
    legs, issues = mr.legs_from_rows(trades, closes or {}, seen)
    fwds = mr.fwds_from_rows(list(fwd_rows), seen)
    eth_iv = {d.isoformat(): iv for d in _days(n)}
    res = mr.rebuild(asset, legs, fwds, prices, eth_prices or prices, eth_iv, D0, D0 + timedelta(days=n - 1))
    return res, legs, issues


def _day(res, iso):
    return next(d for d in res["days"] if d["date"] == iso)


def test_sold_put_marked_then_settled_at_intrinsic():
    prices = _flat(2000.0)
    prices.update({(D0 + timedelta(days=i)).isoformat(): 1900.0 for i in range(10, 60)})
    res, legs, _ = _run([_trade(1, premium_usd=12_000.0)], prices)
    on = _day(res, "2026-01-10")["by_cpty"]["Wave"]
    T = mr.years_to_fix(date(2026, 1, 20), date(2026, 1, 10))
    expect = -100 * float(mr.bs(prices["2026-01-10"], np.array([2000.0]), np.array([T]), np.array([0.6]), np.array([False]))[0])
    assert on["legs"] == 1 and on["options_mtm"] == pytest.approx(expect, abs=0.01)
    assert on["premium_cum"] == 12_000
    # Fixing 08:00 UTC on the 20th uses the 19th's close; from the 20th it is realised.
    after = _day(res, "2026-01-21")["by_cpty"]["Wave"]
    assert after["legs"] == 0 and after["mtm"] == 0
    assert after["realised_cum"] == pytest.approx(-100 * 100.0)
    assert after["pnl"] == pytest.approx(12_000 - 10_000)


def test_daily_pnl_equals_its_attribution_every_day():
    rng = np.random.default_rng(7)
    prices = {d.isoformat(): float(p) for d, p in zip(_days(60), 2000 * np.exp(np.cumsum(rng.normal(0, .03, 60))))}
    trades = [_trade(i, side=rng.choice(["Buy", "Sell"]), option_type=rng.choice(["Call", "Put"]),
                     strike=float(rng.choice([1600, 1800, 2000, 2200, 2400])), qty=float(rng.integers(10, 500)),
                     trade_date=(D0 + timedelta(days=int(rng.integers(0, 30)))).isoformat(),
                     expiry=(D0 + timedelta(days=int(rng.integers(31, 58)))).isoformat(),
                     premium_usd=float(rng.normal(0, 20_000)),
                     counterparty=rng.choice(["Wave", "G20"])) for i in range(40)]
    fwd = [dict(id=1, counterparty="Wave", side="sell", qty=50, forward_price=2100, trade_date="2026-01-08",
                maturity_date="2026-01-30", status="closed", settled_at="2026-01-25T09:00", settled_pnl_usd=1234.0,
                fixing_price=None)]
    res, _, _ = _run(trades, prices, fwd_rows=fwd, n=60)
    for d in res["days"]:
        for c, r in d["by_cpty"].items():
            assert sum(r["attr"].values()) == pytest.approx(r["d_pnl"], abs=0.1), (d["date"], c)


def test_early_close_deleted_and_converted_legs():
    prices = _flat(2000.0)
    trades = [_trade(1, expiry="2026-02-20"),                      # closed early on 01-15 (audit)
              _trade(2, status="deleted"),
              _trade(3, status="converted")]
    res, legs, _ = _run(trades, prices, closes={1: date(2026, 1, 15)})
    assert [l.id for l in legs] == [1] and legs[0].closed_early
    assert _day(res, "2026-01-14")["by_cpty"]["Wave"]["legs"] == 1
    gone = _day(res, "2026-01-15")["by_cpty"]["Wave"]
    assert gone["legs"] == 0 and gone["attr"]["settled"] == 0      # unwound at its own last mark


def test_forward_marks_and_settles_at_its_booked_pnl():
    prices = _flat(2000.0)
    fwd = [dict(id=5, counterparty="KeyRock", side="sell", qty=10, forward_price=2100, trade_date="2026-01-05",
                maturity_date="2026-01-31", status="closed", settled_at="2026-01-20T12:00", settled_pnl_usd=999.0,
                fixing_price=2000.0)]
    res, _, _ = _run([], prices, fwd_rows=fwd)
    assert _day(res, "2026-01-10")["by_cpty"]["KeyRock"]["forward_mtm"] == pytest.approx(1000.0)
    after = _day(res, "2026-01-21")["by_cpty"]["KeyRock"]
    assert after["forwards"] == 0 and after["realised_cum"] == 999.0


def test_implausible_deal_premium_is_rejected_per_deal_not_per_leg():
    prices = _flat(1400.0)
    ok_structure = [_trade(1, side="Buy", option_type="Put", strike=0.72, qty=1e6, premium_usd=-1.365e6,
                           counterparty="Flowdesk", ref_spot=1.0),
                    _trade(2, side="Sell", option_type="Call", strike=0.5, qty=1e6, premium_usd=1.0e6,
                           counterparty="Flowdesk", ref_spot=1.0)]
    typo = [_trade(3, side="Buy", option_type="Call", strike=1700.0, qty=1500.0, premium_usd=-185_904_000.0,
                   premium_per=-123_936.0, counterparty="KeyRock", ref_spot=1400.0)]
    seen = {}
    legs, issues = mr.legs_from_rows(ok_structure + typo, {}, seen)
    by = {l.id: l for l in legs}
    assert by[1].premium == -1.365e6 and by[2].premium == 1.0e6   # structure net is plausible
    assert by[3].premium is None and any("booking error" in i["issue"] for i in issues)
    res, _, _ = _run(typo, prices)
    first = _day(res, "2026-01-05")["by_cpty"]["KeyRock"]
    assert first["attr"]["new"] == pytest.approx(0.0, abs=0.01)    # enters at its own first mark


def test_per_unit_premium_typed_as_usd_is_rebuilt_from_premium_per():
    legs, issues = mr.legs_from_rows([_trade(1, side="Buy", qty=600_000, premium_usd=0.0133, premium_per=-0.0454,
                                             strike=0.7, ref_spot=0.99)], {}, {})
    assert legs[0].premium == pytest.approx(-600_000 * 0.0454)
    assert issues and "per-unit" in issues[0]["issue"]
    # A genuine 1-lot premium below $1 is left alone.
    legs, issues = mr.legs_from_rows([_trade(2, side="Sell", qty=1, premium_usd=0.1767, premium_per=0.1767)], {}, {})
    assert legs[0].premium == pytest.approx(0.1767) and not issues


def test_vol_counterparty_mark_for_flowdesk_fil_and_scaled_dvol_otherwise():
    fil = _flat(1.0, 80)
    eth = _flat(2000.0, 80)
    rng = np.random.default_rng(1)
    for i, d in enumerate(_days(80)):
        fil[d.isoformat()] = float(np.exp(rng.normal(0, .06)))        # ~2x ETH's realised vol
        eth[d.isoformat()] = float(2000 * np.exp(rng.normal(0, .03)))
    trades = [_trade(1, counterparty="Flowdesk", strike=1.0, qty=1e6, expiry="2026-03-15"),
              _trade(2, counterparty="G20", strike=1.0, qty=1e6, expiry="2026-03-15")]
    seen = {}
    legs, _ = mr.legs_from_rows(trades, {}, seen)
    dd = mr.day_detail("FIL", legs, [], fil, eth, {d.isoformat(): 60.0 for d in _days(80)}, date(2026, 3, 1),
                       lambda c: True)
    by = {l["counterparty"]: l for l in dd["legs"]}
    assert by["Flowdesk"]["vol_pct"] == 130.0 and by["Flowdesk"]["vol_source"] == "counterparty mark vol"
    assert by["G20"]["vol_source"] == "DVOL x RV ratio" and 90 < by["G20"]["vol_pct"] < 240


def test_late_bookings_grouped_by_deal():
    trades = [_trade(i, trade_date="2026-11-12", created_at="2026-12-11 21:02:00", counterparty="Flowdesk")
              for i in range(3)] + [_trade(9, trade_date="2026-11-12", created_at="2026-11-13 09:00:00")]
    out = mr.late_bookings(trades, {})
    assert out == [{"counterparty": "Flowdesk", "trade_date": "2026-11-12", "entered": "2026-12-11",
                    "days_late": 29, "legs": 3}]


def test_price_store_exchange_rows_outrank_snapshots():
    async def go():
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await ph.ensure_tables(db)
        await ph._upsert_prices(db, "FIL", [("2026-01-01", 1.0), ("2026-01-02", 1.1)], "Kraken")
        n = await ph._upsert_prices(db, "FIL", [("2026-01-02", 9.9), ("2026-01-03", 1.2)], "snapshot")
        prices = await ph.load_prices(db, "FIL")
        await db.close()
        return n, prices
    n, prices = asyncio.run(go())
    assert n == 1
    assert prices == {"2026-01-01": (1.0, "Kraken"), "2026-01-02": (1.1, "Kraken"), "2026-01-03": (1.2, "snapshot")}


def test_missing_days_carry_the_last_close():
    vals, carried = mr.ffill({"2026-01-01": 1.0, "2026-01-03": 3.0}, _days(4))
    assert vals == [1.0, 1.0, 3.0, 3.0] and carried == [False, True, False, True]
