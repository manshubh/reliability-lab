"""Read a game day's folder: what every page and every draft is made from.

The files are described where they are written (lab_gameday.results). Whatever is
missing, damaged or can't be true is said in words, and the rest is read all the same:
a run that went wrong is the one that people want to read about.
"""

import json
import re
import sys
import traceback
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from lab_gameday.evidence import SERVICES, STATE
from lab_gameday.measures import MEASURES
from lab_gameday.model import Crash, Experiment, Fields
from lab_gameday.results import FaultRecord, Result, Results, Timeline
from lab_report.words import span
from lab_slos.files import Slo, SloError
from lab_slos.files import load as load_slos

# What an experiment and a variant can be called (lab_gameday.model). A name becomes a
# folder, a file and a link, so nothing else may get that far.
_EXPERIMENT = re.compile(r"e[0-9]{2}(-[a-z0-9]+)+")
_VARIANT = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")

# What every experiment leaves besides fault.json, journal.json and the recording. Those
# are read, and whoever reads them says what is wrong with them.
_KEPT = (
    *("result.json", "engine.log", "alerts.json", "k8s-events.json", STATE),
    *(f"logs/{service}.jsonl.gz" for service in SERVICES),
)

# The alert sink, Prometheus and this machine have clocks of their own.
_CLOCKS_APART_SECONDS = 2
_DAY_SECONDS = 86_400


class ReportError(Exception):
    """Something can't be told, and why. One sentence for a person."""


@dataclass(frozen=True)
class Shown:
    """One experiment of the run."""

    # Where its evidence is. The folder's name is the experiment's, with its variant.
    folder: Path
    result: Result
    # None: fault.json is missing or damaged.
    fault: FaultRecord | None
    # A title of a few words, and what was expected to happen. Both as they were at
    # the time of the run. None: nobody knows any more.
    name: str
    hypothesis: str | None
    # What was to be done to the lab, and what was switched off for it, in the words of
    # the run's own steps. None: nobody knows, or nothing was switched off.
    broke: str | None
    without: str | None
    # The checks of its own file, by their ids: as they stood there, and what each looks
    # at, in words. An id says too little to somebody who hasn't read the file. One that
    # nobody knows isn't in there. These are today's words. Whether they were true for the
    # run as well, only its recording can tell (series.looked_at).
    asked: Mapping[str, Mapping[str, Any]]
    looked_at: Mapping[str, str]
    # What can't all be true at once, a sentence for each. With any of these, nobody
    # should believe its verdict.
    contradictions: Sequence[str]
    # What is missing of its evidence, a sentence for each. Whoever reads the recording
    # says it if that is the one.
    missing: Sequence[str]


@dataclass(frozen=True)
class Refused:
    """An experiment that can't be shown."""

    name: str
    why: str


@dataclass(frozen=True)
class Run:
    """One game day."""

    folder: Path
    results: Results
    # Whether results.json is there, which is written last. If not, it was put together
    # from what each experiment left, and nobody knows what else was planned.
    whole: bool
    # None: nobody knows. Then `results` doesn't know it either.
    began: datetime | None
    ended: datetime | None
    # In the order in which they were run.
    shown: Sequence[Shown]
    refused: Sequence[Refused]
    # As the files are now, by their names.
    slos: Mapping[str, Slo]
    # What is missing of the run's own files, or can't be true, a sentence for each.
    missing: Sequence[str]


def load(folder: Path, slos: Path, experiments: Path) -> Run:
    """Raise ReportError if there is nothing in the folder to report about."""
    if not folder.is_dir():
        raise ReportError(f"there is no folder {folder}")
    try:
        promises = {slo.name: slo for slo in load_slos(slos)}
    except (SloError, OSError) as error:
        raise ReportError(f"the SLO files can't be used: {error}") from None
    began: datetime | None
    ended: datetime | None
    try:
        results = _model(Results, folder / "results.json")
    except ReportError as error:
        whole = False
        results, missing = _put_together(folder, str(error))
        moments = [at for result in results.experiments for at in _moments(result.timeline)]
        began, ended = min(moments, default=None), max(moments, default=None)
    else:
        whole = True
        missing = list(_wrong_with(results))
        began, ended = results.started, results.ended

    shown: list[Shown] = []
    refused = []
    for result in results.experiments:
        name = f"{result.experiment}--{result.variant}" if result.variant else result.experiment
        why = _unfit(result)
        if name in [each.folder.name for each in shown]:
            why = "It is there twice. Only the first one is shown."
        if why:
            refused.append(Refused(name, why))
            continue
        try:
            shown.append(_shown(folder / name, result, experiments, began, ended))
        except Exception as error:
            # Something that nobody thought of. The others are worth telling all the same.
            traceback.print_exception(error, file=sys.stderr)
            refused.append(Refused(name, f"It can't be told: {type(error).__name__}."))
    return Run(folder, results, whole, began, ended, shown, refused, promises, missing)


