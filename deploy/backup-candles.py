#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 ChartXMR
"""Keep a copy of the site's own daily candles (USD and BTC) on another machine.

  python3 backup-candles.py            save a copy now
  python3 backup-candles.py --install  save now, then every day at 20:20 (adds one cron line)
  python3 backup-candles.py --remove   stop the daily copy (saved files stay)

Reads only the public /candles address, so it needs no key. Copies go to ~/candle-backups,
one small file per day; the last 60 are kept, plus the first of every month. Bars before
Dec 3 2026 are left out because they ship with the source code (static/bisq-history.json).
"""
import json
import math
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

SITE = os.environ.get("CHARTXMR_SITE", "https://www.chartxmr.com").rstrip("/")
FOLDER = Path(os.environ.get("CANDLE_BACKUPS", Path.home() / "candle-backups"))
FIRST_DAY = "2026-12-03"
KEEP = 60
MARK = "# chartxmr-candle-backup"


def bars(unit, today):
    req = urllib.request.Request(f"{SITE}/candles?limit=10000" + ("&unit=btc" if unit == "btc" else ""),
                                 headers={"User-Agent": "chartxmr-backup"})
    with urllib.request.urlopen(req, timeout=60) as r:
        rows = json.load(r).get("candles") or []
    out = {}
    for x in rows:
        day = str(x.get("ts"))[:10]
        if FIRST_DAY <= day < today:  # closed days only
            o, h, l, c = (float(x[k]) for k in ("open", "high", "low", "close"))
            if not (all(math.isfinite(v) and v > 0 for v in (o, h, l, c)) and l <= min(o, c) and h >= max(o, c)):
                raise ValueError(f"{unit} {day}: bar is not valid")
            out[day] = [o, h, l, c]
    return out


def saved():
    return sorted(FOLDER.glob("candles-????-??-??.json"))


def backup():
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    data = {u: bars(u, today) for u in ("usd", "btc")}
    old = json.loads(saved()[-1].read_text()) if saved() else {}
    for u, rows in data.items():
        lost = sorted(set(old.get(u) or {}) - set(rows))
        if not rows or lost:  # never let a short answer replace a fuller copy
            raise ValueError(f"{u}: the site returned {len(rows)} days" + (f", missing {', '.join(lost[:3])}" if lost else ""))
    FOLDER.mkdir(parents=True, exist_ok=True)
    path = FOLDER / f"candles-{today}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                               "columns": ["open", "high", "low", "close"], **data}))
    tmp.replace(path)
    for f in saved()[:-KEEP]:
        if not f.stem.endswith("-01"):
            f.unlink()
    print(f"Saved {len(data['usd'])} USD days and {len(data['btc'])} BTC days to {path}")


def cron(add):
    now = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    if now.returncode and "no crontab" not in now.stderr.lower():
        raise RuntimeError("could not read the current cron jobs: " + now.stderr.strip())
    lines = [x for x in now.stdout.splitlines() if MARK not in x]
    if add:
        lines.append(f'20 20 * * * /usr/bin/python3 "{Path(__file__).resolve()}" >> "{FOLDER}/log.txt" 2>&1 {MARK}')
    subprocess.run(["crontab", "-"], input="".join(x + "\n" for x in lines), text=True, check=True)
    print("Daily copy is on (20:20)." if add else "Daily copy is off. Saved files are still there.")


if __name__ == "__main__":
    try:
        if "--remove" in sys.argv:
            cron(False)
        else:
            backup()
            if "--install" in sys.argv:
                cron(True)
    except Exception as e:
        sys.exit(f"{datetime.now():%Y-%m-%d %H:%M} NOT saved: {e}")
