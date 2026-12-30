"""The sentences that say what went wrong, without a check's id and without a burn rate."""

import math
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from lab_gameday.outcome import CheckResult
from lab_report import promises
from lab_report.charts import Chart, Line
from lab_report.fakes import Bundle, too_many_calls
from lab_report.run import Run, Shown, load
from lab_report.series import OTHERWISE, Spent
from lab_report.told import Told, felt, tell
from lab_slos.files import Slo
from lab_slos.files import load as load_slos

ROOT = Path(__file__).parents[3]
SLOS = {slo.name: slo for slo in load_slos(ROOT / "reliability/slos")}


@pytest.fixture(scope="module")
def run(tmp_path_factory: pytest.TempPathFactory) -> Run:
    bundle = Bundle(tmp_path_factory.mktemp("runs") / "a-run", ROOT)
    bundle.add("e03", too_many_calls)
    bundle.add("e02")
    return load(bundle.finish(), bundle.slos, bundle.experiments)


def a_chart(*points: tuple[float, float], limit: float, judged: tuple[float, float]) -> Chart:
    return Chart(
        id="x",
        title="",
        unit="",
        lines=[Line("x", points)],
        limit=(limit, "whatever"),
        fault=(0, 180),
        marks=[],
        span=(-60, 420),
        judged=judged,
    )


def check(id: str, holds: bool | None, limit: str, measured: str, value: float | None) -> Any:
    return CheckResult(id, holds, limit, measured, value)


def test_a_limit_that_somebody_would_have_to_work_out(run: Run) -> None:
    calls = check("breaker-limits-calls", False, "below 10% of 5.999 a second", "9.88 a second", 9)
    chart = a_chart((60, 9.88), limit=0.5999, judged=(60, 180))
    told = tell(run.shown[0], calls, chart, SLOS)
    assert told.limit_is == "0.6 a second"
    assert told.sentence == (
        "The number of calls that the workers make to payments-sim each second, answered or not: "
        "9.88 a second. The limit: below 10% of 5.999 a second, which is 0.6 a second."
    )
    assert told.short == (
        "the number of calls that the workers make to payments-sim each second (9.88 a second; "
        "the limit: 0.6 a second)"
    )
    # Nobody can say it without the chart, and nothing is made up.
    assert tell(run.shown[0], calls, None, SLOS).limit_is == ""


NOT_BACK = check(
    "backlog-drains", False, "back within 180 s, to 1 or less", "not in the 213 s", None
)


def test_how_much_was_left_when_nobody_looked_any_more(run: Run) -> None:
    chart = a_chart((365, 64), (388, 63), (400, 40), limit=1, judged=(360, 390))
    told = tell(run.shown[0], NOT_BACK, chart, SLOS)
    assert told.measured_is == "still 63, 3 min 28 s after the repair"
    assert told.sentence == (
        "The number of orders placed and not completed yet: not back to normal in the 213 s, and "
        "still 63, 3 min 28 s after the repair. The limit: back within 180 s, to 1 or less."
    )
    assert "(still 63, 3 min 28 s after the repair; the limit: back within" in told.short
    # The numbers of a file that contradicts itself aren't put together.
    doubted = replace(run.shown[0], contradictions=["It can't be."])
    assert tell(doubted, NOT_BACK, chart, SLOS).measured_is == ""
    assert tell(run.shown[0], NOT_BACK, None, SLOS).measured_is == ""
    back = replace(NOT_BACK, holds=True, value=43.0, measured="after 43 s")
    assert tell(run.shown[0], back, chart, SLOS).measured_is == ""


def test_a_last_reading_that_is_no_number(run: Run) -> None:
    chart = a_chart((365, 64), (388, math.nan), limit=1, judged=(360, 390))
    assert tell(run.shown[0], NOT_BACK, chart, SLOS).measured_is == ""


