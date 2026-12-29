#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 ChartXMR
"""Keep a copy of the site's permanent history on this machine.

  sudo python3 backup-history.py            save a copy now
  sudo python3 backup-history.py --install  save now, then every day at 20:40 (run it again after an update)
  sudo python3 backup-history.py --remove   stop the daily copy (saved files stay)

Copies the tables that exist nowhere else: daily and hourly bars, hourly prices by source, daily
Market depth and the outage records. Uses the key this machine already sends prices with. Files go to
chartxmr-backup in the home folder, one per table and month. A new copy replaces an old one only when
it still has every row of it. SUPABASE_SETUP.md says how to load the files back.

Root is used only to read the key and to set up the daily copy, which runs from its own copy of this
script in /opt/chartxmr and logs to /var/log/chartxmr-backup.log. Reading the site and writing the
files is done as the user whose home folder it is.
"""
import json
import os
import pwd
import re
import shlex
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

ENV_FILES = ("/etc/haveno-pusher.env", "/etc/chartxmr-bisq.env")
HOME_USER = os.environ.get("SUDO_USER") or pwd.getpwuid(os.getuid()).pw_name
FOLDER = Path(os.environ.get("HISTORY_BACKUPS") or Path(pwd.getpwnam(HOME_USER).pw_dir) / "chartxmr-backup")
MARK = "# chartxmr-history-backup"
INSTALLED = Path("/opt/chartxmr/backup-history.py")
LOG = "/var/log/chartxmr-backup.log"


def settings():
    for name in ENV_FILES:
        try:
            text = Path(name).read_text()
        except FileNotFoundError:
            continue
        got = dict(line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#"))
        read = lambda k: got.get(k, "").strip("\"' ")
        url, key = urlsplit(read("INGEST_URL")), read("BASICSWAP_INGEST_KEY") or read("HAVENO_INGEST_KEY")
        if url.scheme == "https" and url.netloc and key:
            return f"https://{url.netloc}", key
    raise RuntimeError("no saved site address and key found in " + " or ".join(ENV_FILES))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a):  # the key is only ever sent to the saved address
        return None


def ask(site, key, path):
    req = urllib.request.Request(site + path, headers={"X-API-Key": key, "User-Agent": "chartxmr-backup"})
    for last in (False, False, True):
        try:
            with urllib.request.build_opener(NoRedirect).open(req, timeout=60) as r:
                return json.load(r)
        except Exception:
            if last:
                raise
            time.sleep(5)


def months(first, today):
    y, m = int(first[:4]), int(first[5:7])
    while (y, m) <= (today.year, today.month):
        yield f"{y}-{m:02d}"
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def keep(path, new, key):
    """Save the new rows, unless an earlier copy holds a row that they lack."""
    ids = lambda rows: {tuple(str(x[k]) for k in key) for x in rows}
    if path.exists():
        lost = ids(json.loads(path.read_text())["rows"]) - ids(new["rows"])
        if lost:
            raise ValueError(f"{path.parent.name} {path.stem}: the site's copy lacks {len(lost)} saved rows, so the earlier file stays")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(new, separators=(",", ":")))
    tmp.replace(path)
    return len(new["rows"])


def backup(site, key):
    now = datetime.now(timezone.utc)
    about = ask(site, key, "/api/backup")
    # These become folder and file names.
    if not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", about["first_month"]) or not all(re.fullmatch(r"[a-z0-9_]+", t) for t in about["tables"]):
        raise RuntimeError("the site's list of tables is not in the expected form")
    every = list(months(about["first_month"], now))
    rows, problems = 0, []
    for table, ids in about["tables"].items():
        for month in every:
            path = FOLDER / table / f"{month}.json"
            if month not in every[-2:] and path.exists():
                continue  # finished months are read once and then left alone
            try:
                rows += keep(path, ask(site, key, f"/api/backup/{table}/{month}"), ids)
            except Exception as e:
                problems.append(str(e))
    if problems:
        raise RuntimeError("; ".join(problems[:3]))
    print(f"{now:%Y-%m-%d %H:%M} UTC saved {rows} rows from {len(about['tables'])} tables to {FOLDER}")


def as_home_user(work):
    """Run the work in a separate process that has given up root for good. True when it succeeded."""
    who = pwd.getpwnam(HOME_USER)
    sys.stdout.flush()
    pid = os.fork()
    if pid:
        return os.waitpid(pid, 0)[1] == 0
    code = 1
    try:
        os.initgroups(who.pw_name, who.pw_gid)
        os.setgid(who.pw_gid)
        os.setuid(who.pw_uid)
        os.umask(0o077)
        work()
        code = 0
    except Exception as e:
        print(f"{datetime.now():%Y-%m-%d %H:%M} NOT saved: {e}", file=sys.stderr)
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(code)


def install_copy():
    """The daily copy runs as root, so it must not run a file that another user can change."""
    INSTALLED.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    if Path(__file__).resolve() == INSTALLED:
        return
    tmp = INSTALLED.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    tmp.write_bytes(Path(__file__).read_bytes())
    tmp.chmod(0o644)
    tmp.replace(INSTALLED)


def cron(add):
    now = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    if now.returncode and "no crontab" not in now.stderr.lower():
        raise RuntimeError("could not read the current cron jobs: " + now.stderr.strip())
    lines = [x for x in now.stdout.splitlines() if MARK not in x]
    if add:
        install_copy()
        lines.append(f"40 20 * * * SUDO_USER={shlex.quote(HOME_USER)} /usr/bin/python3 -I {INSTALLED} >> {LOG} 2>&1 {MARK}")
    subprocess.run(["crontab", "-"], input="".join(x + "\n" for x in lines), text=True, check=True)
    print("Daily copy is on (20:40)." if add else "Daily copy is off. Saved files are still there.")


if __name__ == "__main__":
    try:
        if os.getuid() != 0:
            raise RuntimeError("run it with sudo (the saved key is readable by root only)")
        if "--remove" in sys.argv:
            cron(False)
        else:
            site, key = settings()
            if not as_home_user(lambda: backup(site, key)):
                sys.exit(1)
            if "--install" in sys.argv:
                cron(True)
    except Exception as e:
        sys.exit(f"{datetime.now():%Y-%m-%d %H:%M} NOT saved: {e}")
