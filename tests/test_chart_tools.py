"""Fibonacci levels and moving averages, run from the page's own code."""
import json
import re
import subprocess
from pathlib import Path

import pytest

PAGE = (Path(__file__).resolve().parent.parent / "dashboard.html").read_text()


def js(expr, *names):
    code = "\n".join(re.search(rf"^function {n}\(.*$", PAGE, re.M).group(0) for n in names)
    out = subprocess.run(["node", "-e", f"{code}\nconsole.log(JSON.stringify({expr}))"], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


@pytest.mark.parametrize("p1,p2,r,want", [
    (100, 400, 0, 400), (100, 400, 1, 100), (100, 400, .5, 200), (100, 400, .618, 400 * .25 ** .618),
    (400, 100, 0, 100), (400, 100, 1, 400), (400, 100, .5, 200), (400, 100, .618, 100 * 4 ** .618),
])
def test_retracement_runs_from_the_end_of_the_move_to_its_start_on_the_log_scale(p1, p2, r, want):
    assert js(f"fibPrice({p1},{p2},{r})", "fibPrice") == pytest.approx(want, rel=1e-9)


@pytest.mark.parametrize("p1,p2,p3,r,want", [
    (100, 200, 150, 0, 150), (100, 200, 150, 1, 300), (100, 200, 150, 1.618, 150 * 2 ** 1.618),
    (200, 100, 150, 1, 75),
])
def test_extension_repeats_the_same_percentage_move(p1, p2, p3, r, want):
    assert js(f"fibExtPrice({p1},{p2},{p3},{r})", "fibExtPrice") == pytest.approx(want)


CLOSES = [100 + (i * 37 % 23) - (i * 11 % 7) for i in range(260)]
BARS = json.dumps([{"close": c} for c in CLOSES])


@pytest.mark.parametrize("n", [2, 12, 50, 200])
def test_an_average_is_the_mean_of_the_last_n_closes_and_starts_at_bar_n(n):
    got = js(f"calcSMA({BARS},{n})", "calcSMA")
    assert got[:n - 1] == [None] * (n - 1)
    for i in range(n - 1, len(CLOSES)):
        assert got[i] == pytest.approx(sum(CLOSES[i - n + 1:i + 1]) / n)


def test_no_average_is_drawn_from_too_few_bars():
    assert js("calcSMA([{close:1}],20)", "calcSMA") == [None]


@pytest.mark.parametrize("text,want", [
    ("200", [200]), ("48, 50, 52", [48, 50, 52]), ("52.48.50", [48, 50, 52]), (" 20 20 ", [20]), ("48,50,", [48, 50]),
    ("", None), ("1", None), ("0, 50", None), ("1001", None), ("-20", None), ("abc", None), ("20 days", None), ("1,2,3", None),
    ("2,3,4,5,6,7,8,9,10", None),
])
def test_lengths_are_whole_numbers_typed_in_any_order(text, want):
    assert js(f"parseLengths({json.dumps(text)})", "parseLengths") == want


@pytest.mark.parametrize("lengths,want", [
    ([200], [[200]]), ([40, 42, 44, 46], [[40, 42, 44, 46]]), ([10, 30, 90], [[10], [30], [90]]), ([10, 12, 100, 110], [[10, 12], [100, 110]]),
])
def test_only_lengths_close_to_each_other_share_a_color(lengths, want):
    assert js(f"groupLengths({lengths})", "groupLengths") == want
