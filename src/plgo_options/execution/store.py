"""The execution bot's state, in the app's SQLite DB next to the agents' tables.

    exec_orders   one parent order: what to trade, by when, the threshold ramp, progress; via 'bot'
                  (worked on screen) or 'rfq' (one leg of an accepted Block RFQ, created filled)
    exec_ticks    the order's passes: fair value, threshold, best cost, action; takes as they
                  happen, the routine ones once a minute; what the Execution page charts
    exec_fills    every fill, with its cost against the spline at the time, Deribit's mark and the mid
    exec_markouts the market after each fill: horizon 0 is the fill itself (index, spline fair,
                  mid, vol, vega), then 5 s to 1 h after it, as the bot saw them (markouts.py)
    exec_lock     a lease so two scheduler calls never work the same orders at once

A perp hedge (ETH-PERPETUAL, qty in ETH) lists in ``hedge_of`` the option orders created with it, whose
fills it keeps pace with (perp.py); its fills are in ETH too, priced in USD, and stay out of the option
cost table, the markouts and the daily option caps.

An order with ``leftover_rfq`` set sends what is unfilled at its deadline as a Block RFQ (leftovers.py);
``leftover_json`` follows it: {status: pending | sent | filled | lapsed | skipped, detail, rfq, ...}.
"""

from __future__ import annotations

import json
import time
from typing import Any

from plgo_options.data.database import get_db

