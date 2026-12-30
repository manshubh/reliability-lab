"""What somebody is told, and a workflow, about a game day that hasn't begun."""

import json
from pathlib import Path

import pytest

from lab_gameday import plan
from lab_gameday.cli import main
from lab_gameday.files import load, read_names
from lab_gameday.model import Experiment
from lab_gameday.plan import Plan
from lab_gameday.translate import translate

ROOT = Path(__file__).parents[3]
FOLDERS = {
    "--slos": ROOT / "reliability/slos",
    "--alerts": ROOT / "reliability/alerts",
    "--manifests": ROOT / "app/deploy/base",
}
EXPERIMENTS = {e.id[:3]: e for e in load(ROOT / "experiments", read_names(*FOLDERS.values()))}
# How many minutes each took on a laptop, on 29 December 2026, from the first clean one on.
MEASURED = {"e01": 16.6, "e02": 17.6, "e03": 19.9, "e13": 15.4}


def planned(*experiments: Experiment, quiet: int | None = None) -> Plan:
    return plan.make([(each, translate(each, quiet=quiet)) for each in experiments])


def minutes(made: Plan) -> dict[str, float]:
    return {
        each.experiment[:3]: each.minutes for group in made.groups for each in group.experiments
    }


def test_the_files_say_what_belongs_together() -> None:
    crash, gateway = EXPERIMENTS["e01"], EXPERIMENTS["e13"]
    groups = [
        (g.group, [e.experiment for e in g.experiments]) for g in planned(crash, gateway).groups
    ]
    assert groups == [("app-faults", [crash.id]), ("platform", [gateway.id])]
    # Once a file says something else, so does the plan.
    moved = planned(crash.model_copy(update={"group": "platform"}), gateway)
    [together] = moved.groups
    assert [each.experiment for each in together.experiments] == [crash.id, gateway.id]
    assert moved.matrix.group == ["platform"]


@pytest.mark.parametrize("name", MEASURED)
def test_the_time_is_close_to_what_was_measured(name: str) -> None:
    assert minutes(planned(EXPERIMENTS[name]))[name] == pytest.approx(MEASURED[name], abs=1)


def test_the_times_add_up() -> None:
    everything = planned(*EXPERIMENTS.values())
    assert everything.minutes == pytest.approx(sum(minutes(everything).values()))
    assert everything.minutes == pytest.approx(sum(g.minutes for g in everything.groups))
    a_try = planned(*EXPERIMENTS.values(), quiet=2)
    assert (everything.quiet_minutes, a_try.quiet_minutes) == (12, 2)
    assert a_try.minutes == pytest.approx(everything.minutes - 10 * len(EXPERIMENTS))
    assert "QUIET: only 2 min of clean traffic" in plan.in_words(a_try)
    assert "QUIET" not in plan.in_words(everything)


def test_a_variant_is_named() -> None:
    outage = EXPERIMENTS["e03"]
    made = plan.make([(outage, translate(outage, "breaker-off"))])
    assert made.groups[0].experiments[0].variant == "breaker-off"
    assert "min  e03-dependency-outage, variant breaker-off\n" in plan.in_words(made)


@pytest.fixture
def github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """What a workflow's step has handed to GitHub. Never the real one, if these tests run there."""
    outputs = tmp_path / "outputs"
    outputs.write_text("earlier=1\n")
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    return outputs


def command(evidence: Path, *arguments: str) -> int:
    """What `make plan` runs: what wasn't given is there, and empty."""
    folders = [part for flag, folder in FOLDERS.items() for part in (flag, str(folder))]
    given = [str(ROOT / "experiments"), *arguments, *folders, "--evidence", str(evidence)]
    return main(["plan", *given])


def test_the_command_writes_a_plan_and_hands_its_matrix_to_github(
    tmp_path: Path, github: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Like a run's folder, it isn't there yet, nor is the one that it is in.
    file = tmp_path / "evidence" / "try" / "plan.json"
    assert command(file.parent, "", "--variant", "", "--quiet", "") == 0
    made = Plan.model_validate_json(file.read_text())
    assert [*minutes(made)] == [*EXPERIMENTS]
    out = capsys.readouterr().out
    assert all(experiment.id in out for experiment in EXPERIMENTS.values())
    assert out.endswith(f"Written to {file}\n")
    # GitHub takes a line for each name, and fromJSON makes a job for each group of this one.
    [earlier, line] = github.read_text().splitlines()
    assert earlier == "earlier=1"
    assert json.loads(line.removeprefix("matrix=")) == {"group": ["app-faults", "platform"]}


def test_on_a_laptop_there_is_only_the_file(
    tmp_path: Path,
    github: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("GITHUB_OUTPUT")
    assert command(tmp_path / "try", "e13", "--quiet", "2") == 0
    made = Plan.model_validate_json((tmp_path / "try" / "plan.json").read_text())
    assert (made.quiet_minutes, made.matrix.group) == (2, ["platform"])
    assert [*minutes(made)] == ["e13"]
    assert github.read_text() == "earlier=1\n"
    out = capsys.readouterr().out
    assert "e13-gateway-outage" in out
    assert "e01-instance-crash" not in out
    # There is only one group, so nothing could be side by side.
    assert "side by side" not in out


@pytest.mark.parametrize(
    ("arguments", "why"),
    [
        (["e04"], "there is no experiment 'e04'"),
        (["", "--variant", "off"], "a VARIANT belongs to an experiment"),
        (["e03", "--quiet", "12"], "QUIET must be a whole number from 1 to 11, "),
    ],
)
def test_nothing_is_written_when_the_question_is_wrong(
    tmp_path: Path, github: Path, arguments: list[str], why: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert command(tmp_path / "try", *arguments) == 1
    assert why in capsys.readouterr().err
    assert not (tmp_path / "try").exists()
    assert github.read_text() == "earlier=1\n"


def test_a_folder_that_the_game_day_would_refuse_is_refused_now(
    tmp_path: Path, github: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Later would be too late for a rehearsal: the running lab is gone by then.
    (tmp_path / "run.json").write_text("{}")
    assert command(tmp_path) == 1
    error = f"error: {tmp_path} has a game day in it already: give it another LAB_RUN_ID\n"
    assert capsys.readouterr() == ("", error)
    assert not (tmp_path / "plan.json").exists()
    assert github.read_text() == "earlier=1\n"
