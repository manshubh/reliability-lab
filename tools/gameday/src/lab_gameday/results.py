"""What is left of a run once the lab is gone: result.json, fault.json and results.json.

They are made from what an experiment's folder has already, the journal, the
alerts and the state of the cluster, and from its verdict. The lab isn't asked, so
whoever has the folder can make them again.

What nobody knows is null. It is never left out, and never a 0.
"""

import json
from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal, get_args

from pydantic import AwareDatetime, Field, PlainSerializer, WithJsonSchema

from lab_gameday.model import Crash, Experiment, Fault, Fields, Outage, SloCheck
from lab_gameday.outcome import CheckResult, Kind, Outcome, is_number
from lab_gameday.sink import Ring, rings
from lab_gameday.verdict import Verdict, Word


def _written(moment: datetime) -> str:
    """As the alert sink writes a time: 2026-01-31T09:30:00.125Z."""
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


type Moment = Annotated[
    AwareDatetime,
    PlainSerializer(_written, when_used="json"),
    WithJsonSchema({"type": "string", "format": "date-time"}),
]


# What a step has to say that was stopped in the middle of, or whose words are damaged.
_UNREAD = "not known: it was stopped in the middle, or the journal is damaged"


class Rang(Fields):
    """One time that an alert rang, as the alert sink saw it, which is where a phone would be."""

    alert: str
    began: Moment = Field(description="when Prometheus first saw a reason for it")
    reached: Moment = Field(description="when the sink first heard of it")
    ended: Moment | None = Field(
        description="when the sink heard that it was over. null: not for as long as anybody looked"
    )


class Timeline(Fields):
    """When it happened. null: it didn't, or nobody knows when."""

    clean_from: Moment | None = Field(description="the start of the clean minutes")
    clean_to: Moment | None = Field(description="their end")
    broke: Moment | None = Field(
        description="just before the fault was applied, for a crash the first time"
    )
    took_effect: Moment | None = Field(description="when a probe of our own first saw it")
    repaired: Moment | None = Field(description="when the fault had been taken away")
    seen_gone: Moment | None = Field(description="when what it broke was seen to be whole again")
    recovered: Moment | None = Field(
        description="from when on users were served as before, for 30 s at least"
    )
    alerts: list[Rang] | None = Field(
        description="every alert that reached the sink, the first one first. "
        "null: what the sink got wasn't kept"
    )


class Numbers(Fields):
    """What is compared from run to run, beside the `value` of each check."""

    seconds_to_recovery: float | None = Field(
        description="from `repaired` to `recovered`. null: nobody saw that"
    )
    seconds_to_alert: dict[str, float | None] | None = Field(
        description="for each alert that began after `broke`, from there to the first time that it "
        "reached the sink, by two clocks that are up to 1 s apart. null for one that the "
        "experiment's file names and that didn't come. null for all: nothing broke, or what the "
        "sink got wasn't kept"
    )
    peak_burn: dict[str, float | None] = Field(
        description="for each SLO with a check, its highest burn rate over 2 minutes that lie in "
        "the fault, by the gateway's count or the users', whichever is worse. null: not known"
    )


class Result(Fields):
    """What one experiment showed."""

    experiment: str
    variant: str | None = Field(description="which protection was off. null: none")
    quiet_minutes: float | None = Field(
        description="how many minutes had to be clean before anything was broken. With fewer than "
        "usual, it was a quick try and proves nothing: a flag says so. null: not known"
    )
    verdict: Word = Field(
        description="error: nothing was learned about the lab, whatever the numbers say"
    )
    reason: str
    flags: list[str] = Field(description="what to look at, although it doesn't change the verdict")
    checks: list[CheckResult] = Field(description="every check that was judged, and no other")
    timeline: Timeline
    numbers: Numbers


class Step(Fields):
    """What one step did, in its own words."""

    at: Moment | None = Field(
        description="when it was done; for a break, just before. null: it wasn't, or nobody knows"
    )
    ok: bool | None = Field(description="null: it wasn't run, or was stopped in the middle")
    said: str


class FaultRecord(Fields):
    """What was broken, and everything that was done about it.

    For a crash, `broke` and `took_effect` have a step for each kill. The other two
    have one more than was needed: at the end, whatever happened, it is all put back
    again.
    """

    experiment: str
    variant: str | None
    fault: Fault
    broke: list[Step]
    took_effect: list[Step]
    repaired: list[Step]
    seen_gone: list[Step]


