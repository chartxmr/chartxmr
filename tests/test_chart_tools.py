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


@pytest.mark.parametrize("p1,p2,r,want", [
    (400, 100, 1.5, 800), (400, 100, 2, 1600), (400, 100, 1.618, 100 * 4 ** 1.618), (100, 400, 2, 25),
])
def test_extension_goes_past_the_first_point(p1, p2, r, want):
    assert js(f"fibPrice({p1},{p2},{r})", "fibPrice") == pytest.approx(want, rel=1e-9)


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
def test_only_lengths_close_to_each_other_share_an_entry(lengths, want):
    assert js(f"groupLengths({lengths})", "groupLengths") == want


def test_extensions_run_past_the_first_point():
    """A high, then a low: 1 on the high, 0 on the low, and 1.618 above the high. The other way round, below the low."""
    import json, re, subprocess
    page = open("dashboard.html", encoding="utf-8").read()
    js = "\n".join(re.search(p, page).group(0) for p in (r"const FIB_RET=.*", r"function fibPrice.*", r"function fibLevels.*"))
    js += "\nconst v=(a,b)=>Object.fromEntries(fibLevels({type:'fibext',a:{p:a},b:{p:b}}).map(l=>[l.r,l.p]));console.log(JSON.stringify([v(200,100),v(100,200)]))"
    up, down = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)
    assert abs(up["1"] - 200) < 1e-9 and abs(up["0"] - 100) < 1e-9 and abs(up["1.618"] - 100 * 2 ** 1.618) < 1e-9
    assert abs(down["1"] - 100) < 1e-9 and down["1.618"] < 100
    assert "the high or low to go past" in page and "the other end of the move" in page


def test_averages_go_from_light_blue_to_dark_blue_by_length():
    import json, re, subprocess
    page = open("dashboard.html", encoding="utf-8").read()
    js = "\n".join(re.search(p, page).group(0) for p in (r"const MA_BLUES=.*", r"function maBlue.*", r"function maColor.*"))
    js += "\nlet maNow=()=>[{n:[200]},{n:[20,21,22]},{n:[20]}];const three=[20,21,22,200].map(maColor);maNow=()=>[{n:[50]}];console.log(JSON.stringify([three,maColor(50),maBlue(1,3)]))"
    shades, alone, middle = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)

    def light(c):  # WCAG relative luminance
        v = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in (int(i) / 255 for i in re.findall(r"\d+", c))]
        return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2]

    l = [light(c) for c in shades]
    assert l == sorted(l, reverse=True) and len(set(shades)) == 4
    for c in shades:
        r, g, b = map(int, re.findall(r"\d+", c))
        assert b > g > r  # always blue
    assert (l[-1] + 0.05) / (light("rgb(16,16,17)") + 0.05) >= 3  # the darkest still stands out on the chart
    assert alone == middle