def cut_short(shown: Shown) -> str | None:
    """Say so if less was done to the lab than was planned. None: no, or nobody knows."""
    if shown.fault is None or shown.result.timeline.broke is None:
        return None
    fault, lasted, instead = shown.fault.fault, lasting(shown), None
    # It takes a moment to break something, and to repair it.
    if lasted is not None and lasted < fault.duration - 5:
        instead = f"{span(lasted)} instead of {span(fault.duration)}"
    if isinstance(fault, Crash):
        done, planned = kills(shown.fault), int(fault.duration // fault.every)
        if done < planned:
            said = f"It was cut short: {done} of {planned} kills were done"
            return f"{said}, in {instead}." if instead else f"{said}."
    return f"It was cut short: it lasted {instead}." if instead else None


def kills(fault: FaultRecord) -> int:
    """How many of a crash's kills were done, and not only planned."""
    return sum(step.ok is True for step in fault.broke)


def lasting(shown: Shown) -> float | None:
    """For how many seconds the lab was broken. None: nobody knows."""
    broke, repaired = shown.result.timeline.broke, shown.result.timeline.repaired
    if broke is None or repaired is None or shown.contradictions:
        return None
    return _seconds(broke, repaired)


# The run


def _put_together(folder: Path, why: str) -> tuple[Results, list[str]]:
    """What results.json would say, as far as the experiments' own files tell it."""
    known: list[Result] = []
    without = []
    for each in sorted(path for path in folder.iterdir() if path.is_dir()):
        try:
            known.append(_model(Result, each / "result.json"))
        except ReportError:
            # Any other folder has no log of the engine.
            if (each / "engine.log").exists():
                without.append(each.name)
    if not known and not without:
        raise ReportError(f"{why} Nothing else in {folder.name} says what happened, either.")
    # One without any time was never broken, and nobody knows when that was. It comes last.
    known.sort(key=lambda result: (not (at := _moments(result.timeline)), min(at, default=None)))
    run, machine, said = _facts(folder)
    results = Results.model_construct(
        schema_version=1,
        run=run,
        machine=machine,
        # Nobody knows. The type says that they are always there, and in a file they are.
        started=None,
        ended=None,
        verdicts=dict(Counter(result.verdict for result in known)),
        experiments=known,
        without_result=without,
        alerts_never_rung=None,
        failures=[],
    )
    return results, [
        f"{why} It is written last. So the run was stopped before its end, or the file is lost. "
        "Nobody knows what else was planned, and what went wrong beside the experiments.",
        *said,
    ]


def _facts(folder: Path) -> tuple[dict[str, Any] | None, dict[str, Any] | None, list[str]]:
    """What run.json says of the commit and of the machine, and what is wrong with it."""
    facts = _json(folder / "run.json")

    def of(key: str) -> dict[str, Any] | None:
        given = facts.get(key) if isinstance(facts, dict) else None
        plain = isinstance(given, dict) and all(
            each is None or isinstance(each, (str, int)) for each in given.values()
        )
        return given if plain else None

    run, machine = of("run"), of("machine")
    if run and machine:
        return run, machine, []
    said = "run.json is missing or damaged. So nobody knows which commit ran, or on what machine."
    return run, machine, [said]


def _wrong_with(results: Results) -> Iterator[str]:
    counted = Counter(result.verdict for result in results.experiments)
    if {word: many for word, many in results.verdicts.items() if many} != counted:
        yield "results.json counts other verdicts than those of its experiments."
    # No recording is longer than a day, and so no run.
    if not 0 <= _seconds(results.started, results.ended) <= _DAY_SECONDS:
        yield "In results.json, the run's start and its end can't both be right."
    if not results.experiments and not results.without_result:
        yield "results.json names no experiment."


# One experiment


def _unfit(result: Result) -> str | None:
    fits = _EXPERIMENT.fullmatch(result.experiment) and (
        result.variant is None or _VARIANT.fullmatch(result.variant)
    )
    return None if fits else "No experiment can be called that. So nothing was read for it."


def _shown(
    folder: Path,
    result: Result,
    experiments: Path,
    began: datetime | None,
    ended: datetime | None,
) -> Shown:
    missing = []
    if not folder.is_dir():
        missing.append("Its folder is gone, and all of its evidence with it.")
    elif gone := [name for name in _KEPT if not (folder / name).is_file()]:
        missing.append(f"Of its files, there is no {', no '.join(gone)}.")
    fault = None
    try:
        fault = _model(FaultRecord, folder / "fault.json")
    except ReportError as error:
        missing.append(f"{error} So nobody knows what was done to the lab, step by step.")
    if result.timeline.alerts is None:
        missing.append(
            "What reached the alert sink wasn't kept. So nobody knows which alerts rang."
        )
    name, hypothesis = result.experiment, None
    planned = _planned(folder)
    if planned:
        name, hypothesis = planned["title"], planned["description"]
    else:
        said = "journal.json is missing or damaged."
        try:
            file = experiments / f"{result.experiment}.yaml"
            experiment = Experiment.model_validate(yaml.safe_load(file.read_bytes()))
            name, hypothesis = experiment.name, experiment.summary
            said += " So what was expected is told by the experiment's file as it is now."
        except OSError, yaml.YAMLError, ValidationError:
            said += " And the experiment has no file now. So nobody knows what was expected."
        missing.append(said)
    steps = {step["kind"]: step["name"] for step in planned["method"]} if planned else {}
    broke = steps.get("break")
    asked = _asked(planned)
    return Shown(
        folder=folder,
        result=result,
        fault=fault,
        name=name,
        hypothesis=hypothesis,
        # The last kill of six says "(6 of 6)".
        broke=broke and re.sub(r" \(\d+ of \d+\)$", "", broke),
        without=steps.get("variant"),
        asked=asked,
        looked_at={id: words for id, check in asked.items() if (words := _looks_at(check))},
        contradictions=list(_contradictions(folder, result, fault, began, ended)),
        missing=missing,
    )


def _contradictions(
    folder: Path,
    result: Result,
    fault: FaultRecord | None,
    began: datetime | None,
    ended: datetime | None,
) -> Iterator[str]:
    """What the runner never writes. So a file was changed or mixed up, or the runner has a bug."""
    yield from _against_its_checks(result)
    try:
        if _model(Result, folder / "result.json") != result:
            yield "results.json and result.json don't say the same about it."
    except ReportError:
        # Then there is nothing to compare, and what is missing is told elsewhere.
        pass
    if fault and (fault.experiment, fault.variant) != (result.experiment, result.variant):
        yield f"Its fault.json is that of {fault.experiment}."
    wrong = list(_against_each_other(result.timeline))
    if _some_are_outside(result.timeline, began, ended):
        wrong.append("something happened outside of the run")
    if wrong:
        yield f"Its times contradict each other: {', and '.join(wrong)}."
    # These are worked out from the times. If those are wrong, that is told already.
    elif not _fits(result):
        yield "Its key figures don't fit its times."


def _against_its_checks(result: Result) -> Iterator[str]:
    """What each verdict needs is in lab_gameday.verdict."""
    said, times = f"Its verdict is {result.verdict}, and", result.timeline
    failed = [check.id for check in result.checks if check.holds is False]
    unknown = [check.id for check in result.checks if check.holds is None]
    match result.verdict:
        case "pass" | "xpass":
            if failed:
                yield f"{said} it has checks that didn't hold: {', '.join(failed)}."
            if unknown:
                yield f"{said} it has checks without an answer: {', '.join(unknown)}."
            if not result.checks:
                yield f"{said} it has no checks."
            if None in (times.broke, times.repaired, times.recovered):
                yield f"{said} the break, the repair or the recovery was never seen."
        case "xfail" if not failed:
            yield f"{said} it has no check that didn't hold."
        case "skipped" if times.broke or result.checks:
            yield f"{said} something was broken, or checked."


def _against_each_other(times: Timeline) -> Iterator[str]:
    order = (
        ("the clean minutes were over", times.clean_to, "they began", times.clean_from),
        ("the lab was broken", times.broke, "the clean minutes were over", times.clean_to),
        ("the fault was seen", times.took_effect, "the lab was broken", times.broke),
        ("the lab was repaired", times.repaired, "it was broken", times.broke),
        ("the lab was seen to be whole", times.seen_gone, "it was repaired", times.repaired),
        ("users were served as before", times.recovered, "the repair", times.repaired),
    )
    for later, then, earlier, first in order:
        if first and then and then < first:
            yield f"{later} before {earlier}"
    for ring in times.alerts or []:
        for first, then in ((ring.began, ring.reached), (ring.reached, ring.ended)):
            if then and _seconds(first, then) < -_CLOCKS_APART_SECONDS:
                yield f"{ring.alert} was heard of, or was over, before it began"
                break


def _some_are_outside(times: Timeline, began: datetime | None, ended: datetime | None) -> bool:
    """An alert can have begun before the run. Everything else happened in it."""
    if began is None or ended is None:
        return False
    moments = _moments(times)
    return any(at < began or _seconds(ended, at) > _CLOCKS_APART_SECONDS for at in moments)


def _fits(result: Result) -> bool:
    """Whether its numbers are what its times give (`_numbers` in lab_gameday.results)."""
    times, numbers = result.timeline, result.numbers
    took = None
    if times.broke and times.repaired and times.recovered:
        took = _seconds(times.repaired, times.recovered)
    rang: dict[str, float] = {}
    for ring in times.alerts or []:
        if times.broke and ring.began >= times.broke:
            rang.setdefault(ring.alert, _seconds(times.broke, ring.reached))
    to_alert = numbers.seconds_to_alert or {}
    known = {name: at for name, at in to_alert.items() if at is not None}
    quiet = result.quiet_minutes
    if times.clean_from and times.clean_to:
        quiet = _seconds(times.clean_from, times.clean_to) / 60
    return (
        _same(numbers.seconds_to_recovery, took)
        and (numbers.seconds_to_alert is None) == (times.broke is None or times.alerts is None)
        and known.keys() == rang.keys()
        and all(_same(at, rang[name]) for name, at in known.items())
        and _same(result.quiet_minutes, quiet)
        and (quiet is None or quiet > 0)
    )


def _same(one: float | None, other: float | None) -> bool:
    """The times are written with three digits after the second, so a little may be off."""
    if one is None or other is None:
        return one is other
    return abs(one - other) < 0.01


def _moments(timeline: Timeline) -> list[datetime]:
    """When something happened, as the runner and the sink noted it."""
    rang = [at for ring in timeline.alerts or [] for at in (ring.reached, ring.ended)]
    own = [at for name, at in timeline if name != "alerts"]
    return [at for at in (*own, *rang) if at]


def _seconds(start: datetime, end: datetime) -> float:
    return (end - start).total_seconds()


# What the engine was given


def _planned(folder: Path) -> dict[str, Any] | None:
    """None unless everything is there that is read of it."""
    journal = _json(folder / "journal.json")
    try:
        planned = journal["experiment"]
        texts = [planned["title"], planned["description"]]
        texts += [step[key] for step in planned["method"] for key in ("kind", "name")]
    except LookupError, TypeError:
        return None
    return planned if all(isinstance(text, str) for text in texts) else None


def _asked(planned: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Its own checks. Of those that every experiment has, the engine got only the names."""
    asked = {}
    for step in planned["method"] if planned else []:
        try:
            check = step["provider"]["arguments"]["check"]
            asked[str(check["id"])] = dict(check)
        except LookupError, TypeError, ValueError:
            continue
    return asked


def _looks_at(check: Mapping[str, Any]) -> str | None:
    match check:
        case {"slo": str(slo)}:
            return f"the burn rate of {slo}"
        case {"measure": str(measure)} if measure in MEASURES:
            return f"the {MEASURES[measure].description}"
        case {"recovered": _}:
            return "the time until users are served as before"
    return None


# Files


def _model[T: Fields](model: type[T], file: Path) -> T:
    try:
        return model.model_validate_json(file.read_bytes())
    except FileNotFoundError, NotADirectoryError:
        raise ReportError(f"{file.name} is missing.") from None
    except ValueError, OSError:
        raise ReportError(
            f"{file.name} is damaged, or another version of the lab wrote it."
        ) from None


def _json(file: Path) -> Any:
    """None if it isn't there, was cut off, or has text that nobody could write again."""
    try:
        read = json.loads(file.read_bytes())
        # "\ud800" is half a letter. JSON can have that, and a page can't.
        json.dumps(read, ensure_ascii=False).encode()
    except OSError, ValueError, RecursionError:
        return None
    return read
