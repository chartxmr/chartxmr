"""Market depth saved by day, and the copy of the permanent history."""
import asyncio
import importlib.util
import json
import os
import pwd
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

import app

spec = importlib.util.spec_from_file_location("backup_history", Path(__file__).resolve().parent.parent / "deploy/backup-history.py")
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)


def at(day, hour, minute=0):
    return datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}:00+00:00")


def test_a_day_is_the_middle_reading_and_a_missing_source_has_no_row():
    rows = [(at("2026-12-30", h), {"Bisq": [100 + h, 50], "Eigenwallet": [0, 2000]}) for h in range(5)]
    rows.append((at("2026-12-30", 5), {"Bisq": [9999, 50]}))  # one odd reading does not move the day
    got = {x["source"]: x for x in app.build_depth_day(rows)}
    assert set(got) == {"Bisq", "Eigenwallet"}
    assert got["Bisq"] == {"source": "Bisq", "bid_xmr": 102.5, "ask_xmr": 50, "total_xmr": 152.5, "readings": 6, "hours": 6}
    assert got["Eigenwallet"]["bid_xmr"] == 0 and got["Eigenwallet"]["hours"] == 5
    assert app.build_depth_day([(at("2026-12-30", 1), {"Bisq": ["x", 1], "BasicSwap": [-1, 2]}), (at("2026-12-30", 2), None)]) == []


def test_saved_totals_are_the_market_depth_rows():
    view = {"venues": {"Bisq": {"bid": [1.5, 2.25], "ask": [3.0, 0.004]}}}
    assert app.depth_totals(view) == {"Bisq": [3.75, 3.0]} and app.depth_totals(None) == {}


def database(monkeypatch, answer):
    monkeypatch.setattr(app.s, "supabase_url", "https://db.test"); monkeypatch.setattr(app.s, "supabase_service_role_key", "k")
    monkeypatch.setattr(app, "C", httpx.AsyncClient(transport=httpx.MockTransport(answer)))


def test_missing_days_are_saved_oldest_first_and_never_rewritten(monkeypatch):
    saved = {}; posts = []

    def answer(req):
        if req.method == "POST":
            body = json.loads(req.content); posts.append((body, req.headers["prefer"])); saved[body[0]["day"]] = body
            return httpx.Response(201)
        if app.DEPTH_DAY_TABLE in req.url.path:
            return httpx.Response(200, json=[{"day": d} for d in saved])
        start = [v for k, v in req.url.params.multi_items() if k == "observed_at" and v.startswith("gte.")][0][4:14]
        if start == "2026-12-30":
            return httpx.Response(200, json=[])  # a day with no readings at all
        return httpx.Response(200, json=[{"observed_at": f"{start}T{h:02d}:00:00+00:00", "depth": {"Bisq": [h, 10]}} for h in range(24)])

    database(monkeypatch, answer)
    monkeypatch.setattr(app, "DEPTH_DAY_STATE", {"done_day": None, "retry_at": 0.0, "empty": set()})
    now = at("2027-01-01", 0, 5)

    async def runs():
        for _ in range(5):
            app.DEPTH_DAY_STATE["retry_at"] = 0
            await app.depth_day_maintenance(now)
    asyncio.run(runs())
    assert list(saved) == ["2026-12-29", "2026-12-31"] and len(posts) == 2
    assert posts[0][0][0]["basis"] == "all" and "ignore-duplicates" in posts[0][1]
    assert app.DEPTH_DAY_STATE["done_day"] == "2027-01-01"


def test_backup_address_needs_the_key_and_gives_whole_months(monkeypatch):
    asked = []

    def answer(req):
        asked.append(req.url); off = int(req.url.params["offset"])
        return httpx.Response(200, json=[{"day": "2026-12-05", "n": i} for i in range(off, min(off + 1000, 1500))])
    monkeypatch.setattr(app.s, "basicswap_ingest_key", "secret"); monkeypatch.setattr(app, "INGEST_FAIL", {})
    c = TestClient(app.app)
    database(monkeypatch, answer)
    assert c.get("/api/backup").status_code == 401 and c.get("/api/backup/xmr_daily_candles/2026-12").status_code == 401 and not asked
    key = {"X-API-Key": "secret"}
    r = c.get("/api/backup/xmr_daily_candles/2026-12", headers=key)
    assert r.status_code == 200 and len(r.json()["rows"]) == 1500 and r.headers["cache-control"] == "no-store"
    assert [v for k, v in asked[0].params.multi_items() if k == "day"] == ["gte.2026-12-01", "lt.2027-01-01"]
    monkeypatch.setattr(app.s, "haveno_ingest_key", "second")
    assert c.get("/api/backup", headers={"X-API-Key": "second"}).status_code == 200 and c.get("/api/backup", headers={"X-API-Key": "third"}).status_code == 401
    for path in ("/api/backup/xmr_quote_snapshots/2026-12", "/api/backup/xmr_daily_candles/2026-13", "/api/backup/users/2026-12"):
        assert c.get(path, headers=key).status_code == 404
    database(monkeypatch, lambda req: httpx.Response(500))
    assert c.get("/api/backup/xmr_daily_candles/2026-12", headers=key).status_code == 503


