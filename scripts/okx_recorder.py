#!/usr/bin/env python3
"""Run the OKX vs Deribit recorder locally, hourly under launchd, or summarise it.

The recorder itself is src/plgo_options/market_data/okx_recorder.py (the next two ETH
quarterlies, both venues' touch, one ~6 KB file a tick). On the server Cloud Scheduler
would call POST /api/okx-recorder/tick; locally a launchd agent runs one tick an hour:

    .venv/bin/python -u scripts/okx_recorder.py --install --until 2026-12-21   # hourly, stops itself
    .venv/bin/python -u scripts/okx_recorder.py --uninstall                    # stop now
    .venv/bin/python -u scripts/okx_recorder.py --once                         # one tick
    .venv/bin/python -u scripts/okx_recorder.py --summary                      # OKX vs Deribit so far

Files go to data/cache/okx_recorder/ (ignored by git), the log to its recorder.log.
launchd runs a tick missed while the Mac slept once on wake; hours asleep are lost.
After --until (UTC) the next tick removes the agent and records nothing.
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
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plgo_options.market_data import okx_recorder as rec  # noqa: E402

LABEL = "com.plgo.okx-recorder"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
DATA = ROOT / "data" / "cache" / "okx_recorder"


def log(msg: str) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    line = f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M:%S}Z {msg}"
    with open(DATA / "recorder.log", "a") as f:
        f.write(line + "\n")
    print(line, flush=True)


def install(until: str) -> None:
    dt.date.fromisoformat(until)
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    plistlib.dump({
        "Label": LABEL,
        "ProgramArguments": [str(ROOT / ".venv" / "bin" / "python"), "-u", str(Path(__file__).resolve()),
                             "--once", "--until", until],
        "WorkingDirectory": str(ROOT),
        "StartCalendarInterval": {"Minute": 0},  # every hour, on the hour (local clock)
        "StandardOutPath": str(DATA / "launchd.out"),
        "StandardErrorPath": str(DATA / "launchd.out"),
    }, PLIST.open("wb"))
    DATA.mkdir(parents=True, exist_ok=True)
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(PLIST)], check=True)
    log(f"installed {PLIST}: one tick an hour until {until} (UTC)")


def uninstall() -> None:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    PLIST.unlink(missing_ok=True)
    log("uninstalled the hourly agent")


def once(until: str | None) -> None:
    if until and dt.datetime.now(dt.timezone.utc).date().isoformat() > until:
        log(f"recording ended on {until}")
        uninstall()  # last thing this process does: bootout ends it
        return
    try:
        r = asyncio.run(rec.record_tick(root=DATA))
        log(f"tick {r['file'].rsplit('/', 2)[-2:]} rows {r['rows']} expiries {r['expiries']}"
            + (f" errors {r['errors']}" if r["errors"] else "")
            + (f" (after {r['retries']} retr{'y' if r['retries'] == 1 else 'ies'})" if r.get("retries") else ""))
    except Exception as e:
        log(f"tick failed: {type(e).__name__}: {e}\n{traceback.format_exc()}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--summary", action="store_true")
    ap.add_argument("--until", help="last UTC day to record, YYYY-MM-DD")
    a = ap.parse_args()
    if a.install:
        if not a.until:
            ap.error("--install needs --until")
        install(a.until)
    elif a.uninstall:
        uninstall()
    elif a.once:
        once(a.until)
    else:
        print(json.dumps({"days": rec.days(DATA), "summary": rec.summarize(rec.load(DATA))}, indent=1), flush=True)


if __name__ == "__main__":
    main()
    os._exit(0)  # app imports leave a thread that blocks interpreter exit
