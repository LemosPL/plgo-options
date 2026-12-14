#!/usr/bin/env python3
"""OKX vs Deribit, net of fees, on the recorder's data (src/plgo_options/market_data/okx_report.py).

    .venv/bin/python -u scripts/okx_report.py                 # all days recorded
    .venv/bin/python -u scripts/okx_report.py --okx-rate 0.0002

The bot's legs are the option orders in data/plgo_options.db (or DB_DIR's), read-only: each
(instrument, side) once, at its median order size. Writes report.md and report.json next to the
recorder's files and prints the Markdown.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from plgo_options.market_data import okx_recorder, okx_report  # noqa: E402


def bot_legs(db: Path) -> list[dict]:
    if not db.exists():
        return []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT instrument, side, qty FROM exec_orders WHERE instrument != 'ETH-PERPETUAL'").fetchall()
    except sqlite3.OperationalError:
        rows = []
    con.close()
    by: dict[tuple[str, str], list[float]] = {}
    for inst, side, qty in rows:
        by.setdefault((inst, side), []).append(float(qty))
    return [{"instrument": i, "side": s, "qty": sorted(q)[len(q) // 2]} for (i, s), q in sorted(by.items())]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--okx-rate", type=float, default=None, help="OKX option taker rate (default 0.03%%)")
    ap.add_argument("--db", default=None)
    a = ap.parse_args()
    db = Path(a.db) if a.db else (Path(os.environ["DB_DIR"]) / "plgo_options.db" if os.environ.get("DB_DIR")
                                  else Path(__file__).resolve().parents[1] / "data" / "plgo_options.db")
    root = okx_recorder.data_root()
    r = okx_report.report(okx_recorder.load(root), bot_legs(db), a.okx_rate)
    md = okx_report.markdown(r)
    (root / "report.md").write_text(md)
    (root / "report.json").write_text(json.dumps(r, indent=1))
    print(md, flush=True)
    os._exit(0)


if __name__ == "__main__":
    main()