@pytest.mark.parametrize("burn", [None, "10", [], {}, math.nan, math.inf])
def test_a_journal_whose_limit_is_no_number(run: Run, burn: object) -> None:
    asked = {"browse-latency": {"slo": "browse-latency", "burn_below": burn}}
    shown = replace(run.shown[1], asked=asked)
    burned = check("browse-latency", False, "below 1", "2.997 at its worst", 2.997)
    told = tell(shown, burned, None, SLOS)
    assert (told.limit_is, told.what) == ("", "the burn rate of browse-latency")


def test_a_burn_rate_becomes_a_share(run: Run) -> None:
    burned = check("browse-latency", False, "below 1", "2.997 at its worst, 123 s into", 2.997)
    told = tell(run.shown[1], burned, None, SLOS)
    assert (told.limit_is, told.measured_is) == ("under 1%", "that is 3%")
    assert told.sentence == (
        "Requests to browse that took over 250 ms: 3% in the worst 2 minutes. The limit: under 1%."
    )
    assert told.short == (
        "requests to browse that took over 250 ms (3% in the worst 2 minutes; the limit: under 1%)"
    )
    unknown = tell(run.shown[1], replace(burned, holds=None, value=None, measured="?"), None, SLOS)
    assert (unknown.measured_is, unknown.found) == ("", "?")
    # Without its file, nobody knows what the promise allowed.
    assert tell(run.shown[1], burned, None, {}).what == "the burn rate of browse-latency"


@pytest.mark.parametrize(
    ("holds", "value", "peak", "said", "turned"),
    [
        (False, 100.0, 62.5, "62.5%, and with that the check would have held.", True),
        (True, 80.0, 95.0, "95%, and with that the check would have failed.", True),
        (True, 87.5, 62.5, "62.5%, and the check holds either way.", False),
        (False, 100.0, 95.0, "95%, and the check fails either way.", False),
        # Exactly the limit isn't below it.
        (False, 100.0, 90.0, "90%, and the check fails either way.", False),
    ],
)
def test_what_todays_count_would_have_changed(
    run: Run, holds: bool, value: float, peak: float, said: str, turned: bool
) -> None:
    e02 = run.shown[1]
    shown = replace(e02, looked_at={**e02.looked_at, "pool-headroom": OTHERWISE})
    pool = check("pool-headroom", holds, "below 90%", f"{value:g}% at its worst", value)
    told = tell(shown, pool, a_chart((60, peak), limit=90, judged=(0, 180)), SLOS)
    # Today's words may be wrong for it, so it goes by its name.
    assert told.what == "pool headroom"
    assert told.again == f"The run measured {value:g}%. Today's count gives {said}"
    assert told.is_turned is turned
    assert told.sentence.endswith(told.again)


def test_a_limit_that_may_be_reached(run: Run) -> None:
    e03 = run.shown[0]
    shown = replace(e03, looked_at={**e03.looked_at, "db-connections": OTHERWISE})
    used = check("db-connections", False, "at most 4", "5 at its worst", 5.0)
    told = tell(shown, used, a_chart((60, 4), limit=4, judged=(0, 180)), SLOS)
    assert told.again.endswith("gives 4, and with that the check would have held.")


def test_what_nobody_can_count_again(run: Run) -> None:
    e03 = run.shown[0]
    shown = replace(e03, looked_at={**e03.looked_at, "browse-unaffected": OTHERWISE})
    burned = check("browse-unaffected", True, "below 1", "0.5 at its worst", 0.5)
    chart = a_chart(limit=1, judged=(0, 180))
    told = tell(shown, burned, chart, SLOS)
    assert told.again == "The run measured a burn rate of 0.5. Today, nobody can count it again."
    assert not told.is_turned
    assert tell(shown, burned, None, SLOS).again == ""


def test_a_check_that_every_experiment_has(run: Run) -> None:
    fired = check("alerts-fired", False, "SlowBurn within 180 s", "SlowBurn never", None)
    told = tell(run.shown[0], fired, None, SLOS)
    assert told.sentence == "Alerts fired: SlowBurn never. The limit: SlowBurn within 180 s."


