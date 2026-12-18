"""Optimizer v2 endpoints."""

from __future__ import annotations

import json
import os
import sys
import traceback
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, field_validator

from plgo_options.web.routes.portfolio import portfolio_pnl
from plgo_options.optimization.optim_usecase import (
    OptimizerRunParams,
    OptimizerUseCase,
)
from plgo_options.data.database import get_db
from plgo_options.data.deal_grouping import compute_composite_ids
from plgo_options.pricing import exchange_quotes
from plgo_options.web.routes.perps import build_summary as perp_summary
from plgo_options.web.routes.risk_report import optimizer_ladder

router = APIRouter()


def _resolve_snapshot_root() -> Path:
    """Pick where saved optimizer snapshots live.

    Resolution order:
      1. SNAPSHOT_DIR env var (explicit override — typically a GCS FUSE mount on Cloud Run).
      2. DB_DIR/optimization_snapshots — if DB_DIR is set, piggyback on the same persistent
         mount that backs the SQLite DB so snapshots survive container restarts for free.
      3. Local repo-relative ./data/optimization_snapshots (dev fallback; ephemeral on Cloud Run).
    """
    snap = os.environ.get("SNAPSHOT_DIR")
    if snap:
        return Path(snap)
    db_dir = os.environ.get("DB_DIR")
    if db_dir:
        return Path(db_dir) / "optimization_snapshots"
    return Path("data/optimization_snapshots")


# Resolved at import time — the same root is used by both the save path and the
# list/download endpoints, so anything written ends up listable.
SNAPSHOT_ROOT = _resolve_snapshot_root()


async def _fetch_collateral_by_cp(book: str, include_collar_loans: bool = False) -> dict[str, dict[str, float]]:
    """Collateral posted against ONE options book, per counterparty per asset
    (counterparty_collateral.book, the same table the Collateral tab edits).
    Per book because that is what backs this book's positions: the headroom
    diagnostic, the collateral floor and the transfer model all read it, and
    the transfer model moves it without touching what backs the other book.
    Collar loans stay out unless the run includes them, matching the
    positions."""
    from plgo_options.data.collar_loans import drop_collar_loans
    db = await get_db()
    try:
        cur = await db.execute(
            "SELECT counterparty, asset, SUM(qty) AS qty FROM counterparty_collateral "
            "WHERE book = ? COLLATE NOCASE GROUP BY counterparty, asset", (book,))
        rows = [dict(r) for r in await cur.fetchall()]
    except Exception:
        return {}
    if not include_collar_loans:
        rows = drop_collar_loans(rows)
    out: dict[str, dict[str, float]] = {}
    for r in rows:
        if r["qty"]:
            by = out.setdefault(str(r["counterparty"]), {})
            a = str(r["asset"]).upper()
            by[a] = by.get(a, 0.0) + float(r["qty"])
    return out


def _linear_qty_by_cp(port: dict) -> dict[str, float]:
    """OTC perp plus forward quantity per counterparty (lower-cased): both
    are linear in spot, so the co-move reprices them the same way."""
    from plgo_options.web.routes.collateral import _otc_forwards, _otc_perps
    out = {k: v["net_qty"] for k, v in _otc_perps(port).items()}
    for k, f in _otc_forwards(port).items():
        out[k] = out.get(k, 0.0) + f["net_qty"]
    return out


async def _aggregate_collateral_inputs(asset: str, include_collar_loans: bool = False) -> dict | None:
    """Inputs for the aggregate collateral view (the Collateral tab's netted
    basis): collateral posted in EVERY book per counterparty, USD prices of the
    assets other than USD/USDC and this book's own, and each counterparty's
    signed MtM in the other book(s), held constant in this book's stress.
    None if anything fails — the run then simply goes without it."""
    try:
        from plgo_options.data.collar_loans import drop_collar_loans
        from plgo_options.web.routes.collateral import COLLATERAL_BOOKS, _gather_portfolio, _net_mtm_by_cp, _otc_perps
        db = await get_db()
        cur = await db.execute(
            "SELECT counterparty, asset, SUM(qty) AS qty FROM counterparty_collateral GROUP BY counterparty, asset")
        rows = [dict(r) for r in await cur.fetchall()]
        if not include_collar_loans:
            rows = drop_collar_loans(rows)
        coll: dict[str, dict[str, float]] = {}
        for r in rows:
            if r["qty"]:
                by = coll.setdefault(str(r["counterparty"]), {})
                by[str(r["asset"]).upper()] = by.get(str(r["asset"]).upper(), 0.0) + float(r["qty"])
        other_mtm: dict[str, float] = {}
        other_books: dict[str, dict] = {}
        for book in COLLATERAL_BOOKS:
            if book.upper() == asset.upper():
                continue
            port = await _gather_portfolio(book)
            for k, v in _net_mtm_by_cp(port, include_forwards=True).items():
                other_mtm[k] = other_mtm.get(k, 0.0) + v
            if not port:
                continue
            # Per-counterparty value of that book across its own spot ladder
            # (each position's horizon-0 curve), plus OTC perp quantities, so
            # the run can reprice it when that asset co-moves (co_move_beta).
            curves: dict[str, list[float]] = {}
            for p in port.get("positions") or []:
                k = str(p.get("counterparty") or "").strip().lower()
                curve = (p.get("pnl_by_horizon") or {}).get("0") or (p.get("payoff_by_horizon") or {}).get("0")
                if k and curve:
                    prev = curves.get(k)
                    curves[k] = [a + b for a, b in zip(prev, curve)] if prev else list(curve)
            other_books[book.upper()] = {
                "spot": float(port.get("eth_spot") or 0.0),
                "ladder": list(port.get("spot_ladder") or []),
                "curves": curves,
                "perp_qty": _linear_qty_by_cp(port),
            }
        return {"collateral_by_cp": coll, "prices": await _collateral_prices(coll, asset) or {},
                "other_book_mtm_by_cp": other_mtm, "other_books": other_books}
    except Exception as e:
        print(f"aggregate collateral: inputs unavailable ({e})")
        return None


