"""What a run was of, what it ran on, and how busy that machine was.

None of it is judged. But who reads "BROKEN" should see next to it that the
machine was a slow one, or that its CPUs were somebody else's half of the time.
"""

import json
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lab_budget import machine, usage
from lab_budget.lab import LabError
from lab_load.lab import LoadError
from lab_load.prometheus import Prometheus, Samples
from lab_load.results import Run

FILE = "run.json"

# Everything is read every 5 s. Two readings may fail, at either end of a run.
READ_WITHIN_SECONDS = 15


def write(file: Path, minutes: int) -> dict[str, Any]:
    """Write down the run and the machine, with the names that budget.json has for them."""
    facts = {
        "minutes": minutes,
        "run": _or_none(machine.run),
        "machine": _or_none(machine.machine),
    }
    file.write_text(json.dumps(facts, indent=2) + "\n")
    return facts


def _or_none(ask: Callable[[], dict[str, Any]]) -> dict[str, Any] | None:
    """Whatever git or docker can't say, the run is worth more than that."""
    try:
        return ask()
    except LabError, KeyError, ValueError:
        return None


def sentence(facts: dict[str, Any]) -> str:
    run, on = facts["run"], facts["machine"]
    commit = f"Commit `{run['commit'][:12]}`" if run else "Unknown commit"
    if run and run["dirty"]:
        commit += ", with uncommitted changes"
    if not on:
        return f"{commit}, on an unknown machine."
    # Docker's share: on macOS, that is less than the Mac has.
    share = f"{on['cpus']} CPUs and {_gib(on['memory_bytes'])} of memory"
    return f"{commit}, on {processor(on)}, where Docker has {share}."


def processor(on: dict[str, Any]) -> str:
    model = on["cpu_model"] or "an unknown processor"
    return f"{model} ({on['cloud']})" if on["cloud"] else model


@dataclass(frozen=True)
class Use:
    """How busy the machine was, in cores, on average."""

    cpus: int
    busy: float
    # Given to another machine by the host that both run on.
    stolen: float
    least_free_bytes: float


def use(prometheus: Prometheus, run: Run) -> Use:
    """How busy the machine was from the run's start to its end."""
    # The lab's nodes are containers on one machine, and each reports all of it.
    # So never their sum. One that was read all the time is enough.
    free = [
        [(at, value) for at, value in samples if at <= run.ended]
        for samples in prometheus.samples("node_memory_MemAvailable_bytes", since=run.started)
    ]
    # With readings of a part of the run, the rates below would come out too low.
    if not all_along(free, run):
        raise LoadError("Prometheus didn't read the machine from the run's start to its end.")

    # Of each CPU and what it did, the highest that a node says: one that wasn't
    # read all the time says too little.
    each = f"max by (cpu, mode) (rate(node_cpu_seconds_total[{run.ended - run.started:.0f}s]))"
    cpus, modes = set(), defaultdict[str, float](float)
    for series in prometheus.at(each, run.ended):
        cpus.add(series["metric"]["cpu"])
        modes[series["metric"]["mode"]] += float(series["value"][1])
    try:
        busy = usage.busy(modes)
    except LabError as error:
        raise LoadError(f"{error}.") from None
    least_free = min(value for samples in free for _, value in samples)
    return Use(len(cpus), busy, modes["steal"], least_free)


def all_along(series: Sequence[Samples], run: Run) -> bool:
    """Whether one of these was read from the run's start to its end."""
    return any(
        samples
        and samples[0][0] < run.started + READ_WITHIN_SECONDS
        and samples[-1][0] > run.ended - READ_WITHIN_SECONDS
        for samples in series
    )


def used(use: Use) -> str:
    return (
        f"During the run, {use.busy:.2f} of the machine's {use.cpus} cores were busy on average, "
        f"and {use.stolen:.2f} were stolen, that is, given to another machine by the host they "
        f"share. At least {_gib(use.least_free_bytes)} of memory stayed free."
    )


def _gib(size: float) -> str:
    return f"{size / 2**30:.1f} GiB"
