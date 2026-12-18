"""Portfolio P&L & MTM endpoints."""

from __future__ import annotations

import logging
import math
import re
from datetime import datetime, date

from fastapi import APIRouter, HTTPException
import numpy as np
from scipy.stats import norm

from plgo_options.data.database import get_db
from plgo_options.data.collar_loans import split_collar_loans
from plgo_options.data.trade_repository import list_trades
from plgo_options.data.trades import read_eth_trades, read_fil_trades
from plgo_options.pricing.cpty_pricing import mark_vol_pct
from plgo_options.pricing.options import bs_price
from plgo_options.pricing.vol_surface import VolSmile
from plgo_options.market_data.deribit_client import DeribitClient
# Same repricer OptimizerV3.build_payoffs uses for its before/after curves —
# see `pnl_by_horizon` below for why the matrix needs it.
from plgo_options.optimization.math_utils import bs_vec_bridge
# The perp hedge leg (data/perp_repository.py). routes/perps.py depends only on
# data/ + market_data/, so importing it here doesn't create a cycle.
from plgo_options.data.perp_repository import DEFAULT_VENUE as PERP_VENUE
from plgo_options.web.routes.perps import build_summary as build_perp_summary
from plgo_options.web.routes.forwards import build_forward_book

router = APIRouter()
client = DeribitClient()


def _level_band(signed_qty: float, stop_loss, take_profit) -> tuple[float, float]:
    """Spot band a forward stays open in, from its stop / target (None = no limit)."""
    sl = float(stop_loss) if stop_loss and float(stop_loss) > 0 else None
    tp = float(take_profit) if take_profit and float(take_profit) > 0 else None
    below, above = (sl, tp) if signed_qty > 0 else (tp, sl)
    return (below if below is not None else float("-inf"), above if above is not None else float("inf"))


def _clip_curve(ladder: np.ndarray, ys: list[float], lo: float, hi: float) -> list[float]:
    """A curve frozen past [lo, hi]: beyond a level it keeps its value AT the level."""
    y = np.asarray(ys, dtype=float).copy()
    if math.isfinite(lo):
        y[ladder < lo] = np.interp(lo, ladder, y)
    if math.isfinite(hi):
        y[ladder > hi] = np.interp(hi, ladder, y)
    return np.round(y, 2).tolist()


def _clip_synthetic_levels(enriched: list[dict], synthetics: list[dict], levels: dict,
                           ladder: np.ndarray) -> list[dict]:
    """Synthetic forwards still carried as option legs (a call/put pair at one
    strike, e.g. inside a bigger deal) with a stop / target set on the Forwards
    Monitor (forward_levels under syn:<call>-<put>): both legs' curves are
    frozen past the levels, at every horizon, like a booked forward's (the
    pair is unwound there, so the pair's value stays at its value at the
    level). Returns the pairs it applied to, for the chart's level lines."""
    by_id = {e["id"]: e for e in enriched}
    out = []
    for s in synthetics:
        lv = levels.get(s["key"]) or {}
        signed = s["qty"] * (1.0 if s["side"] == "buy" else -1.0)
        lo, hi = _level_band(signed, lv.get("stop_loss"), lv.get("take_profit"))
        legs = [by_id.get(s["call"]["id"]), by_id.get(s["put"]["id"])]
        if (not math.isfinite(lo) and not math.isfinite(hi)) or None in legs:
            continue
        for e in legs:
            for field in ("payoff_by_horizon", "pnl_by_horizon"):
                e[field] = {h: _clip_curve(ladder, ys, lo, hi) for h, ys in (e.get(field) or {}).items()}
            e["synthetic_levels"] = {"key": s["key"], "stop_loss": lv.get("stop_loss"),
                                     "take_profit": lv.get("take_profit")}
        out.append({"key": s["key"], "call_id": s["call"]["id"], "put_id": s["put"]["id"],
                    "counterparty": s["counterparty"], "side": s["side"], "qty": s["qty"],
                    "strike": s["strike"], "expiry": s["expiry"],
                    "stop_loss": lv.get("stop_loss"), "take_profit": lv.get("take_profit")})
    return out


def _forward_positions(book: dict, ladder: list[float], horizons: list[int],
                       decay_cal: list[dict], spot: float, asset: str) -> list[dict]:
    """Open forwards shaped like /pnl positions: curves over the spot ladder
    per horizon, value qty x (S x (1 + carry x T_rem) - K), T_rem = days left
    after the horizon (cash settlement past maturity).

    A stop loss / take profit (forward_levels, set on Trade Management or the
    Forwards Monitor) closes the forward there: past a level the value is
    frozen at the value AT the level (spot clipped to the band). Long: stop
    below, target above; short: target below, stop above. The ladder is spot
    at the horizon, so a level counts as hit whenever spot is past it."""
    carry = float(book.get("carry") or 0.0)
    out = []
    for t in book.get("trades") or []:
        q, K, dtm = float(t["signed_qty"]), float(t["forward_price"]), float(t["days_to_maturity"])
        lo, hi = _level_band(q, t.get("stop_loss"), t.get("take_profit"))

        def val(S: float, h: float, q=q, K=K, dtm=dtm, lo=lo, hi=hi) -> float:
            T = max(dtm - h, 0.0) / 365.0
            S = min(max(S, lo), hi)
            return q * (S * (1.0 + carry * T) - K)

        curves = {str(h): [round(val(S, h), 2) for S in ladder] for h in horizons}
        out.append({
            "id": -100000 - int(t["id"]),
            "forward_id": t["id"],
            "is_forward": True,
            "counterparty": t["counterparty"],
            "trade_id": t.get("external_ref") or "",
            "trade_date": str(t.get("trade_date") or "")[:10],
            "instrument": f"{asset}-FWD-{str(t['maturity_date'])[:10]}",
            "opt": "F",
            "option_type": "Forward",
            "side": "Long" if q > 0 else "Short",
            "side_raw": t["side"],
            "strike": K,
            "expiry": str(t["maturity_date"])[:10],
            "days_remaining": max(dtm, 0.0),
            "qty": abs(q),
            "net_qty": q,
            "iv_pct": 0.0,
            "delta": (t["delta"] / q) if q else 1.0,
            "gamma": 0.0,
            "theta": (t["theta"] / q) if q else 0.0,
            "vega": 0.0,
            "premium_usd": 0.0,
            "premium_per": 0.0,
            "mark_price_usd": t["fair_forward"],
            "current_mtm": t["mtm"],
            "payoff_by_horizon": curves,
            "pnl_by_horizon": curves,
            "mtm_by_horizon": [round(val(spot, h), 2) for h in MATRIX_HORIZONS],
            "value_path": [round(val(spot, c["days"]), 2) for c in decay_cal],
            "db_status": "active",
            "stop_loss": t.get("stop_loss"),
            "take_profit": t.get("take_profit"),
            "levels": t.get("levels"),
        })
    return out


async def _has_open_forwards(asset: str) -> bool:
    try:
        from plgo_options.data.forward_repository import ensure_tables, list_forwards
        db = await get_db()
        await ensure_tables(db)
        return bool(await list_forwards(db, asset.upper(), ("open",)))
    except Exception:
        return False


async def _ensure_mtm_perp_columns(db) -> None:
    """Add the perp columns to portfolio_mtm_history if this DB predates them.

    init_db runs the same migration at startup; this is the belt-and-braces for
    a DB that was created or swapped in without it (the surrounding CREATE
    TABLE IF NOT EXISTS calls exist for the same reason, and a bare CREATE
    can't add a column to a table that already exists).
    """
    cursor = await db.execute("PRAGMA table_info(portfolio_mtm_history)")
    columns = {row[1] for row in await cursor.fetchall()}
    for name in ("perp_qty", "perp_mtm_usd", "perp_funding_usd", "net_delta",
                 "forward_qty", "forward_mtm_usd", "forward_theta"):
        if name not in columns:
            await db.execute(
                f"ALTER TABLE portfolio_mtm_history ADD COLUMN {name} REAL DEFAULT 0"
            )
    await db.commit()


def bs_greeks(S: float, K: float, T: float, r: float, sigma: float, opt: str):
    """Compute BS greeks (delta, gamma, theta, vega) for a single option."""
    if T <= 0 or sigma <= 0 or S <= 0 or K <= 0:
        return None, None, None, None
    sqrt_T = math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma**2) * T) / (sigma * sqrt_T)
    d2 = d1 - sigma * sqrt_T
    nd1 = norm.pdf(d1)
    if opt == "C":
        delta = norm.cdf(d1)
        theta = (-S * nd1 * sigma / (2 * sqrt_T) - r * K * math.exp(-r * T) * norm.cdf(d2)) / 365.25
    else:
        delta = norm.cdf(d1) - 1
        theta = (-S * nd1 * sigma / (2 * sqrt_T) + r * K * math.exp(-r * T) * norm.cdf(-d2)) / 365.25
    gamma = nd1 / (S * sigma * sqrt_T)
    vega = S * nd1 * sqrt_T / 100  # per 1% IV move
    return delta, gamma, theta, vega

