"""Command line entry point: ``budget DIR --steps FILE``."""

import argparse
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lab_budget import lab, machine, steps, storage, summary, usage

# How long the lab is left alone before the watch starts, so that whatever
# used it last (make up, make smoke) is no longer in the numbers.
SETTLE_SECONDS = 60
WATCH_SECONDS = 300

# What must stay free with the lab at rest, for the experiments, the load on
# the system and a noisy neighbor on a shared machine.
MEMORY_FREE = 0.30
CPU_FREE = 0.20


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="budget",
        description="Watch the lab at rest and write down what it needs of the machine.",
    )
    parser.add_argument(
        "directory",
        metavar="DIR",
        type=Path,
        help="where budget.json and summary.md go; its name is the run's id",
    )
    parser.add_argument(
        "--steps", metavar="FILE", type=Path, required=True, help="the steps `make up` recorded"
    )
    args = parser.parse_args(argv)
    try:
        budget = measure(args.directory.name, args.steps, watch_seconds())
    except lab.LabError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    write(budget, args.directory)
    return 0


def watch_seconds() -> int:
    """How long to watch: LAB_BUDGET_SECONDS shortens it, for trying this out."""
    value = os.environ.get("LAB_BUDGET_SECONDS") or str(WATCH_SECONDS)
    # The busiest minute needs a minute to look at.
    if not value.isdecimal() or int(value) < 60:
        raise lab.LabError(f"LAB_BUDGET_SECONDS must be a number of at least 60, got {value!r}")
    return int(value)


def measure(run_id: str, steps_file: Path, seconds: int) -> dict[str, Any]:
    lab.require()
    started = _now()
    # Asked before the wait too, so that a Prometheus that has nothing to say
    # is found out now rather than minutes later.
    lab.prometheus("node_memory_MemTotal_bytes", time.time())
    print(
        f"Leave the lab alone: {SETTLE_SECONDS} s for it to settle, then {seconds} s to watch it.",
        flush=True,
    )
    time.sleep(SETTLE_SECONDS + seconds)

    # One moment for every query, so that they all look at the same window.
    now = time.time()
    at_rest = usage.at_rest(lambda query: lab.prometheus(query, now), seconds)
    pods = json.loads(lab.kubectl("get", "pods", "--all-namespaces", "--output", "json"))
    nodes = json.loads(lab.kubectl("get", "nodes", "--output", "json"))
    return {
        "schema_version": 1,
        "run": {"id": run_id, "started": started, "ended": _now(), **machine.run()},
        "machine": machine.machine(),
        "setup": steps.read(steps_file),
        "at_rest": at_rest,
        "images": storage.images(pods, nodes),
        "disk": storage.disk(),
        "targets": targets(at_rest),
    }


def targets(at_rest: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"name": name, "minimum": minimum, "value": value, "met": value >= minimum}
        for name, minimum, value in (
            ("Memory free", MEMORY_FREE, at_rest["memory"]["free_share"]),
            ("CPU free", CPU_FREE, at_rest["cpu"]["free_share"]),
        )
    ]


def write(budget: dict[str, Any], directory: Path) -> None:
    """Write both files, and show the summary here and, in CI, on the run's page.

    A missed target is a warning, not a failure: runners differ from one run
    to the next, and only a lab that doesn't work should fail its run.
    """
    text = summary.render(budget)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "budget.json").write_text(json.dumps(budget, indent=2) + "\n")
    (directory / "summary.md").write_text(text)
    print(f"\n{text}\nWritten to {directory.resolve()}")
    if budget["run"]["environment"] == "ci":
        for sentence in summary.missed(budget["targets"]):
            print(f"::warning::{sentence}")
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as page:
            page.write(text)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


if __name__ == "__main__":
    sys.exit(main())