from .threshold import ThresholdOrder

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS exec_orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_ts REAL NOT NULL,
        created_by TEXT DEFAULT '',
        instrument TEXT NOT NULL,
        side TEXT NOT NULL,
        qty REAL NOT NULL,
        deadline_ts REAL NOT NULL,
        start_vp REAL NOT NULL,
        end_vp REAL NOT NULL,
        hard_vp REAL NOT NULL,
        cap REAL NOT NULL,
        mode TEXT NOT NULL DEFAULT 'paper',
        via TEXT NOT NULL DEFAULT 'bot',
        status TEXT NOT NULL DEFAULT 'working',
        filled REAL NOT NULL DEFAULT 0,
        cost_usd REAL NOT NULL DEFAULT 0,
        fees_usd REAL NOT NULL DEFAULT 0,
        note TEXT DEFAULT '',
        finished_ts REAL
    )""",
    """CREATE TABLE IF NOT EXISTS exec_ticks (
        order_id INTEGER NOT NULL REFERENCES exec_orders(id),
        ts REAL NOT NULL,
        action TEXT NOT NULL,
        theta_vp REAL, theta_usd REAL, best_cost REAL,
        fair_usd REAL, iv REAL, vega REAL, S REAL,
        qty REAL NOT NULL DEFAULT 0,
        detail TEXT DEFAULT '',
        PRIMARY KEY (order_id, ts)
    )""",
    """CREATE TABLE IF NOT EXISTS exec_fills (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL REFERENCES exec_orders(id),
        ts REAL NOT NULL,
        intent_id TEXT NOT NULL,
        trade_id TEXT NOT NULL,
        price_eth REAL NOT NULL,
        price_usd REAL NOT NULL,
        qty REAL NOT NULL,
        fee_usd REAL NOT NULL,
        cost_usd REAL NOT NULL,
        fair_usd REAL NOT NULL,
        mode TEXT NOT NULL,
        mark_usd REAL,
        mid_usd REAL,
        UNIQUE (order_id, trade_id)
    )""",
    """CREATE TABLE IF NOT EXISTS exec_markouts (
        fill_id INTEGER NOT NULL REFERENCES exec_fills(id),
        horizon REAL NOT NULL,
        ts REAL NOT NULL,
        S REAL, fair_usd REAL, mid_usd REAL, iv REAL, vega REAL,
        PRIMARY KEY (fill_id, horizon)
    )""",
    """CREATE TABLE IF NOT EXISTS exec_lock (
        name TEXT PRIMARY KEY,
        until REAL NOT NULL,
        last_json TEXT DEFAULT '{}'
    )""",
]

WORKING, PAUSED = "working", "paused"
PERP_LIKE = "%-PERPETUAL"
FINISHED = ("filled", "expired", "cancelled")


async def init_exec_tables() -> None:
    db = await get_db()
    for stmt in SCHEMA:
        await db.execute(stmt)
    # Deribit's mark and the screen mid at each fill (9 Nov 2026); earlier fills have none.
    cur = await db.execute("PRAGMA table_info(exec_fills)")
    have = {r[1] for r in await cur.fetchall()}
    for col in ("mark_usd", "mid_usd"):
        if col not in have:
            await db.execute(f"ALTER TABLE exec_fills ADD COLUMN {col} REAL")
    # a routed fill (17 Dec 2026): the other exchange's cost at the touch when it was taken, per contract, its
    # hedge correction included, and this fill's own correction (OKX's: bot.hedge_adj_usd); routing_summary
    for col, kind in (("alt_venue", "TEXT"), ("alt_cost_usd", "REAL"), ("adj_usd", "REAL")):
        if col not in have:
            await db.execute(f"ALTER TABLE exec_fills ADD COLUMN {col} {kind}")
    # Block RFQ legs next to the bot's orders (13 Nov 2026)
    cur = await db.execute("PRAGMA table_info(exec_orders)")
    have = {r[1] for r in await cur.fetchall()}
    if "via" not in have:
        await db.execute("ALTER TABLE exec_orders ADD COLUMN via TEXT NOT NULL DEFAULT 'bot'")
    # the remainder at the deadline as a Block RFQ (20 Nov 2026)
    if "leftover_rfq" not in have:
        await db.execute("ALTER TABLE exec_orders ADD COLUMN leftover_rfq INTEGER NOT NULL DEFAULT 0")
    if "leftover_json" not in have:
        await db.execute("ALTER TABLE exec_orders ADD COLUMN leftover_json TEXT")
    # the perp hedge of a batch of option orders (26 Nov 2026)
    if "hedge_of" not in have:
        await db.execute("ALTER TABLE exec_orders ADD COLUMN hedge_of TEXT")
    # the exchange an option order trades on (9 Dec 2026): Deribit, or OKX
    if "venue" not in have:
        await db.execute("ALTER TABLE exec_orders ADD COLUMN venue TEXT NOT NULL DEFAULT 'deribit'")
    # one leg worked on both venues (15 Dec 2026): the Deribit order's id, on both orders of the pair
    if "route_group" not in have:
        await db.execute("ALTER TABLE exec_orders ADD COLUMN route_group INTEGER")
    await db.commit()


def _order(r: Any) -> ThresholdOrder:
    return ThresholdOrder(id=r["id"], instrument=r["instrument"], side=r["side"], qty=r["qty"],
                          filled=r["filled"], created_ts=r["created_ts"], deadline_ts=r["deadline_ts"],
                          start_vp=r["start_vp"], end_vp=r["end_vp"], hard_vp=r["hard_vp"], cap=r["cap"],
                          mode=r["mode"], status=r["status"], leftover_rfq=bool(r["leftover_rfq"]),
                          hedge_of=tuple(json.loads(r["hedge_of"])) if r["hedge_of"] else (),
                          venue=r["venue"] or "deribit", route_group=r["route_group"],
                          group_filled=float(r["group_filled"] or 0.0) if "group_filled" in r.keys() else 0.0)


async def create_order(instrument: str, side: str, qty: float, deadline_ts: float, start_vp: float,
                       end_vp: float, hard_vp: float, cap: float, mode: str = "paper",
                       created_by: str = "", note: str = "", now: float | None = None,
                       leftover_rfq: bool = False, hedge_of: list[int] | None = None,
                       venue: str = "deribit") -> int:
    db = await get_db()
    cur = await db.execute(
        "INSERT INTO exec_orders (created_ts, created_by, instrument, side, qty, deadline_ts, start_vp,"
        " end_vp, hard_vp, cap, mode, note, leftover_rfq, hedge_of, venue) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (now or time.time(), created_by, instrument, side, qty, deadline_ts, start_vp, end_vp, hard_vp,
         cap, mode, note, int(leftover_rfq), json.dumps(list(hedge_of)) if hedge_of is not None else None, venue))
    await db.commit()
    return cur.lastrowid


async def route(ids: list[int]) -> None:
    """Make ``ids`` (one leg's Deribit order first, then its OKX one) one routed group: the first's id."""
    db = await get_db()
    await db.execute(f"UPDATE exec_orders SET route_group = ? WHERE id IN ({','.join('?' * len(ids))})",
                     (ids[0], *ids))
    await db.commit()


async def record_rfq_leg(instrument: str, side: str, mode: str, fills: list[dict[str, Any]], note: str,
                         created_by: str = "", now: float | None = None) -> int:
    """One leg of an accepted Block RFQ: an order created filled (via 'rfq'), with its trades as fills."""
    now = now or time.time()
    qty = sum(f["qty"] for f in fills)
    db = await get_db()
    cur = await db.execute(
        "INSERT INTO exec_orders (created_ts, created_by, instrument, side, qty, deadline_ts, start_vp, end_vp,"
        " hard_vp, cap, mode, via, status, note, finished_ts) VALUES (?,?,?,?,?,?,0,0,0,?,?,'rfq','filled',?,?)",
        (now, created_by, instrument, side, qty, now, qty, mode, note, now))
    await db.commit()
    await add_fills(cur.lastrowid, fills)
    return cur.lastrowid


async def working_orders() -> list[ThresholdOrder]:
    db = await get_db()
    cur = await db.execute(
        "SELECT o.*, (SELECT COALESCE(SUM(s.filled), 0) FROM exec_orders s WHERE o.route_group IS NOT NULL"
        " AND s.route_group = o.route_group AND s.id != o.id) AS group_filled"
        " FROM exec_orders o WHERE o.status = ? ORDER BY o.id", (WORKING,))
    return [_order(r) for r in await cur.fetchall()]


async def group_ids(oid: int) -> list[int]:
    """The orders routed with ``oid`` (bot.py, "Routing"), itself included; just [oid] if it is not routed."""
    db = await get_db()
    cur = await db.execute("SELECT s.id FROM exec_orders o JOIN exec_orders s ON s.route_group = o.route_group"
                           " WHERE o.id = ? ORDER BY s.id", (oid,))
    return [r[0] for r in await cur.fetchall()] or [oid]


async def get_order(oid: int) -> dict[str, Any] | None:
    db = await get_db()
    cur = await db.execute("SELECT * FROM exec_orders WHERE id = ?", (oid,))
    r = await cur.fetchone()
    return dict(r) if r else None


async def orders_by_id(ids: list[int] | tuple[int, ...]) -> list[dict[str, Any]]:
    if not ids:
        return []
    db = await get_db()
    cur = await db.execute(f"SELECT * FROM exec_orders WHERE id IN ({','.join('?' * len(ids))})", tuple(ids))
    return [dict(r) for r in await cur.fetchall()]


async def list_orders(limit: int = 100) -> list[dict[str, Any]]:
    """Working and paused orders first, then the most recent finished ones; each with its last tick."""
    db = await get_db()
    cur = await db.execute(
        "SELECT o.*, t.action AS last_action, t.detail AS last_detail, t.best_cost AS last_best_cost,"
        " t.theta_usd AS last_theta_usd, t.ts AS last_ts FROM exec_orders o"
        " LEFT JOIN exec_ticks t ON t.order_id = o.id"
        " AND t.ts = (SELECT MAX(ts) FROM exec_ticks WHERE order_id = o.id)"
        " ORDER BY o.status NOT IN ('working','paused'), o.id DESC LIMIT ?", (limit,))
    return [dict(r) for r in await cur.fetchall()]


async def set_status(oid: int, status: str, note: str | None = None) -> None:
    db = await get_db()
    finished = time.time() if status in FINISHED else None
    await db.execute("UPDATE exec_orders SET status = ?, finished_ts = COALESCE(?, finished_ts),"
                     " note = COALESCE(?, note) WHERE id = ?", (status, finished, note, oid))
    await db.commit()


async def set_leftover(oid: int, state: dict[str, Any]) -> None:
    db = await get_db()
    await db.execute("UPDATE exec_orders SET leftover_json = ? WHERE id = ?", (json.dumps(state), oid))
    await db.commit()


async def open_leftovers() -> list[dict[str, Any]]:
    """Expired orders whose remainder is still on its way to a Block RFQ (pending or sent), state parsed."""
    db = await get_db()
    cur = await db.execute("SELECT * FROM exec_orders WHERE status = 'expired' AND leftover_rfq = 1"
                           " AND json_extract(leftover_json, '$.status') IN ('pending', 'sent') ORDER BY id")
    return [dict(r) | {"leftover": json.loads(r["leftover_json"])} for r in await cur.fetchall()]


async def add_tick(oid: int, ts: float, action: str, *, theta_vp=None, theta_usd=None, best_cost=None,
                   fair_usd=None, iv=None, vega=None, S=None, qty: float = 0.0, detail: str = "") -> None:
    db = await get_db()
    await db.execute(
        "INSERT OR REPLACE INTO exec_ticks (order_id, ts, action, theta_vp, theta_usd, best_cost, fair_usd,"
        " iv, vega, S, qty, detail) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (oid, ts, action, theta_vp, theta_usd, best_cost, fair_usd, iv, vega, S, qty, detail))
    await db.commit()


async def routing_summary(mode: str | None = None) -> dict[str, Any]:
    """What routing saved on the fills of routed legs (Routing in bot.py): per leg (route group) and in all,
    each fill's cost per contract (its hedge correction included) against the other exchange's at the touch
    when it was taken. Fills with no price on the other exchange are counted, not compared. The other
    exchange's touch prices only its best level, so a fill larger than that is compared kindly to it."""
    return await _against_alt("o.route_group IS NOT NULL", "o.route_group", mode)


async def shadow_summary(mode: str | None = None) -> dict[str, Any]:
    """What OKX would have saved on Deribit orders it was not offered (bot._shadow): per order and in all,
    each fill's cost against OKX's at the touch when it was taken, OKX's hedge correction in. OKX was not
    asked: its price is a reading, not an order, and taking it might have moved it. Only fills with an OKX
    price are listed (a strike OKX does not list, or its book out, has none). ``saving_usd`` is the Deribit
    fills' against OKX, as in routing_summary; ``okx_saving_usd``, its opposite, what taking on OKX would
    have saved (negative: OKX would have cost more)."""
    out = await _against_alt("o.route_group IS NULL AND f.alt_cost_usd IS NOT NULL", "o.id", mode)
    for x in (*out["legs"], out["total"]):
        x["okx_saving_usd"] = round(-x["saving_usd"], 2)
    t = out["total"]
    t["okx_saving_pct"] = round(100 * t["okx_saving_usd"] / t["cost_usd"], 1) if t["cost_usd"] > 0 else None
    return out


async def _against_alt(where: str, key: str, mode: str | None) -> dict[str, Any]:
    """Fills (``where``) against the other exchange's cost at each, by ``key``: routing_summary, shadow_summary.
    A positive saving: the fill cost less than the other exchange would have."""
    db = await get_db()
    sql = (f"SELECT {key}, o.instrument, o.side, o.mode, o.venue, f.qty, f.cost_usd, f.adj_usd, f.alt_venue,"
           " f.alt_cost_usd, f.ts FROM exec_fills f JOIN exec_orders o ON o.id = f.order_id"
           f" WHERE {where}" + (" AND o.mode = ?" if mode else "") + " ORDER BY f.ts")
    cur = await db.execute(sql, (mode,) if mode else ())
    legs: dict[int, dict[str, Any]] = {}
    for g, inst, side, md, venue, qty, cost, adj, alt_venue, alt_cost, ts in await cur.fetchall():
        leg = legs.setdefault(g, {"group": g, "instrument": inst, "side": side, "mode": md,
                                  "filled": {"deribit": 0.0, "okx": 0.0}, "compared_qty": 0.0,
                                  "cost_usd": 0.0, "alt_cost_usd": 0.0, "saving_usd": 0.0, "last_ts": ts})
        leg["filled"][venue] = round(leg["filled"].get(venue, 0.0) + qty, 6)
        leg["last_ts"] = ts
        if alt_cost is not None:
            own = cost + (adj or 0.0)
            leg["compared_qty"] = round(leg["compared_qty"] + qty, 6)
            leg["cost_usd"] += qty * own
            leg["alt_cost_usd"] += qty * alt_cost
            leg["saving_usd"] += qty * (alt_cost - own)
    out = sorted(legs.values(), key=lambda x: -x["last_ts"])
    for leg in out:
        for k in ("cost_usd", "alt_cost_usd", "saving_usd"):
            leg[k] = round(leg[k], 2)
    total = {k: round(sum(x[k] for x in out), 2) for k in ("cost_usd", "alt_cost_usd", "saving_usd", "compared_qty")}
    total |= {"legs": len(out), "filled": {v: round(sum(x["filled"].get(v, 0.0) for x in out), 6) for v in ("deribit", "okx")},
              "saving_pct": round(100 * total["saving_usd"] / total["alt_cost_usd"], 1) if total["alt_cost_usd"] > 0 else None}
    return {"legs": out, "total": total}


async def add_fills(oid: int, fills: list[dict[str, Any]]) -> None:
    """Record fills and roll them into the order's filled size, cost and fees. A fill carrying the
    market at the time (S, iv, vega) also gets its horizon-0 markout row, which its markouts need."""
    if not fills:
        return
    db = await get_db()
    for f in fills:
        cur = await db.execute(
            "INSERT OR IGNORE INTO exec_fills (order_id, ts, intent_id, trade_id, price_eth, price_usd, qty,"
            " fee_usd, cost_usd, fair_usd, mode, mark_usd, mid_usd, alt_venue, alt_cost_usd, adj_usd)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (oid, f["ts"], f["intent_id"], f["trade_id"], f["price_eth"], f["price_usd"], f["qty"],
             f["fee_usd"], f["cost_usd"], f["fair_usd"], f["mode"], f.get("mark_usd"), f.get("mid_usd"),
             f.get("alt_venue"), f.get("alt_cost_usd"), f.get("adj_usd")))
        if cur.rowcount:  # a fill seen twice is counted once
            await db.execute("UPDATE exec_orders SET filled = filled + ?, cost_usd = cost_usd + ?,"
                             " fees_usd = fees_usd + ? WHERE id = ?",
                             (f["qty"], f["qty"] * f["cost_usd"], f["fee_usd"], oid))
            if f.get("S") is not None and f.get("vega"):
                await db.execute("INSERT OR IGNORE INTO exec_markouts (fill_id, horizon, ts, S, fair_usd, mid_usd, iv, vega)"
                                 " VALUES (?,0,?,?,?,?,?,?)", (cur.lastrowid, f["ts"], f["S"], f["fair_usd"],
                                                                f.get("mid_usd"), f.get("iv"), f["vega"]))
    await db.commit()