async def _collateral_prices(collateral_by_cp: dict, asset: str) -> dict[str, float] | None:
    """USD prices for collateral assets other than USD/USDC and the book's own
    asset (whose price is the run's spot). None when there are none."""
    from plgo_options.web.routes.collateral import USD_ASSETS
    others = sorted({a for by in collateral_by_cp.values() for a in by}
                    - {*USD_ASSETS, asset.upper()})
    if not others:
        return None
    from plgo_options.web.routes.collateral import _effective_prices
    prices, _, _ = await _effective_prices(others)
    return {a: float(prices.get(a, 0.0)) for a in others}


def _collateral_transfer_config(params: "OptimizationParams", posted: dict,
                                prices: dict | None) -> dict | None:
    if not params.enable_collateral_transfers:
        return None
    return {
        "hub": params.collateral_hub,
        "posted": posted,
        "prices": prices or {},
        "carry_pct": params.collateral_carry_pct,
        "horizon_days": params.collateral_horizon_days,
        "buffer_usd": params.collateral_buffer_usd,
        "fee_usd": params.collateral_transfer_fee_usd,
    }


class OptimizationParams(BaseModel):
    asset: str = "ETH"
    # Collar loans (FalconX, Galaxy) are out of the managed book by default;
    # the v4 screen ships with its toggle on and sends true only when a
    # person unticks it. See data.collar_loans.
    include_collar_loans: bool = False
    lam_factor: float = 0.2
    mu_factor: float = 0.0
    target_expiry: str | None = None
    # Cone mode (Optimizer v2 only): sent instead of target_expiry (which is null
    # when this is active). Every listed expiry with dte in [cone_min_dte,
    # cone_max_dte] becomes eligible for new candidates, each scoped to a strike
    # band that widens with that expiry's own ATM vol * sqrt(time-to-expiry). See
    # optimizer_v3.run_lp. None/None (default) = unchanged single-expiry behavior.
    cone_min_dte: int | None = None
    cone_max_dte: int | None = None
    cone_width_sigma: float | None = 1.5
    # Restrict the resolved Cone expiry set to standard exchange quarterlies
    # (last Friday of Mar/Jun/Sep/Dec) only. True by default.
    #
    # Accepts None so a null can't 422 the whole run: the optimizer pages send
    # every cone_* field as null when cone mode is off, and a plain `bool` here
    # rejected that, breaking EVERY non-cone run with an opaque validation
    # error. None is normalised back to the default below rather than passed
    # through, since the engine treats a falsy value as "include weeklies too".
    cone_quarterly_only: bool | None = True

    @field_validator("cone_quarterly_only", mode="after")
    @classmethod
    def _default_quarterly_only(cls, v: bool | None) -> bool:
        return True if v is None else v
    unwind_discount: float = 0.2
    new_position_penalty: float = 0.04
    roll_dte_threshold: int | None = None
    roll_itm_only: bool = False
    collateral_budget_pct: float | None = None
    save_usecase_snapshot: bool = False
    is_replay: bool = False
    # Run the whole optimization as if spot were this price instead of the
    # live mark — candidate strikes, greeks, the target profile anchor, and
    # the payoff ladder all re-center on it (see run_optimizer below; the
    # optimizer engine itself needs no changes, since spot_ladder is already
    # rebuilt fresh from whatever spot it's given on every run). None
    # (default) = live spot, unchanged from before this existed.
    custom_spot: float | None = None
    counterparties: list[str] | None = None
    collateral_tier_free_pct: float | dict[str, float] = 0.0
    collateral_tier_mu: float | dict[str, float] | None = None
    forced_roll_ids: list[int] | None = None
    cash_neutrality_factor: float | dict[str, float] = 0.0
    max_qty: float | None = None
    max_trades: int | None = None
    enable_box_neutralizer: bool = True
    # Post-LP delta cleanup: after the LP's own trades, if the resulting book's
    # net option delta (offset by the current perp holding) still sits outside
    # delta_band_usd, propose one perp trade to flatten it back to zero.
    # Orthogonal to the LP's own shape fit, which rarely reaches for the perp
    # itself. Off by default — a new, opt-in feature until users have tried it.
    enable_delta_rehedge: bool = False
    # False = the run proposes no perp trades: no perp candidates for the LP
    # and no delta re-hedge. A perp already held is left untouched.
    allow_perps: bool = True
    # Band width in USD notional, converted to underlying token units via
    # spot at evaluation time (see optimizer_v3._build_delta_rehedge_trades) —
    # dollar-denominated so the same tolerance means the same real risk on
    # both books regardless of asset (FIL trades near $1, ETH in the
    # thousands) or how far either has moved since. 150,000 approximates the
    # originally ETH-calibrated 75-token band at a representative ETH spot.
    delta_band_usd: float = 150_000.0
    downside_factor: float = 1.0
    # Convex blend [0,1] between fitting today's target (0) and fitting it
    # 90 days forward (1) — see optimizer_v3.run_lp. 0.2 default: mirrors
    # optim_usecase.OptimizerRunParams.t90_weight.
    t90_weight: float = 0.2
    # Power-law tilt on the profile-fit spot_weights (gamma = exp(atm_concentration)):
    # 0 (default) is an exact no-op; >0 concentrates fit pressure at the money;
    # <0 flattens it toward a uniform spread. See optimizer_v3.run_lp.
    atm_concentration: float = 0.0
    # Parametric (auto) target-profile shape overrides — see
    # misc_utils.build_parametric_target_profile_eth. None = engine default.
    # Ignored once manual_target or target_profile_file is set.
    parametric_low_floor_ratio: float | None = None
    parametric_low_floor_payoff: float | None = None
    parametric_trough_payoff: float | None = None
    parametric_high_plateau_ratio: float | None = None
    parametric_high_plateau_payoff: float | None = None
    # Per-counterparty hard loss cap: a counterparty's own (non-rolled book +
    # this run's trades for that CP) may never be worth more than this many
    # dollars less than it is today, at any spot on the ladder — the fleet-wide
    # profile fit above can hide a large single-CP loss if it's netted out by a
    # gain elsewhere in the book, which that counterparty can't see and
    # wouldn't accept. None (default) disables it. Unlike the soft weights
    # above, this is a hard constraint — too tight a cap can make a run
    # infeasible instead of just trading off against a worse fit.
    max_cp_loss_usd: float | dict[str, float] | None = None
    # Carry lever: the book's time decay (value lost at today's spot and vol)
    # over carry_horizon_days. carry_weight charges each dollar of it like a
    # dollar of trading cost (0 = off, the default); max_carry_usd is a hard
    # cap on it (None = no cap) — too tight a cap makes the run infeasible.
    carry_horizon_days: float = 30.0
    carry_weight: float = 0.0
    max_carry_usd: float | None = None
    # Deribit margin: hard limit on the initial margin this run's Deribit legs add (short
    # options at Deribit's standard margin, new longs' premium, the perp), USD. Set it to
    # the Deribit account's available funds, or a share of them. None (default) = no limit.
    deribit_margin_usd: float | None = None
    # OKX margin: the same hard limit for this run's OKX legs, OKX being a separate
    # account (Deribit's standard-margin formula until checked against OKX's). None = no limit.
    okx_margin_usd: float | None = None
    # Carry Lean (0-1): place the book's carry between the run's own solution
    # (0, off) and the lowest carry the other settings allow (1), as a hard
    # cap; combined with max_carry_usd by taking the tighter of the two.
    carry_lean: float = 0.0
    # Keep the aggregate netted collateral balance (Collateral tab basis: every
    # counterparty's whole netting set, all posted collateral, own-asset
    # collateral marked at each spot, free rebalancing) >= 0 at every spot down
    # to this % below today's. None = off; the balance is reported either way.
    survive_drop_pct: float | None = None
    # How much the other assets (ETH, BTC — collateral and the other book) move
    # per 1 move in this book's asset, in the aggregate collateral view. 0 =
    # held constant (default); ~0.3 is ETH's beta to FIL over the past year,
    # 0.6-1.0 a crash where everything falls together.
    co_move_beta: float = 0.0
    # Second fit pillar: "t90" (90 days ahead, default) or "expiry" (the
    # target expiry's own horizon). pillar_anchor: the trades must not lose
    # money at today's spot by that pillar.
    fit_pillar: str = "t90"
    pillar_anchor: bool = False
    # Where the anchor applies: "t90" (90 days ahead) or "expiry" (target
    # expiry), independent of fit_pillar.
    anchor_pillar: str = "t90"
    # Posted collateral (Collateral tab data — USD/USDC + this run's own asset
    # only) is always fetched and reported as cp_worst_case_net in the
    # response, regardless of this flag. Opt-in: when true, that
    # collateral-derived floor ALSO constrains the LP's own trade choices (not
    # just reported) — combined with max_cp_loss_usd by taking whichever is
    # tighter at each spot. Off (default) = informational only, unchanged
    # trade selection from before this existed.
    use_collateral_cap: bool = False
    # Collateral transfer model: collateral posted against this book anywhere
    # but the hub costs carry_pct a year over horizon_days; each counterparty
    # must keep what it would be owed at every spot on the ladder plus
    # buffer_usd, and the run proposes moving the rest to the hub at
    # transfer_fee_usd per transfer. Trades that add liability at a non-hub
    # counterparty pay for the collateral they pin there. Off by default.
    enable_collateral_transfers: bool = False
    collateral_hub: str = "Flowdesk"
    collateral_carry_pct: float = 0.1
    collateral_horizon_days: int = 90
    collateral_buffer_usd: float = 500_000.0
    collateral_transfer_fee_usd: float = 10.0
    # Optional allow-list of DB trade ids: when set, the optimizer's *input book*
    # is scoped to exactly these trades (the "current portfolio" it optimizes
    # against becomes only this subset), instead of the whole asset book. Sourced
    # from a selection of deals on the Deals / Risk screen. None/empty = full book.
    base_trade_ids: list[int] | None = None
    # What the optimizer starts from when counterparties are selected:
    # "portfolio" (default) = the whole asset book, and the selection only says
    # who new trades may be done with ("trade only with G20 to fix the whole
    # book"); "counterparties" = only the selected counterparties' book (their
    # options, forwards and perps) is optimized, and the parametric target's
    # max loss is scaled to that book (see _scope_to_counterparties).
    book_scope: str = "portfolio"
    # Optional user-drawn target payoff the LP fits to, replacing the parametric
    # target. List of {"x": spot, "y": payoff} control points (>=2), interpolated
    # onto the optimizer's spot ladder. None = use the built-in parametric target.
    manual_target: list[dict] | None = None
    # DEPRECATED: the %-of-price bid-ask cost model was replaced by VOL points
    # (bid_ask_vol_pts below). Still accepted for back-compat but no longer drives
    # the optimizer's cost.
    bid_ask_atm_pct: float | dict[str, float] | None = None
    # Per-counterparty transaction cost in VOL POINTS (one-way half-spread). When
    # set, cost = |vega| × VOLpts per executed leg, replacing the %-of-price model.
    # {counterparty: vol_pts} dict (or a flat scalar). None = per-asset default.
    bid_ask_vol_pts: float | dict[str, float] | None = None
    # Netting credit for a multi-leg structure's transaction cost, per
    # counterparty (0-1, or a flat scalar): 1.0 = VOLpts charged on the
    # structure's net vega exposure (a dealer pricing the package off
    # combined risk); 0.0 = every leg priced independently at full VOLpts.
    # None = per-counterparty engine default (see
    # optimizer_v3.DEFAULT_NETTING_PCT_BY_CPTY). Doesn't apply to the box
    # neutralizer — its net-zero vega is a put-call-parity fact, not a
    # netting assumption, and is priced separately via box_fee_bps below.
    netting_pct: float | dict[str, float] | None = None
    # Real execution cost, in basis points of notional, for the box cash
    # neutralizer, per counterparty (or a flat scalar). A box's vega-based
    # cost is provably ~0 (put-call parity), so without this the neutralizer
    # looks free/unlimited despite being 4 real fills against a real
    # bid-ask. A box is economically a synthetic cash loan, priced by
    # dealers as bps of notional (an implied-rate spread), not a flat fee.
    # None = no fee (legacy behavior) until tuned per counterparty.
    box_fee_bps: float | dict[str, float] | None = None
    # Perp/future trading cost, in basis points of notional (price × qty), per
    # counterparty (or a flat scalar). A perp carries zero vega, so the
    # VOLpts model above prices it as free to trade without this. None = engine
    # default (2 bps).
    perp_cost_bps: float | dict[str, float] | None = None
    # Filename of a saved target-profile CSV (in data/) to fit to, e.g.
    # "ETH - target shifted v2.csv". Overridden by manual_target if that is set;
    # None = built-in parametric target.
    target_profile_file: str | None = None
    # When true (default), legs belonging to the same multi-leg "deal" with a
    # counterparty are forced to unwind together (proportionally) rather than
    # letting the LP cherry-pick individual legs, and priced off the deal's
    # net vega. See data.deal_grouping / base_optimizer.get_composite_groups.
    enable_composite_unwind: bool = True
    # Manual composite-grouping overrides from the Deals screen ({counterparty:
    # {leg_id: group_id}}), same shape /api/deals accepts — lets a trader's
    # manual re-grouping there also govern what the optimizer treats as one
    # deal. None/empty = pure auto-detection.
    composite_overrides: dict[str, dict[str, str]] | None = None

