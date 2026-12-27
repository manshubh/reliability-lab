"""What a person reads about a run before it happens."""

from pathlib import Path

import pytest

from lab_gameday.cli import main
from lab_gameday.files import load, read_names
from lab_gameday.model import Experiment
from lab_gameday.show import show
from lab_gameday.translate import translate

ROOT = Path(__file__).parents[3]
FOLDERS = [ROOT / "reliability/slos", ROOT / "reliability/alerts", ROOT / "app/deploy/base"]
EXPERIMENTS = {e.id[:3]: e for e in load(ROOT / "experiments", read_names(*FOLDERS))}


@pytest.mark.parametrize("experiment", EXPERIMENTS.values(), ids=EXPERIMENTS)
def test_everything_is_there_and_fits(experiment: Experiment) -> None:
    text = show(translate(experiment))
    assert max(len(line) for line in text.splitlines()) <= 100
    for name in [
        *(check.id for check in experiment.checks),
        *(expected.alert for expected in experiment.alerts),
        *(f"{abort.slo} burns above {abort.burn_above:g}" for abort in experiment.abort_if),
    ]:
        assert name in text


def times(experiment: str) -> list[list[str]]:
    """When each step begins, how long it may take, and its kind."""
    _, _, table = show(translate(EXPERIMENTS[experiment])).partition("STEP\n")
    lines = table.partition("\n\n")[0].splitlines()
    return [line.split()[:3] for line in lines if ":" in line[:18]]


def test_the_times_of_an_outage() -> None:
    assert times("e03")[:9] == [
        ["-12:00", "3:00", "look"],
        ["-12:00", "17:30", "clean"],
        ["0:00", "1:00", "break"],
        ["0:00", "1:00", "took-effect"],
        ["0:00", "3:30", "watch"],
        ["+3:00", "1:00", "repair"],
        ["+3:00", "3:00", "is-gone"],
        ["+3:00", "8:00", "recover"],
        # The checks come when they can.
        ["2:00", "check", "browse-unaffected:"],
    ]


def test_the_times_of_a_crash() -> None:
    kills = [time for time, _, kind in times("e01") if kind == "break"]
    assert kills == ["0:00", "+0:30", "+1:00", "+1:30", "+2:00", "+2:30"]


def command(name: str) -> int:
    flags = zip(["--slos", "--alerts", "--manifests"], map(str, FOLDERS), strict=True)
    return main(
        ["show", str(ROOT / "experiments"), name, *(part for flag in flags for part in flag)]
    )


@pytest.mark.parametrize("name", ["e03", "e03-dependency-outage"])
def test_an_experiment_by_its_number_or_its_name(
    name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert command(name) == 0
    assert capsys.readouterr().out.startswith("e03-dependency-outage: Dependency outage\n")


def test_an_experiment_that_is_not_there(capsys: pytest.CaptureFixture[str]) -> None:
    assert command("e04") == 1
    assert capsys.readouterr().err == (
        "there is no experiment 'e04'. There are e01-instance-crash, e02-slow-dependency, "
        "e03-dependency-outage, e13-gateway-outage\n"
    )
