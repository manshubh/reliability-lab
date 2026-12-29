"""What a run of an experiment means, in one of six words.

The engine only knows whether it got to the end. For it, a fault that never
happened is a success. So the meaning is worked out here, from the journal
alone, and with suspicion: `pass` only comes out if every step is there and was
ok, everything was put back, and every check has an answer.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from itertools import takewhile, zip_longest
from typing import Any, Literal

from lab_gameday.model import STANDARD_CHECKS, Crash, Experiment, RecoveredCheck, Variant
from lab_gameday.outcome import CheckResult, Outcome
from lab_gameday.translate import only_a_try, translate

type Word = Literal["pass", "fail", "xfail", "xpass", "skipped", "error"]

# What a step has to say that the run was stopped in the middle of.
_CUT = "it was stopped in the middle"
# These are about a moment. An ok without one leaves a hole in every time that is counted from it.
_HAVE_A_MOMENT = ("clean", "break", "took-effect", "repair", "is-gone", "recover")


@dataclass(frozen=True)
class Verdict:
    verdict: Word
    # One sentence, for a person.
    reason: str
    # Every result that there is, whatever the verdict.
    checks: Sequence[CheckResult] = ()
    # What somebody should look at, although the verdict stays the same.
    flags: Sequence[str] = ()


class _Doubt(Exception):
    """Why the journal can't be judged."""


def decide(experiment: Experiment, variant_id: str | None, journal: Any) -> Verdict:
    """Say what the journal of a run means. It never raises: a broken journal is an `error`.

    The order matters. A lab that wasn't put back comes first, whatever else
    happened. Then whatever makes the measurement worthless, and only then what
    was measured. A run with fewer clean minutes has a flag, whatever came out.
    """
    verdict = _decide(experiment, variant_id, journal)
    try:
        quiet = journal["experiment"]["extensions"][0]["quiet"]
    except IndexError, KeyError, TypeError:
        # Then the verdict is an error already.
        return verdict
    return verdict if quiet is None else replace(verdict, flags=[*verdict.flags, only_a_try(quiet)])


def _decide(experiment: Experiment, variant_id: str | None, journal: Any) -> Verdict:
    results: list[CheckResult] = []
    try:
        variant = None if variant_id is None else experiment.variant(variant_id)
    except ValueError as error:
        return Verdict("error", str(error))
    try:
        steps = [_outcome(entry) for entry in journal["run"]]
        results = [step.check for step in steps if step.check]
        _put_back([_outcome(entry) for entry in journal["rollbacks"]], variant)
        _same_run(journal, experiment, variant_id)
        cut = journal["stopped_by"] is not None
        _whole(steps, experiment, variant, cut=cut)
        if why := _not_clean(steps):
            return Verdict("skipped", f"nothing was broken: {why}", results)
        if cut and steps and steps[-1].said == _CUT:
            steps.pop()
        _all_ok(steps)
        if why := _too_much(journal, steps):
            return Verdict("fail", why, results)
        _all_answered(steps, experiment)
        broken = [result for result in results if not result.holds]
        return _by_the_checks(
            experiment, variant, results, broken + _not_recovered(steps, experiment)
        )
    except _Doubt as doubt:
        return Verdict("error", str(doubt), results)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as error:
        why = f"the journal can't be read: {type(error).__name__}: {error}"
        return Verdict("error", why if journal else "there is no journal", results)


def _outcome(entry: Mapping[str, Any]) -> Outcome:
    kind = entry["activity"]["kind"]
    # The engine writes the status when a step has ended, however that was.
    if "status" not in entry and entry["output"] is None:
        return Outcome(kind, None, _CUT)
    if entry["status"] != "succeeded":
        raise _Doubt(f"{kind}: the engine says that it {entry['status']}")
    outcome = Outcome.from_json(entry["output"])
    answers = [outcome.ok, outcome.check.holds if outcome.check else None]
    # Or the text "false" would count as a yes.
    if outcome.kind != kind or not all(isinstance(answer, bool | None) for answer in answers):
        raise _Doubt(f"{kind}: this is no outcome of such a step: {entry['output']}")
    if outcome.ok and outcome.at is None and kind in _HAVE_A_MOMENT:
        raise _Doubt(f"{kind}: it doesn't say when that was")
    return outcome


def _put_back(way_back: Sequence[Outcome], variant: Variant | None) -> None:
    if bad := [f"{step.kind}: {step.said}" for step in way_back if step.ok is not True]:
        raise _Doubt(f"not put back: {'; '.join(bad)}")
    expected = ["repair", "is-gone", *(["undo-variant"] if variant else [])]
    if (kinds := [step.kind for step in way_back]) != expected:
        raise _Doubt(
            f"not put back, as far as anybody knows: the way back should be "
            f"{', '.join(expected)}, and was {', '.join(kinds) or 'nothing'}"
        )


def _same_run(journal: Mapping[str, Any], experiment: Experiment, variant_id: str | None) -> None:
    """Whether the engine got to its end or was stopped, in a run of just what the file says."""
    [made_from] = journal["experiment"]["extensions"]
    of = (made_from["experiment"], made_from["variant"])
    if of != (experiment.id, variant_id):
        raise _Doubt(f"the journal is of another run: {of[0]}, variant {of[1]}")
    now = translate(experiment, variant_id, made_from["quiet"])
    if journal["experiment"]["method"] != now["method"]:
        raise _Doubt("the run isn't the one that the file makes now: a limit was another, say")
    status, stopped_by = journal["status"], journal["stopped_by"]
    if (
        status != ("completed" if stopped_by is None else "interrupted")
        or journal["deviated"] is not False
    ):
        raise _Doubt(
            f"the engine ended in a way that it never should: status {status!r}, "
            f"stopped by {stopped_by!r}, deviated {journal['deviated']!r}"
        )