async def _build_perp_positions(asset: str, pnl_data: dict) -> list[dict]:
    """The perp hedge as synthetic `opt == "F"` positions, one per venue that
    holds a non-flat position (each OTC counterparty, plus the exchange).

    Shaped to match what optimization/models.py's Position expects, with three
    fields that carry real meaning downstream:

    * ``strike`` = average entry. OptimizerV3 values an "F" leg as
      ``qty * (spot - strike)`` (terminal_payoff_for_position /
      bs_value_for_position), so entry is exactly the basis that makes the
      hedge's payoff curve correct.
    * ``expiry`` far in the future. A perp never expires, and
      _get_roll_positions sweeps in anything whose DTE is under the roll
      threshold — a zero DTE here would put the hedge up for rolling.
    * ``counterparty`` = the venue, spelled the way that counterparty's option
      legs spell it ("KeyRock" vs "Keyrock"), so the rehedge and the
      per-counterparty loss cap see the perp in the same bucket as the options
      it hedges. The exchange venue keeps its own name (PERP_COUNTERPARTY).

    Note it is NOT keyed to match the perp *candidate* in
    get_held_positions() — see the comment there.
    """
    summary = await perp_summary(asset)
    spelling = {str(p.get("counterparty") or "").strip().lower(): p.get("counterparty")
                for p in pnl_data.get("positions") or [] if p.get("counterparty")}
    out = []
    for i, venue_summary in enumerate(summary.get("by_venue") or []):
        venue = str(venue_summary["venue"])
        leg = _perp_position(asset, pnl_data, venue_summary,
                             spelling.get(venue.strip().lower(), venue), pos_id=-1 - i)
        if leg is not None:
            out.append(leg)
    # Cash-settled forwards (Forwards screen) ride along the same way: linear
    # in spot, one leg per counterparty at its net qty and qty-weighted
    # forward price, so the fit, the rehedge, the per-counterparty caps and the
    # collateral ladder all see them. The optimizer never trades them.
    for i, c in enumerate(((pnl_data.get("forwards") or {}).get("by_counterparty")) or []):
        cp = str(c.get("counterparty") or "")
        leg = _perp_position(asset, pnl_data, {
            "net_qty": c.get("net_qty"), "avg_entry": c.get("avg_forward_price"),
            "unrealized_pnl_usd": c.get("mtm"),
        }, spelling.get(cp.strip().lower(), cp), pos_id=-1001 - i)
        if leg is not None:
            leg.update({"instrument": f"{asset}-FWD", "option_type": "Forward", "is_forward": True})
            out.append(leg)
    return out