def spent(
    slo: str, bad: int | None, counted: int | None, share: float | None, **more: Any
) -> Spent:
    known: dict[str, Any] = {
        **{"minutes": 3.0, "recovered": True, "by": "the users", "burn": 2.0},
        **{"peak_burn": None, "peak_at": None, "disputed": False},
    }
    return Spent(slo=slo, bad=bad, counted=counted, share=share, **{**known, **more})


LATE = spent("process-order-freshness", 912, 1140, 0.0058)
SLOW = spent("browse-latency", 167, 7042, 0.0002)
FAILED = spent("place-order-availability", 15, 1321, 0.00019)
FINE = spent("view-order-latency", 0, 380, 0.0)
UNKNOWN = spent("browse-availability", None, None, None)


@pytest.mark.parametrize(
    ("budgets", "most", "said"),
    [
        (
            [SLOW, FAILED, LATE, FINE],
            3,
            "Between the break and the recovery, 912 of 1,140 orders weren't completed within 30 "
            "s, 167 of 7,042 requests to browse took over 250 ms and 15 of 1,321 requests to "
            "place an order failed.",
        ),
        (
            [SLOW, FINE, LATE],
            1,
            "912 of 1,140 orders weren't completed within 30 s. Other promises suffered, too.",
        ),
        # So few that the promise allows them.
        (
            [LATE, spent("browse-latency", 1, 7042, 0.0000001, burn=0.01)],
            1,
            "912 of 1,140 orders weren't completed within 30 s.",
        ),
        (
            [spent("browse-latency", 167, 7042, 0.1, recovered=False, disputed=True)],
            2,
            "From the break on, 167 of 7,042 requests to browse took over 250 ms, by today's SLO "
            "file.",
        ),
        ([FINE], 1, "Nobody felt it: every request and every order was served as promised."),
        ([FINE, UNKNOWN], 1, "Nobody knows who felt it."),
        ([], 1, ""),
    ],
)
def test_who_felt_it(budgets: list[Spent], most: int, said: str) -> None:
    assert felt(budgets, SLOS, most) == said


@pytest.mark.parametrize(
    ("name", "promise", "kept"),
    [
        (
            "browse-availability",
            "The catalog can be browsed at any time.",
            "are answered without an error",
        ),
        (
            "browse-latency",
            "The catalog shows without a wait (within 250 ms).",
            "are answered within 250 ms",
        ),
        (
            "process-order-freshness",
            "An order is charged and completed soon after it is placed (within 30 s).",
            "are completed within 30 s",
        ),
    ],
)
def test_a_promise_has_its_number(name: str, promise: str, kept: str) -> None:
    assert (promises.promise(SLOS[name]), promises.kept(SLOS[name])) == (promise, kept)


def test_a_burn_rate_means_more_or_less_from_promise_to_promise() -> None:
    assert promises.share(SLOS["browse-latency"], 3) == pytest.approx(0.03)
    assert promises.share(SLOS["browse-availability"], 3) == pytest.approx(0.015)


def test_every_promise_can_be_told() -> None:
    """A journey that nobody has put into words is told by its name, and in no better words."""
    for slo in SLOS.values():
        assert "requests for" not in promises.asked(slo)
    new: Slo = replace(SLOS["browse-latency"], journey="pay-later")
    assert promises.asked(new) == "requests for pay-later"


def test_everything_that_is_told_can_be_none() -> None:
    told = Told("a-check", None, "a check", "below 1", "nobody knows", "below 1", "nobody knows")
    assert told.sentence == "A check: nobody knows. The limit: below 1."
    assert not told.is_turned


def test_a_shown_without_a_journal_has_only_names(run: Run) -> None:
    bare: Shown = replace(run.shown[0], asked={}, looked_at={})
    assert tell(bare, NOT_BACK, None, SLOS).what == "backlog drains"
