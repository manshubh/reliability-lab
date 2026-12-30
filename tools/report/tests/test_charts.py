"""Each way in which a chart could mislead, or not be readable, without anybody noticing."""

import math
import re
from dataclasses import replace
from itertools import combinations
from pathlib import Path
from xml.etree.ElementTree import Element, fromstring

import pytest

from lab_report import charts
from lab_report.charts import Chart, Line, Mark, highest, in_rows, in_words, svg
from lab_report.words import since

STYLES = Path(charts.__file__).parent

# Three minutes of a fault, in which the users' burn rate climbs to 40.
USERS = Line("users", [(at, 40.0 if 30 <= at <= 180 else 0.0) for at in range(-60, 300, 5)])
GATEWAY = Line("gateway", [(at, 0.0) for at in range(-60, 300, 5)])
HAPPENED = [
    Mark("broken", 0),
    Mark("fault seen", 1.5),
    Mark("fast alert", 61),
    Mark("repaired", 180),
    Mark("users recovered", 215),
]
BURN = Chart(
    id="e00-burn",
    title="An order is accepted when it is placed.",
    unit="burn rate over 2 min",
    lines=[USERS, GATEWAY],
    limit=(6, "below 6"),
    fault=(0, 180),
    marks=HAPPENED,
    span=(-60, 300),
    judged=(115, 190),
)


def drawn(chart: Chart) -> Element:
    [found] = fromstring(svg(chart)).iter("svg")
    return found


def number(element: Element, name: str) -> float:
    return float(element.attrib[name])


def said(chart: Chart) -> list[str]:
    return [text.text or "" for text in drawn(chart).iter("text")]


def lines(chart: Chart, n: int = 1) -> list[str]:
    """The paths of a line, one for each time that the pen was put down."""
    return [p.attrib["d"] for p in drawn(chart).iter("path") if f"line line-{n}" == p.get("class")]


def height_of(chart: Chart, looks: str) -> float:
    """Where a level line is, counted from the top."""
    [path] = [p.attrib["d"] for p in drawn(chart).iter("path") if p.get("class") == looks]
    [level] = {point.split(" ")[1] for point in re.split("[ML]", path) if point}
    return float(level)


def grid(chart: Chart) -> list[float]:
    """The heights of the scale's steps, the highest one first."""
    paths = [p.attrib["d"] for p in drawn(chart).iter("path") if p.get("class") == "grid"]
    return sorted(float(re.split("[ L]", path)[1]) for path in paths)


def test_the_same_chart_gives_the_same_bytes() -> None:
    again = replace(BURN, lines=[replace(line, points=[*line.points]) for line in BURN.lines])
    assert svg(again) == svg(BURN)


def test_every_number_in_the_drawing_is_rounded_once_and_in_one_way() -> None:
    odd = [(at, 100 / 3 + math.sin(at) / 7) for at in range(-60, 300, 5)]
    drawing = svg(replace(BURN, lines=[Line("users", odd)], marks=[Mark("broken", 1 / 3)]))
    paths = " ".join(re.findall(r' d="(.*?)"', drawing))
    numbers = re.findall(r"-?\d+(?:\.\d+)?(?:e-?\d+)?", paths)
    assert len(numbers) > 140
    assert [n for n in numbers if not re.fullmatch(r"\d{1,3}(\.\d)?", n)] == []


CALM = {
    "far below its limit": 0.001,
    "nothing at all": 0.0,
    "just under it": 5.999,
    "over it": 8.0,
    "far over it": 200.0,
}


@pytest.mark.parametrize("what", CALM)
def test_the_limit_is_always_inside_the_scale(what: str) -> None:
    chart = replace(BURN, lines=[Line("users", [(at, CALM[what]) for at in range(0, 200, 5)])])
    top, *_, bottom = grid(chart)
    for looks in ("limit", "judged"):
        assert top <= height_of(chart, looks) <= bottom
    assert "below 6" in said(chart)
    # And so is the highest value, with some room above it for its number.
    [peak] = drawn(chart).iter("circle")
    assert top + 10 < number(peak, "cy") <= bottom