async def leg_costs(limit: int = 50) -> list[dict[str, Any]]:
    """Each order with fills, most recent first: what its fills cost against the spline, Deribit's
    mark and the screen mid, before the fee, in USD and in vol points (USD over the filled
    contracts' vega at each fill), and the fee. A reference a fill lacks leaves that fill out of
    its column, with the contracts it covers in *_qty."""
    db = await get_db()
    cur = await db.execute(
        "SELECT o.id, o.instrument, o.side, o.qty AS order_qty, o.filled, o.status, o.mode, o.via, f.ts, f.qty,"
        " f.price_usd, f.fair_usd, f.mark_usd, f.mid_usd, f.fee_usd, COALESCE(t.vega, m.vega) AS vega FROM exec_fills f"
        " JOIN exec_orders o ON o.id = f.order_id"
        " LEFT JOIN exec_ticks t ON t.order_id = f.order_id AND t.ts = f.ts"
        # a testnet fill lands after its tick (the exchange's time): its own markout row has the vega it was priced at
        " LEFT JOIN exec_markouts m ON m.fill_id = f.id AND m.horizon = 0"
        f" WHERE o.instrument NOT LIKE '{PERP_LIKE}' AND o.id IN (SELECT f2.order_id FROM exec_fills f2"
        f" JOIN exec_orders o2 ON o2.id = f2.order_id WHERE o2.instrument NOT LIKE '{PERP_LIKE}'"
        " GROUP BY f2.order_id ORDER BY MAX(f2.ts) DESC LIMIT ?)",
        (limit,))
    legs: dict[int, dict[str, Any]] = {}
    for r in await cur.fetchall():
        g = legs.setdefault(r["id"], {k: r[k] for k in ("id", "instrument", "side", "order_qty", "filled",
                                                         "status", "mode", "via")} | {"last_ts": 0.0, "fee_usd": 0.0})
        g["last_ts"] = max(g["last_ts"], r["ts"])
        g["fee_usd"] += r["fee_usd"]
        g["fee_vega"] = g.get("fee_vega", 0.0) + (r["qty"] * r["vega"] if r["vega"] else 0.0)
        g["fee_vp_usd"] = g.get("fee_vp_usd", 0.0) + (r["fee_usd"] if r["vega"] else 0.0)
        sign = 1.0 if r["side"] == "buy" else -1.0
        for name, ref in (("spline", r["fair_usd"]), ("mark", r["mark_usd"]), ("mid", r["mid_usd"])):
            if ref is None:
                continue
            g[f"{name}_usd"] = g.get(f"{name}_usd", 0.0) + sign * (r["price_usd"] - ref) * r["qty"]
            g[f"{name}_qty"] = g.get(f"{name}_qty", 0.0) + r["qty"]
            if r["vega"]:
                g[f"{name}_vp_usd"] = g.get(f"{name}_vp_usd", 0.0) + sign * (r["price_usd"] - ref) * r["qty"]
                g[f"{name}_vega"] = g.get(f"{name}_vega", 0.0) + r["qty"] * r["vega"]
    await _remainders(db, legs)
    out = []
    for g in sorted(legs.values(), key=lambda g: -g["last_ts"]):
        for name in ("spline", "mark", "mid", "fee"):
            v = g.pop(f"{name}_vega", 0.0)
            g[f"{name}_vp"] = g.pop(f"{name}_vp_usd", 0.0) / v if v else None
            g[f"{name}_vega"] = v
        out.append(g)
    return out