def _perp_position(asset: str, pnl_data: dict, summary: dict, counterparty: str,
                   pos_id: int) -> dict | None:
    qty = float(summary.get("net_qty") or 0.0)
    if abs(qty) < 1e-9:
        return None
    avg_entry = float(summary.get("avg_entry") or 0.0)
    spot = float(pnl_data.get("spot") or pnl_data.get("eth_spot") or 0.0)
    ladder = pnl_data.get("spot_ladder") or []
    # A perp's value is linear in spot and has no time dimension, so the same
    # curve serves every horizon on both the payoff chart and the P&L matrix.
    curve = [round(qty * (float(s) - avg_entry), 2) for s in ladder]
    horizons = sorted({
        *(pnl_data.get("all_horizons") or []),
        *(pnl_data.get("matrix_horizons") or []),
        *(pnl_data.get("chart_horizons") or []),
        *(pnl_data.get("pnl_matrix_horizons") or []),
    })
    by_horizon = {str(h): curve for h in horizons}
    return {
        "id": pos_id,
        "counterparty": counterparty,
        "instrument": f"{asset}-PERPETUAL",
        "opt": "F",
        "option_type": "Perp",
        "side": "Long" if qty > 0 else "Short",
        "strike": avg_entry,
        "expiry": "2099-12-31",
        "days_remaining": 36500,
        "net_qty": qty,
        "qty": abs(qty),
        "iv_pct": 0.0,
        # Delta 1 per token by construction; a perp carries no gamma, theta or
        # vega, which is why the VOLpts cost model can't price it either.
        "delta": 1.0,
        "gamma": 0.0,
        "theta": 0.0,
        "vega": 0.0,
        "mark_price_usd": float(summary.get("mark_price") or spot),
        "current_mtm": float(summary.get("unrealized_pnl_usd") or 0.0),
        "payoff_by_horizon": by_horizon,
        "pnl_by_horizon": by_horizon,
        "mtm_by_horizon": [round(qty * (spot - avg_entry), 2)
                           for _ in (pnl_data.get("matrix_horizons") or [])],
        "composite_id": None,
        "db_status": "active",
    }


