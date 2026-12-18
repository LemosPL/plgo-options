"""Counterparty marks near the money: only DEEP in-the-money legs go to intrinsic.

Flowdesk FIL used to price any in-the-money leg at intrinsic on a forward
shaded 4.5% against us, with no time value: a put one cent in the money came
out at 0.0284 while its out-of-the-money neighbour was 0.085. Both the Python
mirror (optimizer) and app.js (Pricing tab) are checked here on the same cases.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from plgo_options.pricing.cpty_pricing import resolve_price

S = 0.4415
T = 98 / 365.25
LEAN = 0.045
APP_JS = Path(__file__).resolve().parents[1] / "src/plgo_options/web/static/app.js"


def _shaded_intrinsic(K, opt, side):
    sign = (1 if side == "buy" else -1) if opt == "C" else (-1 if side == "buy" else 1)
    f = S * (1 + sign * LEAN)
    return max(f - K, 0.0) if opt == "C" else max(K - f, 0.0)


def _py(K, opt, side):
    return resolve_price("Flowdesk", "FIL", S, K, T, opt, side)[0]


# ── node harness: run app.js's own applyCptyPricing ───────────────────────────
def _node():
    for c in (shutil.which("node"), r"C:\Program Files\nodejs\node.exe", "/usr/bin/node"):
        if c and os.path.exists(c):
            return c
    return None


def _extract(src: str, start: str) -> str:
    i = src.index(start)
    j = src.index("{", i) if start.startswith("const") else src.index(") {", i) + 2
    depth = 0
    for k in range(j, len(src)):
        depth += {"{": 1, "}": -1}.get(src[k], 0)
        if depth == 0:
            end = k + 1
            return src[i:end] + (";" if start.startswith("const") else "")
    raise AssertionError(start)


@pytest.fixture(scope="module")
def js_price():
    node = _node()
    if not node:
        pytest.skip("node not available")
    src = APP_JS.read_bytes().decode("utf-8", "replace")
    consts = "\n".join(m.group(0) for m in re.finditer(r"^const CPTY_ITM_\w+ = [\d.]+;", src, re.M))
    lib = "\n".join([
        _extract(src, "function normCdf("), _extract(src, "function pricerBs("),
        _extract(src, "function pricerDelta("), consts,
        _extract(src, "const CPTY_PRICING = {"), _extract(src, "function getCptyMethod("),
        _extract(src, "function applyCptyPricing("),
    ])
    cache = {}

    def price(cases):
        key = json.dumps(cases)
        if key not in cache:
            script = lib + f"""
const m = getCptyMethod("flowdesk", "FIL");
const out = {key}.map(([K, type, side]) => applyCptyPricing(m, {{ spot: {S}, K, T: {T}, type, side }}));
process.stdout.write(JSON.stringify(out));"""
            r = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=60)
            assert r.returncode == 0, r.stderr
            cache[key] = json.loads(r.stdout)
        return cache[key]
    return price


@pytest.fixture(params=["py", "js"])
def price(request, js_price):
    if request.param == "py":
        return lambda cases: [_py(*c) for c in cases]
    return lambda cases: [r["prem"] for r in js_price(cases)]




def test_near_the_money_itm_put_priced_at_flat_vol(price):
    (p,) = price([[0.45, "P", "buy"]])
    assert 0.085 <= p <= 0.105


def test_one_cent_strike_change_does_not_jump(price):
    a, b = price([[0.44, "P", "buy"], [0.45, "P", "buy"]])
    assert abs(b - a) / min(a, b) < 0.15


def test_deep_itm_unchanged(price):
    c, p = price([[0.25, "C", "sell"], [1.20, "P", "sell"]])
    assert round(c, 4) == 0.1716
    assert round(p, 4) == 0.7386


def test_otm_unchanged(price):
    c, p = price([[1.20, "C", "buy"], [0.25, "P", "buy"]])
    assert round(c, 4) == 0.0027
    assert round(p, 4) == 0.0098


@pytest.mark.parametrize("opt", ["C", "P"])
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_sweep_monotonic_and_above_intrinsic(price, opt, side):
    strikes = [round(0.20 + i / 100, 2) for i in range(131)]          # 0.20 .. 1.50
    prices = price([[K, opt, side] for K in strikes])
    for K, p in zip(strikes, prices):
        assert p >= _shaded_intrinsic(K, opt, side) - 1e-12, (K, p)
    for (k0, p0), (k1, p1) in zip(zip(strikes, prices), zip(strikes[1:], prices[1:])):
        if opt == "C":
            assert p1 <= p0 + 1e-12, (k0, p0, k1, p1)                 # calls fall with strike
        else:
            assert p1 >= p0 - 1e-12, (k0, p0, k1, p1)                 # puts rise with strike
        assert abs(p1 - p0) <= 0.01 + 1e-9, (k0, p0, k1, p1)          # continuous: slope <= 1


def test_js_delta_and_label_follow_the_price_rule(js_price):
    near, deep, otm = js_price([[0.45, "P", "buy"], [1.20, "P", "sell"], [0.44, "P", "buy"]])
    assert near["mode"] != "itm" and near["ivShown"] == 95
    assert -0.5 < near["delta"] < -0.35
    assert deep["mode"] == "itm" and deep["ivShown"] == 0 and deep["delta"] == -1
    assert otm["mode"] == "otm" and otm["ivShown"] == 95


def test_keyrock_never_intrinsic_near_the_money():
    # Two-vol rule untouched: the 0.45 put still carries time value at 163% ask.
    p, vol = resolve_price("KeyRock", "FIL", S, 0.45, T, "P", "buy")
    assert vol == 163.0 and p > 0.45 - S + 0.05
