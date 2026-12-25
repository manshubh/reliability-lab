"""What a run says of its machine: which one it was, and how busy.

The readings are made up, and the Prometheus that adds them up is a real one.
"""

import gzip
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from lab_load import ran_on
from lab_load.lab import LoadError
from lab_load.ran_on import sentence, use, used
from lab_load.recording import opened
from lab_load.results import Run

START = 1798120715
RUN = Run(START - 15, START, START + 600, [])

RUNNER = {
    "cpu_model": "AMD EPYC 9V45 96-Core Processor",
    "cloud": "Azure",
    "cpus": 4,
    "memory_bytes": 16760320000,
}
LAPTOP = {"cpu_model": "Apple M5", "cloud": None, "cpus": 4, "memory_bytes": 10490785792}
CLEAN = {"commit": "c787ef0b937d777cd00c41679c6ad9b1112d55dc", "dirty": False}

# What each of a machine's two CPUs did with a second.
RUNNER_CPUS: list[dict[str, float]] = [
    {"user": 0.5, "system": 0.1, "softirq": 0.1, "idle": 0.2, "iowait": 0, "steal": 0.1},
    {"user": 0.4, "system": 0.1, "softirq": 0, "idle": 0.1, "iowait": 0.2, "steal": 0.2},
]


def line(name: str, readings: dict[int, float], **labels: str) -> str:
    samples = [[START + at, str(value)] for at, value in readings.items()]
    return json.dumps({"metric": {"__name__": name, **labels}, "values": samples}) + "\n"


def recording(
    file: Path, cpus: list[dict[str, float]], last: dict[str, int], first: int = -15
) -> Path:
    """What each of these nodes said of the same machine, every 5 s, until its last reading."""
    text = ""
    for node, end in last.items():
        times = range(first, end + 1, 5)
        for cpu, modes in enumerate(cpus):
            for mode, share in modes.items():
                spent = {at: 5_000 + at * share for at in times}
                text += line(
                    "node_cpu_seconds_total", spent, instance=node, cpu=str(cpu), mode=mode
                )
        # 8 GiB, and in the middle of the run, once, 3.
        free = {at: 3 * 2.0**30 if at == 300 else 2.0**33 for at in times}
        text += line("node_memory_MemAvailable_bytes", free, instance=node)
    file.write_bytes(gzip.compress(text.encode()))
    return file


def test_a_machine_is_counted_once_and_stolen_time_is_not_busy(tmp_path: Path) -> None:
    # Two of the nodes are gone before the end, the others were there all along.
    last = {"a": 100, "b": 605, "c": 605, "d": 400}
    with opened(recording(tmp_path / "a.gz", RUNNER_CPUS, last)) as prometheus:
        measured = use(prometheus, RUN)
    assert (measured.cpus, measured.least_free_bytes) == (2, 3 * 2**30)
    # Added up by hand: 0.7 and 0.5 of the two CPUs, and 0.1 and 0.2.
    assert measured.busy == pytest.approx(1.2, abs=0.001)
    assert measured.stolen == pytest.approx(0.3, abs=0.001)
    assert used(measured) == (
        "During the run, 1.20 of the machine's 2 cores were busy on average, and 0.30 were "
        "stolen, that is, given to another machine by the host they share. At least 3.0 GiB of "
        "memory stayed free."
    )


def test_an_idle_counter_that_runs_slow_changes_nothing(tmp_path: Path) -> None:
    # As in OrbStack's VM: 0.6 s of idle time are missing in each second.
    slow = [{"user": 0.15, "system": 0.05, "idle": 0.2, "iowait": 0, "steal": 0}] * 2
    with opened(recording(tmp_path / "a.gz", slow, {"a": 605})) as prometheus:
        assert use(prometheus, RUN).busy == pytest.approx(0.4, abs=0.001)


def test_a_kind_of_time_that_nobody_counted_is_not_a_zero(tmp_path: Path) -> None:
    no_steal = [{mode: s for mode, s in cpu.items() if mode != "steal"} for cpu in RUNNER_CPUS]
    with (
        opened(recording(tmp_path / "a.gz", no_steal, {"a": 605})) as prometheus,
        pytest.raises(LoadError, match="no CPU time for mode steal"),
    ):
        use(prometheus, RUN)


@pytest.mark.parametrize(("first", "last"), [(-15, -10), (-15, 400), (200, 605)])
def test_readings_of_a_part_of_the_run_are_not_a_quieter_machine(
    first: int, last: int, tmp_path: Path
) -> None:
    # As after a Prometheus that was replaced, and its data with it.
    with (
        opened(recording(tmp_path / "a.gz", RUNNER_CPUS, {"a": last}, first)) as prometheus,
        pytest.raises(LoadError, match="didn't read the machine from the run's start to its end"),
    ):
        use(prometheus, RUN)


@pytest.mark.parametrize(
    ("run", "on", "said"),
    [
        (
            CLEAN,
            RUNNER,
            "Commit `c787ef0b937d`, on AMD EPYC 9V45 96-Core Processor (Azure), where Docker has "
            "4 CPUs and 15.6 GiB of memory.",
        ),
        (
            {**CLEAN, "dirty": True},
            LAPTOP,
            "Commit `c787ef0b937d`, with uncommitted changes, on Apple M5, where Docker has "
            "4 CPUs and 9.8 GiB of memory.",
        ),
        (
            None,
            {**RUNNER, "cpu_model": None},
            "Unknown commit, on an unknown processor (Azure), where Docker has 4 CPUs and "
            "15.6 GiB of memory.",
        ),
        (CLEAN, None, "Commit `c787ef0b937d`, on an unknown machine."),
    ],
)
def test_the_sentence(run: dict[str, Any] | None, on: dict[str, Any] | None, said: str) -> None:
    assert sentence({"run": run, "machine": on}) == said


def test_what_cannot_be_had_costs_nothing(
    stand_in: Callable[[str, str], None], tmp_path: Path
) -> None:
    # A git that refuses, and no docker at all.
    stand_in("git", "echo 'fatal: detected dubious ownership' >&2; exit 128")
    file = tmp_path / "run.json"
    assert ran_on.write(file, 30) == {"minutes": 30, "run": None, "machine": None}
    assert json.loads(file.read_text()) == {"minutes": 30, "run": None, "machine": None}


def test_the_names_are_those_of_the_measured_budget(
    stand_in: Callable[[str, str], None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Where these tests run as well, and the run has an address.
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    docker = {
        "OperatingSystem": "Ubuntu 24.04.3 LTS",
        "Architecture": "x86_64",
        "NCPU": 4,
        "MemTotal": 16766038016,
        "ServerVersion": "28.0.4",
        "KernelVersion": "6.14.0-1012-azure",
    }
    stand_in("docker", f"echo '{json.dumps(docker)}'")
    stand_in("git", f'[ "$1" = status ] || echo {CLEAN["commit"]}')
    facts = ran_on.write(tmp_path / "run.json", 30)
    assert set(facts["run"]) == {"commit", "dirty", "environment", "url"}
    assert (facts["run"]["commit"], facts["run"]["dirty"]) == (CLEAN["commit"], False)
    assert (facts["machine"]["cpus"], facts["machine"]["memory_bytes"]) == (4, 16766038016)
    assert {"cpu_model", "cloud", "architecture", "runner_image"} < set(facts["machine"])
