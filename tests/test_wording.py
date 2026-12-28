"""Public text describes how the price is worked out. It never says how the price compares with anyone else's, or how good it is."""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLAIMS = re.compile(
    r"\b(often|usually|typically|generally|always|normally|tends? to be|mostly)\s+(\w+\s+)?(higher|lower|cheaper|above|below|better|closer)\b"
    r"|\b(higher|lower|cheaper|better|more accurate|fairer) than (an? |the |any |most |other )?(centralized |other )?(exchange|site|chart|market price)"
    r"|\b(most accurate|most reliable|real|true|fairest) (monero |xmr )?price\b|\bbest (monero|xmr) price\b"
    r"|\b(many|most) (of them )?follow\b|\bcarry a premium\b|\bguaranteed (price|accurate|uptime)\b", re.I)


def test_public_text_makes_no_claims_about_prices():
    files = subprocess.check_output(["git", "ls-files"], cwd=ROOT, text=True).split()
    found = []
    for name in files:
        if name.startswith(("tests/", "static/", "LICENSES/")) or not name.endswith((".md", ".html", ".py", ".sh", ".sql")):
            continue
        for n, line in enumerate((ROOT / name).read_text().splitlines(), 1):
            found += [f"{name}:{n}: {m.group(0)}" for m in CLAIMS.finditer(line)]
    assert not found, found
