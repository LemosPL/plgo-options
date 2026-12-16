"""The optimizer offers an exchange only the options it lists (exchange_quotes.listed): OKX's strike
grid is coarser than Deribit's, whose vol surface the candidate strikes come from."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from plgo_options.optimization.base_optimizer import BaseOptimizer
from plgo_options.pricing import exchange_quotes

EXPIRY = date.today() + timedelta(days=30)


def test_okx_ids_become_a_listing_one_sided_or_not():
    code = EXPIRY.strftime("%y%m%d")
    tickers = [{"instId": f"ETH-USD-{code}-1600-C", "bidPx": "", "askPx": ""},   # listed, unquoted
               {"instId": f"ETH-USD-{code}-1600-P"}, {"instId": "ETH-USD-SWAP"}, {"instId": "junk"}]
    assert exchange_quotes.listing(exchange_quotes.okx_names(tickers)) == {
        (EXPIRY, 1600.0, "C"), (EXPIRY, 1600.0, "P")}


def test_listed_is_unknown_without_a_listing_of_today(monkeypatch):
    monkeypatch.setitem(exchange_quotes._LISTED, ("okx", "ETH"), {(EXPIRY, 1600.0, "C")})
    monkeypatch.setitem(exchange_quotes._LOADED_ON, ("okx", "ETH"), date.today())
    assert exchange_quotes.listed("OKX", "ETH", EXPIRY, 1600, "C", date.today()) is True
    assert exchange_quotes.listed(" okx ", "eth", EXPIRY, 1550, "C", date.today()) is False
    assert exchange_quotes.listed("OKX", "ETH", EXPIRY, 1550, "C", date.today() - timedelta(days=1)) is None  # a replay
    assert exchange_quotes.listed("Keyrock", "ETH", EXPIRY, 1550, "C", date.today()) is None


def _optimizer():
    opt = object.__new__(BaseOptimizer)
    opt.spot, opt.asset, opt.asset_precision, opt.positions = 1600.0, "ETH", 0, []
    opt.today = datetime.combine(date.today(), datetime.min.time())
    opt.vol_surface = [{"expiry_code": EXPIRY.strftime("%d%b%y").upper(), "expiry_date": EXPIRY.isoformat(),
                        "dte": 30, "strikes": [1500.0, 1550.0, 1600.0, 1650.0, 1700.0], "ivs": [70.0] * 5}]
    return opt


def test_okx_is_offered_only_its_strikes_deribit_and_otc_every_one(monkeypatch):
    listed_okx = {(EXPIRY, k, o) for k in (1500.0, 1600.0, 1700.0) for o in ("C", "P")}
    monkeypatch.setitem(exchange_quotes._LISTED, ("okx", "ETH"), listed_okx)
    monkeypatch.setitem(exchange_quotes._LOADED_ON, ("okx", "ETH"), date.today())
    monkeypatch.delitem(exchange_quotes._LISTED, ("deribit", "ETH"), raising=False)
    cands = _optimizer()._build_candidates(counterparties=["Deribit", "OKX", "Keyrock"])
    strikes = lambda cp: sorted((c.strike, c.opt) for c in cands if c.counterparty == cp and c.opt != "F")  # noqa: E731
    assert strikes("OKX") == [(1500.0, "P"), (1600.0, "C"), (1600.0, "P"), (1700.0, "C")]
    assert strikes("Deribit") == strikes("Keyrock")
    assert len(strikes("Deribit")) == 6   # 1500/1550/1600 puts, 1600/1650/1700 calls


def test_an_okx_expiry_it_does_not_list_gets_no_okx_legs(monkeypatch):
    monkeypatch.setitem(exchange_quotes._LISTED, ("okx", "ETH"), {(EXPIRY + timedelta(days=7), 1600.0, "C")})
    monkeypatch.setitem(exchange_quotes._LOADED_ON, ("okx", "ETH"), date.today())
    cands = _optimizer()._build_candidates(counterparties=["OKX"])
    assert [c for c in cands if c.opt in ("C", "P")] == []


def test_a_strike_only_okx_lists_is_offered_to_okx_alone_at_the_surfaces_vol(monkeypatch):
    opt = _optimizer()
    opt.vol_surface[0]["ivs"] = [74.0, 72.0, 70.0, 72.0, 74.0]
    listed_okx = {(EXPIRY, 1625.0, "C"), (EXPIRY, 1575.0, "P"), (EXPIRY, 1600.0, "C"),
                  (EXPIRY, 9000.0, "C")}                       # 9000: beyond 4x spot, left out
    monkeypatch.setitem(exchange_quotes._LISTED, ("okx", "ETH"), listed_okx)
    monkeypatch.setitem(exchange_quotes._LOADED_ON, ("okx", "ETH"), date.today())
    monkeypatch.delitem(exchange_quotes._LISTED, ("deribit", "ETH"), raising=False)
    cands = opt._build_candidates(counterparties=["Deribit", "OKX"])
    okx = {(c.strike, c.opt): c for c in cands if c.counterparty == "OKX" and c.opt != "F"}
    assert sorted(okx) == [(1575.0, "P"), (1600.0, "C"), (1625.0, "C")]   # 1625 put not listed
    assert 70.0 < okx[(1625.0, "C")].iv_pct < 72.0 and 70.0 < okx[(1575.0, "P")].iv_pct < 72.0
    assert not [c for c in cands if c.counterparty == "Deribit" and c.strike in (1575.0, 1625.0)]
