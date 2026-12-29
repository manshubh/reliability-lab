"""Print a whole run before it happens, for a person.

Everything is read from the translated run, the same one that the engine would
get, so what is shown can't differ from what is done.
"""

import textwrap
from collections.abc import Iterator, Sequence

from lab_gameday.translate import ABORT_EVERY_SECONDS, Json, only_a_try

_WIDTH = 100
_ABOUT = (
    "TIME counts from the moment when the lab is broken. LIMIT is the longest that a step may "
    "take. The checks have no time: they begin once users are served as before. What a burn rate "
    "is: docs/slos.md. How the rest is measured: tools/gameday/src/lab_gameday/measures.py."
)


def show(run: Json) -> str:
    """The run step by step, and when it would stop."""
    [made_from] = run["extensions"]
    variant = f", variant {made_from['variant']}" if made_from["variant"] else ""
    lines = [
        f"{made_from['experiment']}{variant}: {run['title']}",
        *_wrapped(run["description"]),
        *([f"QUIET: {only_a_try(made_from['quiet'])}"] if made_from["quiet"] else []),
        "",
        *_wrapped(_ABOUT),
        "",
        "    TIME   LIMIT  STEP",
        *_steps(run["method"]),
        "",
        "At the end, whatever happened, once more:",
        *_steps(run["rollbacks"], timed=False),
        "",
        "It stops at once, and the lab is put back, when",
    ]
    for control in run["controls"]:
        for abort in control["provider"]["arguments"]["probes"]:
            asked = f"asked every {ABORT_EVERY_SECONDS} s of the fault"
            lines += _wrapped(f"{abort['name']}, or nobody can say ({asked})", "  - ")
    lines.append("  - a step before the checks fails, or takes longer than its limit")
    lines.append("  - somebody presses Ctrl-C")
    return "\n".join(lines)


def _steps(steps: Sequence[Json], timed: bool = True) -> Iterator[str]:
    """One step a line, with the time that it is planned for. Only waiting takes any."""
    # What comes before the first break waits for the clean minutes, and for nothing else.
    now = -sum(step["provider"]["arguments"].get("minutes", 0) * 60 for step in steps)
    for step in steps:
        arguments = step["provider"]["arguments"]
        now = arguments.get("at", now)
        time = _clock(now, sign=True) if timed and step["kind"] != "check" else ""
        limit = _clock(arguments["time_limit"])
        yield from _wrapped(step["name"], f"{time:>8} {limit:>7}  {step['kind']:13}")
        now = arguments.get("until", 0 if "minutes" in arguments else now)


def _clock(seconds: float, sign: bool = False) -> str:
    minutes, rest = divmod(round(abs(seconds)), 60)
    mark = "" if not sign or not seconds else "-" if seconds < 0 else "+"
    return f"{mark}{minutes}:{rest:02}"


def _wrapped(text: str, before: str = "") -> list[str]:
    return textwrap.wrap(text, _WIDTH, initial_indent=before, subsequent_indent=" " * len(before))
