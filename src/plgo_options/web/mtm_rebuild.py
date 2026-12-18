"""MTM history rebuilt from the trades and the stored daily prices.

The old MTM History screen showed ``portfolio_mtm_history``: one book-level
row per day, written the first time somebody opened Portfolio P&L that day,
frozen with whatever pricing was live then. Days nobody opened the screen are
missing, a methodology change splits the series, and nothing says which
counterparty moved.

This rebuilds every day from scratch, per counterparty, from:

* the trade blotter (``trades``) - each leg lives from its trade date until it
  expires, or until the day it was closed early (the audit log's status
  change), whichever comes first. Deleted legs never existed; legs converted to
  a forward are skipped because the forward (same trade date) stands in for
  them exactly;
* the forward book (``forward_trades``) - linear, qty x (spot - forward),
  settled at its own fixing / settled P&L when it has one;
* the stored daily closes and vols (``data.price_history``).

Valuation, at each UTC daily close:

* time to expiry runs to 08:00 UTC on the expiry date;
* vol = the counterparty's own flat mark vol when one is calibrated
  (cpty_pricing.mark_vol_pct - what its statements use, same as live MTM),
  else ETH's 30-day ATM implied (Deribit DVOL) for ETH, and DVOL x the 30-day
  FIL/ETH realised-vol ratio for FIL (the scaling the live FIL surface uses).
  Flat across strikes: there is no stored historical skew;
* an expired leg settles at intrinsic on the close before its 08:00 fixing.

Per counterparty and day it reports MTM, and lifetime P&L = premiums received
- paid + settled payoffs + MTM, with the day's P&L change split into spot,
time, vol and new trades. One methodology for every day, so the series does
not jump when the live pricing changes.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import numpy as np
from scipy.special import ndtr


def _pdf(x):
    return np.exp(-0.5 * np.asarray(x) ** 2) / math.sqrt(2.0 * math.pi)

from plgo_options.data.collar_loans import is_collar_loan
from plgo_options.pricing.cpty_pricing import mark_vol_pct

FIXING_HOURS = 8.0          # options and forwards fix at 08:00 UTC
RV_WINDOW = 30              # realised-vol window for the FIL/ETH scaling
RV_RATIO_BOUNDS = (0.5, 4.0)
DEFAULT_VOL_PCT = {"ETH": 70.0, "FIL": 110.0}   # only if no stored vol at all
UNASSIGNED = "Unassigned"


# ── inputs ────────────────────────────────────────────────────────────────────

def parse_day(v) -> date | None:
    s = str(v or "").strip()[:10]
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


@dataclass
class Leg:
    id: int
    cpty: str
    opt: str              # "C" / "P"
    dir: int              # +1 bought, -1 sold
    qty: float
    strike: float
    start: date           # trade date: in the book from this close on
    end: date             # first day NOT in the book (expiry, or early close)
    expiry: date
    premium: float | None # signed cash to us on the trade date (None: booking error, entered at first mark)
    closed_early: bool = False
    flags: list[str] = field(default_factory=list)
    created: date | None = None   # when it was entered in the blotter
    cap: float = 0.0              # most the leg can be worth (qty x spot / strike)
    trade_id: str = ""


@dataclass
class Fwd:
    id: int
    cpty: str
    dir: int
    qty: float
    price: float
    start: date
    end: date             # settled / maturity: first day not in the book
    settle_pnl: float | None   # known settled P&L, else None (use spot)
    fixing: float | None


def norm_cpty(name, seen: dict[str, str]) -> str:
    raw = " ".join(str(name or "").split())
    if not raw:
        return UNASSIGNED
    key = raw.replace(" ", "").lower()
    return seen.setdefault(key, raw)


DELETED_AS_MISTAKE_DAYS = 2


def legs_from_rows(trades: list[dict], closes: dict, seen: dict[str, str]) -> tuple[list[Leg], list[dict]]:
    """Blotter rows -> legs. ``closes`` maps trade id -> {"expired": date,
    "deleted": date}: when its status last moved there (the audit log), which
    dates an early close. A bare date is read as the expired date.

    Deleted legs: one deleted within DELETED_AS_MISTAKE_DAYS of being entered
    was a booking mistake and never existed. One deleted later sat in the live
    book until then - rolls have been recorded by deleting the old legs (KeyRock
    ETH, 29 Jul 2026: the May book deleted a minute before the new structure was
    booked) - so it is a position closed on its deletion date."""
    legs, issues = [], []
    for t in trades:
        status = str(t.get("status") or "").lower()
        if status == "converted":
            continue
        c = closes.get(int(t["id"])) if t.get("id") is not None else None
        c = {"expired": c} if isinstance(c, date) else (c or {})
        deleted_on = None
        if status == "deleted":
            created = parse_day(t.get("created_at"))
            deleted_on = c.get("deleted")
            if not created or not deleted_on or (deleted_on - created).days <= DELETED_AS_MISTAKE_DAYS:
                continue
        opt = str(t.get("option_type") or "")[:1].upper()
        side = str(t.get("side") or "").lower()
        start, expiry = parse_day(t.get("trade_date")), parse_day(t.get("expiry"))
        qty, strike = abs(float(t.get("qty") or 0)), float(t.get("strike") or 0)
        if opt not in ("C", "P") or side not in ("buy", "sell") or not start or not expiry or qty <= 0 or strike <= 0:
            if status == "deleted":
                continue
            issues.append({"id": t.get("id"), "trade_id": t.get("trade_id"),
                           "issue": "unpriceable leg (type/side/date/qty/strike missing) - left out"})
            continue
        d = 1 if side == "buy" else -1
        flags = []
        prem = float(t.get("premium_usd") or 0.0)
        per = float(t.get("premium_per") or 0.0)
        from_per = -d * qty * abs(per)
        if per != 0.0 and (prem == 0.0 or (abs(prem) < 1.0 and abs(abs(prem) - abs(from_per)) > 1.0)):
            # premium_usd missing (or a per-unit number typed into the USD
            # field): rebuild it from premium per unit, the Deals-page rule.
            if prem != 0.0:
                flags.append(f"premium_usd {prem:g} looked per-unit; used premium_per x qty")
            prem = from_per
        end = expiry
        closed_early = False
        if status == "deleted":
            cd = min(x for x in (c.get("expired"), deleted_on) if x)
            if cd <= start:
                continue                      # gone before it was ever traded
            flags.append("closed by deletion")
        else:
            cd = c.get("expired") if status == "expired" else None
        if cd and start <= cd < expiry:
            end, closed_early = max(cd, start + timedelta(days=1)), True
        # Most an option can be worth per unit: spot for a call, strike for a put.
        ref = float(t.get("ref_spot") or 0.0)
        legs.append(Leg(int(t["id"]), norm_cpty(t.get("counterparty"), seen), opt, d, qty, strike,
                        start, end, expiry, prem, closed_early, flags,
                        created=parse_day(t.get("created_at")),
                        cap=qty * ((ref if ref > 0 else strike * 2.0) if opt == "C" else strike),
                        trade_id=str(t.get("trade_id") or "")))
        notes = [f for f in flags if f != "closed by deletion"]   # counted in stats, not an issue
        if notes:
            issues.append({"id": t["id"], "trade_id": t.get("trade_id"), "issue": "; ".join(notes)})

    # Re-bookings. A leg closed early and then entered again with the same
    # terms and the SAME trade date (quantity may be corrected) was a booking
    # redone, not a close and a new trade: the re-entry stands for the whole
    # period and the original is dropped. Applying both from the trade date
    # double-counted Flowdesk ETH by ~$10M for a month (Aug 2026: 2493-2510
    # expired on 08-25, re-entered as 2622-2652 on 08-27). Real rolls book
    # their offsets on a new trade date, so they are not caught by this.
    by_terms: dict[tuple, list[Leg]] = {}
    for l in legs:
        by_terms.setdefault((l.cpty, l.opt, l.dir, l.strike, l.expiry, l.start), []).append(l)
    superseded: set[int] = set()
    for group in by_terms.values():
        if len(group) < 2:
            continue
        # A deleted leg with a surviving twin (same terms, same trade date) was
        # a duplicate cleaned up late, not a position closed by deletion.
        survivors = [m for m in group if "closed by deletion" not in m.flags]
        for l in group:
            if "closed by deletion" in l.flags and survivors:
                superseded.add(l.id)
                issues.append({"id": l.id, "trade_id": l.trade_id, "kind": "rebooked",
                               "issue": f"deleted duplicate of #{survivors[0].id} (same terms and trade date) - dropped"})
        for l in group:
            if l.id in superseded:
                continue
            if not l.closed_early:
                continue
            later = [m for m in group if m is not l and m.id not in superseded and m.created and
                     m.created >= l.end - timedelta(days=1) and (m.created, m.id) > (l.created or date.min, l.id)]
            if later:
                superseded.add(l.id)
                issues.append({"id": l.id, "trade_id": l.trade_id,
                               "issue": f"re-booked as #{later[0].id} (same terms and trade date, entered "
                                        f"{later[0].created.isoformat()}) - original dropped", "kind": "rebooked"})
    legs = [l for l in legs if l.id not in superseded]
    # A structure's net premium may sit on one leg, so plausibility is judged per
    # deal (counterparty + trade date): its net premium can't exceed what all
    # its legs together could be worth. Beyond that it is a booking error (e.g.
    # 123,936/ETH on a 1700 call with ETH at 1,400) - the deal's premiums are
    # left out and it enters at its first marks, so one typo can't swamp the P&L.
    caps: dict[tuple[str, date], list[Leg]] = {}
    for l in legs:
        caps.setdefault((l.cpty, l.start), []).append(l)
    for (cpty, start), members in caps.items():
        net = sum(l.premium or 0.0 for l in members)
        cap = sum(l.cap for l in members)
        if cap > 0 and abs(net) > cap * 1.05:
            for l in members:
                l.premium = None
                l.flags.append("deal premium rejected")
                issues.append({"id": l.id, "trade_id": l.trade_id,
                               "issue": f"{cpty} {start.isoformat()} deal: net premium {net:,.0f} exceeds the most "
                                        f"its legs could be worth ({cap:,.0f}) - booking error? premiums ignored, "
                                        f"legs entered at their first marks"})
    return legs, issues


def fwds_from_rows(rows: list[dict], seen: dict[str, str]) -> list[Fwd]:
    out = []
    for f in rows:
        if str(f.get("status") or "").lower() == "deleted":
            continue
        start, mat = parse_day(f.get("trade_date")), parse_day(f.get("maturity_date"))
        if not start or not mat:
            continue
        settled = parse_day(f.get("settled_at"))
        closed = str(f.get("status") or "").lower() == "closed"
        end = min(mat, settled) if (closed and settled) else mat
        end = max(end, start + timedelta(days=1))
        spnl = f.get("settled_pnl_usd")
        fix = f.get("fixing_price")
        out.append(Fwd(int(f["id"]), norm_cpty(f.get("counterparty"), seen),
                       1 if str(f.get("side")).lower() == "buy" else -1, abs(float(f.get("qty") or 0)),
                       float(f.get("forward_price") or 0), start, end,
                       float(spnl) if (closed and spnl is not None) else None,
                       float(fix) if fix not in (None, "") else None))
    return out


# ── market series ─────────────────────────────────────────────────────────────

def ffill(series: dict[str, float], days: list[date]) -> tuple[list[float | None], list[bool]]:
    """Value per day, carrying the last known value forward; flags carried days."""
    keys = sorted(series)
    out, carried, j, last = [], [], 0, None
    for d in days:
        iso = d.isoformat()
        while j < len(keys) and keys[j] <= iso:
            last = series[keys[j]]
            j += 1
        out.append(last)
        carried.append(iso not in series)
    return out, carried


def realised_vol(spots: list[float | None], window: int = RV_WINDOW) -> list[float | None]:
    out: list[float | None] = []
    rets: list[float] = []
    for i, s in enumerate(spots):
        p = spots[i - 1] if i else None
        if s and p and s > 0 and p > 0:
            rets.append(math.log(s / p))
        else:
            rets.append(float("nan"))
        w = [r for r in rets[-window:] if r == r]
        out.append(float(np.std(w, ddof=1) * math.sqrt(365.0)) if len(w) >= 10 else None)
    return out


def vol_series(asset: str, days: list[date], spot: list, eth_spot: list, eth_iv: list) -> tuple[list[float], list[str]]:
    """ATM vol (%) per day for legs without a counterparty mark vol."""
    if asset == "ETH":
        return ([v if v else DEFAULT_VOL_PCT["ETH"] for v in eth_iv],
                ["DVOL" if v else "default" for v in eth_iv])
    rv_a, rv_e = realised_vol(spot), realised_vol(eth_spot)
    vols, src = [], []
    for iv, a, e in zip(eth_iv, rv_a, rv_e):
        if iv and a and e:
            ratio = min(max(a / e, RV_RATIO_BOUNDS[0]), RV_RATIO_BOUNDS[1])
            vols.append(iv * ratio)
            src.append("DVOL x RV ratio")
        else:
            vols.append(DEFAULT_VOL_PCT.get(asset, 100.0))
            src.append("default")
    return vols, src


# ── pricing ───────────────────────────────────────────────────────────────────

def bs(S: float, K: np.ndarray, T: np.ndarray, sig: np.ndarray, is_call: np.ndarray) -> np.ndarray:
    """Black-Scholes at r=0, vectorised over legs; T<=0 -> intrinsic."""
    K = np.asarray(K, float)
    T = np.asarray(T, float)
    sig = np.asarray(sig, float)
    intrinsic = np.where(is_call, np.maximum(S - K, 0.0), np.maximum(K - S, 0.0))
    live = (T > 0) & (sig > 0)
    v = np.sqrt(np.where(live, T, 1.0)) * np.where(live, sig, 1.0)
    d1 = (np.log(S / K) + 0.5 * v * v) / v
    d2 = d1 - v
    call = S * ndtr(d1) - K * ndtr(d2)
    put = K * ndtr(-d2) - S * ndtr(-d1)
    return np.where(live, np.where(is_call, call, put), intrinsic)


def years_to_fix(expiry: date, day: date) -> float:
    """From the close of `day` (00:00 UTC next day) to 08:00 UTC on expiry."""
    return max(((expiry - day).days - 1) + FIXING_HOURS / 24.0, 0.0) / 365.25


# ── the rebuild ───────────────────────────────────────────────────────────────

def _blank():
    return {"mtm": 0.0, "options_mtm": 0.0, "forward_mtm": 0.0, "legs": 0, "forwards": 0,
            "premium_cum": 0.0, "realised_cum": 0.0, "pnl": 0.0, "d_mtm": 0.0, "d_pnl": 0.0,
            "attr": {"spot": 0.0, "time": 0.0, "vol": 0.0, "new": 0.0, "settled": 0.0},
            "delta": 0.0, "vega": 0.0}


def rebuild(asset: str, legs: list[Leg], fwds: list[Fwd], prices: dict[str, float],
            eth_prices: dict[str, float], eth_iv: dict[str, float],
            start: date, end: date, report_from: date | None = None) -> dict:
    """Day-by-day, per-counterparty MTM and P&L from ``start`` to ``end``.

    Everything is accumulated from ``start`` (cumulative premium / settlements
    need the whole history); only days >= ``report_from`` are returned."""
    asset = asset.upper()
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    spot, spot_carried = ffill(prices, days)
    eth_s, _ = ffill(eth_prices, days)
    iv, _ = ffill(eth_iv, days)
    atm, atm_src = vol_series(asset, days, spot, eth_s, iv)

    n = len(legs)
    K = np.array([l.strike for l in legs], float)
    Q = np.array([l.dir * l.qty for l in legs], float)
    is_call = np.array([l.opt == "C" for l in legs], bool)
    cp = [l.cpty for l in legs]
    starts = np.array([l.start.toordinal() for l in legs])
    ends = np.array([l.end.toordinal() for l in legs])
    exp_ord = np.array([l.expiry.toordinal() for l in legs], float)
    # Legs whose counterparty has its own mark vol (evaluated each day against
    # that day's spot: a two-sided method's far-wing rule depends on it).
    has_mark = np.array([mark_vol_pct(l.cpty, asset, l.strike, l.strike) is not None for l in legs], bool)

    cpties = sorted({l.cpty for l in legs} | {f.cpty for f in fwds})
    state = {c: {"premium_cum": 0.0, "realised_cum": 0.0} for c in cpties}
    prev_val = np.zeros(n)          # leg values at the previous close
    prev_T = np.zeros(n)
    prev_sig = np.zeros(n)
    prev_open = np.zeros(n, bool)
    prev_fwd: dict[int, float] = {}
    prev_mtm = {c: 0.0 for c in cpties}
    prev_pnl = {c: 0.0 for c in cpties}
    out_days = []

    for di, day in enumerate(days):
        S = spot[di]
        if not S:
            continue
        o = day.toordinal()
        sig_atm = atm[di] / 100.0
        T = np.maximum((exp_ord - o - 1) + FIXING_HOURS / 24.0, 0.0) / 365.25
        open_ = (starts <= o) & (o < ends)
        sig = np.full(n, sig_atm)
        val = np.zeros(n)
        idx_open = np.nonzero(open_)[0]
        for i in idx_open:
            if has_mark[i]:
                mv = mark_vol_pct(cp[i], asset, S, K[i])
                if mv is not None:
                    sig[i] = mv / 100.0
        if len(idx_open):
            val[idx_open] = bs(S, K[idx_open], T[idx_open], sig[idx_open], is_call[idx_open]) * Q[idx_open]
        rows = {c: _blank() for c in cpties}

        # Premiums land on the trade date.
        for i in np.nonzero(starts == o)[0]:
            state[cp[i]]["premium_cum"] += _premium(legs[i], val[i])
        # Legs leaving the book today realise their last value: intrinsic for an
        # expiry (T=0 at the prior close's fixing), the model value for an
        # early close (the unwind price is not stored).
        leaving = prev_open & ~open_
        for i in np.nonzero(leaving)[0]:
            l = legs[i]
            if l.closed_early:
                realised = prev_val[i]
            else:
                fix_spot = spot[di - 1] if di else S
                realised = Q[i] * (max(fix_spot - l.strike, 0.0) if l.opt == "C" else max(l.strike - fix_spot, 0.0))
            state[cp[i]]["realised_cum"] += realised
            rows[cp[i]]["attr"]["settled"] += realised - prev_val[i]

        # Attribution for legs open on both closes: spot, then time, then vol.
        both = prev_open & open_
        if both.any():
            idx = np.nonzero(both)[0]
            v_spot = bs(S, K[idx], prev_T[idx], prev_sig[idx], is_call[idx]) * Q[idx]
            v_time = bs(S, K[idx], T[idx], prev_sig[idx], is_call[idx]) * Q[idx]
            for j, i in enumerate(idx):
                a = rows[cp[i]]["attr"]
                a["spot"] += v_spot[j] - prev_val[i]
                a["time"] += v_time[j] - v_spot[j]
                a["vol"] += val[i] - v_time[j]
        for i in np.nonzero(open_ & ~prev_open)[0]:
            # Day-one P&L of a new leg: premium plus its first mark.
            rows[cp[i]]["attr"]["new"] += val[i] + _premium(legs[i], val[i])

        # Greeks for the open book (per counterparty), for the table.
        if open_.any():
            idx = np.nonzero(open_)[0]
            live = (T[idx] > 0)
            v = np.sqrt(np.where(live, T[idx], 1.0)) * sig[idx]
            d1 = (np.log(S / K[idx]) + 0.5 * v * v) / v
            dlt = np.where(live, np.where(is_call[idx], ndtr(d1), ndtr(d1) - 1.0),
                           np.where(is_call[idx], (S > K[idx]) * 1.0, (S < K[idx]) * -1.0))
            vega = np.where(live, S * _pdf(d1) * np.sqrt(np.where(live, T[idx], 0.0)) / 100.0, 0.0)
            for j, i in enumerate(idx):
                r = rows[cp[i]]
                r["options_mtm"] += val[i]
                r["legs"] += 1
                r["delta"] += Q[i] * dlt[j]
                r["vega"] += Q[i] * vega[j]

        # Forwards.
        cur_fwd: dict[int, float] = {}
        for f in fwds:
            r = rows[f.cpty]
            if f.start.toordinal() <= o < f.end.toordinal():
                m = f.dir * f.qty * (S - f.price)
                cur_fwd[f.id] = m
                r["forward_mtm"] += m
                r["forwards"] += 1
                r["delta"] += f.dir * f.qty
                if f.id in prev_fwd:
                    r["attr"]["spot"] += m - prev_fwd[f.id]
                else:
                    r["attr"]["new"] += m
            elif f.id in prev_fwd:
                if f.settle_pnl is not None:
                    realised = f.settle_pnl
                elif f.fixing:
                    realised = f.dir * f.qty * (f.fixing - f.price)
                else:
                    realised = prev_fwd[f.id]
                state[f.cpty]["realised_cum"] += realised
                r["attr"]["settled"] += realised - prev_fwd[f.id]

        for c in cpties:
            r = rows[c]
            r["mtm"] = r["options_mtm"] + r["forward_mtm"]
            r["premium_cum"] = state[c]["premium_cum"]
            r["realised_cum"] = state[c]["realised_cum"]
            r["pnl"] = r["premium_cum"] + r["realised_cum"] + r["mtm"]
            r["d_mtm"] = r["mtm"] - prev_mtm[c]
            r["d_pnl"] = r["pnl"] - prev_pnl[c]
            prev_mtm[c], prev_pnl[c] = r["mtm"], r["pnl"]

        if report_from is None or day >= report_from:
            out_days.append({
                "date": day.isoformat(),
                "spot": S,
                "spot_carried": bool(spot_carried[di]),
                "atm_vol_pct": round(atm[di], 2),
                "atm_vol_source": atm_src[di],
                "by_cpty": {c: _round(rows[c]) for c in cpties
                            if rows[c]["legs"] or rows[c]["forwards"] or abs(rows[c]["d_pnl"]) > 0.5
                            or abs(rows[c]["pnl"]) > 0.5},
            })

        prev_val, prev_T, prev_sig, prev_open = val, T, sig, open_
        prev_fwd = cur_fwd

    return {"asset": asset, "counterparties": cpties, "days": out_days,
            "mark_vol_legs": int(np.count_nonzero(has_mark))}


def _round(r: dict) -> dict:
    out = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in r.items() if k != "attr"}
    out["delta"] = round(r["delta"], 2)
    out["vega"] = round(r["vega"], 2)
    out["attr"] = {k: round(v, 2) for k, v in r["attr"].items()}
    return out


def totals(day: dict, include: set[str] | None = None) -> dict:
    """Sum a day's counterparties (optionally a subset)."""
    t = _blank()
    for c, r in day["by_cpty"].items():
        if include is not None and c not in include:
            continue
        for k in ("mtm", "options_mtm", "forward_mtm", "legs", "forwards", "premium_cum",
                  "realised_cum", "pnl", "d_mtm", "d_pnl", "delta", "vega"):
            t[k] += r[k]
        for k in t["attr"]:
            t["attr"][k] += r["attr"][k]
    return _round(t)


