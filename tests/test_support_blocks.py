"""The pictures in the Support panel: one file holding a count, their sizes, then the JPEGs."""
import struct
from pathlib import Path

from fastapi.testclient import TestClient
import app

ROOT = Path(app.__file__).parent


def test_the_picture_file_is_whole():
    d = (ROOT / "static/support-blocks.bin").read_bytes(); n = struct.unpack_from("<I", d)[0]; sizes = struct.unpack_from(f"<{n}I", d, 4); at = 4 * (n + 1)
    assert n > 20 and at + sum(sizes) == len(d) < 1_000_000
    for z in sizes:
        assert d[at:at + 2] == b"\xff\xd8" and d[at + z - 2:at + z] == b"\xff\xd9"; at += z


def test_both_files_are_served_and_kept_by_the_cdn():
    c = TestClient(app.app)
    for path, kind in (("/support-blocks.jpg", "image/jpeg"), ("/support-blocks.bin", "application/octet-stream")):
        r = c.get(path + "?v=1", follow_redirects=False)
        assert r.status_code == 200 and r.headers["content-type"] == kind and "s-maxage" in r.headers["cache-control"]


def test_the_panel_never_says_a_donation_arrived():
    html = (ROOT / "dashboard.html").read_text(); js = html[html.index("// \"Support\" in the footer"):]
    assert "'Address copied'" in js and "received" not in js and "/support-blocks.bin" not in html[:html.index("// \"Support\" in the footer")]