@pytest.mark.parametrize(
    ("highest", "steps"),
    [
        (0, ["0", "0.5", "1"]),
        (0.6, ["0", "0.2", "0.4", "0.6", "0.8"]),
        (1, ["0", "0.5", "1", "1.5"]),
        (2.997, ["0", "1", "2", "3", "4"]),
        (100, ["0", "50", "100", "150"]),
        (200, ["0", "100", "200", "300"]),
    ],
)
def test_the_scale_has_steps_that_people_count_in(highest: float, steps: list[str]) -> None:
    chart = replace(BURN, lines=[Line("users", [(0, highest)])], limit=None, judged=None)
    texts = [t.text for t in drawn(chart).iter("text") if t.get("text-anchor") == "end"]
    assert texts == steps


@pytest.mark.parametrize("unknown", [None, math.nan, math.inf])
def test_nobody_knows_is_a_gap_and_not_a_line_through_it(unknown: float | None) -> None:
    points = [(0, 1.0), (5, 1.0), (10, unknown), (15, 2.0), (20, 2.0)]
    chart = replace(BURN, lines=[Line("users", points)], judged=None)
    assert [path.count("L") + 1 for path in lines(chart)] == [2, 2]
    assert highest(chart) == (15, 2)


def test_one_reading_between_two_gaps_is_a_dot() -> None:
    chart = replace(BURN, lines=[Line("users", [(0, None), (5, 3.0), (10, None)])])
    [path] = lines(chart)
    first, second = path.removeprefix("M").split("L")
    assert first == second


def test_a_chart_without_a_single_value_says_so() -> None:
    chart = replace(BURN, lines=[Line("users", [(0, None), (5, math.nan)]), Line("gateway", [])])
    assert "nobody knows" in said(chart)
    assert lines(chart) == []
    assert [*drawn(chart).iter("circle")] == []
    assert "nobody knows the values" in in_words(chart)
    assert "at most" not in in_words(chart)


def test_a_note_can_be_seen_and_is_not_there_without_a_reason() -> None:
    def notes(chart: Chart) -> list[str | None]:
        return [e.text for e in fromstring(svg(chart)).iter("span") if e.get("class") == "note"]

    assert notes(replace(BURN, note="Believe only half of it.")) == ["Believe only half of it."]
    assert notes(BURN) == [None]


def test_what_is_outside_the_span_is_not_drawn() -> None:
    points = [(-90, 99.0), (0, 1.0), (300, 2.0), (305, 99.0)]
    marks = [Mark("too early", -61), Mark("first", -60), Mark("last", 300), Mark("too late", 301)]
    chart = replace(BURN, lines=[Line("users", points)], marks=marks, fault=(-100, 400))
    [path] = lines(chart)
    assert path.count("L") == 1
    assert {"first", "last"} <= {*said(chart)}
    assert not {"too early", "too late"} & {*said(chart)}
    assert f"first at {since(-60)}" in in_words(chart)
    assert "too early" not in in_words(chart)
    [fault] = drawn(chart).iter("rect")
    ends = [float(x) for x in re.findall(r"[ML]([\d.]+) ", path)]
    # It fills all of the chart, and nothing beside it.
    assert number(fault, "x") < ends[0]
    assert number(fault, "x") + number(fault, "width") == ends[1]


# Five things that happen, at the times of real experiments and at worse ones.
TIMES: dict[str, list[float]] = {
    "a payments outage": [0, 2.6, 60.9, 180.4, 180.4],
    "a gateway that is gone for a minute": [0, 1.5, 35, 60.2, 116.6],
    "all within a second": [0, 0.2, 0.4, 0.6, 0.8],
    "all at once": [10, 10, 10, 10, 10],
    "all at the very end": [299, 299.5, 299.8, 300, 300],
    "one a second": [0, 1, 2, 3, 4],
    "every 12 seconds": [0, 12, 24, 36, 48],
}


def boxes(chart: Chart) -> list[tuple[str, float, float, float, float]]:
    """The words above the drawing, each with its left, right, upper and lower end."""
    found = []
    labels = {mark.label for mark in chart.marks} | {"fault"}
    for text in drawn(chart).iter("text"):
        if text.text in labels:
            width = len(text.text) * 6.2
            left = number(text, "x") - (width / 2 if text.get("text-anchor") == "middle" else 0)
            base = number(text, "y")
            found.append((text.text, left, left + width, base - 11, base + 3))
    return found


