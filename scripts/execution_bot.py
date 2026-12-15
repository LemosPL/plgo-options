#!/usr/bin/env python3
"""Run the execution bot locally, the way Cloud Scheduler runs it on Cloud Run.

On the server, Cloud Scheduler calls POST /api/execution-bot/tick every minute and each call
works the open orders for 55 seconds (bot.run_minute). Locally nothing calls it, so orders
created on a local server sit untouched (9-10 Dec 2026: a day of OKX paper batches never
worked). This runs bot.run_minute back to back against the local DB (data/plgo_options.db,
or $DB_DIR), with or without the web server up:

    .venv/bin/python -u scripts/execution_bot.py --install     # a launchd agent: always on, restarts itself
    .venv/bin/python -u scripts/execution_bot.py --uninstall   # stop it
    .venv/bin/python -u scripts/execution_bot.py --run         # the same loop in this terminal
    .venv/bin/python -u scripts/execution_bot.py --once        # one bot minute
    .venv/bin/python -u scripts/execution_bot.py --status      # the agent, the working orders, the last run

Everything the server's bot does applies: the kill switch, the rails, testnet orders sent to
Deribit testnet and OKX demo, live only if EXEC_BOT_LIVE is set. The bot's lease (exec_lock)
keeps two runners on one DB from working the same minute. The Mac asleep, nothing runs: on wake
the loop goes on, and orders past their deadline are expired on the first pass.

The log is data/cache/execution_bot/bot.log (ignored by git): a line for each minute that worked
an order, errors always; it starts over past 5 MB.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import plistlib
import subprocess
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plgo_options.execution import bot, store  # noqa: E402

LABEL = "com.plgo.execution-bot"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
DATA = ROOT / "data" / "cache" / "execution_bot"
LOG = DATA / "bot.log"
MAX_LOG = 5_000_000
IDLE = 60.0  # seconds between minutes with nothing to work, and after an error


def log(msg: str) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    if LOG.exists() and LOG.stat().st_size > MAX_LOG:
        LOG.replace(LOG.with_suffix(".log.1"))
    line = f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M:%S}Z {msg}"
    with open(LOG, "a") as f:
        f.write(line + "\n")
    print(line, flush=True)


def summary(r: dict) -> str | None:
    """One line for a bot minute that worked something, None for an idle one."""
    if r.get("skipped"):   # another runner (the server's /tick, a second agent) holds the lease: it works them
        return None
    if not r.get("passes") and not r.get("orders"):
        return None
    acts: dict[str, int] = {}
    for o in r.get("orders", []):
        acts[o["action"]] = acts.get(o["action"], 0) + 1
    takes = r.get("takes") or []
    took = ", ".join(f"#{t['id']} {t.get('qty', 0):g}" for t in takes)
    return (f"{r.get('passes', 0)} pass(es), {len(takes)} take(s)"
            + (f" ({took})" if takes else "")
            + f"; last pass: {', '.join(f'{n} {a}' for a, n in sorted(acts.items())) or 'no orders'}"
            + (f"; quotes {r['quotes']}" if r.get("quotes") else "")
            + (" ; HALTED (kill switch)" if r.get("halted") else "")
            + (f"; {r['failed']} failed, last: {r['error']}" if r.get("failed") else ""))


async def minute() -> dict:
    r = await bot.run_minute()
    if line := summary(r):
        log(line)
    return r


async def run() -> None:
    log(f"runner started (pid {os.getpid()})")
    await store.init_exec_tables()   # the web app's startup does this too; the runner may start first after an update
    while True:
        t = time.time()
        try:
            r = await minute()
            busy = bool(r.get("passes"))
        except Exception as e:  # a bad minute must not end the runner: say so, wait, go on
            log(f"minute failed: {type(e).__name__}: {e}\n{traceback.format_exc()}")
            busy = False
        # run_minute works ~55 s when there is something to do: start the next one straight after
        await asyncio.sleep(1.0 if busy else max(0.0, IDLE - (time.time() - t)))


def install() -> None:
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    DATA.mkdir(parents=True, exist_ok=True)
    plistlib.dump({
        "Label": LABEL,
        "ProgramArguments": [str(ROOT / ".venv" / "bin" / "python"), "-u", str(Path(__file__).resolve()), "--run"],
        "WorkingDirectory": str(ROOT),
        "RunAtLoad": True,
        "KeepAlive": True,           # restarted if it dies; at login too
        "ThrottleInterval": 30,      # but not more often than every 30 s
        "StandardOutPath": str(DATA / "launchd.out"),
        "StandardErrorPath": str(DATA / "launchd.out"),
    }, PLIST.open("wb"))
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(PLIST)], check=True)
    log(f"installed {PLIST}: the bot works the local DB's orders every minute")


def uninstall() -> None:
    log("uninstalling the agent")
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    PLIST.unlink(missing_ok=True)


async def status() -> dict:
    agent = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, text=True)
    state = next((ln.split("=", 1)[1].strip() for ln in agent.stdout.splitlines() if ln.strip().startswith("state =")),
                 None) if agent.returncode == 0 else "not installed"
    orders = [o for o in await store.list_orders(500) if o["status"] in (store.WORKING, store.PAUSED)]
    last = await store.last_run(bot.LOCK)
    return {"agent": state, "db": str(store_db_path()),
            "open_orders": [f"#{o['id']} {o['status']} {o['mode']} {o.get('venue', 'deribit')} {o['side']} "
                            f"{o['qty']:g} {o['instrument']} (filled {o['filled']:g})" for o in orders],
            "last_run": dt.datetime.fromtimestamp(last["ts"], dt.timezone.utc).isoformat() if last and last.get("ts") else None}


def store_db_path() -> Path:
    from plgo_options.data.database import DB_PATH
    return DB_PATH


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    for flag in ("--install", "--uninstall", "--run", "--once", "--status"):
        g.add_argument(flag, action="store_true")
    a = ap.parse_args()
    if a.install:
        install()
    elif a.uninstall:
        uninstall()
    elif a.run:
        asyncio.run(run())
    elif a.once:
        r = asyncio.run(minute())
        print(summary(r) or "nothing to work", flush=True)
    else:
        print(json.dumps(asyncio.run(status()), indent=1), flush=True)


if __name__ == "__main__":
    main()
    os._exit(0)  # app imports leave a thread that blocks interpreter exit
