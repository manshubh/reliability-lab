"""Judge runs that were kept once more, and put them side by side, a row for each.

A run's folder has all that its verdict was made of, and the rules here are the
same. So with another target in the SLO files, this says what the same runs
would have said.
"""

import json
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Any

from lab_load import counts, gateway, ran_on, recording, results, verdict
from lab_load.lab import LoadError
from lab_load.prometheus import Prometheus
from lab_load.results import Run
from lab_load.verdict import Missing, Verdict
from lab_slos.files import Slo

NOTES = """\
- The numbers under an SLO are burn rates. Under 0.1, the promise was kept. **Bold** is one \
that was broken, or that nobody can judge (NO DATA, missing). "Too short to say" is neither: a \
single unlucky request would have broken it.
- Another `threshold_seconds` for process-order-freshness changes nothing here: the database \
decided during the run which orders were late.
- Busy and stolen are the machine's cores, on average. On a runner, k6 is part of that. On a Mac \
it isn't, as it runs outside Docker's machine. So the two can't be compared.
- An alert "from before" was already ringing when the traffic began. A fault in this run may have \
kept it ringing.
- "-" is what nobody could find out. If that is a verdict, the reason is below."""


@dataclass
class Row:
    run: str
    # By the names of the columns. What isn't known is left out.
    cells: dict[str, str] = field(default_factory=dict)
    # Why the run, or one of its promises, has no verdict.
    gaps: list[str] = field(default_factory=list)


def kept(directory: Path) -> Run:
    """The run whose files are there, if it has a recording as well."""
    summary = directory / "k6.json"
    if not summary.is_file():
        raise LoadError(f"there is no run in {directory}: it has no {summary.name}")
    if not (directory / recording.FILE).is_file():
        raise LoadError(f"the run in {directory} has no recording ({recording.FILE})")
    try:
        return results.read(summary)
    except (ValueError, KeyError, TypeError) as error:
        raise LoadError(f"{summary} can't be used: {error!r}") from None


def judge(folder: Path, slos: Sequence[Slo]) -> Row:
    """Whatever can't be read, the rest of the row is filled all the same."""
    row, directory = Row(folder.name), folder / "baseline"
    facts, unknown = _facts(directory / ran_on.FILE)
    on = facts.get("machine")
    row.cells["Processor"] = ran_on.processor(on) if on else unknown
    try:
        run = kept(directory)
        minutes = (run.ended - run.started) / 60
        row.cells["Minutes"] = f"{minutes:.1f}"
        with recording.opened(directory / recording.FILE) as prometheus:
            row.cells |= _machine(prometheus, run) | _alerts(prometheus, run)
            # A run without its facts can't say how long it was meant to last.
            planned = facts.get("minutes") or round(minutes)
            for judged in _verdicts(prometheus, slos, run, planned):
                row.cells[judged.slo.name] = verdict.cell(judged)
                if isinstance(judged, Missing):
                    row.gaps.append(f"{judged.slo.name} is missing: {judged.why}")
    except LoadError as error:
        row.gaps.append(f"no verdict: {error}")
    # The table is made to be passed on, and a path says whose machine it was.
    row.gaps = [
        gap.replace(f"{directory}/", "").replace(f" in {directory}", "") for gap in row.gaps
    ]
    return row


def _facts(file: Path) -> tuple[dict[str, Any], str]:
    """What the run wrote down about itself, and what to say of the machine without it."""
    try:
        facts = json.loads(file.read_text())
    except FileNotFoundError:
        return {}, f"no `{file.name}`"
    except OSError, ValueError:
        facts = None
    if not isinstance(facts, dict):
        return {}, f"`{file.name}` can't be read"
    return facts, "-"


def _verdicts(
    prometheus: Prometheus, slos: Sequence[Slo], run: Run, minutes: int
) -> list[Verdict | Missing]:
    """The run's own had one only if all of this was in order."""
    if problems := results.problems(run, minutes):
        raise LoadError(f"the traffic wasn't sent as planned: {'; '.join(problems)}")
    if minutes == 1:
        raise LoadError("the first minute isn't judged, and there was no other")
    for journey, limit_ms in counts.limits_ms(slos).items():
        # Another limit than the run had costs that promise alone (see counts.py).
        with suppress(gateway.NoBucket):
            gateway.seen(prometheus, {journey: limit_ms}, run)
    return [counts.judge(prometheus, slo, run) for slo in slos]


def _machine(prometheus: Prometheus, run: Run) -> dict[str, str]:
    try:
        use = ran_on.use(prometheus, run)
    except LoadError:
        return {}
    return {"Busy": f"{use.busy:.2f} of {use.cpus}", "Stolen": f"{use.stolen:.2f}"}


def _alerts(prometheus: Prometheus, run: Run) -> dict[str, str]:
    """Which began to ring during the run, and how many were ringing already."""
    # An alert that doesn't ring has no series. The rules beside it always do.
    rules = prometheus.samples('{__name__=~"slo:.+"}', since=run.prepared)
    if not ran_on.all_along(rules, run):
        return {}
    began: set[str] = set()
    before: set[str] = set()
    for series in prometheus.series('ALERTS{alertstate="firing"}', since=run.prepared):
        times = [at for at, _ in series["values"]]
        # After a gap, it rang anew.
        starts = [b for a, b in pairwise([0, *times]) if b - a > recording.AFTERLIFE_SECONDS]
        (before if starts[-1] < run.started else began).add(series["metric"]["alertname"])
    rang = ", ".join(sorted(began)) or "none"
    if old := before - began:
        rang += f" (from before: {', '.join(sorted(old))})"
    return {"Alerts that rang": rang}


def table(rows: Sequence[Row], slos: Sequence[Slo]) -> str:
    left = ["Run", "Processor"]
    right = ["Minutes", *(slo.name for slo in slos), "Busy", "Stolen"]
    columns = [*left, *right, "Alerts that rang"]
    lines = [columns, *([row.run, *(row.cells.get(c, "-") for c in columns[1:])] for row in rows)]
    text = [f"| {' | '.join(cells)} |" for cells in lines]
    text.insert(1, f"| {' | '.join(['---'] * len(left) + ['---:'] * len(right) + ['---'])} |")
    reasons = [f"- **{row.run}:** {gap}" for row in rows for gap in row.gaps]
    return "\n".join([*text, "", NOTES, *reasons])
