"""Terms/Privacy guard: any text change must come with a new effective date (see tools/policy_lock.py)."""
import json, sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import policy_lock as pl

def test_policy_text_changes_have_new_effective_date():
    lock = json.loads(pl.LOCK.read_text())
    for n in pl.PAGES:
        date, digest = pl.read(n)
        rec = lock[n]
        if digest != rec["sha256"]:
            today = {datetime.now(timezone.utc).strftime("%B %-d, %Y"), (datetime.now(timezone.utc) - timedelta(hours=12)).strftime("%B %-d, %Y")}
            # A second edit on the same day may keep that day's date; any other change needs a new date.
            assert date != rec["effective"] or date in today, f"{n} changed: update its 'Effective' date, then run python tools/policy_lock.py"
            raise AssertionError(f"{n} changed with a new date: run python tools/policy_lock.py to record it")
        assert date == rec["effective"]

def test_effective_dates_not_in_future():
    tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
    for n in pl.PAGES:
        d = datetime.strptime(pl.read(n)[0], "%B %d, %Y").replace(tzinfo=timezone.utc)
        assert d <= tomorrow, f"{n} effective date is in the future"

def test_dashboard_notice_uses_server_policy_version():
    root = Path(__file__).resolve().parent.parent
    assert '"__POLICY_VERSION__"' in (root / "dashboard.html").read_text()
    assert ".replace(\"__POLICY_VERSION__\",policy_version())" in (root / "app.py").read_text()


def test_vercel_upload_excludes_docs_and_scripts():
    # Vercel serves every uploaded file as a public URL; docs, deploy scripts and tests must stay out of the upload.
    from pathlib import Path
    rules = (Path(__file__).resolve().parent.parent / ".vercelignore").read_text().split()
    for r in ("*.md", "deploy/", "tests/", "tools/", "supabase/", ".github/", ".env.example"):
        assert r in rules


def test_open_source_notices_stay():
    root = Path(__file__).resolve().parent.parent
    link = "https://github.com/chartxmr/chartxmr"
    assert "GNU AFFERO GENERAL PUBLIC LICENSE" in (root / "LICENSE").read_text()
    for f in ("dashboard.html", "app.py", "pages/terms.html"):
        assert link in (root / f).read_text(), f
    assert "Lightweight Charts" in (root / "THIRD_PARTY_NOTICES.md").read_text()


def test_agree_notice_shows_terms_date():
    import app
    html = (Path(__file__).resolve().parent.parent / "dashboard.html").read_text()
    assert "updated __TERMS_DATE__." in html
    assert app.terms_date() == pl.read("terms.html")[0]


def test_use_rules_and_currency_line_match_on_both_pages():
    pages = Path(__file__).resolve().parent.parent / "pages"
    terms = (pages / "api-terms.html").read_text()
    dev = (pages / "developers.html").read_text()
    for rule in ("any lawful website or application", "solely responsible for that use and its results", "use it to automatically execute, settle or liquidate trades, swaps, loans or bets", "use it to set the rates of an exchange or swap service without written permission", "sell access to the price or chart, or build a stored history or competing data feed from it"):
        assert rule in terms and rule in dev
    assert "checkout" not in terms + dev
    assert "does not hold, receive, send or convert money or Monero for anyone" in terms and "in good faith" in terms
    assert "converted at the European Central Bank's daily rates" in terms
