"""Read the times and facts that `make up` leaves in its steps file.

step() and record() in platform/cluster/common.sh write it, one event per
line, its fields separated by tabs:

    <epoch> start <script> <step>
    <epoch> end <script> <step> <seconds>
    <epoch> fact <name> <value>
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def read(path: Path) -> dict[str, Any] | None:
    """The last `make up`, or None when it left no record."""
    if not path.is_file() or not path.stat().st_size:
        return None
    return parse(path.read_text())


def parse(text: str) -> dict[str, Any]:
    events = [line.split("\t") for line in text.splitlines()]
    facts: dict[str, str] = {}
    steps: list[dict[str, Any]] = []
    for _, event, *fields in events:
        match event, fields:
            case "start", [script, name]:
                # A step without an end is the one that make up died in.
                steps.append({"script": script, "name": name, "seconds": None})
            case "end", [_, _, seconds]:
                steps[-1]["seconds"] = int(seconds)
            case "fact", [name, value]:
                facts[name] = value
    first, last = int(events[0][0]), int(events[-1][0])
    return {
        "started": datetime.fromtimestamp(first, UTC).isoformat(),
        "finished": all(step["seconds"] is not None for step in steps),
        "seconds": last - first,
        # None when make up died before it knew.
        "fresh_cluster": facts["cluster"] == "created" if "cluster" in facts else None,
        "image_cache_bytes_before_pulls": _number(facts.get("image_cache_bytes")),
        "disk_free_bytes_before_pulls": _number(facts.get("disk_free_bytes")),
        "steps": steps,
    }


def _number(value: str | None) -> int | None:
    return None if value is None else int(value)