def test_every_permanent_table_is_in_the_copy():
    sql = "".join(p.read_text() for p in Path(app.__file__).resolve().parent.joinpath("supabase").glob("*.sql"))
    import re
    made = set(re.findall(r"create table if not exists public\.(\w+)", sql))
    # Raw readings are deleted after 14 days; the old currency bars are no longer used.
    assert made - {"xmr_quote_snapshots", "xmr_daily_candles_fx"} == set(app.BACKUP_TABLES)


def test_a_copy_never_loses_rows(monkeypatch, tmp_path):
    path = tmp_path / "t" / "2026-12.json"
    rows = [{"day": f"2026-12-{d:02d}", "source": "Bisq", "v": 1} for d in range(1, 5)]
    assert b.keep(path, {"rows": rows}, ["day", "source"]) == 4
    before = path.read_text()
    with pytest.raises(ValueError):
        b.keep(path, {"rows": rows[1:] + [{"day": "2026-12-09", "source": "Bisq", "v": 1}]}, ["day", "source"])
    assert path.read_text() == before
    assert b.keep(path, {"rows": rows + [{"day": "2026-12-09", "source": "Bisq", "v": 1}]}, ["day", "source"]) == 5


def test_finished_months_are_read_once(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(b, "FOLDER", tmp_path); b_backup = lambda: b.backup("https://x.test", "k")
    asked = []

    def ask(site, key, path):
        asked.append(path)
        return {"first_month": "2026-10", "tables": {"t": ["day"]}} if path == "/api/backup" else {"rows": [{"day": path}]}
    monkeypatch.setattr(b, "ask", ask)
    b_backup(); first = len(asked); asked.clear(); b_backup()
    assert first >= 4 and asked[0] == "/api/backup" and len(asked) == 3
    assert "k" not in capsys.readouterr().out.split()
    assert list(b.months("2026-11", datetime(2027, 2, 3, tzinfo=timezone.utc))) == ["2026-11", "2026-12", "2027-01", "2027-02"]


def test_the_key_comes_from_the_senders_file(monkeypatch, tmp_path):
    env = tmp_path / "a.env"; env.write_text("INGEST_URL=https://site.test/api/ingest/basicswap\nBASICSWAP_INGEST_KEY=abc=1\n")
    monkeypatch.setattr(b, "ENV_FILES", (str(tmp_path / "none"), str(env)))
    assert b.settings() == ("https://site.test", "abc=1")
    env.write_text("INGEST_URL=https://site.test/api/ingest/haveno\nHAVENO_INGEST_KEY=only-haveno\n")
    assert b.settings() == ("https://site.test", "only-haveno")
    env.write_text("INGEST_URL=http://site.test/x\nBASICSWAP_INGEST_KEY=abc\n")
    with pytest.raises(RuntimeError):
        b.settings()


@pytest.mark.parametrize("about", [{"first_month": "2026-12", "tables": {"../../etc": ["day"]}}, {"first_month": "2026-12/../x", "tables": {"t": ["day"]}}])
def test_names_from_the_site_never_leave_the_folder(monkeypatch, tmp_path, about):
    monkeypatch.setattr(b, "FOLDER", tmp_path / "copy")
    monkeypatch.setattr(b, "ask", lambda *a: about)
    with pytest.raises(RuntimeError):
        b.backup("https://x.test", "k")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.getuid() != 0, reason="needs root to give it up")
def test_files_are_written_without_root(monkeypatch, tmp_path, capfd):
    monkeypatch.setattr(b, "HOME_USER", "nobody")
    root_only = tmp_path / "root-only"; root_only.write_text("same"); root_only.chmod(0o600)

    def overwrite():
        assert os.getuid() == os.geteuid() == pwd.getpwnam("nobody").pw_uid and 0 not in os.getgroups()
        root_only.write_text("changed")
    assert b.as_home_user(overwrite) is False
    assert root_only.read_text() == "same" and "NOT saved" in capfd.readouterr().err
    assert b.as_home_user(lambda: None) is True and os.getuid() == 0


