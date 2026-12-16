"""Counterparty collateral & margin endpoints.

Data model — one row per (counterparty, portfolio_asset):

    counterparty_margin (
        counterparty,          -- "FlowDesk", "KeyRock", ...
        portfolio_asset,       -- ETH or FIL — which options book this backs
        eth_qty,               -- ETH posted as collateral against this book
        fil_qty,               -- FIL posted as collateral against this book
        requested_usd,         -- USD amount the counterparty themselves ask for
        notes,
        updated_at
    )

Liability per row = Σ max(0, −MtM_usd) across the counterparty's open
positions in `portfolio_asset` options (BS MtM, matches Portfolio P&L page),
then netted against the MtM of any perp hedge held with that counterparty:
max(0, options liability − perp MtM). Options stay gross; only the perp nets,
since it exists to offset that counterparty's option delta. A perp on an
exchange venue (Binance Futures) is exchange margin and nets against nothing.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

from plgo_options.data.collar_loans import drop_collar_loans
from plgo_options.data.database import get_db
from plgo_options.market_data.deribit_client import DeribitClient
from plgo_options.web.routes.portfolio import portfolio_pnl

_client = DeribitClient()

router = APIRouter()

# Live collateral prices are fetched from Deribit at most once every 10 minutes.
# Reloading the Collateral Map (e.g. after editing/saving quantities) reuses this
# cache instead of re-hitting the exchange. Manual price overrides are unaffected
# — they live in collateral_price and apply immediately in _effective_prices.
_PRICE_TTL_SECONDS = 600
_live_price_cache: dict = {"ts": 0.0, "prices": None}

# Flat haircuts applied to posted collateral, per asset. Currently every asset
# counts at face value — the blanket ETH 10% / FIL 50% / BTC 15% / WAVE 50%
# haircuts were removed in favour of counterparty-specific terms (below), so
# the only haircut in force is the KeyRock FIL concentration tier.
HAIRCUTS = {"ETH": 0.0, "FIL": 0.0, "BTC": 0.0, "WAVE": 0.0, "USDC": 0.0}

# P&L counted as collateral, entered in USD on the Collateral Map (one row per
# source). Valued at $1 like USDC, never haircut, never moved with spot, and
# may be negative (a loss owed reduces the collateral).
PNL_ASSETS = ("PNL_TRADES", "PNL_ETH_FWD", "PNL_FIL_FWD")
PNL_LABELS = {"PNL_TRADES": "PnL – Trades", "PNL_ETH_FWD": "PnL – ETH Forwards", "PNL_FIL_FWD": "PnL – FIL Forwards"}
# Everything worth exactly $1 a unit.
USD_ASSETS = ("USD", "USDC", *PNL_ASSETS)

# Open forwards' UNREALISED P&L (MTM at live spot) counts automatically in this
# row, per counterparty, in the book of the forward's asset, on top of what is
# typed in the cell. Realised / closed P&L is entered by hand (USD). Because it
# sits on the collateral side here, the Collateral Map's liabilities leave the
# forwards out (include_forwards=False), so each forward is counted once.
AUTO_PNL_ASSET = "PNL_TRADES"


def forward_pnl_rows(fwd_mtm_by_book: dict[str, dict[str, dict]]) -> list[dict]:
    """{book: {cp_lower: {"counterparty", "mtm"}}} -> collateral-map rows
    {counterparty, asset: PNL_TRADES, book, qty, auto: True}."""
    out = []
    for book, by_cp in fwd_mtm_by_book.items():
        for f in by_cp.values():
            if abs(float(f.get("mtm") or 0.0)) > 0.005:
                out.append({"counterparty": f["counterparty"], "asset": AUTO_PNL_ASSET, "book": book,
                            "qty": round(float(f["mtm"]), 2), "auto": True})
    return out


def merge_auto_pnl(rows: list[dict], auto: list[dict]) -> list[dict]:
    """rows + the auto P&L rows, spelled like the counterparty's existing
    collateral rows (case-insensitive) so they land on the same counterparty."""
    spelling = {str(r["counterparty"]).strip().lower(): r["counterparty"] for r in rows}
    return list(rows) + [{**a, "counterparty": spelling.get(a["counterparty"].lower(), a["counterparty"])}
                         for a in auto]

# Counterparty-specific concentration haircuts. Quantity *up to* threshold_qty
# counts at the flat rate above; only the excess above it is haircut at `rate`.
# Thresholds are in native token units (not USD) — KeyRock's 5.5M is 5.5M FIL,
# so their 7.4M FIL posts 5.5M at face and 1.9M at 50%.
TIERED_HAIRCUTS: dict[str, list[dict]] = {
    "keyrock": [{"asset": "FIL", "threshold_qty": 5_500_000.0, "rate": 0.50}],
}
TARGET_MARGIN = 1.00

# Collateral asset legs (other than USDC, which is always face value).
_TOKEN_ASSETS = ("ETH", "FIL", "BTC", "WAVE")


async def _gather_portfolio(asset: str) -> dict | None:
    try:
        return await portfolio_pnl(asset=asset, include_expired=False)
    except (HTTPException, StarletteHTTPException) as e:
        if getattr(e, "status_code", 500) in (404, 502):
            return None
        raise


def _tiers_for(counterparty: str | None) -> dict[str, dict]:
    """Concentration-haircut tiers for a counterparty, keyed by asset."""
    if not counterparty:
        return {}
    return {t["asset"]: t for t in TIERED_HAIRCUTS.get(counterparty.strip().lower(), [])}


def effective_haircut_rate(counterparty: str | None, asset: str, qty: float) -> float:
    """Blended haircut rate for holding `qty` of `asset` at `counterparty`.

    Price-independent (it depends only on quantity), so callers holding just a
    slice of a counterparty's position can apply this rate to their slice.
    """
    flat = HAIRCUTS.get(asset, 0.0)
    tier = _tiers_for(counterparty).get(asset)
    if not tier or not qty:
        return flat
    excess = max(0.0, abs(qty) - float(tier["threshold_qty"]))
    if not excess:
        return flat
    # Stricter of the two applies to the excess; the base keeps the flat rate.
    rate = max(flat, float(tier["rate"]))
    return flat + (excess / abs(qty)) * (rate - flat)


def _haircut_value(
    qtys: dict[str, float],
    prices: dict[str, float],
    counterparty: str | None = None,
) -> tuple[float, float]:
    """Value a bundle of collateral in USD.

    qtys keyed by asset (ETH/FIL/BTC/WAVE/USDC). prices is USD per unit for
    each token (USDC is always 1.0). Returns (no_haircut_usd, haircut_usd).

    Pass `counterparty` to apply that counterparty's concentration tiers
    (see TIERED_HAIRCUTS); without it only the flat HAIRCUTS apply.
    """
    nh = hc = 0.0
    for asset, qty in qtys.items():
        if not qty:
            continue
        px = 1.0 if asset in USD_ASSETS else prices.get(asset, 0.0)
        usd = qty * px
        nh += usd
        hc += usd * (1 - effective_haircut_rate(counterparty, asset, qty))
    return nh, hc


def _row_qtys(row: dict) -> dict[str, float]:
    """Collateral quantities posted on a single margin row."""
    return {
        "ETH": float(row.get("eth_qty") or 0),
        "FIL": float(row.get("fil_qty") or 0),
        "BTC": float(row.get("btc_qty") or 0),
        "WAVE": float(row.get("wave_qty") or 0),
        "USDC": float(row.get("usdc_usd") or 0),
    }


async def _load_margin_rows() -> list[dict]:
    db = await get_db()
    cursor = await db.execute(
        """SELECT counterparty, portfolio_asset, eth_qty, fil_qty, usdc_usd,
                  btc_qty, wave_qty, wave_price, margin_req_tokens,
                  requested_usd, notes, updated_at
           FROM counterparty_margin"""
    )
    rows = drop_collar_loans(await cursor.fetchall())
    return [
        {
            "counterparty": r["counterparty"],
            "portfolio_asset": (r["portfolio_asset"] or "").upper(),
            "eth_qty": float(r["eth_qty"] or 0),
            "fil_qty": float(r["fil_qty"] or 0),
            "usdc_usd": float(r["usdc_usd"] or 0),
            "btc_qty": float(r["btc_qty"] or 0),
            "wave_qty": float(r["wave_qty"] or 0),
            "wave_price": float(r["wave_price"] or 0),
            "margin_req_tokens": float(r["margin_req_tokens"] or 0),
            "requested_usd": (None if r["requested_usd"] is None else float(r["requested_usd"])),
            "notes": r["notes"] or "",
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]


def _otc_perps(data: dict | None) -> dict[str, dict]:
    """OTC perp legs of a single-asset portfolio response, keyed by
    counterparty (lower-cased): {"venue", "net_qty", "avg_entry", "mtm"}.
    Exchange venues are left out — their margin is not OTC collateral."""
    out: dict[str, dict] = {}
    for v in ((data or {}).get("perp") or {}).get("by_venue") or []:
        if v.get("is_exchange") or abs(float(v.get("net_qty") or 0)) < 1e-9:
            continue
        out[str(v["venue"]).strip().lower()] = {
            "venue": v["venue"],
            "net_qty": float(v["net_qty"]),
            "avg_entry": float(v.get("avg_entry") or 0),
            "mtm": float(v.get("unrealized_pnl_usd") or 0),
        }
    return out


def _otc_forwards(data: dict | None) -> dict[str, dict]:
    """Forward MtM per counterparty (lower-cased) from a single-asset
    portfolio response: {"counterparty", "net_qty", "mtm"}."""
    out: dict[str, dict] = {}
    for c in ((data or {}).get("forwards") or {}).get("by_counterparty") or []:
        k = str(c.get("counterparty") or "").strip().lower()
        if k:
            out[k] = {"counterparty": c["counterparty"], "net_qty": float(c.get("net_qty") or 0.0),
                      "mtm": float(c.get("mtm") or 0.0)}
    return out


def _compute_liabilities(data: dict | None, include_forwards: bool = True) -> tuple[dict[str, float], dict[str, str], dict[str, int]]:
    """For a single-asset portfolio response, return:
       liabilities[cp_lower], display_names[cp_lower], position_count[cp_lower].

    Option legs count gross (Σ max(0, −MtM)); an OTC perp held with the
    counterparty then nets against that total, floored at zero. The perp
    counts as one position.
    """
    liabilities: dict[str, float] = {}
    display: dict[str, str] = {}
    counts: dict[str, int] = {}
    if not data:
        return liabilities, display, counts
    for p in data.get("positions", []):
        cp = (p.get("counterparty") or "").strip()
        if not cp:
            continue
        k = cp.lower()
        display.setdefault(k, cp)
        mtm = float(p.get("current_mtm") or 0)
        if mtm < 0:
            liabilities[k] = liabilities.get(k, 0.0) + (-mtm)
        counts[k] = counts.get(k, 0) + 1
    for k, perp in _otc_perps(data).items():
        display.setdefault(k, perp["venue"])
        liabilities[k] = max(0.0, liabilities.get(k, 0.0) - perp["mtm"])
        counts[k] = counts.get(k, 0) + 1
    # Forwards net the same way: a forward we are losing on adds to what we owe.
    # (The Collateral Map counts them on the collateral side instead: off.)
    for k, f in (_otc_forwards(data) if include_forwards else {}).items():
        display.setdefault(k, f["counterparty"])
        liabilities[k] = max(0.0, liabilities.get(k, 0.0) - f["mtm"])
        counts[k] = counts.get(k, 0) + 1
    return liabilities, display, counts


def _net_mtm_by_cp(data: dict | None, include_forwards: bool = True) -> dict[str, float]:
    """Signed MtM per counterparty (lower-cased) for a single-asset portfolio
    response: every option position plus any OTC perp held with it. The
    netted liability is max(0, −Σ) of this — one netting set per
    counterparty, as an ISDA/CSA treats it — against the gross Σ max(0, −MtM)
    of _compute_liabilities, where a winning position offsets nothing."""
    out: dict[str, float] = {}
    if not data:
        return out
    for p in data.get("positions", []):
        cp = (p.get("counterparty") or "").strip().lower()
        if cp:
            out[cp] = out.get(cp, 0.0) + float(p.get("current_mtm") or 0)
    for k, perp in _otc_perps(data).items():
        out[k] = out.get(k, 0.0) + perp["mtm"]
    for k, f in (_otc_forwards(data) if include_forwards else {}).items():
        out[k] = out.get(k, 0.0) + f["mtm"]
    return out


@router.get("/summary")
async def collateral_summary(asset: str = "all"):
    """Per-(counterparty, portfolio_asset) margin breakdown.

    Query params:
        asset: "all" | "ETH" | "FIL" — filter to a single options book or both.

    Each returned row is one counterparty × portfolio_asset bucket with:
        liability_usd          — Σ max(0,−MtM) for that counterparty in that book
        eth_qty, fil_qty       — collateral posted against that book
        collateral_usd_*       — USD value with/without haircuts
        margin_ratio_*         — collateral / liability (None if liability == 0)
        requested_usd          — what the counterparty says we owe
        diff_usd               — ours_liability − requested  (positive = we owe more than they're asking; negative = they're calling too much)
        shortfall_*            — max(0, liability − collateral)
    """
    asset_filter = (asset or "all").strip().lower()
    want_eth = asset_filter in ("all", "eth")
    want_fil = asset_filter in ("all", "fil")
    if not (want_eth or want_fil):
        raise HTTPException(status_code=400, detail="asset must be one of: all, ETH, FIL")

    # Always fetch both books for display-name stability (case differences across
    # ETH "FlowDesk" vs FIL "Flowdesk"). The asset filter only controls which
    # rows we *return*, not which we look up names from.
    eth_data, fil_data = await asyncio.gather(_gather_portfolio("ETH"), _gather_portfolio("FIL"))

    if want_eth and want_fil and not eth_data and not fil_data:
        raise HTTPException(status_code=404, detail="No trades found for either asset")

    spots: dict[str, float] = {}
    if eth_data:
        spots["ETH"] = float(eth_data.get("eth_spot") or 0)
    if fil_data:
        spots["FIL"] = float(fil_data.get("eth_spot") or 0)  # field name is misleading; it's the asset spot

    eth_liab, eth_disp, eth_count = _compute_liabilities(eth_data)
    fil_liab, fil_disp, fil_count = _compute_liabilities(fil_data)

    # Canonical display name: ETH casing wins over FIL casing (alphabetical
    # tiebreak when neither has been seen).
    all_display: dict[str, str] = {}
    for k, n in eth_disp.items(): all_display.setdefault(k, n)
    for k, n in fil_disp.items(): all_display.setdefault(k, n)

    # Pull stored margin rows and merge in any counterparties we know about from the DB.
    margin_rows = await _load_margin_rows()
    by_key: dict[tuple[str, str], dict] = {
        (m["counterparty"].lower(), m["portfolio_asset"]): m
        for m in margin_rows
    }
    for m in margin_rows:
        all_display.setdefault(m["counterparty"].lower(), m["counterparty"])

    # Collateral can be posted in an asset that has no live option book (e.g. a
    # FIL-only portfolio still holding ETH as collateral). Trade data won't carry
    # that asset's spot, so fall back to a direct live fetch — otherwise that
    # collateral would silently value at $0. Mirrors the BTC block below.
    if not spots.get("ETH") and any(m["eth_qty"] for m in margin_rows):
        try:
            spots["ETH"] = float(await _client.get_eth_spot_price())
        except Exception:
            pass
    if not spots.get("FIL") and any(m["fil_qty"] for m in margin_rows):
        try:
            spots["FIL"] = float(await _client.get_fil_spot_price())
        except Exception:
            pass

    eth_spot = spots.get("ETH", 0.0)
    fil_spot = spots.get("FIL", 0.0)

    # BTC spot for any BTC collateral (WAVE is valued at its stored manual price).
    btc_spot = 0.0
    if any(m["btc_qty"] for m in margin_rows):
        try:
            btc_spot = float(await _client.get_btc_spot_price())
        except Exception:
            btc_spot = 0.0
    if btc_spot:
        spots["BTC"] = btc_spot

    # Build per-(counterparty, portfolio_asset) rows.
    out_rows: list[dict] = []
    for k in sorted(all_display.keys()):
        cp = all_display[k]
        portfolios: list[str] = []
        if want_eth:
            portfolios.append("ETH")
        if want_fil:
            portfolios.append("FIL")

        for pa in portfolios:
            if pa == "ETH":
                liability = eth_liab.get(k, 0.0)
                pos_count = eth_count.get(k, 0)
            else:
                liability = fil_liab.get(k, 0.0)
                pos_count = fil_count.get(k, 0)

            stored = by_key.get((k, pa))
            qtys = _row_qtys(stored) if stored else _row_qtys({})
            wave_price = float(stored["wave_price"]) if stored else 0.0
            margin_req_tokens = float(stored["margin_req_tokens"]) if stored else 0.0
            requested = (stored["requested_usd"] if stored else None)
            notes = (stored["notes"] if stored else "")
            updated_at = (stored["updated_at"] if stored else None)

            # Skip pure-empty rows when filter is "all" and there's nothing here.
            if (pos_count == 0 and not any(qtys.values())
                    and not requested and margin_req_tokens == 0):
                continue

            prices = {"ETH": eth_spot, "FIL": fil_spot, "BTC": btc_spot, "WAVE": wave_price}
            nh, hc = _haircut_value(qtys, prices, counterparty=k)
            ratio_nh = (nh / liability) if liability > 0 else None
            ratio_hc = (hc / liability) if liability > 0 else None

            # Counterparty's margin requirement, in the book's native token,
            # valued at that token's spot.
            book_spot = eth_spot if pa == "ETH" else fil_spot
            margin_req_usd = margin_req_tokens * book_spot

            # Balance (surplus) / debit (to post): post-haircut collateral minus
            # our MtM liability. Positive = balance; negative = we owe more.
            balance_usd = hc - liability

            diff_usd = None if requested is None else round(liability - float(requested), 2)

            out_rows.append({
                "counterparty": cp,
                "portfolio_asset": pa,
                "position_count": pos_count,
                "liability_usd": round(liability, 2),
                "eth_qty": round(qtys["ETH"], 4),
                "fil_qty": round(qtys["FIL"], 4),
                "btc_qty": round(qtys["BTC"], 6),
                "wave_qty": round(qtys["WAVE"], 4),
                "wave_price": round(wave_price, 6),
                "usdc_usd": round(qtys["USDC"], 2),
                "collateral_usd_no_haircut": round(nh, 2),
                "collateral_usd_haircut": round(hc, 2),
                "margin_ratio_no_haircut": ratio_nh,
                "margin_ratio_haircut": ratio_hc,
                "margin_req_tokens": round(margin_req_tokens, 4),
                "margin_req_usd": round(margin_req_usd, 2),
                "requested_usd": (None if requested is None else round(float(requested), 2)),
                "diff_usd": diff_usd,
                "notes": notes,
                "balance_usd": round(balance_usd, 2),
                "shortfall_no_haircut": round(max(0.0, liability - nh), 2),
                "shortfall_haircut": round(max(0.0, liability - hc), 2),
                "updated_at": updated_at,
            })

    # Portfolio totals across filtered rows.
    def _sum(field: str) -> float:
        return sum((r[field] or 0) for r in out_rows)

    total_liab = _sum("liability_usd")
    total_nh = _sum("collateral_usd_no_haircut")
    total_hc = _sum("collateral_usd_haircut")
    total_req = sum((r["requested_usd"] or 0) for r in out_rows if r["requested_usd"] is not None)
    any_request = any(r["requested_usd"] is not None for r in out_rows)

    portfolio = {
        "liability_usd": round(total_liab, 2),
        "eth_qty": round(_sum("eth_qty"), 4),
        "fil_qty": round(_sum("fil_qty"), 4),
        "btc_qty": round(_sum("btc_qty"), 6),
        "wave_qty": round(_sum("wave_qty"), 4),
        "usdc_usd": round(_sum("usdc_usd"), 2),
        "collateral_usd_no_haircut": round(total_nh, 2),
        "collateral_usd_haircut": round(total_hc, 2),
        "margin_ratio_no_haircut": (total_nh / total_liab) if total_liab > 0 else None,
        "margin_ratio_haircut": (total_hc / total_liab) if total_liab > 0 else None,
        "margin_req_usd": round(_sum("margin_req_usd"), 2),
        "balance_usd": round(_sum("balance_usd"), 2),
        "shortfall_no_haircut": round(max(0.0, total_liab - total_nh), 2),
        "shortfall_haircut": round(max(0.0, total_liab - total_hc), 2),
        "requested_usd": round(total_req, 2) if any_request else None,
        "diff_usd": round(total_liab - total_req, 2) if any_request else None,
    }

    return {
        "asset_filter": "ETH" if asset_filter == "eth" else "FIL" if asset_filter == "fil" else "all",
        "spots": spots,
        "haircuts": HAIRCUTS,
        "target_margin": TARGET_MARGIN,
        "rows": out_rows,
        "portfolio": portfolio,
    }


class MarginUpdate(BaseModel):
    counterparty: str
    portfolio_asset: str
    eth_qty: float = 0.0
    fil_qty: float = 0.0
    usdc_usd: float = 0.0
    btc_qty: float = 0.0
    wave_qty: float = 0.0
    wave_price: float = 0.0
    margin_req_tokens: float = 0.0
    requested_usd: float | None = None
    notes: str | None = None


@router.put("/margin")
async def upsert_margin(payload: MarginUpdate):
    cp = payload.counterparty.strip()
    pa = payload.portfolio_asset.strip().upper()
    if not cp:
        raise HTTPException(status_code=400, detail="counterparty required")
    if pa not in ("ETH", "FIL"):
        raise HTTPException(status_code=400, detail="portfolio_asset must be ETH or FIL")
    if min(payload.eth_qty, payload.fil_qty, payload.usdc_usd,
           payload.btc_qty, payload.wave_qty, payload.wave_price,
           payload.margin_req_tokens) < 0:
        raise HTTPException(status_code=400, detail="quantities must be >= 0")
    if payload.requested_usd is not None and payload.requested_usd < 0:
        raise HTTPException(status_code=400, detail="requested_usd must be >= 0")

    db = await get_db()
    now = datetime.utcnow().isoformat()
    await db.execute(
        """INSERT INTO counterparty_margin
              (counterparty, portfolio_asset, eth_qty, fil_qty, usdc_usd, btc_qty,
               wave_qty, wave_price, margin_req_tokens, requested_usd, notes, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(counterparty, portfolio_asset) DO UPDATE SET
              eth_qty = excluded.eth_qty,
              fil_qty = excluded.fil_qty,
              usdc_usd = excluded.usdc_usd,
              btc_qty = excluded.btc_qty,
              wave_qty = excluded.wave_qty,
              wave_price = excluded.wave_price,
              margin_req_tokens = excluded.margin_req_tokens,
              requested_usd = excluded.requested_usd,
              notes = excluded.notes,
              updated_at = excluded.updated_at""",
        (
            cp, pa,
            float(payload.eth_qty),
            float(payload.fil_qty),
            float(payload.usdc_usd),
            float(payload.btc_qty),
            float(payload.wave_qty),
            float(payload.wave_price),
            float(payload.margin_req_tokens),
            (None if payload.requested_usd is None else float(payload.requested_usd)),
            payload.notes,
            now,
        ),
    )
    await db.commit()
    return {
        "counterparty": cp,
        "portfolio_asset": pa,
        "eth_qty": float(payload.eth_qty),
        "fil_qty": float(payload.fil_qty),
        "usdc_usd": float(payload.usdc_usd),
        "btc_qty": float(payload.btc_qty),
        "wave_qty": float(payload.wave_qty),
        "wave_price": float(payload.wave_price),
        "margin_req_tokens": float(payload.margin_req_tokens),
        "requested_usd": payload.requested_usd,
        "notes": payload.notes,
        "updated_at": now,
    }


@router.get("/scenario")
async def collateral_scenario(asset: str = "ETH"):
    """Spot-ladder stress view for a single options book.

    For each spot price in the asset's ladder, repricing positions via BS at
    that spot (horizon=0, IV frozen at today's), returns:
        liability_usd            — Σ max(0, −MtM) across positions in this book
        collateral_usd_haircut   — collateral value at this scenario spot, w/ haircuts
        collateral_usd_no_haircut
        residual_haircut         — collateral − liability  (positive = surplus)
        margin_ratio_haircut

    The *other* asset's collateral (e.g., FIL holdings against the ETH book) is
    valued at its current spot — only the laddered asset's price moves.
    """
    a = (asset or "").strip().upper()
    if a not in ("ETH", "FIL"):
        raise HTTPException(status_code=400, detail="asset must be ETH or FIL")

    data = await _gather_portfolio(a)
    if not data:
        raise HTTPException(status_code=404, detail=f"No {a} trades")

    current_spot = float(data.get("eth_spot") or 0)  # field misleadingly named in portfolio_pnl
    ladder: list[float] = list(data.get("spot_ladder") or [])
    positions: list[dict] = data.get("positions") or []
    otc_perps = _otc_perps(data)
    fwd_block = data.get("forwards") or {}
    fwd_trades = fwd_block.get("trades") or []
    fwd_carry = float(fwd_block.get("carry") or 0.0)

    if not ladder:
        raise HTTPException(status_code=502, detail="No spot ladder from portfolio engine")

    # Fetch the *other* asset's current spot for fixed-side collateral valuation.
    other_spot = 0.0
    try:
        if a == "ETH":
            other_spot = float(await _client.get_fil_spot_price())
        else:
            other_spot = float(await _client.get_eth_spot_price())
    except Exception:
        other_spot = 0.0

    # Load collateral rows for this book only.
    margin_rows = await _load_margin_rows()
    rows_for_book = [m for m in margin_rows if m["portfolio_asset"] == a]
    total_eth_qty = sum(m["eth_qty"] for m in rows_for_book)
    total_fil_qty = sum(m["fil_qty"] for m in rows_for_book)
    total_btc_qty = sum(m["btc_qty"] for m in rows_for_book)
    total_usdc = sum(m["usdc_usd"] for m in rows_for_book)
    # WAVE has no price feed — value each row at its stored manual price, in USD.
    total_wave_usd = sum(m["wave_qty"] * m["wave_price"] for m in rows_for_book)

    # BTC spot is fixed across the ladder (no BTC options book to move it).
    btc_spot = 0.0
    if total_btc_qty:
        try:
            btc_spot = float(await _client.get_btc_spot_price())
        except Exception:
            btc_spot = 0.0

    # For each spot in the ladder, sum liability and value the collateral.
    scenarios = []
    for i, s in enumerate(ladder):
        # Liability at this spot = Σ max(0, −signed_qty × value) across positions.
        # portfolio_pnl already returns payoff_by_horizon["0"] = signed_qty × value
        # at each spot in the ladder.
        # Per counterparty first, so an OTC perp nets against its own
        # counterparty's options only (see _compute_liabilities).
        liab_by_cp: dict[str, float] = {}
        for p in positions:
            mtm_arr = (p.get("payoff_by_horizon") or {}).get("0") or []
            if i < len(mtm_arr):
                mtm = float(mtm_arr[i])
                if mtm < 0:
                    k = (p.get("counterparty") or "").strip().lower()
                    liab_by_cp[k] = liab_by_cp.get(k, 0.0) - mtm
        for k, perp in otc_perps.items():
            perp_mtm = perp["net_qty"] * (float(s) - perp["avg_entry"])
            liab_by_cp[k] = max(0.0, liab_by_cp.get(k, 0.0) - perp_mtm)
        # Forwards net per counterparty the same way, marked at this spot.
        fwd_by_cp: dict[str, float] = {}
        for f in fwd_trades:
            k = str(f.get("counterparty") or "").strip().lower()
            T = max(float(f.get("days_to_maturity") or 0), 0) / 365.0
            fwd_by_cp[k] = fwd_by_cp.get(k, 0.0) + float(f["signed_qty"]) * (
                float(s) * (1 + fwd_carry * T) - float(f["forward_price"]))
        for k, m in fwd_by_cp.items():
            liab_by_cp[k] = max(0.0, liab_by_cp.get(k, 0.0) - m)
        liability = sum(liab_by_cp.values())

        eth_px = s if a == "ETH" else other_spot
        fil_px = s if a == "FIL" else other_spot
        px_map = {"ETH": eth_px, "FIL": fil_px, "BTC": btc_spot}
        # Concentration tiers are per counterparty, so value each counterparty's
        # bundle on its own and sum — valuing one aggregate bundle would blow
        # through a single counterparty's threshold using everyone's holdings.
        nh = hc = 0.0
        for m in rows_for_book:
            cp = m["counterparty"]
            r_nh, r_hc = _haircut_value(
                {"ETH": m["eth_qty"], "FIL": m["fil_qty"],
                 "BTC": m["btc_qty"], "USDC": m["usdc_usd"]},
                px_map,
                counterparty=cp,
            )
            nh += r_nh
            hc += r_hc
            # WAVE is already in USD (no price feed); haircut it in place.
            w_usd = m["wave_qty"] * m["wave_price"]
            nh += w_usd
            hc += w_usd * (1 - effective_haircut_rate(cp, "WAVE", m["wave_qty"]))

        residual_nh = nh - liability
        residual_hc = hc - liability
        ratio_nh = (nh / liability) if liability > 0 else None
        ratio_hc = (hc / liability) if liability > 0 else None

        scenarios.append({
            "spot": round(float(s), 4),
            "spot_pct": (round((s / current_spot - 1) * 100, 2) if current_spot > 0 else 0.0),
            "liability_usd": round(liability, 2),
            "collateral_usd_no_haircut": round(nh, 2),
            "collateral_usd_haircut": round(hc, 2),
            "residual_no_haircut": round(residual_nh, 2),
            "residual_haircut": round(residual_hc, 2),
            "margin_ratio_no_haircut": ratio_nh,
            "margin_ratio_haircut": ratio_hc,
        })

    return {
        "asset": a,
        "current_spot": current_spot,
        "other_asset": "FIL" if a == "ETH" else "ETH",
        "other_spot": other_spot,
        "haircuts": HAIRCUTS,
        "total_eth_qty": round(total_eth_qty, 4),
        "total_fil_qty": round(total_fil_qty, 4),
        "total_btc_qty": round(total_btc_qty, 6),
        "total_usdc_usd": round(total_usdc, 2),
        "total_wave_usd": round(total_wave_usd, 2),
        "btc_spot": round(btc_spot, 2),
        "ladder": scenarios,
    }


@router.delete("/margin")
async def delete_margin(counterparty: str, portfolio_asset: str):
    cp = counterparty.strip()
    pa = portfolio_asset.strip().upper()
    if not cp or pa not in ("ETH", "FIL"):
        raise HTTPException(status_code=400, detail="counterparty and portfolio_asset (ETH|FIL) required")
    db = await get_db()
    await db.execute(
        "DELETE FROM counterparty_margin WHERE counterparty = ? COLLATE NOCASE AND portfolio_asset = ? COLLATE NOCASE",
        (cp, pa),
    )
    await db.commit()
    return {"ok": True}


# ───────────────────────── Collateral Map ─────────────────────────
# Matrix of token holdings per (counterparty, asset). USD value = qty × price.
# Stored in counterparty_collateral. Prices default to live market, overridable
# per asset via collateral_price.

MAP_ASSETS = ["USDC", "ETH", "FIL", "BTC", *PNL_ASSETS]
MAP_ASSET_LABELS = {"USDC": "USD / USDC", "ETH": "ETH", "FIL": "FIL", "BTC": "BTC", **PNL_LABELS}

# Each collateral holding is allocated to one of the two options books. The
# Portfolio P&L page pulls the slice matching the page's asset directly.
COLLATERAL_BOOKS = ["ETH", "FIL"]


async def _live_prices(force: bool = False) -> dict[str, float]:
    """Live USD price per collateral asset (USDC is always 1.0).

    Cached for _PRICE_TTL_SECONDS (10 min) so repeated map loads don't re-hit
    Deribit. `force=True` bypasses the cache.
    """
    cached = _live_price_cache.get("prices")
    if (not force and cached is not None
            and (time.monotonic() - _live_price_cache["ts"]) < _PRICE_TTL_SECONDS):
        return dict(cached)

    out = {"USDC": 1.0, "ETH": 0.0, "FIL": 0.0, "BTC": 0.0}
    try:
        out["ETH"] = float(await _client.get_eth_spot_price())
    except Exception:
        pass
    try:
        out["FIL"] = float(await _client.get_fil_spot_price())
    except Exception:
        pass
    try:
        out["BTC"] = float(await _client.get_btc_spot_price())
    except Exception:
        pass
    # Only cache a successful-ish fetch (keep last good prices if a leg failed to 0,
    # fall back to prior cache value for that asset).
    if cached:
        for a in out:
            if not out[a] and cached.get(a):
                out[a] = cached[a]
    _live_price_cache["prices"] = dict(out)
    _live_price_cache["ts"] = time.monotonic()
    return dict(out)


async def _effective_prices(assets: list[str]) -> tuple[dict, dict, dict]:
    """Return (effective_prices, manual_overrides, live_prices) for `assets`.

    Effective = manual override if set, else live market (USDC always 1.0).
    """
    live = await _live_prices()
    db = await get_db()
    cur = await db.execute("SELECT asset, price FROM collateral_price")
    overrides = {r["asset"].upper(): float(r["price"]) for r in await cur.fetchall()}
    prices: dict[str, float] = {}
    for a in assets:
        if a in PNL_ASSETS:
            prices[a] = 1.0              # USD amounts: no override
        elif a in overrides:
            prices[a] = overrides[a]
        elif a in USD_ASSETS:
            prices[a] = 1.0
        else:
            prices[a] = live.get(a, 0.0)
    return prices, overrides, live


async def _liability_by_cp(fwd_mtm: dict | None = None) -> tuple[dict[str, dict[str, float]], dict[str, str], dict[str, int], dict[str, float]]:
    """Per-counterparty MtM liability, per option book: {cp: {"ETH": x, "FIL": y}}.

    Each book's liability is computed on its own (an OTC perp nets only within
    its own book), so ETH + FIL is the counterparty's total. Also returns the
    display names, the open position count per counterparty, and the netted
    liability (max(0, −Σ MtM) over the counterparty's whole book, both assets —
    one netting set)."""
    liab: dict[str, dict[str, float]] = {}
    disp: dict[str, str] = {}
    counts: dict[str, int] = {}
    net_mtm: dict[str, float] = {}
    fwd_mtm = {} if fwd_mtm is None else fwd_mtm
    fwd_mtm.clear()
    # Both books at once: each is a full /pnl (market data + pricing).
    ports = await asyncio.gather(*[_gather_portfolio(b) for b in COLLATERAL_BOOKS])
    for book, port in zip(COLLATERAL_BOOKS, ports):
        # Forwards: on the collateral side (PnL - Trades), not in the liability.
        fwd_mtm[book] = _otc_forwards(port)
        for k, v in _net_mtm_by_cp(port, include_forwards=False).items():
            net_mtm[k] = net_mtm.get(k, 0.0) + v
        l, d, n = _compute_liabilities(port, include_forwards=False)
        for k, v in l.items():
            liab.setdefault(k, {b: 0.0 for b in COLLATERAL_BOOKS})[book] = v
        for k, name in d.items():
            disp.setdefault(k, name)
        for k, c in n.items():
            counts[k] = counts.get(k, 0) + c
    netted = {k: max(0.0, -v) for k, v in net_mtm.items()}
    return liab, disp, counts, netted


@router.get("/map")
async def collateral_map():
    """Collateral map: USD value of each asset sitting at each counterparty.

    Cells are token quantities (counterparty_collateral); USD = qty × price.
    Also returns, per counterparty, our MtM liability and the post-haircut
    balance (surplus) / debit (to post) = haircut collateral − liability.
    """
    db = await get_db()
    cur = await db.execute("SELECT counterparty, asset, book, qty FROM counterparty_collateral")
    rows = await cur.fetchall()
    # Collar-loan counterparties leave the map with their posted collateral AND
    # their liability together. The liability already went when portfolio_pnl
    # dropped their trades, so keeping the posted side here would show haircut
    # collateral against nothing and report a meaningless surplus.
    #
    # Note what this costs: what is posted to FalconX and Galaxy is no longer
    # visible on this screen. That was the explicit choice — those books are
    # managed as loans, not as desk risk — but it does mean the collateral map
    # is now the managed book's map, not everything the firm has posted.
    rows = drop_collar_loans(rows)

    assets = list(MAP_ASSETS)
    for r in rows:
        a = (r["asset"] or "").upper()
        if a and a not in assets:
            assets.append(a)

    prices, overrides, live = await _effective_prices(assets)

    # Per counterparty: quantities split by book (ETH / FIL). The total posted
    # per asset is the sum across books.
    cps: dict[str, dict] = {}
    for r in rows:
        k = r["counterparty"].lower()
        book = (r["book"] or "FIL").upper()
        book = book if book in COLLATERAL_BOOKS else "FIL"
        entry = cps.setdefault(k, {"display": r["counterparty"],
                                   "books": {b: {} for b in COLLATERAL_BOOKS}})
        entry["books"][book][(r["asset"] or "").upper()] = float(r["qty"] or 0)
    # Manual cells as typed (what the inputs show and save), before the auto P&L.
    manual = {k: {b: dict(v["books"][b]) for b in COLLATERAL_BOOKS} for k, v in cps.items()}
    fwd_mtm: dict[str, dict] = {}
    liab, liab_disp, pos_counts, liab_netted = await _liability_by_cp(fwd_mtm)
    auto_rows = drop_collar_loans(forward_pnl_rows(fwd_mtm))
    auto_by_cp: dict[str, dict[str, float]] = {}
    for a in auto_rows:
        k = a["counterparty"].lower()
        entry = cps.setdefault(k, {"display": a["counterparty"], "books": {b: {} for b in COLLATERAL_BOOKS}})
        cell = entry["books"][a["book"]]
        cell[AUTO_PNL_ASSET] = float(cell.get(AUTO_PNL_ASSET, 0.0)) + a["qty"]
        auto_by_cp.setdefault(k, {})[a["book"]] = auto_by_cp.get(k, {}).get(a["book"], 0.0) + a["qty"]
    for k, n in liab_disp.items():
        cps.setdefault(k, {"display": n, "books": {b: {} for b in COLLATERAL_BOOKS}})

    out_cps = []
    for k, info in cps.items():
        books = {b: {a: float(info["books"].get(b, {}).get(a, 0) or 0) for a in assets}
                 for b in COLLATERAL_BOOKS}
        qtys = {a: sum(books[b][a] for b in COLLATERAL_BOOKS) for a in assets}
        usd = {a: round(qtys[a] * prices[a], 2) for a in assets}
        total = round(sum(usd.values()), 2)
        _nh, hc = _haircut_value(qtys, prices, counterparty=k)
        lb = liab.get(k, {})
        l = sum(lb.values())
        # Per book: the collateral posted against that book (map rows) vs that
        # book's liability. The concentration haircut rate depends on the
        # counterparty's TOTAL holding, so each book's slice gets that same
        # blended rate and the two books add up to the counterparty total.
        by_book = {}
        for b in COLLATERAL_BOOKS:
            mkt = sum(books[b][a] * prices[a] for a in assets)
            hcb = sum(books[b][a] * prices[a] * (1 - effective_haircut_rate(k, a, qtys[a]))
                      for a in assets if books[b][a])
            lbb = float(lb.get(b, 0.0))
            by_book[b] = {"collateral_usd": round(mkt, 2), "collateral_haircut_usd": round(hcb, 2),
                          "liability_usd": round(lbb, 2), "balance_usd": round(hcb - lbb, 2),
                          "usd": {a: round(books[b][a] * prices[a], 2) for a in assets}}
        ln = liab_netted.get(k, 0.0)
        out_cps.append({
            "counterparty": info["display"],
            "books": books,
            "manual_books": {b: {a: float((manual.get(k) or {}).get(b, {}).get(a, 0) or 0) for a in assets}
                             for b in COLLATERAL_BOOKS},
            "auto_pnl": {b: round(v, 2) for b, v in (auto_by_cp.get(k) or {}).items()},
            "qtys": qtys,
            "usd": usd,
            "total_usd": total,
            "liability_usd": round(l, 2),
            "collateral_haircut_usd": round(hc, 2),
            "balance_usd": round(hc - l, 2),
            "liability_netted_usd": round(ln, 2),
            "balance_netted_usd": round(hc - ln, 2),
            "by_book": by_book,
            "positions": pos_counts.get(k, 0),
        })
    out_cps.sort(key=lambda c: c["total_usd"], reverse=True)
    book_totals = {
        b: {f: round(sum(c["by_book"][b][f] for c in out_cps), 2)
            for f in ("collateral_usd", "collateral_haircut_usd", "liability_usd", "balance_usd")}
        for b in COLLATERAL_BOOKS}

    asset_totals = {a: round(sum(c["usd"][a] for c in out_cps), 2) for a in assets}
    grand_total = round(sum(asset_totals.values()), 2)

    return {
        "assets": assets,
        "asset_labels": {a: MAP_ASSET_LABELS.get(a, a) for a in assets},
        "usd_assets": [a for a in assets if a in USD_ASSETS],
        "auto_pnl_asset": AUTO_PNL_ASSET,
        "pnl_assets": list(PNL_ASSETS),
        "prices": prices,
        "price_overrides": overrides,
        "live_prices": live,
        "haircuts": HAIRCUTS,
        # Keyed by lowercased counterparty so the frontend can apply the same
        # concentration tiers client-side (Portfolio P&L collateral overlay).
        "haircut_tiers": TIERED_HAIRCUTS,
        "counterparties": out_cps,
        "asset_totals": asset_totals,
        "grand_total_usd": grand_total,
        "total_liability_usd": round(sum(sum(v.values()) for v in liab.values()), 2),
        "book_totals": book_totals,
        "total_balance_usd": round(sum(c["balance_usd"] for c in out_cps), 2),
        "total_liability_netted_usd": round(sum(c["liability_netted_usd"] for c in out_cps), 2),
        "total_balance_netted_usd": round(sum(c["balance_netted_usd"] for c in out_cps), 2),
    }


class MapCell(BaseModel):
    counterparty: str
    asset: str
    book: str = "FIL"  # which options book this collateral backs: ETH or FIL
    qty: float = 0.0


@router.put("/map/cell")
async def upsert_map_cell(payload: MapCell):
    cp = payload.counterparty.strip()
    a = payload.asset.strip().upper()
    book = payload.book.strip().upper()
    if not cp:
        raise HTTPException(status_code=400, detail="counterparty required")
    if not a:
        raise HTTPException(status_code=400, detail="asset required")
    if book not in COLLATERAL_BOOKS:
        raise HTTPException(status_code=400, detail="book must be ETH or FIL")
    if payload.qty < 0 and a not in PNL_ASSETS:
        raise HTTPException(status_code=400, detail="qty must be >= 0")
    db = await get_db()
    now = datetime.utcnow().isoformat()
    await db.execute(
        """INSERT INTO counterparty_collateral (counterparty, asset, book, qty, updated_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(counterparty, asset, book) DO UPDATE SET
              qty = excluded.qty, updated_at = excluded.updated_at""",
        (cp, a, book, float(payload.qty), now),
    )
    await db.commit()
    return {"ok": True}


class MapCells(BaseModel):
    cells: list[MapCell]


@router.put("/map/cells")
async def upsert_map_cells(payload: MapCells):
    """Bulk-save edited collateral quantities in one request/transaction.

    Lets the Collateral Map batch a screen's worth of edits behind a single
    "Save changes" click instead of a round-trip + reload per cell.
    """
    now = datetime.utcnow().isoformat()
    rows = []
    for c in payload.cells:
        cp = c.counterparty.strip()
        a = c.asset.strip().upper()
        book = c.book.strip().upper()
        if not cp or not a:
            raise HTTPException(status_code=400, detail="counterparty and asset required")
        if book not in COLLATERAL_BOOKS:
            raise HTTPException(status_code=400, detail="book must be ETH or FIL")
        if c.qty < 0 and a not in PNL_ASSETS:
            raise HTTPException(status_code=400, detail="qty must be >= 0")
        rows.append((cp, a, book, float(c.qty), now))

    db = await get_db()
    await db.executemany(
        """INSERT INTO counterparty_collateral (counterparty, asset, book, qty, updated_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(counterparty, asset, book) DO UPDATE SET
              qty = excluded.qty, updated_at = excluded.updated_at""",
        rows,
    )
    await db.commit()
    return {"ok": True, "saved": len(rows)}


class PriceUpdate(BaseModel):
    asset: str
    price: float | None = None  # null clears the override (revert to live)


@router.put("/price")
async def upsert_price(payload: PriceUpdate):
    a = payload.asset.strip().upper()
    if not a:
        raise HTTPException(status_code=400, detail="asset required")
    db = await get_db()
    if payload.price is None:
        await db.execute("DELETE FROM collateral_price WHERE asset = ? COLLATE NOCASE", (a,))
    else:
        if payload.price < 0:
            raise HTTPException(status_code=400, detail="price must be >= 0")
        now = datetime.utcnow().isoformat()
        await db.execute(
            """INSERT INTO collateral_price (asset, price, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(asset) DO UPDATE SET price = excluded.price, updated_at = excluded.updated_at""",
            (a, float(payload.price), now),
        )
    await db.commit()
    return {"ok": True}


class CounterpartyAdd(BaseModel):
    counterparty: str


@router.post("/counterparty")
async def add_map_counterparty(payload: CounterpartyAdd):
    cp = payload.counterparty.strip()
    if not cp:
        raise HTTPException(status_code=400, detail="counterparty required")
    db = await get_db()
    now = datetime.utcnow().isoformat()
    # A zero USDC row makes the counterparty appear as a column in the map.
    await db.execute(
        """INSERT OR IGNORE INTO counterparty_collateral (counterparty, asset, book, qty, updated_at)
           VALUES (?, 'USDC', 'FIL', 0, ?)""",
        (cp, now),
    )
    await db.commit()
    return {"ok": True}


@router.delete("/counterparty")
async def delete_map_counterparty(counterparty: str):
    cp = counterparty.strip()
    if not cp:
        raise HTTPException(status_code=400, detail="counterparty required")
    db = await get_db()
    await db.execute(
        "DELETE FROM counterparty_collateral WHERE counterparty = ? COLLATE NOCASE", (cp,)
    )
    await db.commit()
    return {"ok": True}
