"""The source links go only to each source's own site, and are the same everywhere."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SITES = {
    "BasicSwap": "https://basicswapdex.com/docs/user-guides",
    "Bisq": "https://bisq.network/getting-started/",
    "Eigenwallet": "https://docs.eigenwallet.org/getting_started/first_swap",
    "RetoSwap": "https://retoswap.com/",
}


def test_same_links_in_the_menu_about_and_lite():
    html = (ROOT / "dashboard.html").read_text()
    lite = (ROOT / "app.py").read_text()
    menu = dict(re.findall(r'(\w+):"(https://[^"]+)"', re.search(r"const SRC_SITE=\{(.*?)\};", html)[1]))
    menu["RetoSwap"] = menu.pop("Haveno")
    assert menu == SITES
    for name, url in SITES.items():
        link = f'<a href="{url}" rel="noopener noreferrer" target="_blank">{name}</a>'
        assert link in html and link in lite, name
