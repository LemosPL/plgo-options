"""Stored daily prices and implied vol, the inputs the MTM rebuild values the
book with.

Two tables, one row per (asset, date):

* ``asset_price_daily`` - the UTC daily close. Filled from Kraken's daily OHLC
  (720 days back), OKX daily candles as fallback, and finally the spot the app
  itself recorded in ``portfolio_mtm_history`` for any day neither covers.
  Rows from an exchange win over a recorded snapshot; a refresh never deletes.
* ``asset_vol_daily`` - ETH's 30-day at-the-money implied vol (Deribit DVOL
  daily close). FIL has no listed options, so there is no FIL row: the rebuild
  derives FIL vol from ETH DVOL x realised-vol ratio, the same scaling the live
  surface uses (see web.mtm_rebuild).

Once stored the rows stay, so history keeps growing past the 720 days an
exchange will hand back, and the rebuild is reproducible from the DB alone.
"""
from __future__ import annotations

import logging
import time
from datetime import date, datetime, timezone

import httpx

log = logging.getLogger(__name__)

PRICE_SCHEMA = """
CREATE TABLE IF NOT EXISTS asset_price_daily (
    asset TEXT NOT NULL,
    price_date TEXT NOT NULL,
    close REAL NOT NULL,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (asset, price_date)
)"""

VOL_SCHEMA = """
CREATE TABLE IF NOT EXISTS asset_vol_daily (
    asset TEXT NOT NULL,
    vol_date TEXT NOT NULL,
    atm_iv_pct REAL NOT NULL,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (asset, vol_date)
)"""

# Exchange data outranks the app's own snapshot spot for the same day.
_SOURCE_RANK = {"snapshot": 0, "OKX": 1, "Kraken": 2}
TIMEOUT = 15.0


async def ensure_tables(db) -> None:
    await db.execute(PRICE_SCHEMA)
    await db.execute(VOL_SCHEMA)


def _utc_day(ts_seconds: float) -> str:
    return datetime.fromtimestamp(ts_seconds, timezone.utc).date().isoformat()


async def _kraken(http: httpx.AsyncClient, asset: str) -> list[tuple[str, float]]:
    r = await http.get(f"https://api.kraken.com/0/public/OHLC?pair={asset}USD&interval=1440")
    r.raise_for_status()
    j = r.json()
    if j.get("error"):
        raise RuntimeError(str(j["error"]))
    rows = next(v for k, v in j["result"].items() if k != "last")
    # The last row is today's candle, still open: not a close yet.
    return [(_utc_day(int(x[0])), float(x[4])) for x in rows[:-1] if float(x[4]) > 0]


async def _okx(http: httpx.AsyncClient, asset: str) -> list[tuple[str, float]]:
    r = await http.get(f"https://www.okx.com/api/v5/market/history-candles?instId={asset}-USDT&bar=1Dutc&limit=300")
    r.raise_for_status()
    rows = [x for x in r.json()["data"] if x[8] == "1"]   # confirmed candles only
    return sorted((_utc_day(int(x[0]) / 1000), float(x[4])) for x in rows if float(x[4]) > 0)


async def _deribit_dvol(http: httpx.AsyncClient, currency: str, days: int = 800) -> list[tuple[str, float]]:
    end = int(time.time() * 1000)
    start = end - days * 86_400_000
    r = await http.get("https://www.deribit.com/api/v2/public/get_volatility_index_data",
                       params={"currency": currency, "start_timestamp": start,
                               "end_timestamp": end, "resolution": "1D"})
    r.raise_for_status()
    data = r.json()["result"]["data"]
    today = date.today().isoformat()
    # [ts, open, high, low, close]; skip today's still-moving candle.
    return [(d, float(x[4])) for x in data if (d := _utc_day(x[0] / 1000)) < today and float(x[4]) > 0]


