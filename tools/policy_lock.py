"""Record the current Terms/Privacy text after you update a page AND its effective date.

Run: python tools/policy_lock.py
Refuses to record a page whose text changed while its "Effective ..." date did not.
"""
import hashlib, json, re, sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "tests" / "policy_lock.json"
PAGES = ("terms.html", "privacy.html", "api-terms.html")
DATE_RE = re.compile(r'<p class="muted">Effective ([A-Z][a-z]+ \d{1,2}, \d{4})</p>')

def read(name):
    text = (ROOT / "pages" / name).read_text()
    m = DATE_RE.search(text)
    if not m:
        raise SystemExit(f"{name}: no 'Effective <Month D, YYYY>' line found")
    # Only the policy itself, from its title down; the site header and stylesheet above it are not policy text.
    body = DATE_RE.sub("", text[text.index("<h1>"):])
    return m.group(1), hashlib.sha256(body.encode()).hexdigest()

def main():
    old = json.loads(LOCK.read_text()) if LOCK.exists() else {}
    new = {}
    for n in PAGES:
        date, digest = read(n)
        prev = old.get(n)
        now = datetime.now(timezone.utc)
        today = {now.strftime("%B %-d, %Y"), (now - timedelta(hours=5)).strftime("%B %-d, %Y")}
        # Dec 12 2026: a second edit on the same day may keep that day's date.
        if prev and prev["sha256"] != digest and prev["effective"] == date and date not in today:
            sys.exit(f"{n}: text changed but the effective date is still {date}. Update the date first.")
        new[n] = {"effective": date, "sha256": digest}
    LOCK.write_text(json.dumps(new, indent=1) + "\n")
    print("recorded:", {k: v["effective"] for k, v in new.items()})

if __name__ == "__main__":
    main()