def managed(cpties: list[str], include_collar_loans: bool) -> set[str]:
    return {c for c in cpties if include_collar_loans or not is_collar_loan(c)}


def day_detail(asset: str, legs: list[Leg], fwds: list[Fwd], prices: dict[str, float],
               eth_prices: dict[str, float], eth_iv: dict[str, float], day: date, want) -> dict:
    """Every leg and forward open at ``day``'s close, valued by the same rules
    as rebuild(), so any number on the chart can be traced to its trades."""
    asset = asset.upper()
    window = [day - timedelta(days=i) for i in range(RV_WINDOW * 2, -1, -1)]
    spot, carried = ffill(prices, window)
    eth_s, _ = ffill(eth_prices, window)
    iv, _ = ffill(eth_iv, window)
    atm, src = vol_series(asset, window, spot, eth_s, iv)
    S = spot[-1]
    if not S:
        return {"asset": asset, "date": day.isoformat(), "spot": None, "legs": [], "forwards": []}
    o = day.toordinal()
    rows = []
    for l in legs:
        if not want(l.cpty) or not (l.start.toordinal() <= o < l.end.toordinal()):
            continue
        mv = mark_vol_pct(l.cpty, asset, S, l.strike)
        vol = mv if mv is not None else atm[-1]
        T = years_to_fix(l.expiry, day)
        px = float(bs(S, np.array([l.strike]), np.array([T]), np.array([vol / 100.0]),
                      np.array([l.opt == "C"]))[0])
        rows.append({"id": l.id, "counterparty": l.cpty, "type": "Call" if l.opt == "C" else "Put",
                     "side": "Buy" if l.dir > 0 else "Sell", "qty": l.qty, "strike": l.strike,
                     "trade_date": l.start.isoformat(), "expiry": l.expiry.isoformat(),
                     "closes": l.end.isoformat() if l.closed_early else None,
                     "days_left": (l.expiry - day).days, "vol_pct": round(vol, 2),
                     "vol_source": "counterparty mark vol" if mv is not None else src[-1],
                     "price": round(px, 6), "mtm": round(l.dir * l.qty * px, 2),
                     "premium": None if l.premium is None else round(l.premium, 2)})
    frows = []
    for f in fwds:
        if not want(f.cpty) or not (f.start.toordinal() <= o < f.end.toordinal()):
            continue
        frows.append({"id": f.id, "counterparty": f.cpty, "side": "Buy" if f.dir > 0 else "Sell",
                      "qty": f.qty, "forward_price": f.price, "trade_date": f.start.isoformat(),
                      "ends": f.end.isoformat(), "mtm": round(f.dir * f.qty * (S - f.price), 2)})
    rows.sort(key=lambda r: (r["counterparty"], r["expiry"], r["strike"]))
    return {"asset": asset, "date": day.isoformat(), "spot": S, "spot_carried": bool(carried[-1]),
            "atm_vol_pct": round(atm[-1], 2), "atm_vol_source": src[-1],
            "legs": rows, "forwards": frows,
            "options_mtm": round(sum(r["mtm"] for r in rows), 2),
            "forward_mtm": round(sum(r["mtm"] for r in frows), 2)}


def _premium(leg: Leg, first_mark: float) -> float:
    """Signed premium cash; a rejected (implausible) premium is replaced by
    minus the leg's first mark, i.e. no day-one P&L."""
    return -first_mark if leg.premium is None else leg.premium


LATE_BOOKING_DAYS = 2


def late_bookings(trades: list[dict], seen: dict[str, str]) -> list[dict]:
    """Deals entered more than LATE_BOOKING_DAYS after their trade date. The
    rebuild applies them from the trade date; the live marks recorded in
    between never saw them - the usual reason the two lines differ."""
    groups: dict[tuple, dict] = {}
    for t in trades:
        if str(t.get("status") or "").lower() == "deleted":
            continue
        td, cd = parse_day(t.get("trade_date")), parse_day(t.get("created_at"))
        if not td or not cd or (cd - td).days <= LATE_BOOKING_DAYS:
            continue
        cp = norm_cpty(t.get("counterparty"), seen)
        g = groups.setdefault((cp, td, cd), {"counterparty": cp, "trade_date": td.isoformat(),
                                             "entered": cd.isoformat(), "days_late": (cd - td).days, "legs": 0})
        g["legs"] += 1
    return sorted(groups.values(), key=lambda g: g["entered"], reverse=True)
