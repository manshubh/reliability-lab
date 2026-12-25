"""What only a run on GitHub would show about the workflows that make a lab, and too late."""

from itertools import product
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"


def lab(name: str) -> dict[str, Any]:
    job: dict[str, Any] = yaml.safe_load((WORKFLOWS / name).read_text())["jobs"]["lab"]
    return job


def test_no_two_of_the_ten_labs_have_the_same_name() -> None:
    job = lab("baseline.yml")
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


@pytest.mark.parametrize("workflow", ["smoke.yml", "baseline.yml"])
def test_the_evidence_is_kept_whatever_happens(workflow: str) -> None:
    job = lab(workflow)
    # Another lab's failure ends none of them.
    assert job["strategy"]["fail-fast"] is False
    [upload] = [step for step in job["steps"] if "upload-artifact" in step.get("uses", "")]
    assert upload["with"] == {"name": "evidence-${{ env.LAB_RUN_ID }}", "path": "evidence/"}
    snapshot, *_, down = steps = job["steps"][-3:]
    assert (snapshot["run"], steps[1], down["run"]) == ("make snapshot", upload, "make down")
    assert [step["if"] for step in steps] == ["always()"] * 3


@pytest.mark.parametrize("workflow", ["smoke.yml", "baseline.yml"])
def test_a_failure_is_red(workflow: str) -> None:
    job = lab(workflow)
    # It would make every failure green. ON_BROKEN lets through a broken promise.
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


@pytest.mark.parametrize("workflow", ["smoke.yml", "baseline.yml"])
def test_a_step_that_hangs_leaves_time_for_the_rest(workflow: str) -> None:
    job = lab(workflow)
    # All but the first two, which fetch the code and the tools.
    limits = [step["timeout-minutes"] for step in job["steps"][2:]]
    assert sum(limits) < job["timeout-minutes"]
