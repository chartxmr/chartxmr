"""Everything the pages load from this site must also be served by the .onion gateway."""
import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("onion_proxy", ROOT / "deploy/onion/onion_proxy.py")
onion = importlib.util.module_from_spec(spec)
spec.loader.exec_module(onion)


def test_gateway_serves_everything_the_pages_load():
    html = (ROOT / "dashboard.html").read_text()
    css = (ROOT / "pages/pages.css").read_text()
    wanted = set(re.findall(r"fetch\('(/[^'?]+)", html))
    wanted |= set(re.findall(r"url\(['\"]?(/[^)'\"?]+)", html + css))
    wanted |= set(re.findall(r'(?:src|href)="(/[^"?#$]*)', html))
    missing = sorted(p for p in wanted if onion.canonical_target(p) is None)
    assert wanted and not missing, missing


def test_gateway_refuses_everything_else():
    for path in ("/api/ingest/bisq", "/docs", "/.env", "/fonts/../app.py"):
        assert onion.canonical_target(path) is None
