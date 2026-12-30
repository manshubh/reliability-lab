"""From an experiment's file to its verdict, with everything in between but the lab."""

from collections.abc import Callable
from pathlib import Path

import pytest

from lab_gameday.fakes import Fakes, hang, refuse
from lab_gameday.files import load, read_names
from lab_gameday.translate import translate
from lab_gameday.verdict import decide

ROOT = Path(__file__).parents[3]
NAMES = read_names(ROOT / "reliability/slos", ROOT / "reliability/alerts", ROOT / "app/deploy/base")
FILE = (ROOT / "experiments/e03-dependency-outage.yaml").read_text()

KNOWN_WEAKNESS = """
known_weakness:
    issue: https://github.com/example/lab/issues/1
    expect_failing: [breaker-limits-calls]
"""


def nothing(_: Fakes) -> None:
    """The lab does all that the experiment hopes for."""


def too_many_calls(fakes: Fakes) -> None:
    fakes.measures["payments-calls"] = (6, 9.7)


def an_unexpected_alert(fakes: Fakes) -> None:
    fakes.alerts_wrong = {"no-unexpected-alerts"}


def an_abort(fakes: Fakes) -> None:
    fakes.burns["browse-availability"] = 60
    fakes.trouble["still_on"] = hang


def a_silent_prometheus(fakes: Fakes) -> None:
    fakes.trouble |= {"burn": refuse("Prometheus doesn't answer"), "still_on": hang}


def no_clean_minutes(fakes: Fakes) -> None:
    fakes.trouble["was_clean"] = refuse("an alert is on")


def no_repair(fakes: Fakes) -> None:
    fakes.trouble["remove"] = refuse("the API server doesn't answer")


@pytest.mark.parametrize(
    ("happens", "more", "variant", "verdict", "reason"),
    [
        (nothing, "", None, "pass", "all 11 checks held"),
        (too_many_calls, "", None, "fail", "breaker-limits-calls"),
        (an_abort, "", None, "fail", "burned at 60.0 over the last 30s"),
        (too_many_calls, KNOWN_WEAKNESS, None, "xfail", "breaker-limits-calls"),
        (nothing, KNOWN_WEAKNESS, None, "xpass", "all 11 checks held"),
        (too_many_calls, "", "breaker-off", "xfail", "breaker-limits-calls"),
        (nothing, "", "breaker-off", "xpass", "should have failed"),
        (an_unexpected_alert, "", "breaker-off", "fail", "breaker-limits-calls should have failed"),
        (no_clean_minutes, "", None, "skipped", "an alert is on"),
        (no_repair, "", None, "error", "not put back"),
        (a_silent_prometheus, "", None, "error", "Prometheus doesn't answer"),
    ],
)
def test_from_the_file_to_the_verdict(
    tmp_path: Path,
    happens: Callable[[Fakes], None],
    more: str,
    variant: str | None,
    verdict: str,
    reason: str,
) -> None:
    file = tmp_path / "e03-dependency-outage.yaml"
    file.write_text(FILE + more)
    [experiment] = load(file, NAMES)
    fakes = Fakes()
    happens(fakes)

    decided = decide(experiment, variant, fakes.play(translate(experiment, variant)))

    assert decided.verdict == verdict, decided.reason
    assert reason in decided.reason