@router.post("/run")
async def run_optimizer(params: OptimizationParams):
    """Gather optimizer inputs, persist a reproducible use case, and run it."""
    print("run_optimizer()")
    try:
        # Matches "Load Risk Profile"'s own /pnl fetch (include_expired defaults to
        # False there) — this used to be harmless since the optimizer discarded
        # whatever positions it was given in favor of a fresh xlsx re-read; now
        # that it uses these positions directly, True here would flood the book
        # with every historically-expired trade as if it were still live.
        pnl_data = await portfolio_pnl(
            asset=params.asset.upper(), include_expired=False,
            include_collar_loans=params.include_collar_loans)
    except HTTPException as e:
        raise HTTPException(
            status_code=e.status_code,
            detail=f"Failed to gather portfolio data for asset {params.asset.upper()}: {e.detail}",
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to gather portfolio data: {e}")

    # Hypothetical spot: override before OptimizerUseCase.from_portfolio_payload
    # reads it. That's the ONE place spot enters the optimizer — it re-derives
    # spot_ladder fresh (still centered on whatever spot it's given, still
    # bounded by the same shared min/max) every call, and every downstream
    # candidate/greek/target-profile calculation reads spot from there, so no
    # other change is needed for the whole run to re-center on it. Existing
    # positions are still the real book — bs_value_for_position reprices them
    # sticky-strike (same as the payoff chart), not literally repriced at the
    # live spot, so this is a real "what would I trade if spot gapped to X"
    # scenario, not just a display trick.
    if params.custom_spot is not None and params.custom_spot > 0:
        pnl_data["spot"] = params.custom_spot
        pnl_data["eth_spot"] = params.custom_spot

    # Scope the input book to a caller-selected subset of trades, if requested.
    # Positions in the /pnl payload carry the DB trade id under "id" (same id the
    # forced_roll_ids / Deals-screen leg_ids use), so we filter by it here — the
    # LP engine then treats this subset as the entire current portfolio.
    if params.base_trade_ids:
        wanted = {int(i) for i in params.base_trade_ids}
        all_positions = pnl_data.get("positions", []) or []
        filtered = [p for p in all_positions if int(p.get("id", -1)) in wanted]
        if not filtered:
            raise HTTPException(
                status_code=400,
                detail=("None of the selected trades were found in the current "
                        f"{params.asset.upper()} book (they may be expired or from "
                        "a different asset)."),
            )
        pnl_data["positions"] = filtered
        print(f"base_trade_ids: scoped book to {len(filtered)}/{len(all_positions)} positions")

    scope = _scope_counterparties(params)
    if scope:
        all_positions = pnl_data.get("positions", []) or []
        scoped = [p for p in all_positions if str(p.get("counterparty") or "").strip().lower() in scope]
        if not scoped:
            raise HTTPException(
                status_code=400,
                detail=(f"No open {params.asset.upper()} positions with "
                        f"{', '.join(params.counterparties or [])}: nothing to optimize on its own."),
            )
        pnl_data["_all_option_positions"] = all_positions
        pnl_data["positions"] = scoped

    # ── Inject the perp hedge leg ─────────────────────────────────────────
    # portfolio_pnl deliberately keeps the hedge out of `positions` (it would
    # show up in the Deals grouping and reconciliation). The optimizer is the
    # one consumer that must see it, per counterparty: without it, the rehedge
    # reads an existing perp position of zero at each counterparty and
    # re-proposes the entire delta hedge on every run, however much is on.
    #
    # Injected after base_trade_ids scoping on purpose — a trade-level subset
    # of the options book is still hedged by the whole perp position — but
    # before composite tagging, which skips it (no composite_id).
    try:
        perp_positions = await _build_perp_positions(params.asset.upper(), pnl_data)
        if perp_positions:
            pnl_data["positions"] = list(pnl_data.get("positions", []) or []) + perp_positions
        for leg in perp_positions:
            print(f"perp hedge: injected {leg['net_qty']:,.2f} {params.asset.upper()} "
                  f"@ {leg['strike']:,.4f} avg entry on {leg['counterparty']}")
    except Exception as e:
        print(f"perp hedge: injection skipped ({e})")

    scope_info = None
    if scope:
        # Perp / forward legs too: only the selected counterparties' own.
        pnl_data["positions"] = [p for p in pnl_data.get("positions", []) or []
                                 if str(p.get("counterparty") or "").strip().lower() in scope]
        scope_info = _scope_target(params, pnl_data)
    pnl_data.pop("_all_option_positions", None)

    # Tag each position with the multi-leg "deal"/composite it belongs to
    # (same grouping the Deals screen shows), so the LP can prefer unwinding
    # a whole composite over cherry-picking one of its legs. Cheap and always
    # computed — enable_composite_unwind (below) is what actually gates
    # whether the LP acts on it.
    positions = pnl_data.get("positions", []) or []
    composite_ids = compute_composite_ids(positions, params.composite_overrides)
    for p in positions:
        p["composite_id"] = composite_ids.get(p.get("id"))

    # Always fetched — drives the cp_worst_case_net diagnostic in the response
    # regardless of use_collateral_cap; that flag only controls whether it
    # additionally constrains the LP's own trade choices (see below).
    collateral_by_cp = await _fetch_collateral_by_cp(params.asset.upper(), params.include_collar_loans)
    collateral_prices = await _collateral_prices(collateral_by_cp, params.asset)
    aggregate_collateral = await _aggregate_collateral_inputs(params.asset.upper(), params.include_collar_loans)

    print(params)
    run_params = OptimizerRunParams(
        asset=params.asset.upper(),
        lam_factor=params.lam_factor,
        mu_factor=params.mu_factor,
        target_expiry=params.target_expiry,
        cone_min_dte=params.cone_min_dte,
        cone_max_dte=params.cone_max_dte,
        cone_width_sigma=params.cone_width_sigma,
        cone_quarterly_only=params.cone_quarterly_only,
        unwind_discount=params.unwind_discount,
        new_position_penalty=params.new_position_penalty,
        roll_dte_threshold=params.roll_dte_threshold,
        roll_itm_only=params.roll_itm_only,
        collateral_budget_pct=params.collateral_budget_pct,
        is_replay=False,
        counterparties=params.counterparties,
        collateral_tier_free_pct=params.collateral_tier_free_pct,
        collateral_tier_mu=params.collateral_tier_mu,
        forced_roll_ids=params.forced_roll_ids,
        cash_neutrality_factor=params.cash_neutrality_factor,
        max_qty=params.max_qty,
        max_trades=params.max_trades,
        enable_box_neutralizer=params.enable_box_neutralizer,
        enable_delta_rehedge=params.enable_delta_rehedge,
        allow_perps=params.allow_perps,
        delta_band_usd=params.delta_band_usd,
        downside_factor=params.downside_factor,
        t90_weight=params.t90_weight,
        atm_concentration=params.atm_concentration,
        parametric_low_floor_ratio=params.parametric_low_floor_ratio,
        parametric_low_floor_payoff=params.parametric_low_floor_payoff,
        parametric_trough_payoff=params.parametric_trough_payoff,
        parametric_high_plateau_ratio=params.parametric_high_plateau_ratio,
        parametric_high_plateau_payoff=params.parametric_high_plateau_payoff,
        max_cp_loss_usd=params.max_cp_loss_usd,
        carry_horizon_days=params.carry_horizon_days,
        carry_weight=params.carry_weight,
        max_carry_usd=params.max_carry_usd,
        deribit_margin_usd=params.deribit_margin_usd,
        okx_margin_usd=params.okx_margin_usd,
        carry_lean=params.carry_lean,
        aggregate_collateral=aggregate_collateral,
        survive_drop_pct=params.survive_drop_pct,
        co_move_beta=params.co_move_beta,
        fit_pillar=params.fit_pillar,
        pillar_anchor=params.pillar_anchor,
        anchor_pillar=params.anchor_pillar,
        collateral_by_cp=collateral_by_cp,
        enforce_collateral_cap=params.use_collateral_cap,
        collateral_transfer=_collateral_transfer_config(params, collateral_by_cp, collateral_prices),
        collateral_prices=collateral_prices,
        manual_target=params.manual_target,
        bid_ask_atm_pct=params.bid_ask_atm_pct,
        bid_ask_vol_pts=params.bid_ask_vol_pts,
        netting_pct=params.netting_pct,
        box_fee_bps=params.box_fee_bps,
        perp_cost_bps=params.perp_cost_bps,
        target_profile_file=params.target_profile_file,
        enable_composite_unwind=params.enable_composite_unwind,
    )

    # Deribit is priced off its live book (pricing.exchange_quotes): load it just
    # before the run that selects it. A failed load is not fatal - Deribit legs
    # then fall back to the mid vol surface, like any uncalibrated counterparty.
    for venue in ("Deribit", "OKX"):
        if params.asset.upper() == "ETH" and any(
                str(c).strip().lower() == venue.lower() for c in (params.counterparties or [])):
            try:
                n = await exchange_quotes.load(venue, "ETH")
                print(f"run_optimizer(): {venue} ETH book loaded, {n} two-sided options")
            except Exception as e:
                print(f"run_optimizer(): {venue} book load failed, mid vol fallback: {e}")

    usecase = OptimizerUseCase.from_portfolio_payload(pnl_data, run_params)
    try:
        result = usecase.run()
        if params.save_usecase_snapshot:
            # Save AFTER run() so the snapshot captures the result, not just the
            # inputs. Written under the same persistent root the list/download
            # endpoints scan, so it's immediately visible in the snapshots browser.
            save_dir = SNAPSHOT_ROOT / "usecases"
            save_path = usecase.save_auto(save_dir)
            print(f"Saved usecase snapshot (with result) to {save_path}")
    except Exception as e:
        tb = traceback.format_exc()
        # Print defensively: the optimizer's own messages contain symbols like
        # "≠" and "σ", and a Windows console is cp1252, so a plain print(tb)
        # raises UnicodeEncodeError *inside the error handler*. That replaced
        # the real failure with a bare 500 and no detail at all, making every
        # local optimizer error unreadable. Encode-and-replace instead so the
        # traceback always reaches the log, whatever the console encoding.
        try:
            print(tb)
        except UnicodeEncodeError:
            enc = sys.stdout.encoding or "utf-8"
            print(tb.encode(enc, "replace").decode(enc, "replace"))
        raise HTTPException(
            status_code=500,
            detail=f"Optimization failed: {e}\n\n{tb}",
        )

    # The Collateral Platform's spot x vol ladder, before and after the
    # proposed trades (and transfers), per counterparty. Display only, so a
    # failure here never costs the run.
    if isinstance(result, dict) and result.get("status") == "ok":
        try:
            transfers = result.get("collateral_transfers") or {}
            result["collateral_ladder"] = optimizer_ladder(
                positions, result.get("trades") or [],
                float(pnl_data.get("spot") or pnl_data.get("eth_spot") or 0.0), params.asset.upper(),
                collateral_by_cp,
                {cp: v.get("posted_after_qty") or {} for cp, v in (transfers.get("by_counterparty") or {}).items()},
                params.counterparties)
        except Exception as e:
            print(f"collateral ladder skipped ({e})")

    if isinstance(result, dict) and scope_info:
        result["book_scope"] = scope_info
    return result


def _scope_counterparties(params: OptimizationParams) -> set[str] | None:
    """Lower-cased counterparties whose book alone is optimized, or None."""
    if (params.book_scope or "portfolio").lower() != "counterparties":
        return None
    cps = {str(c).strip().lower() for c in (params.counterparties or [])
           if c and str(c).strip() and str(c).strip().upper() != "ALL"}
    return cps or None


def _scope_target(params: OptimizationParams, pnl_data: dict) -> dict:
    """Scale the parametric target to the scoped book (same V shape and
    breakevens, max loss = that book's own value at spot), unless a manual or
    saved target is in use. A book worth more than zero at spot has no loss
    to anchor on: the full target is then scaled by the book's share of the
    gross option quantity. Updates params in place; returns what it did."""
    positions = pnl_data.get("positions", []) or []
    value = sum(float(p.get("current_mtm") or 0.0) for p in positions)
    info = {"counterparties": list(params.counterparties or []), "positions": len(positions),
            "book_value_usd": round(value, 2), "target": "as given"}
    if params.manual_target or params.target_profile_file:
        info["target"] = "manual / saved target, not scaled"
        return info
    full = params.parametric_trough_payoff
    if full is None:
        full = -15_750_000.0 if params.asset.upper() == "FIL" else -20_000_000.0
    if value < 0:
        trough, basis = value, "book value at spot"
    else:
        def gross(ps):
            return sum(abs(float(p.get("net_qty") or p.get("qty") or 0.0)) for p in ps
                       if str(p.get("opt") or "").upper() in ("C", "P"))
        share = gross(positions) / max(gross(pnl_data.get("_all_option_positions") or positions), 1e-12)
        trough, basis = full * share, f"{share:.1%} of the portfolio's gross option quantity"
    params.parametric_trough_payoff = trough
    info.update(target="scaled", trough_payoff=round(trough, 2), portfolio_trough_payoff=full, basis=basis)
    return info


@router.get("/target-profiles")
async def list_target_profiles_endpoint(asset: str = "ETH"):
    """List the saved target-profile CSVs (built-in + user-created) available for
    an asset, so the UI can offer them alongside the built-in parametric target."""
    from plgo_options.optimization.misc_utils import list_target_profiles
    return {"asset": asset.upper(), "profiles": list_target_profiles(asset.upper())}


class SaveTargetProfileRequest(BaseModel):
    asset: str = "ETH"
    name: str
    points: list[dict]  # [{x: spot, y: payoff}, ...]


@router.post("/target-profile/save")
async def save_target_profile_endpoint(req: SaveTargetProfileRequest):
    """Persist the user's current target curve as a named, selectable profile.
    Saving with the name of an existing user profile updates (overwrites) it."""
    from pathlib import Path
    from plgo_options.optimization.misc_utils import save_target_profile
    try:
        filename = save_target_profile(req.asset.upper(), req.name, req.points)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, f"Failed to save target profile: {e}")
    return {"file": filename, "name": Path(filename).stem}


