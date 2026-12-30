"""What a game day would run, and about how long that takes, before anything begins.

For whoever has to choose the time, and for a program: plan.json has the same. An experiment's
group is what its file says. Experiments of one group share a lab, and each group can have a
lab of its own, so that they run side by side. For that, there is a matrix, the word that
GitHub has for a list of jobs.
"""

import math
import os
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Literal

from pydantic import Field

from lab_gameday.model import Experiment, Fields, MeasureCheck, RecoveredCheck
from lab_gameday.seams import LabError
from lab_gameday.translate import CLEAN_MINUTES, Json, only_a_try
from lab_load import ran_on

FILE = "plan.json"
# What an experiment takes besides waiting for clean minutes, the fault, and the recovery:
# a look at the lab, the checks, and the end of the last alert. E01, whose file allows no time
# for a recovery, was over 89 and 92 seconds after its repair.
_AROUND_SECONDS = 90


class Planned(Fields):
    """One experiment that would be run."""

    experiment: str
    variant: str | None = Field(description="which protection would be off. null: none")
    minutes: float = Field(
        description="about how long it takes: its clean minutes, its fault, the longest that its "
        "file allows for a recovery, and a minute and a half for all the rest. One that fails can "
        "take longer. With a variant, two restarts come on top, to switch the protection off and on"
    )


class Group(Fields):
    """Experiments that are run one after the other, in one lab."""

    group: str
    minutes: float = Field(description="how long all of them take. Making the lab isn't in it")
    experiments: list[Planned]


class Matrix(Fields):
    """A GitHub workflow's `strategy.matrix`, by way of `fromJSON`: a job for each group."""

    group: list[str]


class Plan(Fields):
    """What a game day would run."""

    schema_version: Literal[1]
    quiet_minutes: int = Field(
        description="how many minutes have to be clean before anything is broken. With fewer than "
        "usual, it is a quick try and proves nothing"
    )
    minutes: float = Field(description="how long everything takes in one lab, group after group")
    groups: list[Group] = Field(description="in the order in which the files name them")
    matrix: Matrix


def make(runs: Sequence[tuple[Experiment, Json]]) -> Plan:
    """The plan for these experiments, at least one, each with its translated run."""
    # The same for all of them.
    clean = _made_from(runs[0][1])["quiet"] or CLEAN_MINUTES
    groups: dict[str, list[Planned]] = {}
    for experiment, run in runs:
        broken = experiment.fault.duration + _to_recover(experiment)
        planned = Planned(
            experiment=experiment.id,
            variant=_made_from(run)["variant"],
            minutes=round(clean + (broken + _AROUND_SECONDS) / 60, 1),
        )
        groups.setdefault(experiment.group, []).append(planned)
    in_groups = [
        Group(group=name, minutes=_together(members), experiments=members)
        for name, members in groups.items()
    ]
    return Plan(
        schema_version=1,
        quiet_minutes=clean,
        minutes=_together(in_groups),
        groups=in_groups,
        matrix=Matrix(group=[*groups]),
    )


def _made_from(run: Json) -> Json:
    """What the translation has noted about the question: the variant and the clean minutes."""
    made_from: Json
    [made_from] = run["extensions"]
    return made_from


def _together(parts: Sequence[Planned] | Sequence[Group]) -> float:
    return round(sum(part.minutes for part in parts), 1)


def _to_recover(experiment: Experiment) -> float:
    """How many seconds after the repair the file allows until all is as before."""
    allowed = [0.0]
    for check in experiment.after:
        match check:
            case RecoveredCheck():
                allowed.append(check.recovered.within)
            case MeasureCheck(back_within=float(within)):
                allowed.append(within)
    return max(allowed)


def in_words(plan: Plan) -> str:
    return "\n".join(_lines(plan))


def _lines(plan: Plan) -> Iterator[str]:
    if plan.quiet_minutes != CLEAN_MINUTES:
        yield f"QUIET: {only_a_try(plan.quiet_minutes)}"
    for group in plan.groups:
        yield f"{group.group}, about {math.ceil(group.minutes)} min:"
        for each in group.experiments:
            variant = f", variant {each.variant}" if each.variant else ""
            yield f"{each.minutes:6.1f} min  {each.experiment}{variant}"
    yield ""
    yield f"In one lab, one after the other: about {math.ceil(plan.minutes)} min."
    if len(plan.groups) > 1:
        longest = math.ceil(max(group.minutes for group in plan.groups))
        yield f"In a lab for each group, side by side: about {longest} min."
    yield "Making a lab comes on top. An experiment that fails can take longer."


def check_unused(folder: Path) -> None:
    """Raise LabError if a game day's files are in the folder: another one would mix with them."""
    if (folder / ran_on.FILE).exists():
        raise LabError(f"{folder} has a game day in it already: give it another LAB_RUN_ID")


def save(plan: Plan, folder: Path) -> Path:
    """Write plan.json. In a workflow, hand its matrix to GitHub as well.

    Raise LabError if the game day would refuse the folder. A rehearsal has to know that
    before it deletes the running lab.

    GitHub has to know a workflow's jobs before they begin, and can't read a file for that. It
    reads what a step of an earlier job has added to the file that GITHUB_OUTPUT names.
    """
    check_unused(folder)
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / FILE
    file.write_text(plan.model_dump_json(indent=2) + "\n", encoding="utf-8")
    if output := os.environ.get("GITHUB_OUTPUT"):
        with Path(output).open("a", encoding="utf-8") as outputs:
            outputs.write(f"matrix={plan.matrix.model_dump_json()}\n")
    return file