class Results(Fields):
    """A whole run: one game day, with all its experiments."""

    schema_version: Literal[1]
    run: dict[str, str | bool | None] | None = Field(
        description="as in run.json: the commit, whether anything wasn't committed (`dirty`), and "
        "where it ran"
    )
    machine: dict[str, str | int | None] | None = Field(description="as in run.json")
    started: Moment
    ended: Moment
    verdicts: dict[Word, int] = Field(description="how many experiments have each verdict")
    experiments: list[Result]
    without_result: list[str] = Field(
        description="the experiments that were planned and aren't among them: the run was stopped "
        "before they began, or what they showed is lost"
    )
    alerts_never_rung: list[str] | None = Field(
        description="the alerts that no experiment of this run made ring, so nobody knows whether "
        "they work. One that began before the fault doesn't count. null: not known, as an "
        "experiment's alerts weren't kept"
    )
    failures: list[str] = Field(
        description="what went wrong beside the experiments, such as traffic that wasn't sent as "
        "planned, or evidence that is missing. The verdicts don't know of it. []: nothing"
    )


def write(
    folder: Path, experiment: Experiment, variant: str | None, journal: Any, verdict: Verdict
) -> Result:
    """Write fault.json and result.json. Any journal will do, a broken one or None too."""
    steps = _steps(journal)

    def said(kind: Kind) -> list[Step]:
        return [step for its_kind, step in steps if its_kind == kind]

    fault = FaultRecord(
        experiment=experiment.id,
        variant=variant,
        fault=experiment.fault,
        broke=said("break"),
        took_effect=said("took-effect"),
        repaired=said("repair"),
        seen_gone=said("is-gone"),
    )
    _save(folder / "fault.json", fault)

    def first(kind: Kind) -> datetime | None:
        return next((step.at for step in said(kind) if step.ok and step.at), None)

    broke, clean_to, quiet = first("break"), first("clean"), _quiet_minutes(journal)
    records = _alerts(folder)
    timeline = Timeline(
        clean_from=None
        if clean_to is None or quiet is None
        else clean_to - timedelta(minutes=quiet),
        clean_to=clean_to,
        broke=broke,
        took_effect=first("took-effect"),
        # The way back repairs whatever happened, also what was never broken.
        repaired=broke and first("repair"),
        seen_gone=broke and first("is-gone"),
        recovered=first("recover"),
        alerts=None if records is None else _rang(rings(records), broke),
    )
    result = Result(
        experiment=experiment.id,
        variant=variant,
        quiet_minutes=quiet,
        verdict=verdict.verdict,
        reason=verdict.reason,
        flags=[*verdict.flags, *_not_by_us(folder, experiment, variant)],
        checks=[*verdict.checks],
        timeline=timeline,
        numbers=_numbers(experiment, timeline, verdict.checks),
    )
    _save(folder / "result.json", result)
    return result


def write_all(
    folder: Path,
    planned: Sequence[str],
    start: float,
    end: float,
    alerts: Collection[str],
    failures: Iterable[str],
) -> Results:
    """Write results.json, from the results of all experiments that were `planned`.

    Those are the names of their folders, in the order of the run. `alerts` are the
    names of all alerts that there are. `failures` are what went wrong beside the
    experiments, in sentences.
    """
    results = {name: _result(folder / name) for name in planned}
    known = [result for result in results.values() if result]
    begun = [result for name, result in results.items() if (folder / name).is_dir()]
    heard = all(result and result.timeline.alerts is not None for result in begun)
    rang = {ring.alert for result in known for ring in _made_ring(result.timeline)}
    facts = _read(folder / "run.json") or {}
    found = Counter(result.verdict for result in known)
    everything = Results(
        schema_version=1,
        run=facts.get("run"),
        machine=facts.get("machine"),
        started=_moment(start),
        ended=_moment(end),
        verdicts={word: found[word] for word in get_args(Word.__value__)},
        experiments=known,
        without_result=[name for name, result in results.items() if not result],
        alerts_never_rung=[name for name in alerts if name not in rang] if heard else None,
        # This gets published, and a path says whose machine it was.
        failures=[
            failure.replace(f"{folder}/", "").replace(str(Path.home()), "~") for failure in failures
        ],
    )
    _save(folder / "results.json", everything)
    return everything


def _result(folder: Path) -> Result | None:
    try:
        return Result.model_validate_json((folder / "result.json").read_text(encoding="utf-8"))
    except FileNotFoundError, ValueError:
        return None


def _steps(journal: Any) -> list[tuple[Any, Step]]:
    """The kind of every step and what it said, those of the way back last."""
    steps = []
    for part in ("run", "rollbacks"):
        entries = journal.get(part) if isinstance(journal, dict) else None
        for entry in entries if isinstance(entries, list) else []:
            try:
                kind = entry["activity"]["kind"]
            except KeyError, TypeError:
                continue
            try:
                outcome = Outcome.from_json(entry["output"])
                at = None if outcome.at is None else _moment(outcome.at)
                step = Step(at=at, ok=outcome.ok, said=outcome.said)
            except KeyError, ValueError:
                step = Step(at=None, ok=None, said=_UNREAD)
            steps.append((kind, step))
    return steps