async def _remainders(db, legs: dict[int, dict[str, Any]]) -> None:
    """What an order left at its deadline, as the replay counts it (scripts/execution_replay.py): crossed at
    the touch on its last tick with a price, fee included, against the spline; the whole remainder at the
    top-of-book price, so a lower bound. ``left_qty`` the contracts, ``left_usd`` / ``left_vega`` their
    cost and vega, None when no tick priced it. Only expired orders: a cancelled order's rest was a choice,
    not a trade. A remainder a Block RFQ filled is in the table as its RFQ legs, so only what it left out
    (rounding, ``unsent``) counts."""
    ids = [i for i, g in legs.items() if g["status"] == "expired" and g["order_qty"] > g["filled"]]
    if not ids:
        return
    q = ",".join("?" * len(ids))
    cur = await db.execute(f"SELECT id, leftover_json FROM exec_orders WHERE id IN ({q})", ids)
    lo = {r["id"]: json.loads(r["leftover_json"]) if r["leftover_json"] else None for r in await cur.fetchall()}
    cur = await db.execute(
        f"SELECT t.order_id, t.best_cost, t.vega FROM exec_ticks t JOIN (SELECT order_id, MAX(ts) AS ts FROM exec_ticks"
        f" WHERE order_id IN ({q}) AND best_cost IS NOT NULL AND vega IS NOT NULL GROUP BY order_id) l"
        f" ON l.order_id = t.order_id AND l.ts = t.ts", ids)
    last = {r["order_id"]: (r["best_cost"], r["vega"]) for r in await cur.fetchall()}
    for i in ids:
        g = legs[i]
        left = g["order_qty"] - g["filled"]
        st = lo.get(i)
        if st and st.get("status") == "filled":
            left = float(st.get("unsent", {}).get(f"{g['instrument']} {g['side']}", 0))
        if left <= 0:
            continue
        g["left_qty"] = left
        cost, vega = last.get(i, (None, None))
        g["left_usd"] = left * cost if cost is not None else None
        g["left_vega"] = left * vega if cost is not None else None


