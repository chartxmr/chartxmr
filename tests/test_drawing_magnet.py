"""The drawing magnet: points land on a bar's high or low when close to it, and nowhere else."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = Path(__file__).resolve().parents[1] / "dashboard.html"
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="needs node")
# y on screen is 1000 - price; bar i sits at x = i * spacing
BARS = [{"time": i, "open": o, "high": h, "low": l, "close": c} for i, (o, h, l, c) in
        enumerate([(500, 540, 460, 510), (510, 530, 440, 450), (450, 520, 400, 470), (470, 560, 450, 520)])]


def snap(x, y, spacing=20, **opts):
    code = re.search(r"function nearestWick\(.*?\n  return best\}", PAGE.read_text(), re.S).group(0)
    js = f"{code}\nconsole.log(JSON.stringify(nearestWick({json.dumps(BARS)},0,{spacing},p=>1000-p,{x},{y},{json.dumps(opts)})))"
    got = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)
    return got and (got["t"], got["k"], got["p"])


def test_lands_exactly_on_the_nearest_wick_tip():
    assert snap(41, 590) == (2, "low", 400)
    assert snap(38, 488) == (2, "high", 520)


def test_stays_free_away_from_a_tip_and_never_uses_open_or_close():
    assert snap(40, 540) is None  # mid bar
    assert snap(0, 490) is None  # on a close, 30 px from the high
    assert snap(60, 480) is None  # on a close, 40 px from the high
    assert snap(200, 590) is None and snap(-30, 540) is None  # beyond the bars


def test_wide_bars_only_use_the_bar_under_the_pointer():
    # 9 px left of bar 2 is still bar 2; past halfway it is bar 1, whose low is out of reach.
    assert snap(31, 600) == (2, "low", 400)
    assert snap(29, 600) is None


def test_thin_bars_prefer_the_tip_that_stands_out():
    assert snap(6, 592, spacing=4) == (2, "low", 400)


def test_touch_reaches_further_than_a_mouse():
    assert snap(40, 622) is None and snap(40, 622, touch=True) == (2, "low", 400)


def test_a_held_tip_lets_go_a_little_later():
    assert snap(40, 618) is None and snap(40, 618, held={"t": 2, "k": "low"}) == (2, "low", 400)


def test_the_first_point_is_not_used_twice():
    assert snap(40, 600, notBar=2) is None
    assert snap(40, 600, notPoint={"t": 2, "p": 400}) is None and snap(40, 480, notPoint={"t": 2, "p": 400}) == (2, "high", 520)
