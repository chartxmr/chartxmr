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


@pytest.mark.parametrize("n", [20, 50, 100, 200])
def test_averages_match_the_definition_and_start_only_once_there_are_enough_bars(n):
    sma, ema = js(f"[calcSMA({BARS},{n}),calcEMA({BARS},{n})]", "calcSMA", "calcEMA")
    assert sma[:n - 1] == ema[:n - 1] == [None] * (n - 1)
    want = sum(CLOSES[:n]) / n
    assert sma[n - 1] == pytest.approx(want) and ema[n - 1] == pytest.approx(want)
    for i in range(n, len(CLOSES)):
        want += (CLOSES[i] - want) * 2 / (n + 1)
        assert ema[i] == pytest.approx(want)
        assert sma[i] == pytest.approx(sum(CLOSES[i - n + 1:i + 1]) / n)


def test_no_average_is_drawn_from_too_few_bars():
    assert js("[calcSMA([{close:1}],20),calcEMA([{close:1}],20)]", "calcSMA", "calcEMA") == [[None], [None]]