@pytest.mark.parametrize("what", TIMES)
@pytest.mark.parametrize("span", [(-60.0, 300.0), (-60.0, 1200.0)])
def test_no_word_is_written_over_another(what: str, span: tuple[float, float]) -> None:
    marks = [replace(mark, at=at) for mark, at in zip(HAPPENED, TIMES[what], strict=True)]
    chart = replace(BURN, marks=marks, span=span)
    words = boxes(chart)
    assert len(words) == 6
    for one, other in combinations(words, 2):
        beside = one[2] <= other[1] or other[2] <= one[1]
        above = one[4] <= other[3] or other[4] <= one[3]
        assert beside or above, f"{one} and {other}"
    # Nor does the line of a mark run through the word of another one.
    for path in drawn(chart).iter("path"):
        if path.get("class") == "mark":
            x, upper = map(float, path.attrib["d"].removeprefix("M").split("L")[0].split(" "))
            crossed = [w for w, left, right, _, low in words if left < x < right and upper < low]
            assert [word for word in crossed if word != "fault"] == []


@pytest.mark.parametrize("what", TIMES)
def test_no_word_is_cut_off(what: str) -> None:
    marks = [replace(mark, at=at) for mark, at in zip(HAPPENED, TIMES[what], strict=True)]
    many = Line("orders", [(0, 1_100_000.0)])
    chart = replace(BURN, marks=marks, lines=[many], limit=(6, "above 14.4, it should ring"))
    drawing = drawn(chart)
    for text in drawing.iter("text"):
        width = len(text.text or "") * 6.2
        shift = {"start": 0.0, "middle": 0.5, "end": 1.0}[text.attrib["text-anchor"]]
        left = number(text, "x") - shift * width
        assert left >= 0, text.text
        assert left + width <= number(drawing, "width"), text.text
        assert 9 <= number(text, "y") <= number(drawing, "height") - 3, text.text


def test_the_last_time_stands_clear_of_what_the_axis_is_called() -> None:
    words = [text for text in drawn(replace(BURN, span=(-60, 420))).iter("text")]
    [last] = [text for text in words if text.text == "+7:00"]
    [axis] = [text for text in words if text.text == "min:s from the break"]
    assert last.get("y") == axis.get("y")
    # It is centered on the end of the chart. Between two words there is one letter at least.
    assert number(last, "x") + 5 * 7.5 / 2 + 6 <= number(axis, "x")


def test_labels_that_have_room_stay_in_one_row() -> None:
    assert in_rows([(0, 50), (60, 50), (120, 50)]) == [0, 0, 0]
    assert in_rows([(0, 50), (40, 50), (120, 50)]) == [1, 0, 0]
    assert in_rows([(0, 50), (1, 50), (2, 50)]) == [2, 1, 0]
    assert in_rows([]) == []


def test_the_faults_word_is_above_its_shade() -> None:
    chart = replace(BURN, fault=(0, 60), span=(-60, 900))
    [shade], [word] = drawn(chart).iter("rect"), [w for w in boxes(chart) if w[0] == "fault"]
    assert word[4] <= number(shade, "y")
    middle = number(shade, "x") + number(shade, "width") / 2
    assert (word[1] + word[2]) / 2 == pytest.approx(middle, abs=0.1)


def test_a_fault_that_nobody_knows_the_end_of_has_no_shade() -> None:
    chart = replace(BURN, fault=None)
    assert [*drawn(chart).iter("rect")] == []
    assert "fault" not in said(chart)
    assert "The fault was on" not in in_words(chart)


@pytest.mark.parametrize("ends", [-10, 0])
def test_a_fault_that_ends_before_it_begins_has_no_shade(ends: float) -> None:
    assert [*drawn(replace(BURN, fault=(0, ends))).iter("rect")] == []


@pytest.mark.parametrize("at", [240, 270, 290, 300])
def test_a_peak_at_the_end_does_not_touch_the_name_of_the_limit(at: float) -> None:
    chart = replace(BURN, lines=[Line("users", [(0, 1.0), (at, 5.75)])], judged=None)
    [peak] = [text for text in drawn(chart).iter("text") if text.text == "5.75"]
    [limit] = [text for text in drawn(chart).iter("text") if text.text == "below 6"]
    begins = number(peak, "x") - (len("5.75") * 6.2 if peak.get("text-anchor") == "end" else 0)
    assert begins + len("5.75") * 6.2 < number(limit, "x")