class DeleteTargetProfileRequest(BaseModel):
    asset: str = "ETH"
    file: str


@router.post("/target-profile/delete")
async def delete_target_profile_endpoint(req: DeleteTargetProfileRequest):
    """Delete a user-created target profile (built-in ones can't be deleted)."""
    from plgo_options.optimization.misc_utils import delete_target_profile
    try:
        delete_target_profile(req.asset.upper(), req.file)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        raise HTTPException(500, f"Failed to delete target profile: {e}")
    return {"deleted": req.file}


class ShiftTargetProfileRequest(BaseModel):
    asset: str = "ETH"
    spot_ladder: list[float]
    current_spot: float
    # What to shift. Exactly one source: `points` (the curve currently shown /
    # edited in the UI, [{x, y}, ...]) wins; else `profile` (a saved CSV filename);
    # else the built-in parametric target.
    points: list[dict] | None = None
    profile: str | None = None
    # Spot the curve's shape was originally drawn around. None = auto-detect it
    # from the curve's trough (see detect_profile_anchor).
    from_spot: float | None = None
    # Spot to move the shape onto. None = current_spot (the live mark).
    to_spot: float | None = None
    # "moneyness" (default) keeps each point's % distance from spot; "parallel"
    # keeps its $ distance. See rescale_target_profile.
    mode: str = "moneyness"
    # Also scale the payoff axis by the same ratio. Off by default — the payoff
    # axis is a USD risk budget, not a spot-linked notional.
    scale_payoff: bool = False


