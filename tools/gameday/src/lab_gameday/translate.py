"""Turn an experiment into a run for Chaos Toolkit.

The result is JSON in Chaos Toolkit's own format: everything that will happen,
in its order, with every time and limit. `gameday show` prints it, the engine
runs it, and the journal keeps it. No lab is asked, and the same experiment
always gives the same run.

Whoever knows Chaos Toolkit may miss three things. There is no steady-state
hypothesis: it ends at its first probe that isn't met, so nobody would learn what
else was broken. Here, checks are steps. There is no `timeout`: on a Python step,
Chaos Toolkit accepts it and ignores it, so each step gets its `time_limit` as an
argument. And there are no `pauses`: one that comes after a step isn't cut short
when the run is stopped, so the repair would wait for its end.
"""

from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from lab_gameday.model import (
    STANDARD_CHECKS,
    Abort,
    Crash,
    Delay,
    ExpectedAlert,
    Experiment,
    Fault,
    Fields,
    MeasureCheck,
    Partition,
    RecoveredCheck,
    SloCheck,
    spelled,
)
from lab_gameday.outcome import Kind

type Json = dict[str, Any]

CLEAN_MINUTES = 12
# How much longer to wait until the last minutes were clean, before giving up.
MORE_CLEAN_MINUTES = 5
# How long to wait for the recovery, from the repair on. An order that has completed
# by then isn't lost, either.
RECOVERY_SECONDS = 300
# How long an alert may still ring, from the recovery on.
ALERTS_END_SECONDS = 180
ABORT_EVERY_SECONDS = 5

type Quiet = int | None

# What a step may take on top of the time that it waits on purpose: to look at
# something, to change something, and to have pods replaced.
_LOOK, _CHANGE, _RESTART = 30, 60, 180


def translate(experiment: Experiment, variant: str | None = None, quiet: Quiet = None) -> Json:
    """The whole run of an experiment as it is, or of one of its variants.

    `quiet` is for trying things out: so many clean minutes instead of 12. An
    alert may then ring for what was there before the fault, or ring too early.
    """
    # Exactly an int: 2.0 and True come out of a damaged journal, and would do.
    if quiet is not None and (type(quiet) is not int or not 0 < quiet < CLEAN_MINUTES):
        raise ValueError(
            f"QUIET must be a whole number from 1 to {CLEAN_MINUTES - 1}, or left out for the "
            f"full {CLEAN_MINUTES} clean minutes, got {quiet!r}"
        )
    minutes = quiet or CLEAN_MINUTES
    _, _, remove, is_gone = _in_words(experiment.fault)
    fault, until = _json(experiment.fault), experiment.fault.duration
    repair = [
        _step("repair", remove, _CHANGE, fault=fault),
        _step("is-gone", is_gone, _RESTART, fault=fault),
    ]
    set_up, undo = _variant(experiment.variant(variant).set) if variant is not None else ([], [])
    clean = (
        f"{minutes} minutes in which no SLO burns and no alert is on, "
        f"{MORE_CLEAN_MINUTES} more at most"
    )
    longest = (minutes + MORE_CLEAN_MINUTES) * 60 + _LOOK
    watch = f"Leave it broken until {spelled(until)} are over"
    served = f"Wait until users are served as before, {spelled(RECOVERY_SECONDS)} at most"
    aborts = {
        "type": "python",
        "module": "chaosaddons.controls.safeguards",
        "arguments": {"probes": [_abort(abort) for abort in experiment.abort_if]},
    }
    made_from = {"experiment": experiment.id, "variant": variant, "quiet": quiet}
    look = "Repair what an earlier run left broken. Does the lab answer?"
    return {
        "title": experiment.name,
        "description": experiment.summary,
        # Chaos Toolkit does nothing with these. They say what the run was made from.
        "extensions": [{"name": "gameday", **made_from}],
        # Its default puts nothing back after an abort or Ctrl-C.
        "runtime": {"rollbacks": {"strategy": "always"}},
        # The addon refuses to run without a single question.
        "controls": [{"name": "aborts", "provider": aborts}] if experiment.abort_if else [],
        "method": [
            _step("look", look, _RESTART, fault=fault),
            *set_up,
            _step("clean", clean, longest, minutes=minutes, more=MORE_CLEAN_MINUTES),
            *_breaks(experiment, fault),
            _step("watch", watch, until + _LOOK, fault=fault, until=until),
            *repair,
            # A recovery is known later than it was: a late order is counted 40 s after the fact.
            _step("recover", served, RECOVERY_SECONDS + _RESTART, wait_up_to=RECOVERY_SECONDS),
            *_checks(experiment),
        ],
        # Once more, whatever happened: each of these may run twice.
        "rollbacks": [_always(step) for step in (*repair, *undo)],
    }