def test_the_number_at_the_peak_is_from_the_stretch_that_was_judged() -> None:
    points = [(0, 90.0), (120, 2.5), (150, 2.997), (185, 2.0), (250, 70.0)]
    chart = replace(BURN, lines=[Line("users", points)])
    assert highest(chart) == (150, 2.997)
    assert "2.997" in said(chart)
    assert highest(replace(chart, judged=None)) == (0, 90)


def test_the_peak_is_that_of_the_worse_line() -> None:
    gateway = Line("gateway", [(at, 41.5) for at in range(120, 130, 5)])
    assert highest(replace(BURN, lines=[USERS, gateway])) == (120, 41.5)


@pytest.mark.parametrize(("value", "side"), [(5.9, "under"), (6.0, "exactly at"), (6.1, "over")])
def test_the_words_say_what_there_is_to_see(value: float, side: str) -> None:
    chart = replace(BURN, lines=[Line("users", [(120, value), (125, 1.0)])])
    words = in_words(chart)
    assert f"{value:g} at most, at +2:00, which is {side} the limit (below 6)" in words
    assert "The fault was on from 0:00 to +3:00" in words
    assert "fast alert at +1:01. repaired at +3:00" in words
    assert "Looked at from +1:55 to +3:10" in words
    [shows] = drawn(chart).iter("desc")
    assert shows.text == words


def test_a_value_that_never_changes_has_no_moment() -> None:
    assert "0 all the time, which is under the limit" in in_words(replace(BURN, lines=[GATEWAY]))


def test_a_screen_reader_finds_the_names_of_the_drawing() -> None:
    figure = fromstring(svg(BURN))
    ids = [element.attrib["id"] for element in figure.iter() if "id" in element.attrib]
    assert len(ids) == len({*ids})
    assert figure.get("id") == BURN.id
    [drawing] = figure.iter("svg")
    assert drawing.get("role") == "img"
    named = drawing.attrib["aria-labelledby"].split()
    assert [element.tag for element in drawing if element.get("id") in named] == ["title", "desc"]
    # Whoever has no mouse can scroll it, too.
    [box] = [element for element in figure if element.get("class") == "scroll"]
    assert box.attrib["tabindex"] == "0"
    assert box.attrib["aria-label"] == BURN.title


def test_two_lines_have_a_key_and_differ_by_more_than_their_color() -> None:
    def keys(chart: Chart) -> list[str | None]:
        spans = fromstring(svg(chart)).iter("span")
        return [span.text for span in spans if "key" in span.attrib["class"]]

    assert keys(BURN) == ["users", "gateway"]
    # One line needs none: the title says what it is.
    assert keys(replace(BURN, lines=[USERS])) == []
    styles = (STYLES / "charts.css").read_text()
    assert re.search(r"\.chart \.line-2 {[^}]*stroke-dasharray", styles)
    assert re.search(r"\.key\.line-2::before {[^}]*dashed", styles)


def test_words_from_the_lab_stay_words() -> None:
    nasty = "<b>\"5 & 6'</b>"
    chart = replace(
        BURN,
        title=nasty,
        unit=nasty,
        limit=(6, nasty),
        marks=[Mark(nasty, 3)],
        lines=[Line(nasty, [(120, 1.0)]), GATEWAY],
    )
    figure = fromstring(svg(chart))
    assert [*figure.iter("b")] == []
    assert sum(element.text == nasty for element in figure.iter()) == 6


def test_a_drawing_asks_the_network_for_nothing_and_runs_nothing() -> None:
    everything = svg(BURN) + (STYLES / "charts.css").read_text()
    for word in ("<script", "http", "url(", "@import", "onload", "javascript"):
        assert word not in everything


def test_everything_that_is_drawn_has_a_style_and_every_color_a_value() -> None:
    styles = (STYLES / "charts.css").read_text()
    looks = {name for names in re.findall(r'class="(.*?)"', svg(BURN)) for name in names.split()}
    assert {name for name in looks if f".{name}" not in styles} == set()
    defined = re.findall(r"(--[\w-]+):", styles)
    # Those of the lines are its own. The others are the page's that it is put into.
    used = {name for name in re.findall(r"var\((--[\w-]+)\)", styles) if "line-" in name}
    assert used
    # Once for light and once for dark.
    assert {color for color in used if defined.count(color) < 2} == set()