@router.post("/target-profile/shift")
async def shift_target_profile_endpoint(req: ShiftTargetProfileRequest):
    """Move a target curve's shape along the strike axis to follow a spot move,
    returning it re-aligned to the caller's spot ladder.

    Target profiles are drawn once and then go stale as the market moves — a curve
    shaped when ETH was 1800 has its trough 60% below a 4500 spot, so the
    optimizer fits to a shape that no longer sits where the risk is. This
    re-centers the same shape on today's spot (or any chosen price) so it can be
    reviewed, saved, and run against.

    The returned payoff is index-aligned to ``spot_ladder``. Shifting moves the
    curve's own strike grid off that ladder, so the tail that moves out of range
    is flat-extrapolated from the curve's end value — expected, and why the
    response reports the shifted domain in ``shifted_range``."""
    import numpy as np
    from plgo_options.optimization.misc_utils import (
        build_parametric_target_profile, detect_profile_anchor,
        load_target_profile_file, rescale_target_profile,
    )
    import pandas as pd

    asset = (req.asset or "ETH").upper()
    if not req.spot_ladder or req.current_spot <= 0:
        raise HTTPException(400, "spot_ladder and a positive current_spot are required.")

    # Resolve the curve to shift.
    try:
        if req.points:
            rows = []
            for pt in req.points:
                try:
                    x = float(pt.get("x")); y = float(pt.get("y"))
                except (TypeError, ValueError, AttributeError):
                    continue
                if np.isfinite(x) and np.isfinite(y):
                    rows.append((x, y))
            rows.sort(key=lambda t: t[0])
            if len(rows) < 2:
                raise HTTPException(400, "Need at least 2 valid points to shift a curve.")
            df = pd.DataFrame(
                {"Payoff($)": [y for _, y in rows]},
                index=pd.Index([x for x, _ in rows], name="Strike($)"),
            )
            df = df[~df.index.duplicated(keep="first")]
        elif req.profile:
            df = load_target_profile_file(req.profile, asset)
        else:
            df = build_parametric_target_profile(
                asset, spot_ladder=req.spot_ladder, current_spot=req.current_spot,
            )
    except HTTPException:
        raise
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        raise HTTPException(500, f"Failed to load the curve to shift: {e}")

    # Reject a supplied-but-invalid price rather than silently falling back to the
    # default, which would shift the curve by a ratio the caller never asked for.
    if req.from_spot is not None and req.from_spot <= 0:
        raise HTTPException(400, "from_spot must be positive (omit it to auto-detect the anchor).")
    if req.to_spot is not None and req.to_spot <= 0:
        raise HTTPException(400, "to_spot must be positive (omit it to use the current spot).")

    # Anchor: caller-supplied, else auto-detected from the curve's own shape.
    try:
        if req.from_spot is not None:
            from_spot, anchor_kind = float(req.from_spot), "given"
        else:
            from_spot, anchor_kind = detect_profile_anchor(df)
        to_spot = float(req.to_spot) if req.to_spot is not None else float(req.current_spot)
        shifted = rescale_target_profile(
            df, from_spot=from_spot, to_spot=to_spot,
            mode=req.mode, scale_payoff=req.scale_payoff,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, f"Failed to shift target profile: {e}")

    strikes = np.asarray(shifted.index, dtype=float)
    payoff = np.asarray(shifted["Payoff($)"], dtype=float)
    ladder = np.asarray(req.spot_ladder, dtype=float)
    aligned = np.interp(ladder, strikes, payoff)
    return {
        "asset": asset,
        "spot_ladder": [float(x) for x in ladder],
        "payoff": [float(v) for v in aligned],
        "from_spot": from_spot,
        "to_spot": to_spot,
        "ratio": (to_spot / from_spot) if from_spot else None,
        "mode": req.mode,
        "scale_payoff": req.scale_payoff,
        "anchor_kind": anchor_kind,
        # Domain the shifted curve actually covers; ladder points outside it are
        # flat-extrapolated in `payoff` above.
        "shifted_range": [float(strikes[0]), float(strikes[-1])],
    }