# Spot ladder: $500 to $7000 at $100 intervals
SPOT_LADDER = list(range(500, 7100, 100))

# MTM matrix horizons (days forward from today)
MATRIX_HORIZONS = [30, 45, 60, 90, 120, 150, 180, 270, 360]

# Payoff chart horizons (days forward)
CHART_HORIZONS = [0, 16, 30, 60, 90, 120, 150]

# Columns of the P&L matrix, on both the Portfolio P&L screen and Optimizer v4
# (frontend OPTV2_HORIZONS). The optimizer run computes its own curves over
# sorted(set(chart_horizons) | {0}); keeping the same set here means the two
# matrices are column-for-column comparable.
PNL_MATRIX_HORIZONS = sorted(set(CHART_HORIZONS + [0]))

DEFAULT_IV = 0.80  # 80% fallback


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _safe_float(v) -> float:
    if v is None:
        return 0.0
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _bs_vec(
    spots: np.ndarray, K: float, T: float, r: float, sigma: float, opt: str,
) -> np.ndarray:
    """Vectorised Black-Scholes across an array of spot prices."""
    if T <= 0:
        return np.maximum(spots - K, 0.0) if opt == "C" else np.maximum(K - spots, 0.0)
    d1 = (np.log(spots / K) + (r + 0.5 * sigma**2) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    if opt == "C":
        return spots * norm.cdf(d1) - K * math.exp(-r * T) * norm.cdf(d2)
    return K * math.exp(-r * T) * norm.cdf(-d2) - spots * norm.cdf(-d1)


def _iso_to_date(s: str) -> date | None:
    if not s:
        return None
    try:
        if "T" in s:
            return datetime.fromisoformat(s).date()
        return date.fromisoformat(s)
    except (ValueError, TypeError):
        return None


def _deribit_expiry_to_date(expiry_str: str) -> date:
    return datetime.strptime(expiry_str, "%d%b%y").date()


_DERIBIT_INSTRUMENT_RE = re.compile(
    r"^ETH-(\d{1,2}[A-Z]{3}\d{2})-(\d+)-([CP])$", re.IGNORECASE
)


def _parse_instrument(instrument: str) -> tuple[date, float, str] | None:
    """Parse Deribit instrument name → (expiry_date, strike, opt_type)."""
    m = _DERIBIT_INSTRUMENT_RE.match(instrument.strip().upper())
    if not m:
        return None
    try:
        expiry = datetime.strptime(m.group(1), "%d%b%y").date()
    except ValueError:
        return None
    return expiry, float(m.group(2)), m.group(3)


def _normalize_instrument(instrument: str) -> str:
    """Normalize instrument name to Deribit format.

    Spreadsheet may have 'ETH-02Mar26-3800-C' but Deribit uses 'ETH-2MAR26-3800-C'
    (no leading zero on day, all uppercase).
    """
    parsed = _parse_instrument(instrument)
    if not parsed:
        return instrument.strip().upper()
    expiry_date, strike, opt = parsed
    day = expiry_date.day
    mon = expiry_date.strftime("%b").upper()
    yr = expiry_date.strftime("%y")
    strike_str = str(int(strike)) if strike == int(strike) else str(strike)
    return f"ETH-{day}{mon}{yr}-{strike_str}-{opt}"


def _build_instrument(expiry_date: date, strike: float, opt: str) -> str:
    """Build Deribit-format instrument name from trade fields."""
    day = expiry_date.day
    mon = expiry_date.strftime("%b").upper()
    yr = expiry_date.strftime("%y")
    strike_str = str(int(strike)) if strike == int(strike) else str(strike)
    return f"ETH-{day}{mon}{yr}-{strike_str}-{opt}"


async def _fetch_smiles() -> dict[str, VolSmile]:
    """Fetch all ETH option IVs from Deribit in one call and build vol smiles."""
    summaries = await client._get("get_book_summary_by_currency", {
        "currency": "ETH",
        "kind": "option",
    })

    expiry_data: dict[str, dict[float, list[float]]] = {}
    for s in summaries:
        name = s.get("instrument_name", "")
        mark_iv = s.get("mark_iv")
        if not name or mark_iv is None or mark_iv <= 0:
            continue
        parts = name.split("-")
        if len(parts) < 4:
            continue
        expiry_data.setdefault(parts[1], {}).setdefault(float(parts[2]), []).append(mark_iv)

    smiles: dict[str, VolSmile] = {}
    for exp, strike_ivs in expiry_data.items():
        strikes = sorted(strike_ivs.keys())
        ivs = [float(np.mean(strike_ivs[k])) for k in strikes]
        if len(strikes) >= 2:
            smiles[exp] = VolSmile(strikes, ivs)
    return smiles


def _match_expiry(pos_expiry: str, deribit_map: dict[str, date]) -> str | None:
    pos_date = _iso_to_date(pos_expiry)
    if pos_date is None:
        return None
    best, best_diff = None, 999
    for dexp, ddate in deribit_map.items():
        diff = abs((ddate - pos_date).days)
        if diff < best_diff:
            best_diff, best = diff, dexp
    return best if best_diff <= 7 else None


def _iv_from_surface(
    pos_expiry: str, strike: float,
    smiles: dict[str, VolSmile], deribit_dates: dict[str, date], today: date,
) -> float | None:
    """IV (in %) for any expiry, matching the Pricing tab's lookupSmileIv.

    Exact expiry-date match -> that smile directly. Otherwise interpolate IV
    LINEARLY IN DTE between the two bracketing expiries (term structure), flat
    beyond the ends. Returns None only when the surface is empty, so the caller
    can fall back to DEFAULT_IV.

    This replaces the old "snap to nearest expiry within 7 days, else flat 80%"
    logic, which mispriced off-cycle / long-dated FIL legs by 100%+ versus the
    Pricing tab (FIL IVs run 130-380%, so the 80% fallback was wildly off).
    """
    if not smiles or not deribit_dates:
        return None
    pos_date = _iso_to_date(pos_expiry)
    if pos_date is None:
        return None
    target_dte = (pos_date - today).days

    # Exact expiry-date match -> use that smile (strike interpolation only).
    for code, ddate in deribit_dates.items():
        if ddate == pos_date and code in smiles:
            return float(smiles[code].iv_at(strike))

    pts = sorted(
        ((ddate - today).days, code)
        for code, ddate in deribit_dates.items() if code in smiles
    )
    if not pts:
        return None
    before = after = None
    for dte, code in pts:
        if dte <= target_dte:
            before = (dte, code)
        if dte >= target_dte and after is None:
            after = (dte, code)
    if before is None:
        before = after
    if after is None:
        after = before
    if before == after:
        return float(smiles[before[1]].iv_at(strike))
    rng = after[0] - before[0]
    w = (target_dte - before[0]) / rng if rng > 0 else 0.5
    iv_b = float(smiles[before[1]].iv_at(strike))
    iv_a = float(smiles[after[1]].iv_at(strike))
    return iv_b * (1.0 - w) + iv_a * w


def _leg_iv(
    counterparty: str, asset: str, pos_expiry: str, strike: float, spot: float,
    smiles: dict[str, VolSmile], deribit_dates: dict[str, date], today: date,
) -> float | None:
    """IV (in %) to mark a leg with no live exchange mark: the counterparty's
    own flat mark vol when calibrated (cpty_pricing.CPTY_MARK_VOL — what its
    statements use), else the term-structure surface.

    FIL has no option market: its surface is ETH's smile scaled by FIL/ETH
    realised vol, and tripling ETH's steep short-dated wings marked 11-day FIL
    wings at 260-440% against the brokers' flat ~130% (19 Oct 2026)."""
    mark = mark_vol_pct(counterparty, asset, spot, strike)
    if mark is not None:
        return mark
    return _iv_from_surface(pos_expiry, strike, smiles, deribit_dates, today)


# ---------------------------------------------------------------------------
# Shared market context (reused by /pnl and the Deals/Risk page)
# ---------------------------------------------------------------------------

async def _fallback_spot_from_trade_history(asset: str) -> float | None:
    """Best-effort 'last known' spot price for *asset*, used when the live
    market-data feed (Deribit) is down — e.g. during their own maintenance
    windows, which return a 503 with no retry that would help. Reads the most
    recently entered trade's own reference spot from the DB (falling back to
    the legacy xlsx if the DB has no rows for this asset). Returns None if
    there's no trade history to fall back to at all — callers decide what to
    do with that (portfolio_pnl still fails loudly; build_market_context's
    "never raises" contract means it settles for 0.0).
    """
    try:
        db = await get_db()
        db_trades = await list_trades(db, include_expired=True, include_deleted=False, asset=asset.upper())
        spots = [_safe_float(t.get("ref_spot")) for t in db_trades if _safe_float(t.get("ref_spot")) > 0]
        if spots:
            return spots[-1]
    except Exception:
        pass
    try:
        legacy_trades = read_fil_trades() if asset.upper() == "FIL" else read_eth_trades()
        spots = [_safe_float(t.get("Ref. Spot Price")) for t in legacy_trades if _safe_float(t.get("Ref. Spot Price")) > 0]
        if spots:
            return spots[-1]
    except Exception:
        pass
    return None


async def build_market_context(asset: str) -> dict:
    """Fetch spot + vol smiles for an asset, returning a reusable context.

    Mirrors the market-data fetch inside ``/pnl`` so other endpoints (e.g. the
    Deals/Risk page) price legs with the SAME term-structure IV as the Pricing
    tab. Never raises — falls back to an empty surface so callers can use
    ``DEFAULT_IV``.

    Returns a dict with: ``spot`` (float), ``smiles`` (dict[str, VolSmile]),
    ``deribit_dates`` (dict[str, date]), ``is_fil`` (bool).
    """
    is_fil = asset.upper() == "FIL"
    smiles: dict[str, VolSmile] = {}
    spot = 0.0

    if is_fil:
        try:
            spot = await client.get_fil_spot_price()
        except Exception:
            spot = 3.0
        try:
            eth_smiles = await _fetch_smiles()
            vol_ratio = await client.get_historical_vol_ratio(days=30)
            eth_spot_ref = await client.get_eth_spot_price()
            for exp_code, smile in eth_smiles.items():
                scaled_ivs = [iv * vol_ratio for iv in smile.ivs.tolist()]
                if eth_spot_ref > 0:
                    fil_strikes = [k / eth_spot_ref * spot for k in smile.strikes.tolist()]
                else:
                    fil_strikes = smile.strikes.tolist()
                smiles[exp_code] = VolSmile(fil_strikes, scaled_ivs)
        except Exception:
            pass
    else:
        try:
            spot = await client.get_eth_spot_price()
        except Exception:
            # Leaving spot at its 0.0 default here (this function's documented
            # "never raises" contract) would silently feed a $0 spot into
            # every caller's pricing — worse than the outage itself. Fall back
            # to the most recent trade's own reference spot instead.
            spot = await _fallback_spot_from_trade_history(asset) or 0.0
        try:
            smiles = await _fetch_smiles()
        except Exception:
            smiles = {}

    deribit_dates: dict[str, date] = {}
    for exp in smiles:
        try:
            deribit_dates[exp] = _deribit_expiry_to_date(exp)
        except ValueError:
            continue

    return {"spot": spot, "smiles": smiles, "deribit_dates": deribit_dates, "is_fil": is_fil}


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

def _decay_calendar(today: date, months: int = 13) -> list[dict]:
    """Month-end checkpoints for the decay calendar: "now" then the last day of
    this month and the next ``months - 1``, as days from today."""
    out = [{"label": "now", "days": 0, "date": today.isoformat()}]
    y, m = today.year, today.month
    for _ in range(months):
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
        end = date.fromordinal(date(ny, nm, 1).toordinal() - 1)       # last day of (y, m)
        out.append({"label": end.strftime("%b %y"), "days": (end - today).days, "date": end.isoformat()})
        y, m = ny, nm
    return out


@router.get("/pnl")
async def portfolio_pnl(asset: str = "ETH", include_expired: bool = False,
                        include_collar_loans: bool = False):
    """Return per-trade MTM across spot ladder and time horizons.

    ``include_collar_loans`` defaults to False: the FalconX and Galaxy books are
    borrowing structures, not risk the desk steers, and leaving them in made
    Optimizer v4 fit its target against legs nobody intends to adjust. Every
    consumer of this payload — v4, the agents, collateral, holistic — therefore
    sees the managed book by default. The Optimizer v4 screen has a toggle to
    bring them back; see ``data.collar_loans``.
    """
    is_fil = asset.upper() == "FIL"
    # 1. Read trades from database
    try:
        db = await get_db()
        db_trades = await list_trades(db, include_expired=include_expired, include_deleted=False, asset=asset.upper())
        if not include_collar_loans:
            db_trades, _dropped = split_collar_loans(db_trades)
        # Map DB fields to legacy column names the enrichment loop expects
        trades = []
        for t in db_trades:
            trades.append({
                "Counterparty": t["counterparty"],
                "ID": t["id"],
                "Initial Trade Date": t["trade_date"],
                "Buy / Sell / Unwind": t["side"],
                "Option Type": t["option_type"],
                "Trade_ID": t.get("trade_id", ""),
                "Option Expiry Date": t["expiry"],
                "Days Remaining to Expiry": 0,  # computed live
                "Strike": t["strike"],
                "Ref. Spot Price": t["ref_spot"],
                "% OTM": t["pct_otm"],
                "ETH Options": t["qty"],
                "$ Notional (mm)": t["notional_mm"],
                "Premium per Contract": t["premium_per"],
                "Premium USD": t["premium_usd"],
                "_db_status": t["status"],
            })

        if not trades:
            trades = read_fil_trades() if is_fil else read_eth_trades()

            if not include_expired:
                today = date.today()
                trades = [
                    trade for trade in trades
                    if (
                        _iso_to_date(str(trade.get("Option Expiry Date") or ""))
                        and _iso_to_date(str(trade.get("Option Expiry Date") or "")) >= today
                    )
                ]
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read trades: {e}")

    # A book holding only forwards (Forwards screen) is still a book: carry on
    # with no option legs rather than 404, so collateral, the optimizer, the
    # risk report and the agents still see the forwards.
    has_forwards = await _has_open_forwards(asset)
    if not trades and not has_forwards:
        raise HTTPException(status_code=404, detail="No trades found")

    # 2. Fetch market data — spot, smiles (for scenario curves), and batch tickers
    smiles = {}
    tickers = {}
    stale_spot = False
    # Set when the vol-smile fetch fails (e.g. Deribit maintenance): smiles
    # stay empty, so vol_surface comes back empty and every IV falls back to
    # DEFAULT_IV. Surfaced so the UI can say so instead of quietly offering
    # no maturities.
    vol_surface_error: str | None = None

    if is_fil:
        # FIL: fetch live spot + ETH vol surface scaled by HV ratio
        try:
            eth_spot = await client.get_fil_spot_price()
        except Exception:
            spots_from_trades = [_safe_float(t.get("Ref. Spot Price")) for t in trades if _safe_float(t.get("Ref. Spot Price")) > 0]
            eth_spot = spots_from_trades[0] if spots_from_trades else 3.0
            stale_spot = True

        # Build FIL vol surface = ETH vol surface × (FIL HV / ETH HV)
        # Project strikes from ETH moneyness to FIL price space
        try:
            eth_smiles = await _fetch_smiles()
            vol_ratio = await client.get_historical_vol_ratio(days=30)
            eth_spot_ref = await client.get_eth_spot_price()
            for exp_code, smile in eth_smiles.items():
                scaled_ivs = [iv * vol_ratio for iv in smile.ivs.tolist()]
                if eth_spot_ref > 0:
                    fil_strikes = [k / eth_spot_ref * eth_spot for k in smile.strikes.tolist()]
                else:
                    fil_strikes = smile.strikes.tolist()
                smiles[exp_code] = VolSmile(fil_strikes, scaled_ivs)
        except Exception as e:
            vol_surface_error = str(e).splitlines()[0] if str(e) else type(e).__name__  # fall back to DEFAULT_IV
    else:
        try:
            eth_spot = await client.get_eth_spot_price()
        except Exception as e:
            # No retry helps here — this is typically Deribit's own maintenance
            # window (a 503 with no retry-after that would make retrying
            # useful), not a transient blip. Fall back to the most recent
            # trade's own reference spot rather than blocking the whole
            # portfolio view — flagged via stale_spot so the UI can warn this
            # isn't a live mark. Searches full trade history (not just
            # `trades`, which honors include_expired and can be active-only —
            # active trades don't always have ref_spot populated, so scoping
            # the fallback to them can leave nothing to fall back to even
            # when older trades have perfectly good history). Only re-raise
            # if there's truly no trade anywhere to fall back to.
            fallback_spot = await _fallback_spot_from_trade_history(asset)
            if fallback_spot is None:
                raise HTTPException(status_code=502, detail=f"Market data error (no fallback spot available): {e}")
            eth_spot = fallback_spot
            stale_spot = True
        try:
            smiles = await _fetch_smiles()
        except Exception as e:
            vol_surface_error = str(e).splitlines()[0] if str(e) else type(e).__name__  # fall back to DEFAULT_IV, same as the FIL branch above

        # Collect unique Deribit instrument names for batch ticker fetch.
        #
        # Only instruments that are still LISTED. An expired option has no
        # ticker by definition, so asking for one is a request that can only
        # fail — and it fails slowly: Deribit errors on a delisted instrument
        # and _get retries with backoff before giving up. With
        # include_expired=true on a book whose trades have all rolled off, that
        # was the entire cost of the request: 77 expired ETH options took 23.6s,
        # every second of it spent waiting for tickers that cannot exist. The
        # enrichment loop below already prices a no-ticker expired option at
        # intrinsic, so nothing downstream needs the failed lookup.
        today_for_tickers = date.today()
        unique_instruments: set[str] = set()
        for t in trades:
            opt_code = "C" if "call" in str(t.get("Option Type") or "").lower() else "P"
            strike_val = _safe_float(t.get("Strike"))
            expiry_dt = _iso_to_date(str(t.get("Option Expiry Date") or ""))
            if expiry_dt and strike_val > 0 and expiry_dt >= today_for_tickers:
                unique_instruments.add(_build_instrument(expiry_dt, strike_val, opt_code))

        # Batch-fetch tickers for live greeks / mark price
        if unique_instruments:
            try:
                tickers = await client.get_option_tickers_batch(list(unique_instruments))
            except Exception:
                pass  # graceful degradation — fall back to BS

    # Deribit expiry → date mapping (for smile matching)
    deribit_dates: dict[str, date] = {}
    for exp in smiles:
        try:
            deribit_dates[exp] = _deribit_expiry_to_date(exp)
        except ValueError:
            continue

    today = date.today()
    decay_cal = _decay_calendar(today)

    # 3. Enrich each trade
    enriched = []
    # Use correct spot ladder for payoff computation per asset
    # $0.20 to $4.50 at $0.10. Was $3.00: the FIL view's range (2.5-4) and
    # upside target ($4) sat past the top, so nothing could test them.
    FIL_SPOT_LADDER = [round(0.2 + i * 0.1, 2) for i in range(44)]
    active_ladder = FIL_SPOT_LADDER if is_fil else SPOT_LADDER
    spot_arr = np.array(active_ladder, dtype=float)
    all_horizons = sorted(set(CHART_HORIZONS + MATRIX_HORIZONS + [0]))

    for idx, t in enumerate(trades):
        # Extract spreadsheet fields
        counterparty = str(t.get("Counterparty") or "").strip()
        db_id = t.get("ID")
        trade_date = str(t.get("Initial Trade Date") or "").strip()
        side_raw = str(t.get("Buy / Sell / Unwind") or "").strip()
        option_type_raw = str(t.get("Option Type") or "").strip()
        trade_id_str = str(t.get("Trade_ID") or "").strip()
        expiry_raw = str(t.get("Option Expiry Date") or "").strip()
        strike = _safe_float(t.get("Strike"))
        ref_spot = _safe_float(t.get("Ref. Spot Price"))
        pct_otm = _safe_float(t.get("% OTM"))
        qty = _safe_float(t.get("ETH Options"))
        notional_mm = _safe_float(t.get("$ Notional (mm)"))
        premium_per = _safe_float(t.get("Premium per Contract"))
        premium_usd = _safe_float(t.get("Premium USD"))

        if strike <= 0 or qty <= 0:
            continue

        # Derive side sign and opt code
        opt = "C" if "call" in option_type_raw.lower() else "P"
        side_lower = side_raw.lower()
        if side_lower in ("buy", "long"):
            sign = 1.0
            side_label = "Long"
        elif side_lower in ("sell", "short"):
            sign = -1.0
            side_label = "Short"
        elif side_lower == "unwind":
            sign = -1.0
            side_label = "Unwind"
        else:
            sign = 1.0
            side_label = side_raw

        signed_qty = sign * qty

        # ------------------------------------------------------------------
        # Build correct instrument name from trade's own fields
        # (Trade_ID is a deal-level ID, not per-option)
        # ------------------------------------------------------------------
        expiry_date = _iso_to_date(expiry_raw)
        if expiry_date:
            prefix = "FIL" if is_fil else "ETH"
            instrument = _build_instrument(expiry_date, strike, opt).replace("ETH-", f"{prefix}-") if not is_fil else f"FIL-{expiry_date.strftime('%d%b%y').upper()}-{int(strike) if strike == int(strike) else strike}-{opt}"
            days_rem = max((expiry_date - today).days, 0)
        else:
            instrument = trade_id_str  # fallback
            days_rem = max(_safe_float(t.get("Days Remaining to Expiry")), 0)

        # ------------------------------------------------------------------
        # Deribit ticker → live IV, greeks, mark price
        # ------------------------------------------------------------------
        ticker = tickers.get(instrument)

        if ticker and ticker.mark_price is not None:
            # Deribit mark_price is in ETH — convert to USD
            deribit_mark_usd = ticker.mark_price * eth_spot
            iv_pct = ticker.mark_iv if ticker.mark_iv else DEFAULT_IV * 100
            delta = ticker.delta
            gamma = ticker.gamma
            theta = ticker.theta
            vega = ticker.vega
        else:
            # No Deribit ticker — compute from BS / smile
            deribit_mark_usd = None
            # IV from the vol surface, interpolated across the term structure —
            # same method as the Pricing tab. Fall back to DEFAULT_IV only when
            # the surface is entirely empty.
            surf_iv = _leg_iv(counterparty, asset, expiry_raw, strike, eth_spot, smiles, deribit_dates, today)
            iv_pct = surf_iv if surf_iv is not None else DEFAULT_IV * 100
            # Compute BS greeks as fallback
            T_bs = max(days_rem, 0) / 365.25
            delta, gamma, theta, vega = bs_greeks(eth_spot, strike, T_bs, 0.0, iv_pct / 100.0, opt)

        sigma = iv_pct / 100.0

        # ------------------------------------------------------------------
        # Current value per contract (USD)
        # ------------------------------------------------------------------
        if deribit_mark_usd is not None:
            cur_value_per = deribit_mark_usd
        else:
            # Fall back to BS for expired / unavailable instruments
            T_now = max(days_rem, 0) / 365.25
            cur_value_per = bs_price(eth_spot, strike, T_now, 0.0, sigma, opt)

        # For expired options with no ticker, use intrinsic
        if days_rem == 0 and deribit_mark_usd is None:
            cur_value_per = max(eth_spot - strike, 0) if opt == "C" else max(strike - eth_spot, 0)
            delta = (1.0 if eth_spot > strike else 0.0) if opt == "C" else (-1.0 if eth_spot < strike else 0.0)
            gamma = 0.0
            theta = 0.0
            vega = 0.0

        # ------------------------------------------------------------------
        # MTM = signed_qty * current_value (mark-to-market value)
        # ------------------------------------------------------------------
        cur_mtm = signed_qty * cur_value_per

        # Live % OTM based on current spot
        pct_otm_live = round((strike / eth_spot - 1) * 100, 1) if eth_spot > 0 else 0.0

        # Live notional based on current spot
        notional_live = round(qty * eth_spot, 2)

        # ------------------------------------------------------------------
        # IV for scenario curves: prefer Deribit ticker, fall back to smile
        # ------------------------------------------------------------------
        scenario_sigma = sigma
        if not (ticker and ticker.mark_iv):
            surf_iv = _leg_iv(counterparty, asset, expiry_raw, strike, eth_spot, smiles, deribit_dates, today)
            if surf_iv is not None:
                scenario_sigma = surf_iv / 100.0

        # ------------------------------------------------------------------
        # MTM at each matrix horizon (at current spot) — FIXED formula
        # ------------------------------------------------------------------
        mtm_horizon = []
        for h in MATRIX_HORIZONS:
            T_h = max(days_rem - h, 0) / 365.25
            if T_h > 0:
                val = bs_price(eth_spot, strike, T_h, 0.0, scenario_sigma, opt)
            else:
                val = max(eth_spot - strike, 0) if opt == "C" else max(strike - eth_spot, 0)
            mtm_horizon.append(round(signed_qty * val, 2))

        # Decay calendar (13 Oct 2026): the position's value now and at each
        # month-end at today's spot and vol, so the time value lost in each
        # calendar month is a difference - decay speeds up near expiry and
        # stops at it, which a flat theta x days cannot show.
        value_path = []
        for ck in decay_cal:
            T_c = max(days_rem - ck["days"], 0) / 365.25
            if T_c > 0:
                vc = bs_price(eth_spot, strike, T_c, 0.0, scenario_sigma, opt)
            else:
                vc = max(eth_spot - strike, 0) if opt == "C" else max(strike - eth_spot, 0)
            value_path.append(round(signed_qty * vc, 2))

        # ------------------------------------------------------------------
        # Payoff curves across spot ladder — FIXED formula
        # ------------------------------------------------------------------
        trade_payoff: dict[str, list[float]] = {}
        for h in all_horizons:
            T_h = max(days_rem - h, 0) / 365.25
            vals = _bs_vec(spot_arr, strike, T_h, 0.0, scenario_sigma, opt)
            mtm_vals = signed_qty * vals
            trade_payoff[str(h)] = np.round(mtm_vals, 2).tolist()

        # ------------------------------------------------------------------
        # P&L-matrix curves — valued exactly the way OptimizerV3.build_payoffs
        # values its "before" book, so the Portfolio P&L matrix and the
        # Optimizer v4 before matrix agree cell for cell.
        #
        # trade_payoff above uses T_h = max(dte - h, 0): once the horizon
        # passes the option's own expiry it snaps to intrinsic at the pillar
        # spot, which is time-invariant — so every column past a position's
        # DTE repeats the same number. On a book whose longest expiry is ~2
        # months that made 60d/90d/120d/150d identical (the "flat across
        # horizons" the matrix showed). bs_vec_bridge instead prices the
        # payoff at the option's TRUE expiry conditioned on today's spot and
        # the pillar spot (Brownian bridge on log-spot), which keeps moving
        # with h — and is what v4 has always shown.
        #
        # Vol is iv_pct (not scenario_sigma) because iv_pct is the field the
        # optimizer reads off this very payload into Position.iv_pct; the two
        # only differ when Deribit returns a ticker with no mark_iv.
        # ------------------------------------------------------------------
        pnl_payoff: dict[str, list[float]] = {}
        for h in PNL_MATRIX_HORIZONS:
            vals = bs_vec_bridge(eth_spot, spot_arr, strike, days_rem, h, iv_pct / 100.0, opt)
            pnl_payoff[str(h)] = np.round(signed_qty * vals, 2).tolist()

        # Truncate date strings for display
        if "T" in trade_date:
            trade_date = trade_date.split("T")[0]
        expiry_display = expiry_raw.split("T")[0] if "T" in expiry_raw else expiry_raw

        enriched.append({
            "id": t.get("ID", idx),
            "counterparty": counterparty,
            "trade_id": trade_id_str,
            "trade_date": trade_date,
            "side_raw": side_raw,
            "option_type": "Call" if opt == "C" else "Put",
            "instrument": instrument,
            "expiry": expiry_display,
            "days_remaining": days_rem,
            "strike": strike,
            "ref_spot": ref_spot,
            "pct_otm_entry": round(pct_otm * 100, 1) if abs(pct_otm) < 10 else round(pct_otm, 1),
            "qty": qty,
            "notional_mm": round(notional_mm, 2),
            "premium_per": round(premium_per, 2),
            "premium_usd": round(premium_usd, 2),
            # Live-computed fields
            "opt": opt,
            "side": side_label,
            "net_qty": signed_qty,
            "pct_otm_live": pct_otm_live,
            "iv_pct": round(iv_pct, 1),
            "delta": round(delta, 4) if delta is not None else None,
            "gamma": round(gamma, 6) if gamma is not None else None,
            "theta": round(theta, 4) if theta is not None else None,
            "vega": round(vega, 4) if vega is not None else None,
            "mark_price_usd": round(cur_value_per, 2),
            "current_mtm": round(cur_mtm, 2),
            # Collateral the counterparty would call us for on this position:
            # only negative MtM (we owe them) is callable. Matches the
            # per-counterparty liability = Σ max(0, −MtM) used in collateral.py.
            "collateral_call_usd": round(max(0.0, -cur_mtm), 2),
            "notional_live": notional_live,
            "mtm_by_horizon": mtm_horizon,
            "value_path": value_path,
            "payoff_by_horizon": trade_payoff,
            # Bridge-repriced curves for P&L matrices (Portfolio P&L, and
            # OptimizerV2's before matrix/trade delta — see optimizer.py).
            # Charts, and OptimizerV2's own trade candidates before running,
            # keep reading payoff_by_horizon. See above.
            "pnl_by_horizon": pnl_payoff,
            "db_status": t.get("_db_status", "active"),
        })

    if not enriched and not has_forwards:
        raise HTTPException(status_code=404, detail="No valid trades found")

    # 3b. Stop / target on synthetic forwards still booked as options.
    synthetic_levels: list[dict] = []
    try:
        from plgo_options.data.forward_repository import get_levels
        from plgo_options.pricing.forwards import find_synthetic_forwards
        active_rows = [t for t in (db_trades if "db_trades" in locals() else []) if t.get("status") == "active"]
        synthetics = find_synthetic_forwards(active_rows)
        if synthetics:
            levels = await get_levels(await get_db(), asset.upper())
            synthetic_levels = _clip_synthetic_levels(enriched, synthetics, levels, spot_arr)
    except Exception as e:
        logging.getLogger(__name__).warning("synthetic forward levels unavailable: %s", e)

    # 4. Totals
    total_entry = sum(abs(ep["premium_usd"]) for ep in enriched)
    total_mtm = sum(ep["current_mtm"] for ep in enriched)
    horizon_totals = [
        round(sum(ep["mtm_by_horizon"][i] for ep in enriched), 2)
        for i in range(len(MATRIX_HORIZONS))
    ]

    # Portfolio greek totals (only from positions with Deribit data)
    total_delta = sum((ep["delta"] or 0) * ep["net_qty"] for ep in enriched)
    total_gamma = sum((ep["gamma"] or 0) * ep["net_qty"] for ep in enriched)
    total_theta = sum((ep["theta"] or 0) * ep["net_qty"] for ep in enriched)
    total_vega = sum((ep["vega"] or 0) * ep["net_qty"] for ep in enriched)

    # Total collateral counterparties would call across the book (Σ max(0, −MtM)).
    total_collateral_call = sum(ep["collateral_call_usd"] for ep in enriched)

    # 5. Serialize vol smiles for frontend roll pricing
    vol_surface = []
    for exp_code, smile in smiles.items():
        exp_date = deribit_dates.get(exp_code)
        if exp_date is None:
            continue
        dte = max((exp_date - today).days, 0)
        vol_surface.append({
            "expiry_code": exp_code,
            "expiry_date": exp_date.isoformat(),
            "dte": dte,
            "strikes": smile.strikes.tolist(),
            "ivs": smile.ivs.tolist(),  # in % (e.g. 80.0)
        })
    vol_surface.sort(key=lambda x: x["dte"])

    spot_ladder = active_ladder

    # ── Perp hedge leg ────────────────────────────────────────────────────
    # The options book above is only half the position: the optimizer's
    # delta-rehedge step hedges net option delta with perps — each
    # counterparty's delta with a perp at that counterparty, plus any legacy
    # hedge on Binance Futures — and those legs live in their own ledger
    # (data/perp_repository.py) because `trades` can only hold Call/Put legs.
    # Fold the total in here so the delta the desk reads is the one it
    # actually runs, and so the daily snapshot records the hedged book rather
    # than the naked options.
    #
    # Deliberately NOT appended to `positions`: that list feeds the Deals
    # grouping and reconciliation, which are option-only. The perp's MtM is
    # netted into per-counterparty liability by routes/collateral.py from
    # `perp.by_venue`, and the optimizer gets the legs injected explicitly
    # (see routes/optimization.py).
    perp_block = {
        "net_qty": 0.0, "avg_entry": 0.0, "mark_price": 0.0, "notional_usd": 0.0,
        "unrealized_pnl_usd": 0.0, "realized_pnl_usd": 0.0,
        "funding_total_usd": 0.0, "funding_last_30d_usd": 0.0,
        "funding_apr_pct": None, "venue": PERP_VENUE, "by_venue": [], "available": False,
    }
    try:
        perp_summary = await build_perp_summary(asset.upper())
        perp_block = {
            "net_qty": perp_summary["net_qty"],
            "avg_entry": perp_summary["avg_entry"],
            "mark_price": perp_summary["mark_price"],
            "notional_usd": perp_summary["notional_usd"],
            "unrealized_pnl_usd": perp_summary["unrealized_pnl_usd"],
            "realized_pnl_usd": perp_summary["realized_pnl_usd"],
            "funding_total_usd": perp_summary["funding"]["total_usd"],
            "funding_last_30d_usd": perp_summary["funding"]["last_30d_usd"],
            "funding_apr_pct": perp_summary["funding_apr_pct"],
            "total_pnl_usd": perp_summary["total_pnl_usd"],
            "venue": perp_summary["venue"],
            "by_venue": [
                {k: v[k] for k in ("venue", "is_exchange", "net_qty", "avg_entry",
                                   "unrealized_pnl_usd")}
                for v in perp_summary.get("by_venue") or []
            ],
            # False only when the ledger is empty — a Binance outage still
            # leaves the position readable, just without a live mark.
            "available": perp_summary["trade_count"] > 0,
        }
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning("Perp hedge lookup failed: %s", e)

    perp_qty = float(perp_block["net_qty"] or 0.0)
    perp_mtm = float(perp_block["unrealized_pnl_usd"] or 0.0)
    perp_funding = float(perp_block["funding_total_usd"] or 0.0)
    # Cash-settled forwards (Forwards screen): linear like the perp, valued at
    # spot + carry. Shipped per counterparty so collateral, the optimizer and
    # the risk report can each net them in where they belong.
    fwd_book = await build_forward_book(asset.upper(), eth_spot)
    forwards_block = {
        "carry": fwd_book["carry"],
        "totals": fwd_book["totals"],
        "by_counterparty": [
            {k: c[k] for k in ("counterparty", "net_qty", "mtm", "delta", "delta_usd", "theta",
                               "avg_forward_price", "count")}
            for c in fwd_book["by_counterparty"]
        ],
        "trades": [
            {k: t.get(k) for k in ("id", "counterparty", "side", "qty", "signed_qty", "forward_price",
                               "trade_date", "maturity_date", "days_to_maturity", "fair_forward", "mtm",
                               "delta", "delta_usd", "theta", "external_ref", "note", "recon", "source_legs",
                               "stop_loss", "take_profit", "levels")}
            for t in fwd_book["trades"]
        ],
    }
    # Closed / settled forwards: listed (greyed, tagged) on Trade Management,
    # never in a curve or total - those read only the open book above.
    try:
        from plgo_options.data.forward_repository import list_forwards
        done = await list_forwards(await get_db(), asset.upper(), ("closed", "settled"))
    except Exception:
        done = []
    forwards_block["closed"] = [
        {k: r.get(k) for k in ("id", "counterparty", "side", "qty", "forward_price", "trade_date", "maturity_date",
                               "fixing_price", "settled_pnl_usd", "settled_at", "status", "external_ref", "note",
                               "source_legs")}
        for r in done
    ]
    # A forward converted from a call/put pair (forward_trades.source_legs)
    # carries its original option legs, shown under it tagged FORWARD on
    # Trade Management / Portfolio P&L - display only, never in the options book.
    try:
        wanted = sorted({int(x) for f in forwards_block["trades"] + forwards_block["closed"]
                         for x in str(f.get("source_legs") or "").split(",") if x.strip()})
        legs_by_id = {}
        if wanted:
            cur = await (await get_db()).execute(
                "SELECT id, trade_id, trade_date, side, option_type, instrument, expiry, strike, qty, premium_usd, status "
                f"FROM trades WHERE id IN ({','.join('?' * len(wanted))})", wanted)
            legs_by_id = {int(r["id"]): dict(r) for r in await cur.fetchall()}
        for f in forwards_block["trades"] + forwards_block["closed"]:
            f["legs"] = [legs_by_id[int(x)] for x in str(f.get("source_legs") or "").split(",")
                         if x.strip() and int(x) in legs_by_id]
    except Exception as e:
        logging.getLogger(__name__).warning("forward source legs unavailable: %s", e)
    fwd_delta = float(fwd_book["totals"]["delta"] or 0.0)
    forward_positions = _forward_positions(
        fwd_book, [float(x) for x in spot_arr], sorted(set(all_horizons) | set(PNL_MATRIX_HORIZONS)),
        decay_cal, float(eth_spot or 0.0), asset.upper())

    # `total_delta` stays options-only so the stored series keeps meaning what
    # it always meant; net_delta is that plus the hedge (a perp is delta 1 per
    # token by construction) and any forwards.
    net_delta = total_delta + perp_qty + fwd_delta

    # Lazy daily MTM snapshot: write one row per (date, asset) the first time
    # the endpoint is hit on a new UTC day. INSERT OR IGNORE is a no-op if a
    # row already exists, so this is safe to call on every request.
    # Self-heal the table in case the DB was created before this migration shipped.
    try:
        await db.execute(
            """CREATE TABLE IF NOT EXISTS portfolio_mtm_history (
                snapshot_date TEXT NOT NULL,
                asset TEXT NOT NULL,
                spot REAL NOT NULL DEFAULT 0,
                mtm_usd REAL NOT NULL DEFAULT 0,
                position_count INTEGER NOT NULL DEFAULT 0,
                delta REAL DEFAULT 0,
                gamma REAL DEFAULT 0,
                theta REAL DEFAULT 0,
                vega REAL DEFAULT 0,
                perp_qty REAL DEFAULT 0,
                perp_mtm_usd REAL DEFAULT 0,
                perp_funding_usd REAL DEFAULT 0,
                net_delta REAL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (snapshot_date, asset)
            )"""
        )
        await _ensure_mtm_perp_columns(db)
        await db.execute(
            """INSERT OR IGNORE INTO portfolio_mtm_history
                 (snapshot_date, asset, spot, mtm_usd, position_count,
                  delta, gamma, theta, vega,
                  perp_qty, perp_mtm_usd, perp_funding_usd, net_delta,
                  forward_qty, forward_mtm_usd, forward_theta)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                today.isoformat(),
                asset.upper(),
                float(eth_spot or 0),
                round(float(total_mtm), 2),
                len(enriched),
                round(float(total_delta), 4),
                round(float(total_gamma), 6),
                round(float(total_theta), 4),
                round(float(total_vega), 4),
                round(perp_qty, 4),
                round(perp_mtm, 2),
                round(perp_funding, 2),
                round(float(net_delta), 4),
                round(float(fwd_book["totals"]["net_qty"] or 0.0), 4),
                round(float(fwd_book["totals"]["mtm"] or 0.0), 2),
                round(float(fwd_book["totals"]["theta"] or 0.0), 4),
            ),
        )
        # Same lazy daily write, per counterparty: the live marks (skew surface,
        # counterparty mark vols) the rebuilt history is compared against.
        await db.execute(CPTY_SNAPSHOT_SCHEMA)
        by_cp: dict[str, list[float]] = {}
        for ep in enriched:
            b = by_cp.setdefault(str(ep.get("counterparty") or "").strip() or "Unassigned", [0.0, 0.0, 0])
            b[0] += float(ep.get("current_mtm") or 0.0)
            b[2] += 1
        for cpb in fwd_book.get("by_counterparty") or []:
            b = by_cp.setdefault(str(cpb.get("counterparty") or "").strip() or "Unassigned", [0.0, 0.0, 0])
            b[1] += float(cpb.get("mtm") or 0.0)
        for cp_name, (o_mtm, f_mtm, n_legs) in by_cp.items():
            await db.execute(
                """INSERT OR IGNORE INTO portfolio_mtm_cpty_history
                     (snapshot_date, asset, counterparty, spot, options_mtm_usd, forward_mtm_usd, legs)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (today.isoformat(), asset.upper(), cp_name, float(eth_spot or 0),
                 round(o_mtm, 2), round(f_mtm, 2), n_legs))
        await db.commit()
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning("MTM snapshot write failed: %s", e)

    return {
        "asset": asset.upper(),
        "eth_spot": eth_spot,
        "spot_ladder": spot_ladder,
        "matrix_horizons": MATRIX_HORIZONS,
        "decay_calendar": decay_cal,             # checkpoints for positions[].value_path
        "chart_horizons": sorted(set(CHART_HORIZONS + [0])),
        "all_horizons": sorted(set(CHART_HORIZONS + MATRIX_HORIZONS + [0])),
        # Columns of the P&L matrix (same set Optimizer v4 draws).
        "pnl_matrix_horizons": PNL_MATRIX_HORIZONS,
        "vol_surface": vol_surface,
        "vol_surface_error": vol_surface_error,
        "no_live_data": False,
        # True when eth_spot came from a fallback (most recent trade's own
        # reference spot) rather than a live feed — e.g. a Deribit outage/
        # maintenance window. The UI should warn the user this isn't a live
        # mark rather than presenting it as one.
        "stale_spot": stale_spot,
        "positions": enriched,
        "perp": perp_block,
        "forwards": forwards_block,
        # The forwards as position-shaped rows (opt "F", is_forward) for screens
        # that sum positions client-side (optimizer pages before a run). NOT
        # part of `positions`, so nothing that reads positions double-counts
        # them (the optimizer run gets them via _build_perp_positions).
        "forward_positions": forward_positions,
        # Synthetic forwards carried as option legs whose curves stop at a
        # stop / target (see _clip_synthetic_levels); the chart draws the levels.
        "synthetic_levels": synthetic_levels,
        "totals": {
            "total_entry_premium": round(total_entry, 2),
            "current_total_mtm": round(total_mtm, 2),
            "mtm_by_horizon": horizon_totals,
            "portfolio_delta": round(total_delta, 2),
            "portfolio_gamma": round(total_gamma, 4),
            "portfolio_theta": round(total_theta, 2),
            "portfolio_vega": round(total_vega, 2),
            "collateral_call": round(total_collateral_call, 2),
            # Options delta plus the perp hedge — the book's real directional
            # exposure. portfolio_delta above is the options leg alone.
            "perp_qty": round(perp_qty, 4),
            "net_delta": round(net_delta, 2),
            "perp_mtm": round(perp_mtm, 2),
            "perp_funding": round(perp_funding, 2),
            "forward_qty": round(float(fwd_book["totals"]["net_qty"] or 0.0), 4),
            "forward_delta": round(fwd_delta, 4),
            "forward_mtm": round(float(fwd_book["totals"]["mtm"] or 0.0), 2),
            "forward_theta": round(float(fwd_book["totals"]["theta"] or 0.0), 2),
            "forward_notional": round(float(fwd_book["totals"]["notional_usd"] or 0.0), 2),
            # Whole book: options + perp + forwards. current_total_mtm and the
            # portfolio_* greeks above stay options-only.
            "book_mtm": round(total_mtm + perp_mtm + float(fwd_book["totals"]["mtm"] or 0.0), 2),
            "book_theta": round(total_theta + float(fwd_book["totals"]["theta"] or 0.0), 2),
        },
    }


CPTY_SNAPSHOT_SCHEMA = """CREATE TABLE IF NOT EXISTS portfolio_mtm_cpty_history (
    snapshot_date TEXT NOT NULL,
    asset TEXT NOT NULL,
    counterparty TEXT NOT NULL,
    spot REAL NOT NULL DEFAULT 0,
    options_mtm_usd REAL NOT NULL DEFAULT 0,
    forward_mtm_usd REAL NOT NULL DEFAULT 0,
    legs INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (snapshot_date, asset, counterparty)
)"""


# ---------------------------------------------------------------------------
# MTM history rebuilt from trades + stored prices (web.mtm_rebuild)
# ---------------------------------------------------------------------------

_REBUILD_CACHE: dict[tuple, dict] = {}
_LAST_PRICE_REFRESH: dict[str, float] = {}
PRICE_AUTO_REFRESH_S = 3600.0


async def _rebuild_inputs(db, asset: str) -> dict:
    """Everything the rebuild reads, straight from the DB."""
    from plgo_options.data import price_history
    from plgo_options.web import mtm_rebuild as mr

    a = asset.upper()
    cur = await db.execute(
        "SELECT id, trade_id, counterparty, trade_date, side, option_type, expiry, strike, qty, ref_spot, "
        "premium_per, premium_usd, status, updated_at, created_at FROM trades WHERE asset = ?", (a,))
    trades = [dict(r) for r in await cur.fetchall()]
    # Last time each trade was marked expired / deleted (dates an early close).
    closes: dict[int, dict[str, date]] = {}
    cur = await db.execute(
        "SELECT trade_id, new_value, MAX(timestamp) FROM trade_audit_log "
        "WHERE field_changed = 'status' AND new_value IN ('expired', 'deleted') GROUP BY trade_id, new_value")
    for r in await cur.fetchall():
        try:
            d = mr.parse_day(r[2])
            if d:
                closes.setdefault(int(r[0]), {})[r[1]] = d
        except (TypeError, ValueError):
            pass
    try:
        cur = await db.execute("SELECT * FROM forward_trades WHERE asset = ?", (a,))
        fwd_rows = [dict(r) for r in await cur.fetchall()]
    except Exception:  # noqa: BLE001 - no forwards table yet
        fwd_rows = []
    priced = await price_history.load_prices(db, a)              # {date: (close, source)}
    prices = {d: v[0] for d, v in priced.items()}
    eth_prices = prices if a == "ETH" else {d: v[0] for d, v in (await price_history.load_prices(db, "ETH")).items()}
    eth_iv = await price_history.load_vols(db, "ETH")
    fp = (len(trades), max((t.get("updated_at") or "" for t in trades), default=""),
          len(fwd_rows), max((str(f.get("updated_at") or "") for f in fwd_rows), default=""),
          len(prices), max(prices, default=""), len(eth_iv), max(eth_iv, default=""))
    return {"trades": trades, "closes": closes, "fwd_rows": fwd_rows, "prices": prices,
            "price_sources": {d: v[1] for d, v in priced.items()},
            "eth_prices": eth_prices, "eth_iv": eth_iv, "fingerprint": fp}


async def _maybe_refresh_prices(db, force: bool = False) -> dict | None:
    """Pull new daily closes at most hourly, and only when the store is behind."""
    import time as _t
    from datetime import timedelta
    from plgo_options.data import price_history

    await price_history.ensure_tables(db)
    cov = await price_history.coverage(db)
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    behind = any((cov.get(a, {}).get("prices") or {}).get("to", "") < yesterday for a in ("ETH", "FIL"))
    last = _LAST_PRICE_REFRESH.get("all", 0.0)
    if not force and (not behind or _t.monotonic() - last < PRICE_AUTO_REFRESH_S):
        return None
    _LAST_PRICE_REFRESH["all"] = _t.monotonic()
    return await price_history.refresh(db)


async def _run_rebuild(asset: str) -> tuple[dict, dict]:
    from plgo_options.web import mtm_rebuild as mr

    db = await get_db()
    try:
        await _maybe_refresh_prices(db)
    except Exception as e:  # noqa: BLE001 - stale prices still rebuild
        logging.getLogger(__name__).warning("price refresh failed: %s", e)
    inp = await _rebuild_inputs(db, asset)
    key = (asset.upper(), inp["fingerprint"], date.today().isoformat())
    if key in _REBUILD_CACHE:
        return _REBUILD_CACHE[key], inp
    seen: dict[str, str] = {}
    legs, issues = mr.legs_from_rows(inp["trades"], inp["closes"], seen)
    fwds = mr.fwds_from_rows(inp["fwd_rows"], seen)
    if not inp["prices"]:
        raise HTTPException(status_code=503, detail="No stored daily prices yet - press Rebuild prices.")
    starts = [l.start for l in legs] + [f.start for f in fwds]
    first = min(starts) if starts else date.today()
    first_px = mr.parse_day(min(inp["prices"]))
    start = max(first, first_px) if first_px else first
    last_px = mr.parse_day(max(inp["prices"]))
    end = max(last_px or date.today(), start)
    res = mr.rebuild(asset, legs, fwds, inp["prices"], inp["eth_prices"], inp["eth_iv"], start, end)
    res["issues"] = issues
    res["legs_total"] = len(legs)
    res["legs_before_prices"] = sum(1 for l in legs if l.start < start)
    res["closed_early"] = sum(1 for l in legs if l.closed_early)
    res["closed_by_deletion"] = sum(1 for l in legs if "closed by deletion" in l.flags)
    res["forwards_total"] = len(fwds)
    res["late_bookings"] = mr.late_bookings(inp["trades"], seen)
    _REBUILD_CACHE.clear()
    _REBUILD_CACHE[key] = res
    return res, inp


@router.get("/mtm-rebuild")
async def mtm_rebuild(asset: str = "ETH", days: int = 90, include_collar_loans: bool = False):
    """Per-counterparty MTM and P&L, rebuilt day by day from the trades and the
    stored daily prices (see web.mtm_rebuild for the methodology)."""
    from datetime import timedelta
    from plgo_options.data import price_history
    from plgo_options.web import mtm_rebuild as mr

    a = asset.upper()
    days = max(1, min(int(days or 90), 3650))
    res, _inp = await _run_rebuild(a)
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    managed = mr.managed(res["counterparties"], include_collar_loans)
    out_days = []
    for d in res["days"]:
        if d["date"] < cutoff:
            continue
        by = {c: r for c, r in d["by_cpty"].items() if c in managed}
        out_days.append({**{k: v for k, v in d.items() if k != "by_cpty"},
                         "by_cpty": by, "total": mr.totals(d, managed)})

    db = await get_db()
    recorded: list[dict] = []
    try:
        cur = await db.execute(
            "SELECT snapshot_date, spot, mtm_usd, COALESCE(forward_mtm_usd, 0) AS f "
            "FROM portfolio_mtm_history WHERE asset = ? AND snapshot_date >= ? ORDER BY snapshot_date",
            (a, cutoff))
        recorded = [{"date": r[0], "spot": r[1], "mtm": round((r[2] or 0) + (r[3] or 0), 2)}
                    for r in await cur.fetchall()]
    except Exception:  # noqa: BLE001
        pass
    recorded_cpty: dict[str, list[dict]] = {}
    try:
        await db.execute(CPTY_SNAPSHOT_SCHEMA)
        cur = await db.execute(
            "SELECT snapshot_date, counterparty, options_mtm_usd + forward_mtm_usd FROM portfolio_mtm_cpty_history "
            "WHERE asset = ? AND snapshot_date >= ? ORDER BY snapshot_date", (a, cutoff))
        for r in await cur.fetchall():
            recorded_cpty.setdefault(r[1], []).append({"date": r[0], "mtm": round(r[2] or 0, 2)})
    except Exception:  # noqa: BLE001
        pass

    cps = [c for c in res["counterparties"] if c in managed]
    return {
        "asset": a,
        "counterparties": cps,
        "collar_loan_counterparties": [c for c in res["counterparties"] if c not in managed],
        "days": out_days,
        "recorded": recorded,
        "recorded_by_cpty": recorded_cpty,
        "coverage": await price_history.coverage(db),
        "stats": {"legs": res["legs_total"], "forwards": res["forwards_total"],
                  "closed_early": res["closed_early"], "mark_vol_legs": res["mark_vol_legs"],
                  "closed_by_deletion": res.get("closed_by_deletion", 0),
                  "legs_before_prices": res["legs_before_prices"]},
        "issues": res["issues"][:200],
        "late_bookings": [b for b in res.get("late_bookings", [])
                          if b["entered"] >= cutoff and b["counterparty"] in managed][:100],
        "issue_count": len(res["issues"]),
        "methodology": {
            "valuation": "UTC daily close; options fix 08:00 UTC on expiry; r = 0",
            "vol": ("counterparty flat mark vol where calibrated, else "
                    + ("Deribit DVOL (30d ATM implied), flat across strikes" if a == "ETH"
                       else "ETH DVOL x 30d FIL/ETH realised-vol ratio, flat across strikes")),
            "lifecycle": ("legs live from trade date to expiry, or to the day they were marked expired "
                          "early (audit log); a leg deleted within 2 days of entry never existed, one deleted "
                          "later was a position closed on its deletion date; a leg closed and re-entered with the "
                          "same terms and trade date is replaced by the re-entry; converted legs are replaced by "
                          "their forward"),
            "pnl": "lifetime P&L = premiums (signed premium_usd) + settled payoffs + open MTM",
        },
    }


@router.get("/mtm-rebuild/day")
async def mtm_rebuild_day(asset: str, day: str, counterparty: str = ""):
    """Leg-by-leg valuation behind one day of the rebuilt history."""
    from datetime import timedelta
    from plgo_options.web import mtm_rebuild as mr

    d = mr.parse_day(day)
    if d is None:
        raise HTTPException(status_code=400, detail="day must be YYYY-MM-DD")
    db = await get_db()
    inp = await _rebuild_inputs(db, asset)
    seen: dict[str, str] = {}
    legs, _ = mr.legs_from_rows(inp["trades"], inp["closes"], seen)
    fwds = mr.fwds_from_rows(inp["fwd_rows"], seen)
    want = counterparty.replace(" ", "").lower()
    return mr.day_detail(asset, legs, fwds, inp["prices"], inp["eth_prices"], inp["eth_iv"], d,
                         (lambda c: not want or c.replace(" ", "").lower() == want))


@router.post("/mtm-rebuild/refresh-prices")
async def mtm_rebuild_refresh_prices():
    """Pull the daily closes (Kraken / OKX) and ETH DVOL into the store now."""
    from plgo_options.data import price_history

    db = await get_db()
    result = await _maybe_refresh_prices(db, force=True)
    _REBUILD_CACHE.clear()
    return {"refreshed": result, "coverage": await price_history.coverage(db)}


@router.get("/mtm-history")
async def mtm_history(asset: str = "ETH", days: int = 90):
    """Return daily MTM history rows for an asset, plus current/Δ1d/Δ7d.

    Δ1d compares the most recent row to the row immediately before it.
    Δ7d compares the most recent row to the row closest to 7 calendar days
    before it (≥ 7 days back; if none qualifies, returns None).
    """
    from datetime import timedelta

    asset_u = asset.upper()
    days = max(1, min(int(days or 90), 730))
    cutoff = (date.today() - timedelta(days=days)).isoformat()

    try:
        db = await get_db()
        await db.execute(
            """CREATE TABLE IF NOT EXISTS portfolio_mtm_history (
                snapshot_date TEXT NOT NULL,
                asset TEXT NOT NULL,
                spot REAL NOT NULL DEFAULT 0,
                mtm_usd REAL NOT NULL DEFAULT 0,
                position_count INTEGER NOT NULL DEFAULT 0,
                delta REAL DEFAULT 0,
                gamma REAL DEFAULT 0,
                theta REAL DEFAULT 0,
                vega REAL DEFAULT 0,
                perp_qty REAL DEFAULT 0,
                perp_mtm_usd REAL DEFAULT 0,
                perp_funding_usd REAL DEFAULT 0,
                net_delta REAL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (snapshot_date, asset)
            )"""
        )
        await _ensure_mtm_perp_columns(db)
        cursor = await db.execute(
            """SELECT snapshot_date, spot, mtm_usd, position_count,
                      delta, gamma, theta, vega,
                      COALESCE(perp_qty, 0) AS perp_qty,
                      COALESCE(perp_mtm_usd, 0) AS perp_mtm_usd,
                      COALESCE(perp_funding_usd, 0) AS perp_funding_usd,
                      COALESCE(net_delta, delta) AS net_delta,
                      COALESCE(forward_qty, 0) AS forward_qty,
                      COALESCE(forward_mtm_usd, 0) AS forward_mtm_usd,
                      COALESCE(forward_theta, 0) AS forward_theta
               FROM portfolio_mtm_history
               WHERE asset = ? AND snapshot_date >= ?
               ORDER BY snapshot_date ASC""",
            (asset_u, cutoff),
        )
        rows = await cursor.fetchall()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read MTM history: {e}")

    history = [
        {
            "date": r["snapshot_date"],
            "spot": r["spot"],
            "mtm_usd": r["mtm_usd"],
            "position_count": r["position_count"],
            "delta": r["delta"],
            "gamma": r["gamma"],
            "theta": r["theta"],
            "vega": r["vega"],
            # Hedge leg as of that snapshot. `delta` above stays options-only
            # so the pre-hedge series remains comparable; `net_delta` is the
            # exposure the desk actually ran that day.
            "perp_qty": r["perp_qty"],
            "perp_mtm_usd": r["perp_mtm_usd"],
            "perp_funding_usd": r["perp_funding_usd"],
            "net_delta": r["net_delta"],
            "forward_qty": r["forward_qty"],
            "forward_mtm_usd": r["forward_mtm_usd"],
            "forward_theta": r["forward_theta"],
            # Whole book that day: options + perp + forwards.
            "book_mtm_usd": round((r["mtm_usd"] or 0) + (r["perp_mtm_usd"] or 0) + (r["forward_mtm_usd"] or 0), 2),
        }
        for r in rows
    ]

    current = history[-1] if history else None
    prev_day = history[-2] if len(history) >= 2 else None

    delta_1d = None
    if current and prev_day:
        delta_1d = {
            "from_date": prev_day["date"],
            "mtm_change": round(current["mtm_usd"] - prev_day["mtm_usd"], 2),
            "book_mtm_change": round(current["book_mtm_usd"] - prev_day["book_mtm_usd"], 2),
            "spot_change": round((current["spot"] or 0) - (prev_day["spot"] or 0), 4),
        }

    delta_7d = None
    if current:
        target = date.fromisoformat(current["date"]) - timedelta(days=7)
        candidates = [h for h in history if date.fromisoformat(h["date"]) <= target]
        if candidates:
            base = candidates[-1]
            delta_7d = {
                "from_date": base["date"],
                "mtm_change": round(current["mtm_usd"] - base["mtm_usd"], 2),
                "book_mtm_change": round(current["book_mtm_usd"] - base["book_mtm_usd"], 2),
                "spot_change": round((current["spot"] or 0) - (base["spot"] or 0), 4),
            }

    return {
        "asset": asset_u,
        "history": history,
        "current": current,
        "delta_1d": delta_1d,
        "delta_7d": delta_7d,
    }


@router.get("/ticker/{instrument_name:path}")
async def get_instrument_ticker(instrument_name: str):
    """Return live Deribit ticker data for a single instrument (for add-trade)."""
    name = instrument_name.strip().upper()
    if not _DERIBIT_INSTRUMENT_RE.match(name):
        raise HTTPException(status_code=400, detail=f"Invalid instrument name: {name}")

    try:
        eth_spot = await client.get_eth_spot_price()
        ticker = await client.get_option_ticker(name)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Deribit error: {e}")

    parsed = _parse_instrument(name)
    expiry_date = parsed[0] if parsed else None
    days_rem = max((expiry_date - date.today()).days, 0) if expiry_date else 0

    mark_usd = (ticker.mark_price or 0) * eth_spot
    greeks = ticker.model_dump() if hasattr(ticker, "model_dump") else ticker.dict()

    return {
        "instrument_name": name,
        "eth_spot": eth_spot,
        "mark_price_eth": ticker.mark_price,
        "mark_price_usd": round(mark_usd, 2),
        "mark_iv": ticker.mark_iv,
        "delta": ticker.delta,
        "gamma": ticker.gamma,
        "theta": ticker.theta,
        "vega": ticker.vega,
        "days_remaining": days_rem,
        "strike": parsed[1] if parsed else None,
        "opt": parsed[2] if parsed else None,
        "expiry": expiry_date.isoformat() if expiry_date else None,
    }