def test_the_daily_copy_runs_from_a_file_only_root_can_change(monkeypatch, tmp_path):
    saved = []

    def crontab(args, input=None, **k):
        saved.append(input)
        return SimpleNamespace(returncode=0, stdout=f"1 1 * * * mine\n2 2 * * * old {b.MARK}\n", stderr="")
    monkeypatch.setattr(b.subprocess, "run", crontab)
    monkeypatch.setattr(b, "INSTALLED", tmp_path / "opt" / "backup-history.py")
    b.cron(True)
    mine, line = saved[-1].splitlines()
    assert mine == "1 1 * * * mine" and f"-I {b.INSTALLED} >> /var/log/" in line and str(Path(b.__file__).parent) not in line
    assert b.INSTALLED.read_bytes() == Path(b.__file__).read_bytes() and b.INSTALLED.stat().st_mode & 0o777 == 0o644
    b.cron(False)
    assert saved[-1] == "1 1 * * * mine\n"


def test_days_shown_leave_out_short_readings_and_keep_gaps():
    rows = [{"day": "2026-12-14", "source": "Bisq", "total_xmr": 489.45, "hours": None, "basis": "total"},
            {"day": "2026-12-16", "source": "Bisq", "total_xmr": 500.04, "hours": 24, "basis": "usd_btc"},
            {"day": "2026-12-16", "source": "Haveno", "total_xmr": 900, "hours": 2, "basis": "usd_btc"}]
    days = app.depth_days(rows)
    assert [d["day"] for d in days] == ["2026-12-14", "2026-12-15", "2026-12-16"]
    assert days[0]["xmr"] == {"Bisq": 489.4} or days[0]["xmr"] == {"Bisq": 489.5}
    assert days[1]["xmr"] == {} and days[2]["xmr"] == {"Bisq": 500.0}  # two hours of RetoSwap are not a day
    assert app.depth_days([]) == []


def test_history_address(monkeypatch):
    c = TestClient(app.app); monkeypatch.setattr(app, "DEPTH_HIST", {"at": 0.0, "days": None})
    database(monkeypatch, lambda req: httpx.Response(500))
    bad = c.get("/depth/history")
    assert bad.status_code == 503 and bad.json()["days"] == [] and bad.headers["cache-control"] == "no-store"
    asked = []
    def saved(n):
        rows = [{"day": f"2027-01-{i + 1:02d}", "source": "Bisq", "total_xmr": 500, "hours": 24, "basis": "all"} for i in range(n)]
        monkeypatch.setattr(app, "DEPTH_HIST", {"at": 0.0, "days": None})
        database(monkeypatch, lambda req: asked.append(str(req.url)) or httpx.Response(200, json=rows))
        return c.get("/depth/history")
    # Nothing is shown before there are 30 days that count offers in every currency.
    assert saved(29).json()["days"] == [] and all("basis=eq.all" in u for u in asked)
    good = saved(30)
    assert len(good.json()["days"]) == 30 and good.json()["days"][0] == {"day": "2027-01-01", "basis": "all", "xmr": {"Bisq": 500.0}} and "s-maxage=600" in good.headers["cache-control"]
    assert "access-control-allow-origin" not in good.headers


def test_bars_by_day_week_and_month():
    import re, subprocess
    page = (Path(app.__file__).parent / "dashboard.html").read_text()
    code = page[page.index("function depthGroups("):page.index("const depthDay=")]
    script = code + """
const day=(i)=>new Date(Date.UTC(2027,0,1+i)).toISOString().slice(0,10),mk=n=>Array.from({length:n},(_,i)=>({day:day(i),basis:'all',xmr:i%7===3?{A:100+i}:{A:100+i,B:50}}));
const t=depthTotals([{xmr:{A:1}},{xmr:{A:1,B:2}},{xmr:{A:3}},{xmr:{}}]);
console.log(JSON.stringify([45,46,315,316,900].map(n=>{const g=depthGroups(mk(n));return [g.length,g[0].from,g[g.length-1].to===day(n-1)]}).concat([depthGroups(mk(49))[0].xmr,t])))"""
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert [x[0] for x in out[:5]] == [45, 7, 45, 11, 30] and all(x[1] == "2027-01-01" and x[2] for x in out[:5])
    assert out[5] == {"A": 103, "B": 50}  # the middle of the week's days
    assert out[6] == [{"t": 1, "miss": []}, {"t": 3, "miss": []}, {"t": 3, "miss": ["B"]}, {"t": 0, "miss": ["A", "B"]}]