class TargetProfileRequest(BaseModel):
    asset: str = "ETH"
    spot_ladder: list[float]
    current_spot: float
    # Optional saved-profile filename (from /target-profiles). None = parametric.
    profile: str | None = None
    # Parametric (auto) shape overrides — ignored when `profile` is set. See
    # misc_utils.build_parametric_target_profile_eth. None = engine default.
    parametric_low_floor_ratio: float | None = None
    parametric_low_floor_payoff: float | None = None
    parametric_trough_payoff: float | None = None
    parametric_high_plateau_ratio: float | None = None
    parametric_high_plateau_payoff: float | None = None


@router.post("/target-profile")
async def target_profile(req: TargetProfileRequest):
    """Return a target payoff aligned to the given spot ladder, so the UI can
    show/seed it before a run. With no ``profile`` this is the built-in parametric
    target (what run_lp fits to by default); with a ``profile`` filename it's that
    saved CSV — matching exactly what run_lp fits to when target_profile_file is set."""
    import numpy as np
    from plgo_options.optimization.misc_utils import (
        build_parametric_target_profile, load_target_profile_file,
    )

    asset = (req.asset or "ETH").upper()
    if not req.spot_ladder or req.current_spot <= 0:
        raise HTTPException(400, "spot_ladder and a positive current_spot are required.")
    try:
        if req.profile:
            df = load_target_profile_file(req.profile, asset)
        else:
            _overrides = {
                k: v for k, v in {
                    "low_floor_ratio": req.parametric_low_floor_ratio,
                    "low_floor_payoff": req.parametric_low_floor_payoff,
                    "trough_payoff": req.parametric_trough_payoff,
                    "high_plateau_ratio": req.parametric_high_plateau_ratio,
                    "high_plateau_payoff": req.parametric_high_plateau_payoff,
                }.items() if v is not None
            }
            df = build_parametric_target_profile(
                asset, spot_ladder=req.spot_ladder, current_spot=req.current_spot, **_overrides,
            )
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        raise HTTPException(500, f"Failed to build target profile: {e}")

    strikes = np.asarray(df.index, dtype=float)
    payoff = np.asarray(df["Payoff($)"], dtype=float)
    ladder = np.asarray(req.spot_ladder, dtype=float)
    # FIL's parametric profile uses its own strike grid; interpolate onto the
    # caller's ladder so the returned payoff is index-aligned to spot_ladder.
    aligned = np.interp(ladder, strikes, payoff)
    return {
        "asset": asset,
        "spot_ladder": [float(x) for x in ladder],
        "payoff": [float(v) for v in aligned],
    }


# Listing/download read from the same Cloud-Run-aware root the optimizer saves to
# (SNAPSHOT_ROOT/usecases), so snapshots persist on the GCS FUSE mount in prod.
SNAPSHOT_DIR = SNAPSHOT_ROOT / "usecases"


@router.get("/snapshots")
async def list_snapshots():
    """List saved usecase snapshot files."""
    if not SNAPSHOT_DIR.exists():
        return {"snapshots": []}
    files = sorted(SNAPSHOT_DIR.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)
    snapshots = []
    for f in files[:50]:
        try:
            with f.open() as fh:
                data = json.load(fh)
            params = data.get("run_params", {})
            inp = data.get("optimizer_input", {})
            result = data.get("result", {})
            snapshots.append({
                "filename": f.name,
                "size_kb": round(f.stat().st_size / 1024, 1),
                "modified": f.stat().st_mtime,
                "asset": params.get("asset", inp.get("asset", "ETH")),
                "target_expiry": params.get("target_expiry", ""),
                "lam_factor": params.get("lam_factor", ""),
                "status": result.get("status", ""),
                "trades_count": len(result.get("replacement_trades", result.get("trades", []))),
            })
        except Exception:
            snapshots.append({"filename": f.name, "size_kb": round(f.stat().st_size / 1024, 1)})
    return {"snapshots": snapshots}


@router.get("/snapshots/{filename}")
async def download_snapshot(filename: str):
    """Download a saved usecase snapshot file."""
    path = SNAPSHOT_DIR / filename
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="Snapshot not found")
    # Security: ensure the resolved path is inside SNAPSHOT_DIR
    if not path.resolve().is_relative_to(SNAPSHOT_DIR.resolve()):
        raise HTTPException(status_code=403, detail="Access denied")
    return FileResponse(path, media_type="application/json", filename=filename)