async def due_markouts(now: float, horizons: tuple[float, ...], late: float = 60.0) -> list[dict[str, Any]]:
    """The (fill, horizon) observations due now: the horizon has passed, none is recorded yet, and
    the fill has its horizon-0 row. ``late``: how long past due one may still be taken (later,
    markouts.missed records it empty so it stops being due)."""
    db = await get_db()
    cur = await db.execute(
        "SELECT f.id AS fill_id, f.ts, o.instrument FROM exec_fills f JOIN exec_orders o ON o.id = f.order_id"
        " JOIN exec_markouts m0 ON m0.fill_id = f.id AND m0.horizon = 0 WHERE f.ts >= ?",
        (now - max(horizons) - late,))
    fills = [dict(r) for r in await cur.fetchall()]
    if not fills:
        return []
    cur = await db.execute(f"SELECT fill_id, horizon FROM exec_markouts WHERE fill_id IN ({','.join('?' * len(fills))})",
                           tuple(f["fill_id"] for f in fills))
    done = {(r["fill_id"], r["horizon"]) for r in await cur.fetchall()}
    return [f | {"horizon": h, "due": f["ts"] + h} for f in fills for h in horizons
            if f["ts"] + h <= now and (f["fill_id"], float(h)) not in done]


async def add_markouts(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    db = await get_db()
    await db.executemany(
        "INSERT OR IGNORE INTO exec_markouts (fill_id, horizon, ts, S, fair_usd, mid_usd, iv, vega) VALUES (?,?,?,?,?,?,?,?)",
        [(r["fill_id"], r["horizon"], r["ts"], r.get("S"), r.get("fair_usd"), r.get("mid_usd"), r.get("iv"), r.get("vega"))
         for r in rows])
    await db.commit()


async def markout_rows(since: float, mode: str | None = None) -> list[dict[str, Any]]:
    """Every fill since ``since`` with a horizon-0 row, joined to its markouts, for markouts.summary."""
    db = await get_db()
    cur = await db.execute(
        "SELECT f.id AS fill_id, f.order_id, f.ts AS fill_ts, f.qty, f.price_usd, f.mode, o.via, o.instrument, o.side,"
        " m.horizon, m.ts, m.S, m.fair_usd, m.mid_usd, m.iv, m.vega FROM exec_fills f"
        " JOIN exec_orders o ON o.id = f.order_id JOIN exec_markouts m ON m.fill_id = f.id"
        " WHERE f.ts >= ?" + (" AND f.mode = ?" if mode else "") + " ORDER BY f.id, m.horizon",
        (since, mode) if mode else (since,))
    return [dict(r) for r in await cur.fetchall()]


async def last_fill_ts(instruments: list[str]) -> dict[tuple[str, str], float]:
    """{(venue, instrument): time of its last screen fill on that venue's book, any bot order}, for those that
    have one. A Block RFQ fill took nothing from the screen book, so it starts no rest; nor does a fill on the
    other venue's book."""
    if not instruments:
        return {}
    db = await get_db()
    cur = await db.execute(
        "SELECT o.venue, o.instrument, MAX(f.ts) AS ts FROM exec_fills f JOIN exec_orders o ON o.id = f.order_id"
        f" WHERE o.via = 'bot' AND o.instrument IN ({','.join('?' * len(set(instruments)))})"
        " GROUP BY o.venue, o.instrument", tuple(set(instruments)))
    return {(r["venue"], r["instrument"]): r["ts"] for r in await cur.fetchall()}


async def recent_costs(order_ids: list[int], since: float) -> dict[int, list[float]]:
    """{order id: the touch's cost in vol points on each recorded tick since ``since``} (threshold.market_vp)."""
    if not order_ids:
        return {}
    db = await get_db()
    cur = await db.execute(
        "SELECT order_id, best_cost / vega AS vp FROM exec_ticks WHERE ts >= ? AND best_cost IS NOT NULL AND vega > 0"
        f" AND action IN ('wait', 'take') AND order_id IN ({','.join('?' * len(order_ids))}) ORDER BY ts",
        (since, *order_ids))
    out: dict[int, list[float]] = {}
    for r in await cur.fetchall():
        out.setdefault(r["order_id"], []).append(r["vp"])
    return out


async def order_detail(oid: int, ticks: int = 2000) -> dict[str, Any] | None:
    o = await get_order(oid)
    if o is None:
        return None
    db = await get_db()
    cur = await db.execute("SELECT * FROM exec_ticks WHERE order_id = ? ORDER BY ts DESC LIMIT ?", (oid, ticks))
    t = [dict(r) for r in await cur.fetchall()][::-1]
    cur = await db.execute("SELECT * FROM exec_fills WHERE order_id = ? ORDER BY ts, id", (oid,))
    return {"order": o, "ticks": t, "fills": [dict(r) for r in await cur.fetchall()]}


async def acquire_lock(name: str, ttl: float, now: float | None = None) -> bool:
    """Take the lease unless someone holds an unexpired one (atomic in SQLite)."""
    now = now or time.time()
    db = await get_db()
    await db.execute("INSERT OR IGNORE INTO exec_lock (name, until) VALUES (?, 0)", (name,))
    cur = await db.execute("UPDATE exec_lock SET until = ? WHERE name = ? AND until < ?", (now + ttl, name, now))
    await db.commit()
    return cur.rowcount == 1


async def release_lock(name: str, last: dict[str, Any] | None = None) -> None:
    db = await get_db()
    await db.execute("UPDATE exec_lock SET until = 0, last_json = COALESCE(?, last_json) WHERE name = ?",
                     (json.dumps(last) if last is not None else None, name))
    await db.commit()


async def last_run(name: str) -> dict[str, Any]:
    db = await get_db()
    cur = await db.execute("SELECT last_json FROM exec_lock WHERE name = ?", (name,))
    r = await cur.fetchone()
    return json.loads(r["last_json"]) if r and r["last_json"] else {}


async def day_totals(mode: str, since: float, venue: str = "deribit") -> tuple[float, float]:
    """(contracts, premium USD) of options filled in ``mode`` on ``venue`` since ``since``: every fill, bot and
    Block RFQ; the perp hedge's are not option contracts or premium."""
    db = await get_db()
    cur = await db.execute("SELECT COALESCE(SUM(f.qty), 0) AS q, COALESCE(SUM(f.qty * f.price_usd), 0) AS p"
                           " FROM exec_fills f JOIN exec_orders o ON o.id = f.order_id"
                           f" WHERE f.mode = ? AND o.venue = ? AND f.ts >= ? AND o.instrument NOT LIKE '{PERP_LIKE}'",
                           (mode, venue, since))
    r = await cur.fetchone()
    return float(r["q"]), float(r["p"])


# An account halted by a failed position check (rails.py): kept in exec_lock as "halt:<scope>" (rails.scope:
# "testnet", "live" for Deribit, "okx_testnet"), until cleared.
async def set_halt(mode: str, reason: str, now: float | None = None) -> None:
    db = await get_db()
    await db.execute("INSERT OR REPLACE INTO exec_lock (name, until, last_json) VALUES (?, 0, ?)",
                     (f"halt:{mode}", json.dumps({"reason": reason, "ts": now or time.time()})))
    await db.commit()


async def halts() -> dict[str, dict[str, Any]]:
    db = await get_db()
    cur = await db.execute("SELECT name, last_json FROM exec_lock WHERE name LIKE 'halt:%'")
    return {r["name"][5:]: json.loads(r["last_json"]) for r in await cur.fetchall()}


async def clear_halt(mode: str) -> None:
    db = await get_db()
    await db.execute("DELETE FROM exec_lock WHERE name = ?", (f"halt:{mode}",))
    await db.commit()
