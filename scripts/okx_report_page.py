#!/usr/bin/env python3
"""The OKX vs Deribit report's data files for its dashboard page (claude.ai artifact), one JSON per section.

    .venv/bin/python -u scripts/okx_report_page.py [--out DIR]

Runs okx_report on every day the recorder holds (scripts/okx_report.py, the same legs from the bot's
database), and writes into DIR (default: the recorder's dir, page/) one file per section,
{rows, meta}: summary, daily, edge, touch, basis, coverage, legs. Each file's meta carries this
script's and the report module's code, so the page's numbers can be traced and rerun. The files are
then uploaded to the dashboard in place of the last ones.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plgo_options.market_data import okx_recorder, okx_report  # noqa: E402

sys.path.insert(0, str(ROOT / "scripts"))
from okx_report import bot_legs  # noqa: E402


def routed(db: Path) -> dict:
    """What the bot has done on OKX so far: orders per venue, routed pairs, and their fills per venue."""
    out = {"okx_orders": 0, "routed_pairs": 0, "routed_fills_okx_eth": 0.0, "routed_fills_deribit_eth": 0.0}
    if not db.exists():
        return out
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        out["okx_orders"] = con.execute("SELECT count(*) FROM exec_orders WHERE venue = 'okx' "
                                        "AND instrument != 'ETH-PERPETUAL'").fetchone()[0]
        out["routed_pairs"] = con.execute("SELECT count(DISTINCT route_group) FROM exec_orders "
                                          "WHERE route_group IS NOT NULL").fetchone()[0]
        for venue, qty in con.execute("SELECT o.venue, sum(f.qty) FROM exec_fills f JOIN exec_orders o "
                                      "ON o.id = f.order_id WHERE o.route_group IS NOT NULL GROUP BY o.venue"):
            out[f"routed_fills_{venue}_eth"] = round(float(qty or 0), 2)
    except sqlite3.OperationalError:
        pass
    # each routed fill against the other exchange's best price when it was taken (store.routing_summary)
    out |= {"routed_compared_eth": 0.0, "routed_saving_usd": 0.0, "routed_alt_cost_usd": 0.0, "routed_saving_pct": None}
    try:
        q, saving, alt = con.execute(
            "SELECT sum(f.qty), sum(f.qty * (f.alt_cost_usd - f.cost_usd - coalesce(f.adj_usd, 0))),"
            " sum(f.qty * f.alt_cost_usd) FROM exec_fills f JOIN exec_orders o ON o.id = f.order_id"
            " WHERE o.route_group IS NOT NULL AND f.alt_cost_usd IS NOT NULL").fetchone()
        out |= {"routed_compared_eth": round(q or 0.0, 2), "routed_saving_usd": round(saving or 0.0, 2),
                "routed_alt_cost_usd": round(alt or 0.0, 2),
                "routed_saving_pct": round(100 * saving / alt, 1) if alt and alt > 0 else None}
    except sqlite3.OperationalError:   # a database from before routed fills kept the other exchange's price
        pass
    # Deribit fills OKX was not offered, against OKX's best price at each (store.shadow_summary)
    out |= {"shadow_compared_eth": 0.0, "shadow_deribit_cost_usd": 0.0, "shadow_okx_saving_usd": 0.0,
            "shadow_okx_saving_pct": None}
    try:
        q, own, saving = con.execute(
            "SELECT sum(f.qty), sum(f.qty * (f.cost_usd + coalesce(f.adj_usd, 0))),"
            " sum(f.qty * (f.cost_usd + coalesce(f.adj_usd, 0) - f.alt_cost_usd)) FROM exec_fills f"
            " JOIN exec_orders o ON o.id = f.order_id"
            " WHERE o.route_group IS NULL AND f.alt_cost_usd IS NOT NULL").fetchone()
        out |= {"shadow_compared_eth": round(q or 0.0, 2), "shadow_deribit_cost_usd": round(own or 0.0, 2),
                "shadow_okx_saving_usd": round(saving or 0.0, 2),
                "shadow_okx_saving_pct": round(100 * saving / own, 1) if own and own > 0 else None}
    except sqlite3.OperationalError:
        pass
    con.close()
    return out


def clean(rows: list[dict]) -> list[dict]:
    """JSON has no NaN or infinity: those become null."""
    return [{k: (None if isinstance(v, float) and not math.isfinite(v) else v) for k, v in r.items()} for r in rows]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=None)
    ap.add_argument("--okx-rate", type=float, default=None)
    a = ap.parse_args()
    db = Path(os.environ["DB_DIR"]) / "plgo_options.db" if os.environ.get("DB_DIR") else ROOT / "data" / "plgo_options.db"
    root = okx_recorder.data_root()
    out = Path(a.out) if a.out else root / "page"
    out.mkdir(parents=True, exist_ok=True)
    r = okx_report.report(okx_recorder.load(root), bot_legs(db), a.okx_rate)
    made = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    summary = {"from": r["from"], "to": r["to"], "ticks": r["ticks"],
               "legs": len(r["legs"]), "legs_saving_usd": r["legs_saving_usd"],
               "legs_dbt_cost_usd": r["legs_dbt_cost_usd"], "legs_saving_pct": r["legs_saving_pct"],
               "crossed_pairs": r["crossed_pairs"], "pairs_both_two_sided": r["pairs_both_two_sided"],
               "crossed_pct": round(100 * r["crossed_pairs"] / r["pairs_both_two_sided"], 2)
               if r["pairs_both_two_sided"] else None,
               "legs_unlisted_on_okx": sum(x["okx_quoted_pct"] == 0 for x in r["legs"])} | routed(db)
    code = [{"label": "scripts/okx_report_page.py", "value": Path(__file__).read_text(), "type": "code", "lang": "python"},
            {"label": "market_data/okx_report.py", "value": Path(okx_report.__file__).read_text(), "type": "code",
             "lang": "python"},
            {"label": "Input", "value": f"the OKX recorder's files, {r['ticks']} hourly ticks {r['from']} to {r['to']} UTC, "
                                        f"and the execution bot's option orders (each instrument and side once, at its "
                                        f"median size)"},
            {"label": "Made", "value": made}]
    sections = {"summary": [summary], "daily": r["daily"], "edge": r["edge"], "touch": r["touch"],
                "basis": r["basis"], "coverage": r["coverage"], "legs": r["legs"]}
    for name, rows in sections.items():
        (out / f"{name}.json").write_text(json.dumps({"rows": clean(rows), "meta": code}))
    print(f"wrote {', '.join(sections)} to {out} ({made})", flush=True)
    os._exit(0)


if __name__ == "__main__":
    main()