def _whole(
    steps: Sequence[Outcome], experiment: Experiment, variant: Variant | None, *, cut: bool
) -> None:
    """Whether every step is there, or every one up to where the run was `cut` short.

    The steps are written down here once more, and not taken from translate.py: a
    step that got lost there would be missed by nobody.
    """
    fault = experiment.fault
    kills = int(fault.duration // fault.every) if isinstance(fault, Crash) else 1
    expected = [
        *("look", *(["variant"] if variant else []), "clean"),
        *(["break", "took-effect"] * kills),
        *("watch", "repair", "is-gone", "recover"),
        *(["check"] * (len(experiment.checks) + len(STANDARD_CHECKS))),
    ]
    if cut:
        expected = expected[: len(steps)]
    found = [step.kind for step in steps]
    for number, (want, have) in enumerate(zip_longest(expected, found, fillvalue="nothing"), 1):
        if want != have:
            raise _Doubt(f"the journal isn't whole: step {number} should be {want}, and is {have}")


def _not_clean(steps: Sequence[Outcome]) -> str | None:
    """Why there was no steady state to begin with, so that nothing was broken."""
    were_ok = len(list(takewhile(lambda step: step.ok, steps)))
    match steps[were_ok:]:
        # The steps after it must say that they did nothing.
        case [Outcome(kind="clean", ok=False, said=why), *later] if all(
            step.ok is None and step.said != _CUT for step in later
        ):
            return why
    return None


def _all_ok(steps: Sequence[Outcome]) -> None:
    for step in steps:
        # These two say something about the lab when they aren't ok.
        if step.ok is None or not (step.ok or step.kind in ("recover", "check")):
            raise _Doubt(f"{step.kind}: {step.said}")


def _too_much(journal: Mapping[str, Any], steps: Sequence[Outcome]) -> str | None:
    """What was so bad that the run was stopped for it.

    In the last seconds of a fault, that may be seen too late to stop anything.
    It was as bad all the same.
    """
    stopped_by = journal["stopped_by"]
    if "safeguards" not in journal:
        if stopped_by is None:
            return None
        raise _Doubt(f"stopped by {stopped_by}")
    answer = journal["safeguards"]["run"]["output"]
    reading, said = answer["reading"], str(answer["said"])
    if reading is None or not math.isfinite(reading):
        raise _Doubt(f"nobody could see how bad it was: {said}")
    if not any(step.kind == "took-effect" for step in steps):
        raise _Doubt(f"stopped before it was seen that the fault took effect: {said}")
    return f"stopped: {said}" if stopped_by else f"too much, just before the end: {said}"


def _all_answered(steps: Sequence[Outcome], experiment: Experiment) -> None:
    """A check without an answer could be the one that failed."""
    expected = sorted([*(check.id for check in experiment.checks), *STANDARD_CHECKS])
    found = sorted(step.check.id for step in steps if step.check)
    if found != expected:
        raise _Doubt(f"the checks should be {', '.join(expected)}, and are {', '.join(found)}")
    if unknown := [
        f"{step.check.id} has no answer ({step.check.measured})"
        for step in steps
        if step.check and (step.check.holds is None or not step.ok)
    ]:
        raise _Doubt("; ".join(unknown))


def _not_recovered(steps: Sequence[Outcome], experiment: Experiment) -> list[CheckResult]:
    """A lab that didn't recover, in an experiment that has no check of its own for that."""
    [recover] = [step for step in steps if step.kind == "recover"]
    if recover.ok:
        return []
    own = {check.id for check in experiment.checks if isinstance(check, RecoveredCheck)}
    if not own:
        # No check of a file can be called that, with a space in it.
        return [CheckResult("the recovery", False, "users are served as before", recover.said)]
    if any(step.check.id in own and step.check.holds for step in steps if step.check):
        # Then the time from which the alerts have to end is wrong, too.
        raise _Doubt(f"one step says that the lab recovered, and another: {recover.said}")
    return []


def _by_the_checks(
    experiment: Experiment,
    variant: Variant | None,
    results: Sequence[CheckResult],
    broken: Sequence[CheckResult],
) -> Verdict:
    weakness = experiment.known_weakness
    known = weakness.expect_failing if weakness else []
    failed, all_held = [result.id for result in broken], f"all {len(results)} checks held"
    what_failed = ", ".join(f"{r.id} ({r.limit}; {r.measured})" for r in broken)
    if variant:
        who, named = variant.id, variant.expect_failing
        look = "The protection may not matter, or the experiment is too weak to show that it does"
    elif weakness:
        who, named = f"known weakness ({weakness.issue})", known
        look = "The weakness may be gone. Look at its issue"
    elif broken:
        return Verdict("fail", f"failed: {what_failed}", results)
    else:
        return Verdict("pass", all_held, results)

    held = ", ".join(name for name in named if name not in failed)
    others = ", ".join(name for name in failed if name not in [*named, *known])
    if not broken:
        return Verdict(
            "xpass", f"{who}: {held} should have failed, and {all_held}", results, [look]
        )
    too_few = f"{held} should have failed, and held" if held else ""
    too_many = f"{others} should have held, and failed" if others else ""
    # A variant has to show everything that it names. A known weakness may be mended in
    # part, and is no excuse for anything else.
    wrong, odd = (too_few, too_many) if variant else (too_many, too_few)
    if wrong:
        return Verdict("fail", f"{who}: {wrong}. What failed: {what_failed}", results)
    return Verdict(
        "xfail", f"{who}: failed, as expected: {what_failed}", results, [odd] if odd else []
    )