def only_a_try(quiet: object) -> str:
    """What everybody has to say about a run with fewer clean minutes."""
    clean = f"only {quiet} min of clean traffic before the fault, not {CLEAN_MINUTES}"
    return f"{clean}: a try, and no evidence"


def _step(kind: Kind, name: str, time_limit: float, function: str = "", **arguments: Any) -> Json:
    """One step. Its function in steps.py is called like its kind, if nothing else is said."""
    changes = kind in ("look", "variant", "break", "repair", "undo-variant")
    function = function or kind.replace("-", "_")
    return {
        "type": "action" if changes else "probe",
        "name": name,
        # Chaos Toolkit keeps a field that it doesn't know, so the journal has it, too.
        "kind": kind,
        "provider": _calls(function, **arguments, time_limit=time_limit),
    }


def _calls(function: str, **arguments: Any) -> Json:
    """How Chaos Toolkit wants to be told which function of steps.py to call."""
    module = "lab_gameday.steps"
    return {"type": "python", "module": module, "func": function, "arguments": arguments}


def _always(step: Json) -> Json:
    provider = step["provider"]
    return step | {"provider": provider | {"arguments": provider["arguments"] | {"always": True}}}


def _breaks(experiment: Experiment, fault: Json) -> Iterator[Json]:
    """Break it, and see whether that worked. A crash comes again and again."""
    apply, took_effect, _, _ = _in_words(experiment.fault)
    aborts = [_abort_in_words(abort) for abort in experiment.abort_if]
    turns, every = 1, 0.0
    if isinstance(experiment.fault, Crash):
        every = experiment.fault.every
        turns = int(experiment.fault.duration // every)
    for turn in range(turns):
        said = f"{apply} ({turn + 1} of {turns})" if turns > 1 else apply
        # The next kill's step begins while the last one's pod restarts, and waits for its time.
        limit, now = every + _CHANGE, {"turn": turn, "at": turn * every}
        yield _step("break", said, limit, "break_it", fault=fault, aborts=aborts, **now)
        yield _step("took-effect", took_effect, _CHANGE, fault=fault, turn=turn)


def _checks(experiment: Experiment) -> Iterator[Json]:
    for check in experiment.checks:
        waits = 0.0
        if isinstance(check, MeasureCheck) and check.back_within:
            # That it stays so is known 30 s later, and a reading may come late.
            waits = check.back_within + _CHANGE
        elif isinstance(check, MeasureCheck) and check.equals:
            waits = RECOVERY_SECONDS
        said = f"{check.id}: {_check_in_words(check)}"
        yield _step("check", said, waits + 2 * _CHANGE, check=_json(check), wait_up_to=waits)
    expected = [_json(alert) for alert in experiment.alerts]
    # The one that waits comes first: then the others see every alert that rang.
    for name in sorted(STANDARD_CHECKS, key=lambda name: name != "alerts-resolved"):
        waits = ALERTS_END_SECONDS if name == "alerts-resolved" else 0
        said = f"{name}: {_alerts_in_words(experiment.alerts)[name]}"
        yield _step("check", said, waits + _CHANGE, "alert_check", check=name, expected=expected)


def _variant(variables: Mapping[str, Mapping[str, str]]) -> tuple[list[Json], list[Json]]:
    """The steps that switch a protection off, and on again."""
    set_to = [f"{s} with {name}={v}" for s, all in variables.items() for name, v in all.items()]
    off, on = f"Restart {_listed(set_to)}", f"Restart {_listed(list(variables))} as before"
    return (
        [_step("variant", off, _RESTART, variables=variables)],
        [_step("undo-variant", on, _RESTART, variables=variables)],
    )


def _abort(abort: Abort) -> Json:
    name = _abort_in_words(abort)
    fields = {"slo": abort.slo, "burn_above": abort.burn_above, "lasting": abort.lasting}
    return {
        "type": "probe",
        "name": name,
        # Any other answer stops the run.
        "tolerance": True,
        "frequency": ABORT_EVERY_SECONDS,
        "provider": _calls("bearable", name=name, **fields),
    }


def _json(fields: Fields) -> Json:
    """As the file has it, without what it left out."""
    return fields.model_dump(mode="json", by_alias=True, exclude_unset=True)


# What the steps are called. `gameday show` and the journal have the same words.


def _in_words(fault: Fault) -> tuple[str, str, str, str]:
    """To break it, to see that it is, to repair it, and to see that it is whole again.

    We look for ourselves, whatever the tool says that made the fault.
    """
    match fault:
        case Crash(service=service):
            return (
                f"Kill the container of one {service} pod, in turns",
                "Did Kubernetes see that container end?",
                f"Kill no {service} container any more",
                f"Is every {service} pod ready?",
            )
        case Delay():
            by = f"{spelled(fault.latency)} (give or take {spelled(fault.jitter)})"
            return (
                f"Delay what {fault.source} answers {_listed(fault.to)} by {by}",
                "Does a query of our own take that much longer?",
                "Take the delay away",
                "Is a query of our own as fast as before?",
            )
        case Partition():
            return (
                f"Drop every packet between {_listed(fault.between)}",
                "Does a connection that was open between them get no answer?",
                "Let the packets through again",
                "Do they get answers from each other again?",
            )
    return (
        f"Take away every pod of the {fault.of}",
        f"Is no pod of the {fault.of} ready any more?",
        f"Bring the pods of the {fault.of} back",
        f"Is every pod of the {fault.of} ready?",
    )


def _check_in_words(check: SloCheck | MeasureCheck | RecoveredCheck) -> str:
    match check:
        case SloCheck():
            return f"the burn rate of {check.slo} below {check.burn_below:g}"
        case RecoveredCheck():
            return f"users were served as before within {spelled(check.recovered.within)}"
        case MeasureCheck(back_within=float(within)):
            return f"{check.measure} was back to normal within {spelled(within)}"
    if check.equals:
        return f"{check.measure} was {check.limit}"
    share = " of before" if check.of else ""
    start = f", from {spelled(check.start)} on" if check.start else ""
    return f"{check.measure} {'below' if check.below else 'at most'} {check.limit}{share}{start}"


def _alerts_in_words(expected: Sequence[ExpectedAlert]) -> dict[str, str]:
    """The checks that every experiment has."""
    must = [f"{a.alert} within {spelled(a.within)}" for a in expected if not a.optional]
    may = [a.alert for a in expected if a.optional]
    return {
        "alerts-resolved": f"each ended within {spelled(ALERTS_END_SECONDS)} of the recovery",
        "alerts-fired": _listed(must) if must else "none had to ring",
        "no-unexpected-alerts": f"no other rang ({_listed(may)} may)" if may else "no other rang",
        "alerts-complete": "each had severity, summary, runbook and dashboard",
        "runbook-resolves": "the link of each leads to a complete runbook",
    }


def _abort_in_words(abort: Abort) -> str:
    return f"{abort.slo} burns above {abort.burn_above:g} for {spelled(abort.lasting)}"


def _listed(things: Sequence[str]) -> str:
    """a, b and c"""
    *others, last = things
    return f"{', '.join(others)} and {last}" if others else last
