"""What gets a chart, and whether a chart and the verdict tell the same story."""

import json
import math
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from lab_gameday.checks import READ_EVERY_SECONDS
from lab_gameday.fakes import Fakes, refuse
from lab_gameday.outcome import CheckResult
from lab_gameday.seams import Samples
from lab_load.recording import FILE
from lab_report.charts import Chart, highest, svg
from lab_report.fakes import BEGAN, FAST, SLOW, Bundle, rang, record
from lab_report.readings import Counted, Recording
from lab_report.run import ReportError, Shown, load
from lab_report.series import (
    MONTH_MINUTES,
    OTHERWISE,
    Spent,
    budget,
    charts,
    last_judged,
    looked_at,
    missing,
)
from lab_slos.files import Slo
from lab_slos.files import load as load_slos

ROOT = Path(__file__).parents[3]
SLOS = {slo.name: slo for slo in load_slos(ROOT / "reliability/slos")}
JOURNEYS = ("browse", "place-order", "view-order")

type Json = dict[str, Any]
# What a gauge says, or by how much a counter climbs in 5 s, so many seconds after the break.
type Value = Callable[[float], float]


@dataclass(frozen=True)
class Trouble:
    """What a fault does to the lab."""

    # The share of bad answers for an SLO, while it is on.
    bad: Mapping[str, float]
    gateway_sees: bool = True
    calls: Value = lambda _: 30
    waiting: Value = lambda _: 0
    pool: Value = lambda _: 1


def play(
    folder: Path,
    number: str,
    trouble: Trouble,
    alerts: list[Json] | None = None,
    asked: list[tuple[str, float, float, float]] | None = None,
) -> Shown:
    """An experiment that was judged by just the numbers that its recording has.

    It is played twice. The first time shows when the lab is broken and repaired, so that a
    recording can be made. The second time, the checks are answered out of that. `asked` gets
    what they wanted to know of the burn rates: of which SLO, over how long, from when to when.
    """
    folder.mkdir()
    first: list[Fakes] = []
    Bundle(folder / "first", ROOT).add(number, first.append)
    [lab] = first
    broke, mended = lab.broke_at or 0, lab.mended_at or 0
    bundle = Bundle(folder / "run", ROOT)
    times = [BEGAN + n * READ_EVERY_SECONDS for n in range(400)]
    # The bundle's own have two values each, normal and broken, which is too simple here.
    measured = [*_measured([at - broke for at in times], broke, trouble)]
    names = {one["metric"]["__name__"] for one in measured}
    answers = bundle.measured(
        BEGAN, times[-1], broke, mended, bad=trouble.bad, gateway_sees=trouble.gateway_sees
    )
    series = [*measured, *(one for one in answers if one["metric"]["__name__"] not in names)]
    record(folder / FILE, series)
    counted = Counted(Recording(folder / FILE), SLOS.values())

    def out_of_the_recording(fakes: Fakes) -> None:
        for question in ("slos", "bad_answers", "measure"):
            setattr(fakes, question, getattr(counted, question))

        def burn(slo: str, window: float, start: float, end: float) -> Samples:
            if asked is not None:
                asked.append((slo, window, start, end))
            return counted.burn(slo, window, start, end)

        setattr(fakes, "burn", burn)  # noqa: B010

    bundle.add(number, out_of_the_recording, alerts=alerts or [], series=series)
    run = load(bundle.finish(), bundle.slos, bundle.experiments)
    [shown] = run.shown
    return shown


def _measured(times: list[float], broke: float, trouble: Trouble) -> Iterator[Json]:
    def series(name: str, values: list[float], **labels: str) -> Json:
        read = [[broke + at, f"{value:g}"] for at, value in zip(times, values, strict=True)]
        return {"metric": {"__name__": name, **labels}, "values": read}

    total, calls = 500.0, []
    for at in times:
        total += trouble.calls(at)
        calls.append(total)
    worker, always = {"job": "worker", "pod": "worker-a"}, [1.0 for _ in times]
    yield series("http_client_requests_total", calls, peer="payments-sim", **worker)
    yield series("cnpg_orders_pending_count", [trouble.waiting(at) for at in times])
    for pod in (worker, {"job": "api", "pod": "api-a"}, {"job": "orders", "pod": "orders-a"}):
        used = [trouble.pool(at) for at in times]
        yield series("db_pool_connections", used, state="in_use", **pod)
        yield series("db_pool_connections_max", [8 for _ in times], **pod)
        yield series("up", always, **pod)


def on(at: float) -> bool:
    return 0 < at <= 180


# Payments are away for 3 minutes. The orders of that time are late, and wait. In the first
# 30 s, the worker calls more often than ever later, when the check looks.
OUTAGE = Trouble(
    bad={"process-order-freshness": 1.0},
    calls=lambda at: (60 if at < 30 else 49.6) if on(at) else 30,
    waiting=lambda at: 6 * at if on(at) else max(0, 1080 - 12 * (at - 180)) if at > 0 else 0,
)
SLOWNESS = Trouble(
    bad={"browse-latency": 0.03, "place-order-latency": 1.0, "place-order-availability": 0.02},
    pool=lambda at: 5 if on(at) else 1,
)
CRASHES = Trouble(bad={"browse-availability": 0.0125, "place-order-availability": 0.0125})
GONE = Trouble(bad={f"{name}-availability": 1.0 for name in JOURNEYS}, gateway_sees=False)

UNANSWERED = "RequestsUnanswered"