async def _upsert_prices(db, asset: str, rows: list[tuple[str, float]], source: str) -> int:
    """Insert or overwrite, but never let a lower-ranked source replace a higher one."""
    n = 0
    rank = _SOURCE_RANK.get(source, 1)
    for d, px in rows:
        cur = await db.execute("SELECT source FROM asset_price_daily WHERE asset=? AND price_date=?", (asset, d))
        have = await cur.fetchone()
        if have is not None and _SOURCE_RANK.get(have["source"] if hasattr(have, "keys") else have[0], 1) > rank:
            continue
        await db.execute(
            """INSERT INTO asset_price_daily (asset, price_date, close, source, updated_at)
               VALUES (?, ?, ?, ?, datetime('now'))
               ON CONFLICT(asset, price_date) DO UPDATE SET
                 close=excluded.close, source=excluded.source, updated_at=excluded.updated_at""",
            (asset, d, float(px), source))
        n += 1
    return n


async def backfill_from_snapshots(db, asset: str) -> int:
    """Fill days no exchange row covers with the spot the app recorded that day."""
    try:
        cur = await db.execute(
            """SELECT snapshot_date, spot FROM portfolio_mtm_history
               WHERE asset=? AND spot > 0 AND snapshot_date NOT IN
                 (SELECT price_date FROM asset_price_daily WHERE asset=?)""", (asset, asset))
        rows = [(r[0], float(r[1])) for r in await cur.fetchall()]
    except Exception:   # noqa: BLE001 - no snapshot table yet
        return 0
    return await _upsert_prices(db, asset, rows, "snapshot")


async def refresh(db, assets: tuple[str, ...] = ("ETH", "FIL")) -> dict:
    """Pull daily closes (and ETH DVOL) from the exchanges and store them.
    Returns per-asset counts and any source errors; never raises for a dead venue."""
    await ensure_tables(db)
    out: dict = {}
    async with httpx.AsyncClient(timeout=TIMEOUT) as http:
        for a in assets:
            a = a.upper()
            info: dict = {"errors": []}
            for name, fn in (("Kraken", _kraken), ("OKX", _okx)):
                try:
                    rows = await fn(http, a)
                    if len(rows) >= 10:
                        info["prices"] = await _upsert_prices(db, a, rows, name)
                        info["price_source"] = name
                        break
                except Exception as e:  # noqa: BLE001
                    info["errors"].append(f"{name}: {type(e).__name__}: {e}"[:200])
            info["snapshot_fill"] = await backfill_from_snapshots(db, a)
            if a == "ETH":
                try:
                    rows = await _deribit_dvol(http, "ETH")
                    for d, v in rows:
                        await db.execute(
                            """INSERT INTO asset_vol_daily (asset, vol_date, atm_iv_pct, source, updated_at)
                               VALUES ('ETH', ?, ?, 'Deribit DVOL', datetime('now'))
                               ON CONFLICT(asset, vol_date) DO UPDATE SET
                                 atm_iv_pct=excluded.atm_iv_pct, source=excluded.source,
                                 updated_at=excluded.updated_at""", (d, v))
                    info["vols"] = len(rows)
                except Exception as e:  # noqa: BLE001
                    info["errors"].append(f"Deribit DVOL: {type(e).__name__}: {e}"[:200])
            out[a] = info
    await db.commit()
    return out


async def load_prices(db, asset: str) -> dict[str, tuple[float, str]]:
    await ensure_tables(db)
    cur = await db.execute("SELECT price_date, close, source FROM asset_price_daily WHERE asset=? ORDER BY price_date",
                           (asset.upper(),))
    return {r[0]: (float(r[1]), r[2]) for r in await cur.fetchall()}


async def load_vols(db, asset: str) -> dict[str, float]:
    await ensure_tables(db)
    cur = await db.execute("SELECT vol_date, atm_iv_pct FROM asset_vol_daily WHERE asset=? ORDER BY vol_date",
                           (asset.upper(),))
    return {r[0]: float(r[1]) for r in await cur.fetchall()}


async def coverage(db) -> dict:
    await ensure_tables(db)
    out = {}
    for table, col, key in (("asset_price_daily", "price_date", "prices"), ("asset_vol_daily", "vol_date", "vols")):
        cur = await db.execute(f"SELECT asset, MIN({col}), MAX({col}), COUNT(*), MAX(updated_at) FROM {table} GROUP BY asset")
        for r in await cur.fetchall():
            out.setdefault(r[0], {})[key] = {"from": r[1], "to": r[2], "rows": r[3], "updated_at": r[4]}
    return out