def _quiet_minutes(journal: Any) -> float | None:
    try:
        steps = journal["experiment"]["method"]
        [clean] = [step["provider"] for step in steps if step["kind"] == "clean"]
        minutes = clean["arguments"]["minutes"]
    except KeyError, TypeError, ValueError:
        return None
    return minutes if is_number(minutes) else None


def _numbers(experiment: Experiment, timeline: Timeline, checks: Iterable[CheckResult]) -> Numbers:
    broke, repaired, recovered = timeline.broke, timeline.repaired, timeline.recovered
    to_alert = None
    if broke and timeline.alerts is not None:
        to_alert = dict.fromkeys(alert.alert for alert in experiment.alerts)
        for rang in _made_ring(timeline):
            if to_alert.get(rang.alert) is None:
                to_alert[rang.alert] = _seconds(broke, rang.reached)
    values = {check.id: check.value for check in checks}
    slos = {check.slo: check.id for check in experiment.checks if isinstance(check, SloCheck)}
    return Numbers(
        seconds_to_recovery=_seconds(repaired, recovered) if repaired and recovered else None,
        seconds_to_alert=to_alert,
        peak_burn={slo: values.get(id) for slo, id in slos.items()},
    )


def _rang(rings: Iterable[Ring], broke: datetime | None) -> list[Rang]:
    return [
        Rang(
            alert=ring.alert,
            began=_moment(ring.began),
            reached=_moment(ring.reached),
            ended=None if ring.ended is None else _moment(ring.ended),
        )
        for ring in rings
        # One that was over before the fault, of which only the end came later.
        if not (broke and ring.over is not None and _moment(ring.over) < broke)
    ]


def _made_ring(timeline: Timeline) -> list[Rang]:
    """The alerts that the fault may have made ring. No other began after it."""
    broke = timeline.broke
    return [rang for rang in timeline.alerts or [] if broke and rang.began >= broke]


def _not_by_us(folder: Path, experiment: Experiment, variant: str | None) -> list[str]:
    """A flag, if a container died or a pod was replaced that the experiment left alone.

    It may be a worker that ran out of memory, and every check can hold all the same.
    """
    state = _read(folder / "cluster-state.json") or {}
    if not (state.get("start") and state.get("end")):
        # The experiment isn't over yet, or evidence is missing, which is a failure already.
        return []
    before, after = (
        {(pod["namespace"], pod["name"], pod["created"]): pod["containers"] for pod in when["Pod"]}
        for when in (state["start"], state["end"])
    )
    # In the app, each container is called like its service.
    ours = {*experiment.variant(variant).set} if variant else set()
    if isinstance(experiment.fault, Crash):
        ours.add(experiment.fault.service)
    spared = {"app"} if isinstance(experiment.fault, Outage) else {"app", "gateway"}
    found = []
    for (namespace, pod, created), containers in after.items():
        if namespace not in spared or pod == "gameday-probe" or ours & containers.keys():
            continue
        was = before.get((namespace, pod, created))
        if was is None:
            found.append(f"{pod} is a new pod")
        for name, now in containers.items():
            # null: a new pod that has no container yet.
            if (now["restartCount"] or 0) > (was[name]["restartCount"] or 0 if was else 0):
                ended = (now["lastState"] or {}).get("terminated", {})
                why = ended.get("reason", "nobody knows why")
                found.append(f"the container {name} of {pod} restarted ({why})")
    return [f"not the experiment's doing: {', '.join(found)}"] if found else []


def _alerts(folder: Path) -> list[dict[str, Any]] | None:
    records = _read(folder / "alerts.json")
    return records if isinstance(records, list) else None


def _read(file: Path) -> Any:
    """What is in it. None if it isn't there or was cut off: then that is what nobody knows."""
    try:
        return json.loads(file.read_text(encoding="utf-8"))
    except FileNotFoundError, ValueError:
        return None


def _moment(at: float) -> datetime:
    # To the millisecond, as it is written, so that whoever reads it gets the same.
    return datetime.fromtimestamp(round(at, 3), UTC)


def _seconds(start: datetime, end: datetime) -> float:
    return (end - start).total_seconds()


def _save(file: Path, what: Fields) -> None:
    file.write_text(what.model_dump_json(by_alias=True, indent=2) + "\n", encoding="utf-8")