@pytest.fixture(scope="module")
def folder(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("series")


@pytest.fixture(scope="module")
def e01(folder: Path) -> Shown:
    return play(folder / "e01", "e01", CRASHES)


@pytest.fixture(scope="module")
def e02(folder: Path) -> Shown:
    return play(folder / "e02", "e02", SLOWNESS)


@pytest.fixture(scope="module")
def e03(folder: Path) -> Shown:
    return play(folder / "e03", "e03", OUTAGE, [*rang(FAST, 780, 960), *rang(SLOW, 806, 1040)])


@pytest.fixture(scope="module")
def e13(folder: Path) -> Shown:
    return play(folder / "e13", "e13", GONE, rang(UNANSWERED, 755, 830))


@pytest.fixture(params=["e01", "e02", "e03", "e13"])
def each(request: pytest.FixtureRequest) -> Shown:
    shown: Shown = request.getfixturevalue(request.param)
    return shown


def number_of(shown: Shown) -> str:
    return shown.result.experiment[:3]


def by_id(shown: Shown, slos: Mapping[str, Slo] = SLOS) -> dict[str, Chart]:
    """Without the experiment's name, which every id begins with."""
    drawn = charts(shown, slos)
    assert all(chart.id.startswith(f"{shown.folder.name}-") for chart in drawn)
    return {chart.id.removeprefix(f"{shown.folder.name}-"): chart for chart in drawn}


def result_of(shown: Shown, id: str) -> CheckResult:
    [result] = [check for check in shown.result.checks if check.id == id]
    return result


def limit_of(chart: Chart) -> tuple[float, str]:
    """To ten digits: some limits are a share of another number."""
    assert chart.limit
    return round(chart.limit[0], 10), chart.limit[1]


def judged_in(chart: Chart) -> list[float]:
    assert chart.judged
    return [*chart.judged]


def broke_at(shown: Shown) -> float:
    assert shown.result.timeline.broke
    return shown.result.timeline.broke.timestamp()


def with_result(shown: Shown, **changes: object) -> Shown:
    return replace(shown, result=shown.result.model_copy(update=changes))


def with_timeline(shown: Shown, **changes: object) -> Shown:
    return with_result(shown, timeline=shown.result.timeline.model_copy(update=changes))


def with_value(shown: Shown, id: str, value: float) -> Shown:
    """As if the check had found this number."""
    return with_result(
        shown,
        checks=[
            replace(check, value=value) if check.id == id else check
            for check in shown.result.checks
        ],
    )


def with_recording(shown: Shown, there: Path, change: Callable[[Json], Json | None]) -> Shown:
    """The same experiment with another recording: what `change` makes of each series."""
    there.mkdir()
    (there / "journal.json").write_bytes((shown.folder / "journal.json").read_bytes())
    kept = [
        {"metric": dict(labels), "values": [[at, f"{value:.17g}"] for at, value in samples]}
        for name in NAMES
        for labels, samples in Recording(shown.folder / FILE).matching(name)
    ]
    assert kept
    record(there / FILE, [changed for each in kept if (changed := change(each))])
    return replace(shown, folder=there)


def with_journal(shown: Shown, there: Path, change: Callable[[Json], object]) -> Shown:
    """The same experiment with another journal: `change` has it in its hands."""
    changed = with_recording(shown, there, lambda one: one)
    file = there / "journal.json"
    journal = json.loads(file.read_bytes())
    change(journal)
    file.write_text(json.dumps(journal))
    return changed


# Every series that somebody asks for.
NAMES = (
    "served_total",
    "in_time_total",
    "traefik_router_requests_total",
    "cnpg_orders_due_total",
    "cnpg_orders_late_total",
    "cnpg_orders_pending_count",
    "http_client_requests_total",
    "db_pool_connections",
    "db_pool_connections_max",
    "up",
)


# A chart and its check.


def test_the_highest_value_drawn_is_the_number_in_the_result(each: Shown) -> None:
    drawn, compared = by_id(each), 0
    for check in each.result.checks:
        # That one's number is a time.
        if check.id not in drawn or check.id == "backlog-drains":
            continue
        chart = drawn[check.id]
        peak, limit = highest(chart), chart.limit
        assert peak
        assert limit
        assert check.value == pytest.approx(peak[1], rel=1e-9)
        assert not chart.note
        # And it lies on the side of the limit that the verdict says.
        assert (peak[1] < limit[0]) == check.holds
        # At the very moment that the check names, unless it was the same all the time.
        if " s into the fault" in check.measured:
            assert f"{peak[0]:.0f} s into the fault" in check.measured
        compared += 1
    # E13 has no check with numbers over time.
    assert compared == {"e01": 2, "e02": 4, "e03": 4, "e13": 0}[number_of(each)]


def test_a_check_and_its_chart_look_at_the_same_stretch(folder: Path) -> None:
    asked: list[tuple[str, float, float, float]] = []
    shown = play(folder / "looks", "e02", SLOWNESS, asked=asked)
    # Over 2 minutes, only the checks of the file ask.
    looked = {slo: [start, end] for slo, window, start, end in asked if window == 120}
    assert looked
    for id, slo in {
        "browse-latency": "browse-latency",
        "orders-accepted": "place-order-availability",
    }.items():
        stretch = [at - broke_at(shown) for at in looked[slo]]
        assert judged_in(by_id(shown)[id]) == pytest.approx(stretch, abs=0.01)


def test_whatever_failed_comes_first(e02: Shown, e03: Shown) -> None:
    assert {check.id for check in e02.result.checks if not check.holds} == {"browse-latency"}
    assert [*by_id(e02)] == [
        "browse-latency",
        "browse-availability",
        "orders-accepted",
        "pool-headroom",
        "slo-place-order-latency",
    ]
    assert {check.id for check in e03.result.checks if not check.holds} == {"breaker-limits-calls"}
    assert [*by_id(e03)] == [
        "breaker-limits-calls",
        "browse-unaffected",
        "orders-accepted",
        "db-connections",
        "backlog-drains",
        "slo-process-order-freshness",
    ]


def test_a_limit_that_is_a_share_of_before_is_drawn_as_a_number(e03: Shown) -> None:
    chart = by_id(e03)["breaker-limits-calls"]
    assert limit_of(chart) == (0.6, "below 0.6")
    # From 30 s on, and a rate looks back over 30 s more. Before that, it was worse.
    assert judged_in(chart) == pytest.approx([60, 180], abs=5)
    before = [value or 0 for at, value in chart.lines[0].points if 0 < at < 60]
    assert max(before) > (highest(chart) or (0, 99))[1]


def test_an_average_says_so_and_nothing_else_does(e02: Shown, e03: Shown) -> None:
    drawn = by_id(e03)
    assert drawn["breaker-limits-calls"].unit == "a second, on average over the 30 s before"
    units = [drawn[id].unit for id in ("db-connections", "backlog-drains")]
    assert units == ["", ""]
    assert by_id(e02)["pool-headroom"].unit == "%"


def test_the_last_value_that_was_judged_is_told_with_its_time(e03: Shown, folder: Path) -> None:
    calls = by_id(e03)["breaker-limits-calls"]
    at, value = last_judged(calls) or (0, 0)
    # After the repair come other numbers, which nobody held against the limit.
    assert 175 <= at <= 180
    assert value == pytest.approx(9.92)
    assert (calls.limit or (0, ""))[0] == pytest.approx(0.6)
    # A backlog that shrinks, and that is still there when its time is up.
    slow = replace(OUTAGE, waiting=lambda at: 0 if at <= 0 else max(0, 900 - 2 * at))
    chart = by_id(play(folder / "slow", "e03", slow))["backlog-drains"]
    at, value = last_judged(chart) or (0, 0)
    assert 385 <= at <= 390
    assert value == 900 - 2 * at
    assert value < (highest(chart) or (0, 0))[1]


def test_nothing_judged_has_no_last_value(e03: Shown) -> None:
    chart = by_id(e03)["db-connections"]
    unread = [replace(line, points=[(at, None) for at, _ in line.points]) for line in chart.lines]
    assert last_judged(replace(chart, lines=unread)) is None


def test_a_share_is_drawn_as_the_percentage_that_the_check_says(e02: Shown) -> None:
    chart = by_id(e02)["pool-headroom"]
    assert limit_of(chart) == (90, "below 90%")
    assert (highest(chart) or (0, 0))[1] == 62.5
    assert chart.unit == "%"


def test_a_backlog_that_drained_has_the_moment_at_which_it_had(e03: Shown) -> None:
    chart, result = by_id(e03)["backlog-drains"], result_of(e03, "backlog-drains")
    assert result.holds
    [back] = [mark.at for mark in chart.marks if mark.label == "back to normal"]
    assert e03.result.timeline.repaired
    repaired = e03.result.timeline.repaired.timestamp() - broke_at(e03)
    assert back == pytest.approx(repaired + (result.value or 0))
    # 1,080 orders at 12 a second.
    assert 265 < back < 280
    assert chart.limit == (1, "1 or less")
    assert (highest(chart) or (0, 9))[1] <= 1


def test_a_backlog_that_stays_is_over_its_limit_when_the_time_is_up(folder: Path) -> None:
    stays = replace(OUTAGE, waiting=lambda at: 0 if at <= 0 else 61)
    shown = play(folder / "stays", "e03", stays)
    result = result_of(shown, "backlog-drains")
    assert (result.holds, result.value) == (False, None)
    chart = by_id(shown)["backlog-drains"]
    # It has 3 minutes from the repair, which came after 3 minutes.
    assert judged_in(chart) == pytest.approx([360, 390], abs=5)
    assert (highest(chart) or (0, 0))[1] == 61
    assert "back to normal" not in {mark.label for mark in chart.marks}
    assert chart.span[1] >= judged_in(chart)[1]


# A definition that was changed after the run.


@pytest.mark.parametrize("id", ["browse-latency", "pool-headroom"])
def test_a_chart_that_cannot_agree_with_its_check_says_so(e02: Shown, id: str) -> None:
    then = with_value(e02, id, 100)
    notes = {name: chart.note for name, chart in by_id(then).items() if chart.note}
    assert [*notes] == [id]
    assert "and the check found 100. Either it is counted in another way today" in notes[id]
    assert notes[id] in svg(by_id(then)[id])
    # The words of today would be wrong next to it, and those of the others are right.
    assert e02.looked_at[id] != OTHERWISE
    assert looked_at(then, SLOS) == {**e02.looked_at, id: OTHERWISE}


def test_what_is_counted_as_it_was_then_keeps_its_words(each: Shown) -> None:
    assert each.looked_at
    assert looked_at(each, SLOS) == each.looked_at


def test_an_slo_with_another_promise_than_at_the_time_says_so(e01: Shown) -> None:
    stricter = replace(SLOS["browse-availability"], target_percent=99.7)
    slos = SLOS | {stricter.name: stricter}
    assert by_id(e01, slos)["browse-burn"].note
    assert not by_id(e01, slos)["order-burn"].note
    assert looked_at(e01, slos)["browse-burn"] == OTHERWISE


def test_without_a_recording_nobody_says_that_anything_was_changed(
    e02: Shown, tmp_path: Path
) -> None:
    then = with_value(replace(e02, folder=tmp_path), "browse-latency", 100)
    assert looked_at(then, SLOS) == e02.looked_at


# What suffered without a check.


def test_an_slo_without_a_check_has_a_chart_if_it_burned(each: Shown) -> None:
    suffered = {
        "e01": set[str](),
        "e02": {"slo-place-order-latency"},
        "e03": {"slo-process-order-freshness"},
        "e13": {f"slo-{name}-availability" for name in JOURNEYS},
    }
    assert {id for id in by_id(each) if id.startswith("slo-")} == suffered[number_of(each)]


def test_a_title_says_what_was_promised_and_how_much_of_it(e02: Shown, e03: Shown) -> None:
    # Of a check, and of an SLO that has none.
    assert "250 ms" in by_id(e02)["browse-latency"].title
    assert "30 s" in by_id(e03)["slo-process-order-freshness"].title


def test_it_is_drawn_as_the_recovery_was_judged(e02: Shown) -> None:
    chart = by_id(e02)["slo-place-order-latency"]
    assert chart.limit == (1, "allowed: 1")
    assert "over 30 s" in chart.unit
    [recovered] = [mark.at for mark in chart.marks if mark.label == "users recovered"]
    [users, *_] = chart.lines
    known = [(at, value) for at, value in users.points if value is not None]
    assert max(value for at, value in known if at >= recovered) < 1
    assert max(value for at, value in known if at < recovered) >= 1


def test_without_a_recovery_every_slo_that_burned_shows_it(e02: Shown) -> None:
    drawn = by_id(with_timeline(e02, recovered=None))
    # These have a check over 2 minutes, which doesn't say why nobody recovered.
    assert {"slo-browse-latency", "slo-place-order-availability"} < {*drawn}
    assert "users recovered" not in {m.label for chart in drawn.values() for m in chart.marks}


@pytest.mark.parametrize(
    ("took", "limit"),
    [
        ({FAST: None, SLOW: 90}, 14.4),
        ({FAST: 60, SLOW: None}, 6),
        ({FAST: 121, SLOW: 181}, 6),
        ({}, 6),
    ],
)
def test_an_alert_that_should_have_rung_shows_how_fast_it_burned(
    e03: Shown, took: dict[str, float | None], limit: float
) -> None:
    checks = [
        replace(check, holds=False) if check.id == "alerts-fired" else check
        for check in e03.result.checks
    ]
    numbers = e03.result.numbers.model_copy(update={"seconds_to_alert": took})
    silent = with_result(e03, checks=checks, numbers=numbers)
    chart = by_id(silent)["slo-process-order-freshness"]
    assert chart.limit == (limit, f"above {limit:g}, it should ring")
    assert "over 2 min" in chart.unit


def test_the_lowest_limit_counts_whichever_alert_comes_first(e03: Shown, tmp_path: Path) -> None:
    def turn_around(journal: Json) -> None:
        for step in journal["experiment"]["method"]:
            step["provider"]["arguments"].get("expected", []).reverse()

    numbers = e03.result.numbers.model_copy(update={"seconds_to_alert": {}})
    fired = replace(result_of(e03, "alerts-fired"), holds=False)
    silent = with_result(
        with_journal(e03, tmp_path / "e03", turn_around), checks=[fired], numbers=numbers
    )
    assert limit_of(by_id(silent)["slo-process-order-freshness"])[0] == 6


def test_an_optional_alert_that_stays_silent_is_no_miss(e02: Shown) -> None:
    fired = replace(result_of(e02, "alerts-fired"), holds=False)
    drawn = by_id(with_result(e02, checks=[fired]))
    assert "slo-view-order-latency" not in drawn
    assert (drawn["slo-place-order-latency"].limit or (0, ""))[0] == 6


def test_an_experiment_that_was_stopped_shows_what_for(e01: Shown, tmp_path: Path) -> None:
    def stop(journal: Json) -> None:
        said = "browse-availability burned at 60.1 over the last 30s, above 50"
        journal["safeguards"] = {"run": {"output": {"reading": 60.1, "said": said}}}

    stopped = with_result(with_journal(e01, tmp_path / "e01", stop), checks=[])
    drawn = by_id(stopped)
    chart = drawn["slo-browse-availability"]
    assert chart.limit == (50, "at 50, it is stopped")
    assert "over 30 s" in chart.unit
    assert judged_in(chart) == pytest.approx([30, 180], abs=5)
    # Orders suffered as well, and nothing was stopped for them.
    assert {id: c.limit and c.limit[0] for id, c in drawn.items()} == {
        "slo-browse-availability": 50,
        "slo-place-order-availability": 1,
    }


# The two sides, the holes, and the marks.


def test_the_gateway_sees_nothing_while_it_is_gone(e13: Shown) -> None:
    chart = by_id(e13)["slo-browse-availability"]
    users, gateway = chart.lines
    assert (users.name, gateway.name) == ("users", "gateway")
    during = [at for at, _ in users.points if 35 <= at <= 60]
    assert len(during) >= 5
    # Its burn rate isn't 0 then. It has none.
    assert {dict(gateway.points)[at] for at in during} == {None}
    assert all(dict(users.points)[at] == pytest.approx(200) for at in during)
    assert {value for _, value in gateway.points} == {None, 0}


def test_orders_are_drawn_by_the_time_at_which_they_were_placed(e03: Shown) -> None:
    chart = by_id(e03)["slo-process-order-freshness"]
    assert [line.name for line in chart.lines] == ["database"]
    late = [at for at, burn in chart.lines[0].points if burn and burn > 1]
    # By the time at which they were judged, it would begin 40 s after the break.
    assert min(late) <= 10
    assert max(late) < 180 + 30 + 10
    assert "by the time the orders were placed" in chart.unit


def without_readings(shown: Shown, start: float, end: float) -> Callable[[Json], Json | None]:
    """So many seconds after the break."""

    def cut(series: Json) -> Json | None:
        values = [v for v in series["values"] if not start < v[0] - broke_at(shown) < end]
        return series | {"values": values} if values else None

    return cut


def test_a_line_has_a_place_for_every_5_seconds(each: Shown) -> None:
    for chart in charts(each, SLOS):
        for line in chart.lines:
            times = [at for at, _ in line.points]
            assert {round(after - at, 6) for at, after in pairwise(times)} == {5}
            assert times[0] - chart.span[0] < 5
            assert chart.span[1] - times[-1] < 5


def test_what_was_not_read_is_a_hole_in_the_line(e03: Shown, tmp_path: Path) -> None:
    drawn = by_id(with_recording(e03, tmp_path / "e03", without_readings(e03, 100, 160)))
    for id in ("breaker-limits-calls", "db-connections", "browse-unaffected"):
        unknown = [at for at, value in drawn[id].lines[0].points if value is None]
        # Up to 6 s old, a reading still counts. And a rate needs some of them.
        assert min(unknown) == pytest.approx(105, abs=6), id
        assert 150 < max(unknown) < 195, id


def test_all_charts_of_an_experiment_have_one_time_axis(each: Shown) -> None:
    [span] = {chart.span for chart in charts(each, SLOS)}
    assert span[0] == -60
    timeline = each.result.timeline
    ends = [*(ring.ended for ring in timeline.alerts or []), timeline.recovered]
    assert all(span[1] >= end.timestamp() - broke_at(each) for end in ends if end)
    # The recording goes on for much longer, and nothing happens there.
    assert span[1] < 600


def test_an_alert_that_never_ended_is_drawn_up_to_the_end(folder: Path) -> None:
    shown = play(folder / "rings", "e03", OUTAGE, rang(FAST, 780, None))
    last = Recording(shown.folder / FILE).last - broke_at(shown)
    assert {chart.span[1] for chart in charts(shown, SLOS)} == {last}


def test_a_recording_that_ends_early_ends_the_axis(e03: Shown, tmp_path: Path) -> None:
    def up_to(seconds: float) -> Callable[[Json], Json | None]:
        end = broke_at(e03) + seconds

        def cut(series: Json) -> Json | None:
            values = [value for value in series["values"] if value[0] <= end]
            return series | {"values": values} if values else None

        return cut

    drawn = charts(with_recording(e03, tmp_path / "short", up_to(100)), SLOS)
    [end] = {chart.span[1] for chart in drawn}
    assert end == pytest.approx(100, abs=5)
    with pytest.raises(ReportError, match="ends before anything was broken"):
        charts(with_recording(e03, tmp_path / "shorter", up_to(-1)), SLOS)


def test_a_recording_that_begins_late_shows_nothing(e03: Shown, tmp_path: Path) -> None:
    def since_the_repair(series: Json) -> Json:
        return series | {"values": [v for v in series["values"] if v[0] > broke_at(e03) + 180]}

    with pytest.raises(ReportError, match="begins only after everything was broken"):
        charts(with_recording(e03, tmp_path / "late", since_the_repair), SLOS)


def test_an_alert_is_drawn_where_it_belongs(e03: Shown, e13: Shown) -> None:
    def labels(chart: Chart) -> list[str]:
        return [mark.label for mark in chart.marks]

    drawn = by_id(e03)
    assert labels(drawn["slo-process-order-freshness"]) == [
        "broken",
        "fault seen",
        "fast alert",
        "slow alert",
        "repaired",
        "users recovered",
    ]
    assert "fast alert" not in labels(drawn["browse-unaffected"])
    # This one is about no SLO, so it is about all of them.
    for chart in by_id(e13).values():
        assert f"{UNANSWERED} alert" in labels(chart)


def test_what_nobody_knows_has_no_mark(e03: Shown) -> None:
    unknown = with_timeline(e03, took_effect=None, repaired=None, recovered=None, alerts=None)
    drawn = charts(unknown, SLOS)
    assert drawn
    for chart in drawn:
        assert [(mark.label, mark.at) for mark in chart.marks] == [("broken", 0)]
        assert chart.fault is None


def test_nothing_broken_is_nothing_to_draw(folder: Path) -> None:
    def never_clean(fakes: Fakes) -> None:
        fakes.trouble["was_clean"] = refuse("an alert is on")

    (folder / "skipped").mkdir()
    bundle = Bundle(folder / "skipped/run", ROOT)
    bundle.add("e03", never_clean)
    [shown] = load(bundle.finish(), bundle.slos, bundle.experiments).shown
    assert shown.result.verdict == "skipped"
    assert charts(shown, SLOS) == []
    assert budget(shown, SLOS) == []
    assert looked_at(shown, SLOS) == shown.looked_at


# What is missing.


def test_nothing_is_missing_of_a_whole_recording(each: Shown) -> None:
    assert missing(each, SLOS) == []


def test_the_last_orders_are_not_missed_before_they_can_be_judged(
    e02: Shown, tmp_path: Path
) -> None:
    # Users have recovered, and were fine for 30 s more. That is all that anybody looked at.
    assert e02.result.timeline.recovered
    enough = e02.result.timeline.recovered.timestamp() - broke_at(e02) + 32
    cut = with_recording(e02, tmp_path / "e02", without_readings(e02, enough, 9999))
    assert missing(cut, SLOS) == []


@pytest.mark.parametrize("end", [10, 60, 130, 185])
def test_a_recording_that_ends_too_early_is_said(e02: Shown, tmp_path: Path, end: int) -> None:
    short = with_recording(e02, tmp_path / "e02", without_readings(e02, end, 9999))
    first, *_ = missing(short, SLOS)
    assert "The recording ends at +" in first
    assert "the experiment went on until +" in first
    # The rest is drawn, and no budget rests on half of the readings.
    assert charts(short, SLOS)
    known = {one.slo: one.counted for one in budget(short, SLOS)}
    assert {*known.values()} == {None}


@pytest.mark.parametrize(
    ("gone", "named", "spared"),
    [
        ("_total", "browse-availability", ""),
        ("served_total", "place-order-availability", "place-order-latency"),
        ("cnpg", "process-order-freshness", "browse"),
    ],
)
def test_what_was_not_read_at_all_is_named(
    e03: Shown, tmp_path: Path, gone: str, named: str, spared: str
) -> None:
    def without(series: Json) -> Json | None:
        return None if gone in series["metric"]["__name__"] else series

    said = missing(with_recording(e03, tmp_path / "e03", without), SLOS)
    [holes] = [sentence for sentence in said if sentence.startswith("Nothing was read from 0:00")]
    assert named in holes
    assert not spared or spared not in holes


def test_a_recording_without_the_gateway_says_so(e02: Shown, tmp_path: Path) -> None:
    def without(series: Json) -> Json | None:
        return None if "traefik" in series["metric"]["__name__"] else series

    blind = with_recording(e02, tmp_path / "e02", without)
    assert missing(blind, SLOS) == [
        "The recording has nothing of what the gateway counted, only the users' side."
    ]
    assert [line.name for line in by_id(blind)["browse-latency"].lines] == ["users"]


def test_a_hole_where_the_check_looked_is_no_change_of_what_it_counts(
    e02: Shown, tmp_path: Path
) -> None:
    holed = with_recording(e02, tmp_path / "e02", without_readings(e02, 110, 200))
    # The highest value was in the hole.
    then = with_value(with_value(holed, "browse-latency", 3.5), "pool-headroom", 70)
    drawn = by_id(then)
    assert "Readings are missing from +1:5" in drawn["browse-latency"].note
    assert "The check found 3.5." in drawn["browse-latency"].note
    assert "Readings are missing from +1:5" in drawn["pool-headroom"].note
    assert looked_at(then, SLOS) == e02.looked_at
    said = " ".join(missing(then, SLOS))
    assert "Nothing was read from +1:5" in said
    assert "browse-latency" in said
    assert "pool-headroom" in said


def test_a_counter_that_was_no_number_once_is_not_known_from_then_on(
    e02: Shown, tmp_path: Path
) -> None:
    def odd(series: Json) -> Json:
        values = [
            [at, "NaN" if 48 < at - broke_at(e02) < 53 else value] for at, value in series["values"]
        ]
        return series | {"values": values}

    then = with_recording(e02, tmp_path / "e02", odd)
    [said, *_] = missing(then, SLOS)
    assert "Nothing was read from +0:4" in said
    # The table of orders only grows, so there, the next number says it all.
    counters = {*SLOS} - {"process-order-freshness"}
    assert {name for name in SLOS if name in said} == counters
    for one in budget(then, SLOS):
        assert (one.counted is None) == (one.slo in counters)
        assert one.peak_burn is None or math.isfinite(one.peak_burn)


def test_a_recording_that_was_read_too_seldom_is_one_long_story(e02: Shown, tmp_path: Path) -> None:
    def every_fourth(series: Json) -> Json:
        return series | {"values": series["values"][::4]}

    [said, *_] = missing(with_recording(e02, tmp_path / "e02", every_fourth), SLOS)
    assert " times between +0:0" in said
    assert len(said) < 300


def test_an_slo_that_there_is_no_more_is_said(e02: Shown) -> None:
    left = {name: slo for name, slo in SLOS.items() if name != "browse-latency"}
    assert "browse-latency" not in by_id(e02, left)
    assert missing(e02, left) == [
        "There is no SLO called browse-latency any more. So browse-latency has no chart, and "
        "only its result says what it found."
    ]
    assert "browse-latency" not in {one.slo for one in budget(e02, left)}


@pytest.mark.parametrize("moment", ["0001-01-01T00:00:00Z", "2026-09-22T08:00:00Z"])
def test_a_break_that_the_recording_does_not_have_is_said_at_once(e03: Shown, moment: str) -> None:
    lost = with_timeline(e03, broke=datetime.fromisoformat(moment))
    with pytest.raises(ReportError, match=r"begins only after|ends before"):
        charts(lost, SLOS)
    assert missing(lost, SLOS) == []
    assert looked_at(lost, SLOS) == e03.looked_at


@pytest.mark.parametrize("field", ["repaired", "recovered"])
def test_a_moment_that_the_recording_does_not_have_ends_nothing(e02: Shown, field: str) -> None:
    late = with_timeline(e02, **{field: datetime.fromisoformat("9999-12-31T00:00:00Z")})
    end = Recording(e02.folder / FILE).last - broke_at(e02)
    assert all(chart.span[1] <= end for chart in charts(late, SLOS))
    assert "The recording ends at" in missing(late, SLOS)[0]
    known = {one.counted for one in budget(late, SLOS)}
    assert (known == {None}) == (field == "recovered")


def test_nothing_is_repaired_before_it_is_broken(e02: Shown) -> None:
    before = datetime.fromtimestamp(broke_at(e02) - 10, UTC)
    for chart in charts(with_timeline(e02, repaired=before, recovered=before), SLOS):
        assert chart.fault is None
        assert not {"repaired", "users recovered"} & {mark.label for mark in chart.marks}


def test_a_limit_that_nobody_can_read_is_no_limit(e03: Shown) -> None:
    checks = [
        replace(check, limit="below 10% of 1.2.3 a second before the fault")
        if check.id == "breaker-limits-calls"
        else check
        for check in e03.result.checks
    ]
    assert by_id(with_result(e03, checks=checks))["breaker-limits-calls"].limit is None


@pytest.mark.parametrize("key", ["slo", "burn_above", "lasting"])
@pytest.mark.parametrize("value", [None, "10", -5, 0, 1e300, [], True])
def test_an_abort_that_nobody_can_read_stopped_nothing(
    e01: Shown, tmp_path: Path, key: str, value: object
) -> None:
    def stop(journal: Json) -> None:
        said = "browse-availability burned at 60.1 over the last 30s, above 50"
        journal["safeguards"] = {"run": {"output": {"reading": 60.1, "said": said}}}
        [aborts] = journal["experiment"]["controls"]
        aborts["provider"]["arguments"]["probes"][0]["provider"]["arguments"][key] = value

    stopped = with_journal(e01, tmp_path / "e01", stop)
    assert all("stopped" not in limit_of(chart)[1] for chart in by_id(stopped).values())


@pytest.fixture
def in_utc() -> Iterator[None]:
    """A machine on which a time without a zone looks right."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TZ", "UTC")
        time.tzset()
        yield
    time.tzset()


def test_a_time_without_a_zone_is_not_taken_for_one_of_here(
    e03: Shown, tmp_path: Path, in_utc: None
) -> None:
    def repair_began(zone: str) -> Shown:
        at = datetime.fromtimestamp(broke_at(e03) + 100, UTC).replace(tzinfo=None)

        def change(journal: Json) -> None:
            for step in journal["run"]:
                if step["activity"]["kind"] == "repair":
                    step["start"] = f"{at.isoformat()}{zone}"

        return with_journal(e03, tmp_path / (zone or "none"), change)

    assert judged_in(by_id(repair_began("+00:00"))["db-connections"])[1] == pytest.approx(100)
    assert judged_in(by_id(repair_began(""))["db-connections"])[1] == pytest.approx(180, abs=5)


@pytest.mark.parametrize("journal", ["", "{", "[]", '{"experiment": {"method": [7, {}]}}', "null"])
def test_without_a_journal_there_is_still_what_suffered(
    e03: Shown, tmp_path: Path, journal: str
) -> None:
    broken = with_recording(e03, tmp_path / "e03", lambda one: one)
    (broken.folder / "journal.json").write_text(journal)
    assert [*by_id(broken)] == ["slo-process-order-freshness"]


def test_a_measure_that_there_is_no_more_has_no_chart(e03: Shown, tmp_path: Path) -> None:
    def rename(journal: Json) -> None:
        for step in journal["experiment"]["method"]:
            match step["provider"]["arguments"]:
                case {"check": {"measure": "payments-calls"} as check}:
                    check["measure"] = "calls-of-then"

    renamed = with_journal(e03, tmp_path / "e03", rename)
    assert [*by_id(renamed)] == [id for id in by_id(e03) if id != "breaker-limits-calls"]
    assert missing(renamed, SLOS) == [
        "Nothing that is measured is called calls-of-then any more. So breaker-limits-calls has "
        "no chart, and only its result says what it found."
    ]


def test_a_check_that_the_journal_has_twice_is_drawn_once(e03: Shown, tmp_path: Path) -> None:
    def twice(journal: Json) -> None:
        journal["experiment"]["method"] *= 2

    drawn = charts(with_journal(e03, tmp_path / "e03", twice), SLOS)
    assert len(drawn) == len({chart.id for chart in drawn}) == len(by_id(e03))


def test_a_missing_recording_is_said_and_not_drawn(e03: Shown, tmp_path: Path) -> None:
    lost = replace(e03, folder=tmp_path)
    for ask in (charts, budget):
        with pytest.raises(ReportError, match=f"^{FILE} is missing"):
            ask(lost, SLOS)
    # It is said once, by those two.
    assert missing(lost, SLOS) == []


def test_a_damaged_reading_is_said_and_not_drawn(e03: Shown, tmp_path: Path) -> None:
    def odd(series: Json) -> Json:
        return series | {"values": [*series["values"][:-1], [series["values"][-1][0], "+Inf"]]}

    damaged = with_recording(e03, tmp_path / "e03", odd)
    for ask in (charts, budget):
        with pytest.raises(ReportError, match="isn't what Prometheus writes"):
            ask(damaged, SLOS)
    assert missing(damaged, SLOS) == []
    assert looked_at(damaged, SLOS) == e03.looked_at


def test_the_same_evidence_gives_the_same_drawings(each: Shown) -> None:
    first, second = ([svg(chart) for chart in charts(each, SLOS)] for _ in range(2))
    assert first
    assert first == second


# The budget.


def spent(shown: Shown, slo: str) -> Spent:
    [found] = [one for one in budget(shown, SLOS) if one.slo == slo]
    return found


def test_the_budget_has_every_slo_and_its_sums_can_be_checked(each: Shown) -> None:
    found = budget(each, SLOS)
    assert [one.slo for one in found] == sorted(SLOS)
    for one in found:
        assert one.recovered
        assert one.counted
        assert one.bad is not None
        allowed = (100 - SLOS[one.slo].target_percent) / 100
        assert one.burn is not None
        assert one.burn == pytest.approx(one.bad / one.counted / allowed)
        assert one.share == pytest.approx(one.burn * one.minutes / MONTH_MINUTES)
        assert (one.peak_at is None) == (one.peak_burn == 0)


def test_every_late_order_is_in_the_budget(e03: Shown) -> None:
    late = spent(e03, "process-order-freshness")
    # 30 orders every 5 s, all of them late for 3 minutes.
    assert late.bad == pytest.approx(30 * 180 / 5, abs=30)
    assert late.by == "the database"
    assert late.counted == pytest.approx(late.minutes * 60 / 5 * 30, abs=60)


def test_a_gateway_that_is_gone_is_counted_by_the_users(e13: Shown) -> None:
    browse = spent(e13, "browse-availability")
    assert browse.by == "the users"
    # 160 answers every 5 s, and all of them bad for a minute.
    assert browse.bad == pytest.approx(160 * 60 / 5, abs=160)
    # Of a month's 43,200 minutes, 216 may be bad.
    assert browse.share == pytest.approx(1 / 216, rel=0.15)


def test_what_only_the_gateway_saw_is_counted_by_the_gateway(e01: Shown, tmp_path: Path) -> None:
    def fine_for_the_users(series: Json) -> Json:
        if series["metric"].get("condition") != "zero":
            return series
        return series | {"values": [[at, "0"] for at, _ in series["values"]]}

    browse = spent(with_recording(e01, tmp_path / "e01", fine_for_the_users), "browse-availability")
    assert browse.by == "the gateway"
    assert browse.bad


def test_the_highest_burn_rate_is_the_one_of_the_check(e01: Shown, e02: Shown) -> None:
    for shown in (e01, e02):
        peaks = shown.result.numbers.peak_burn
        assert peaks
        for slo, peak in peaks.items():
            assert spent(shown, slo).peak_burn == pytest.approx(peak)


def test_without_a_recovery_the_budget_goes_up_to_the_end(e13: Shown) -> None:
    end = Recording(e13.folder / FILE).last - broke_at(e13)
    for one in budget(with_timeline(e13, recovered=None), SLOS):
        assert not one.recovered
        assert one.counted
        # Whether an order was late is known 40 s after it was placed.
        late = 40 if one.slo == "process-order-freshness" else 0
        assert one.minutes == pytest.approx((end - late) / 60)


def test_a_hole_in_the_middle_takes_nothing_from_the_budget(e02: Shown, tmp_path: Path) -> None:
    holed = with_recording(e02, tmp_path / "e02", without_readings(e02, 60, 150))
    whole = {one.slo: (one.bad, one.counted, one.share) for one in budget(e02, SLOS)}
    assert {one.slo: (one.bad, one.counted, one.share) for one in budget(holed, SLOS)} == whole
    # But it can hide a peak, unless the run has found that itself.
    for one in budget(holed, SLOS):
        if one.slo in e02.result.numbers.peak_burn:
            assert one.peak_burn == e02.result.numbers.peak_burn[one.slo]
        elif one.slo.startswith("view-order"):
            assert one.peak_burn is None
        assert not one.disputed


def test_a_budget_needs_a_reading_from_just_before_the_break(e02: Shown, tmp_path: Path) -> None:
    holed = with_recording(e02, tmp_path / "e02", without_readings(e02, -100, 3))
    unknown = {one.slo for one in budget(holed, SLOS) if one.counted is None}
    # Orders are judged 40 s after they were placed, and by then, it was read again.
    assert unknown == {*SLOS} - {"process-order-freshness"}
    near = with_recording(e02, tmp_path / "near", without_readings(e02, -4, 1))
    assert None not in {one.counted for one in budget(near, SLOS)}
    # And if it wasn't read just at the recovery, the reading after it has to do.
    end = spent(e02, "browse-latency").minutes * 60
    later = with_recording(e02, tmp_path / "later", without_readings(e02, end - 9, end + 1))
    assert None not in {one.counted for one in budget(later, SLOS)}


def test_a_promise_that_was_changed_since_the_run_is_said(e01: Shown) -> None:
    stricter = replace(SLOS["browse-availability"], target_percent=99.7)
    then = {one.slo: one for one in budget(e01, SLOS)}
    now = {one.slo: one for one in budget(e01, SLOS | {stricter.name: stricter})}
    assert [name for name, one in now.items() if one.disputed] == ["browse-availability"]
    assert not any(one.disputed for one in then.values())
    # The run's own number stays. The others are by today's promise.
    assert now[stricter.name].peak_burn == then[stricter.name].peak_burn
    assert (now[stricter.name].share or 0) > (then[stricter.name].share or 0)


def test_what_nobody_counted_is_not_a_budget_that_was_kept(e03: Shown, tmp_path: Path) -> None:
    def without_k6(series: Json) -> Json | None:
        return None if series["metric"].get("job") == "k6" else series

    blind = with_recording(e03, tmp_path / "e03", without_k6)
    browse = spent(blind, "browse-availability")
    assert (browse.bad, browse.counted, browse.by, browse.burn, browse.share) == (None,) * 5
    # The run has found this one itself, when it could still ask.
    assert (browse.peak_burn, browse.peak_at) == (0, None)
    view = spent(blind, "view-order-availability")
    assert (view.peak_burn, view.peak_at) == (None, None)
    assert spent(blind, "process-order-freshness").bad
