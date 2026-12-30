"""What only a run on GitHub would show about the workflows that make a lab, and too late."""

from itertools import product
from pathlib import Path
from typing import Any

import pytest
import yaml

from repo_checks.workflows import check_rehearsals

ROOT = Path(__file__).parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"
LABS = ["smoke.yml", "baseline.yml", "gameday.yml"]


def lab(name: str) -> dict[str, Any]:
    job: dict[str, Any] = yaml.safe_load((WORKFLOWS / name).read_text())["jobs"]["lab"]
    return job


@pytest.mark.parametrize("workflow", ["baseline.yml", "gameday.yml"])
def test_no_two_of_the_ten_labs_have_the_same_name(workflow: str) -> None:
    job = lab(workflow)
    axes = {name: values for name, values in job["strategy"]["matrix"].items() if name != "include"}
    names = set()
    for values in product(*axes.values()):
        name = job["env"]["LAB_RUN_ID"]
        for axis, value in zip(axes, values, strict=True):
            name = name.replace(f"${{{{ matrix.{axis} }}}}", str(value))
        assert "matrix" not in name
        names.add(name.replace("${{ github.run_id }}-${{ github.run_attempt }}", "123-1"))
    assert len(names) == 10
    assert {"123-1-x64-1", "123-1-arm64-5"} < names


@pytest.mark.parametrize("workflow", LABS)
def test_the_evidence_is_kept_whatever_happens(workflow: str) -> None:
    job = lab(workflow)
    # Another lab's failure ends none of them.
    assert job["strategy"]["fail-fast"] is False
    [upload] = [step for step in job["steps"] if "upload-artifact" in step.get("uses", "")]
    assert upload["with"] == {"name": "evidence-${{ env.LAB_RUN_ID }}", "path": "evidence/"}
    snapshot, *_, down = steps = job["steps"][-3:]
    assert (snapshot["run"], steps[1], down["run"]) == ("make snapshot", upload, "make down")
    assert [step["if"] for step in steps] == ["always()"] * 3


@pytest.mark.parametrize("workflow", LABS)
def test_a_failure_is_red(workflow: str) -> None:
    job = lab(workflow)
    # It would make every failure green. ON_BROKEN lets through a broken promise, and
    # nothing lets through a failed experiment.
    assert not [part for part in (job, *job["steps"]) if "continue-on-error" in part]


def test_how_long_and_what_a_broken_promise_does_reach_the_tool() -> None:
    [baseline] = [
        step for step in lab("baseline.yml")["steps"] if step.get("run") == "make baseline"
    ]
    assert baseline["env"] == {"MINUTES": "${{ inputs.minutes }}", "ON_BROKEN": "warn"}
    makefile = (ROOT / "Makefile").read_text().splitlines()
    # On a laptop, a broken promise fails the command.
    assert {"MINUTES ?= 30", "ON_BROKEN ?= fail", "export MINUTES ON_BROKEN"} <= set(makefile)
    [recipe] = [line for line in makefile if "load run " in line]
    # Not $(MINUTES): make would put the value into the command, where it runs as code.
    assert '--minutes "$$MINUTES"' in recipe
    assert '--on-broken "$$ON_BROKEN"' in recipe
    # And a typing error doesn't cost the running lab.
    [rehearsal] = [line for line in makefile if line.startswith("rehearse-baseline:")]
    assert "require-minutes" in rehearsal


@pytest.mark.parametrize("workflow", LABS)
def test_a_step_that_hangs_leaves_time_for_the_rest(workflow: str) -> None:
    job = lab(workflow)
    # All but the first two, which fetch the code and the tools.
    limits = [step["timeout-minutes"] for step in job["steps"][2:]]
    assert sum(limits) < job["timeout-minutes"]


def test_a_game_day_is_reported_however_it_ended() -> None:
    steps = lab("gameday.yml")["steps"]
    [number] = [at for at, step in enumerate(steps) if step.get("run") == "make report"]
    gameday, report, snapshot = steps[number - 1 : number + 2]
    assert (gameday["run"], snapshot["run"]) == ("make gameday", "make snapshot")
    # Its rehearsal does the same, see test_rehearse.py. Neither of them reports a game day
    # that never began, as when the lab couldn't be made.
    assert report["if"] == f"always() && steps.{gameday['id']}.outcome != 'skipped'"


def test_a_wrong_question_does_not_cost_the_running_lab() -> None:
    makefile = (ROOT / "Makefile").read_text().splitlines()
    [rehearsal] = [line for line in makefile if line.startswith("rehearse-gameday:")]
    # What stands before the help text is done before the first stage, which deletes the lab.
    assert "plan" in rehearsal.partition("##")[0].split()
    # The plan refuses what the game day would, so both have to be asked the same.
    [planned] = [line for line in makefile if "gameday plan " in line]
    [game_day] = [line for line in makefile if "gameday run " in line]
    folder = '--evidence "$(CURDIR)/evidence/$(LAB_RUN_ID)"'
    for asked in ('../experiments "$$EXP" --variant "$$VARIANT" --quiet "$$QUIET" ', folder):
        assert asked in planned
        assert asked in game_day


def test_a_game_day_and_its_rehearsal_cannot_drift_apart(tmp_path: Path) -> None:
    workflow = (WORKFLOWS / "gameday.yml").read_text()
    makefile = (ROOT / "Makefile").read_text()

    def said(workflow: str, makefile: str) -> list[str]:
        (tmp_path / "gameday.yml").write_text(workflow)
        (tmp_path / "Makefile").write_text(makefile)
        problems = check_rehearsals([tmp_path / "gameday.yml"], tmp_path / "Makefile")
        # The other two have no workflow in this folder.
        return [each for each in problems if each.startswith("make rehearse-gameday ")]

    assert said(workflow, makefile) == []
    for stage in ("tools", "up", "smoke", "gameday", "report", "snapshot", "down"):
        step = f"- run: make {stage}\n"
        assert workflow.count(step) == 1
        assert len(said(workflow.replace(step, "- run: make help\n"), makefile)) == 1
    recipe = "platform/rehearse.sh up smoke gameday report\n"
    assert makefile.count(recipe) == 1
    for stage in ("up ", "smoke ", "gameday ", " report"):
        assert len(said(workflow, makefile.replace(recipe, recipe.replace(stage, "")))) == 1
