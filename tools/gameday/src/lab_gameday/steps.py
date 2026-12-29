"""The functions that a run calls, one for each kind of step.

The engine is given their names in JSON (translate.py) and calls them one after
the other. It hands over nothing but JSON, so what they share, the lab above
all, is in the run that `at_work` opens before the engine starts.

Left alone, the engine carries on after a step that failed, lets a step take
forever, and doesn't say what went wrong. `step` sees to all three.
"""

import functools
import inspect
import math
import signal
import threading
import traceback
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Concatenate, NoReturn

from pydantic import TypeAdapter

from lab_gameday import checks
from lab_gameday.checks import READ_EVERY_SECONDS, Readings
from lab_gameday.measures import MEASURES
from lab_gameday.model import (
    Check,
    ExpectedAlert,
    Fault,
    MeasureCheck,
    RecoveredCheck,
    SloCheck,
    spelled,
)
from lab_gameday.outcome import CheckResult, Kind, Outcome
from lab_gameday.seams import LabError, Samples, Seams, Variables

# How often a step that waits looks again.
LOOK_EVERY = READ_EVERY_SECONDS
# How long to go on asking, in seconds, when there was no answer.
_PATIENCE = 30
# A kill that comes later than this is too close to the next one, which hits the
# other pod: both would be down.
_KILL_LATE_BY = 2 * LOOK_EVERY
# An abort whose question got no answer this many times in a row stops the run.
_ANSWERS_MISSED = 3
# How long the first break waits for every abort to have looked once. In real seconds.
_ON_GUARD_WITHIN = 10

# `Metrics.burn` or `Metrics.bad_answers`.
type _AskSlo = Callable[[str, float, float, float], Samples]

_FAULT: TypeAdapter[Fault] = TypeAdapter(Fault)
_CHECK: TypeAdapter[SloCheck | MeasureCheck | RecoveredCheck] = TypeAdapter(Check)


@dataclass
class _Run:
    """What the steps of one run tell each other. All times are the clock's."""

    seams: Seams
    # Why nothing more may be broken, once that is so.
    ended: str = ""
    clean: tuple[float, float] = (0, 0)
    broke_at: float | None = None
    # When the first repair began, and when it was done.
    mending_at: float | None = None
    mended_at: float = 0
    # The recovery, or when the run stopped waiting for it.
    settled_at: float = 0
    # For each abort: set once it has looked, and how often in a row it got no answer.
    on_guard: dict[str, threading.Event] = field(default_factory=dict)
    unanswered: dict[str, int] = field(default_factory=dict)
    # An abort has asked for the end.
    stopping: bool = False


_run: _Run | None = None


@contextmanager
def at_work(seams: Seams) -> Iterator[None]:
    """Let the steps work with these, for one run."""
    global _run
    if _run:
        raise RuntimeError("a run is going on already, and there is only one lab")
    _run = _Run(seams)
    try:
        yield
    finally:
        _run = None


def _current() -> _Run:
    if not _run:
        raise RuntimeError("steps only work inside at_work()")
    return _run


def over() -> bool:
    """Whether the experiment has ended, so that the steps left only say why they weren't run."""
    return bool(_current().ended)


class OutOfTimeError(BaseException):
    """Not an Exception, so that no `except Exception` on its way out takes it for its own."""


@contextmanager
def alarm(seconds: float) -> Iterator[None]:
    """Raise OutOfTimeError in here once the time is up, even in a call that hangs.

    An alarm signal, because nothing else gets out of such a call. In a thread,
    the call would go on after we had given up on it, and could still break
    something while the lab is being put back.
    """

    def ring(*_: object) -> NoReturn:
        raise OutOfTimeError

    before = signal.signal(signal.SIGALRM, ring)
    # Every second from then on: Python drops an exception that is raised in a destructor.
    signal.setitimer(signal.ITIMER_REAL, seconds, 1)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


def step[**P](
    kind: Kind,
) -> Callable[[Callable[Concatenate[_Run, P], str | Outcome]], Callable[..., dict[str, Any]]]:
    """Make a step of a function that returns what it did, or raises.

    The step takes two more arguments. `time_limit` is how long it may take, in
    seconds. With `always`, it runs even when the experiment has ended: that is
    for the way back. A step that is about a moment returns that as well, in an
    `Outcome`: the time of a break or a repair counts in every later number.

    Once a step has raised, the experiment has ended, and the steps after it only
    say why they weren't run. Two kinds have more to say than that. A `recover`
    that saw no recovery returns that as its `Outcome`, and the checks go on. A
    `check` ends nothing even if it raises: the others can still get an answer.
    """

    def wrap(
        do: Callable[Concatenate[_Run, P], str | Outcome],
    ) -> Callable[..., dict[str, Any]]:
        @functools.wraps(do)
        def call(*, time_limit: float, always: bool = False, **arguments: Any) -> dict[str, Any]:
            run = _current()
            if run.ended and not always:
                return Outcome(kind, None, f"not run: {run.ended}").as_json()
            try:
                if "fault" in arguments:
                    arguments["fault"] = _FAULT.validate_python(arguments["fault"])
                with alarm(time_limit):
                    done = do(run, **arguments)  # type: ignore[call-arg]
                return (Outcome(kind, True, done) if isinstance(done, str) else done).as_json()
            except OutOfTimeError:
                why = f"not done within {time_limit:g} s"
            except LabError as error:
                why = str(error)
            except Exception as error:
                # The place, but not the whole traceback: it holds folders of this machine.
                at = traceback.extract_tb(error.__traceback__)[-1]
                place = f"{Path(at.filename).name}:{at.lineno}"
                why = f"crashed at {place}: {type(error).__name__}: {error}"
            if kind != "check":
                run.ended = run.ended or f"the step {kind!r} wasn't ok ({why})"
            return Outcome(kind, False, why).as_json()

        # The engine compares a run's arguments with this before anything starts.
        _, *own = inspect.signature(do).parameters.values()
        added = [
            inspect.Parameter("time_limit", inspect.Parameter.KEYWORD_ONLY),
            inspect.Parameter("always", inspect.Parameter.KEYWORD_ONLY, default=False),
        ]
        call.__signature__ = inspect.Signature([*own, *added])  # type: ignore[attr-defined]
        return call

    return wrap


@step("look")
def look(run: _Run, fault: Fault) -> str:
    looked = run.seams.lab.sweep_and_look()
    # Not any sooner: the sweep would take it away again.
    return f"{looked.removesuffix('.')}; {run.seams.faults.get_ready(fault)}"


@step("variant")
def variant(run: _Run, variables: Variables) -> str:
    return run.seams.toggles.set(variables)


@step("undo-variant")
def undo_variant(run: _Run, variables: Variables) -> str:
    return run.seams.toggles.put_back(variables)


@step("clean")
def clean(run: _Run, minutes: float, more: float) -> Outcome:
    """Let `minutes` go by, and up to `more` until the last `minutes` were clean."""
    clock, seconds = run.seams.clock, minutes * 60
    clock.sleep(seconds)
    give_up = clock.time() + more * 60
    while True:
        now = clock.time()
        run.clean = (now - seconds, now)
        try:
            return Outcome("clean", True, run.seams.lab.was_clean(seconds), at=now)
        except LabError as error:
            if now >= give_up:
                raise LabError(f"still not clean after {more:g} minutes more: {error}") from None
        clock.sleep(LOOK_EVERY)


@step("break")
def break_it(run: _Run, fault: Fault, turn: int, at: float, aborts: list[str]) -> Outcome:
    """Apply the fault, `at` seconds after it was first applied."""
    if run.broke_at is None:
        # An addon asks for the aborts, and if it can't start, only the engine's debug log says so.
        for name in aborts:
            if not run.on_guard.setdefault(name, threading.Event()).wait(_ON_GUARD_WITHIN):
                raise LabError(f"nothing was broken: nobody watches whether {name}")
        run.broke_at = run.seams.clock.time()
    _keep_watching(run, fault, at)
    now = run.seams.clock.time()
    if (late := now - run.broke_at - at) > _KILL_LATE_BY:
        raise LabError(f"no more kills: this one is {late:.0f} s late, and too close to the next")
    # From before it was applied: nobody knows when in that second it began to hurt.
    return Outcome("break", True, run.seams.faults.apply(fault, turn), at=now)


@step("took-effect")
def took_effect(run: _Run, fault: Fault, turn: int) -> Outcome:
    said = run.seams.faults.took_effect(fault, turn)
    return Outcome("took-effect", True, said, at=run.seams.clock.time())


@step("watch")
def watch(run: _Run, fault: Fault, until: float) -> str:
    """Wait until so many seconds after the first break."""
    _keep_watching(run, fault, until)
    return f"the fault stayed on for {spelled(until)}, and the lab was measured all the time"


def _keep_watching(run: _Run, fault: Fault, until: float) -> None:
    clock = run.seams.clock
    while (left := (run.broke_at or 0) + until - clock.time()) > 0:
        clock.sleep(min(left, LOOK_EVERY))
        run.seams.lab.still_measuring()
        try:
            run.seams.faults.still_on(fault)
        except LabError:
            # A single answer can get lost. A fault that has ended is still gone.
            run.seams.faults.still_on(fault)


@step("repair")
def repair(run: _Run, fault: Fault) -> Outcome:
    first = run.mending_at is None
    if first:
        run.mending_at = run.seams.clock.time()
    said = run.seams.faults.remove(fault)
    now = run.seams.clock.time()
    if first:
        run.mended_at = run.settled_at = now
    return Outcome("repair", True, said, at=now)


@step("is-gone")
def is_gone(run: _Run, fault: Fault) -> Outcome:
    said = run.seams.faults.is_gone(fault)
    return Outcome("is-gone", True, said, at=run.seams.clock.time())


@step("recover")
def recover(run: _Run, wait_up_to: float) -> Outcome:
    """Wait until the users are served as before, but not longer than so many seconds.

    That they aren't is an answer, too, and the checks go on. If nobody could see
    whether they are, the step raises.
    """
    # It is known later than it was: once 30 good seconds are over, for the slowest SLO as well.
    known_after = checks.SETTLED_SECONDS + max(run.seams.metrics.slos().values())
    in_time, said, after = _ask(
        run,
        lambda: checks.recovery(wait_up_to, *_users(run)),
        lambda answer: answer[0] is not None,
        until=run.mended_at + wait_up_to + known_after + _PATIENCE,
    )
    if in_time is None:
        raise LabError(f"nobody could see whether the users are served as before: {said}")
    run.settled_at = run.mended_at + after if in_time else run.seams.clock.time()
    if not in_time:
        return Outcome("recover", False, f"not within {wait_up_to:g} s: {said}")
    served = f"served as before {math.ceil(after)} s after the repair"
    return Outcome("recover", True, served, at=run.settled_at)


@step("check")
def check(run: _Run, check: dict[str, Any], wait_up_to: float) -> Outcome:
    """Judge one check of the file.

    Without an answer, it is asked again for a while, and at least until
    `wait_up_to` seconds after the repair. With `equals`, it is also asked again
    after a wrong one: an order that still waits isn't lost.
    """
    what = _CHECK.validate_python(check)
    not_yet = (None, False) if isinstance(what, MeasureCheck) and what.equals else (None,)
    until = max(run.seams.clock.time() + _PATIENCE, run.mended_at + wait_up_to)
    try:
        result = _ask(run, lambda: _judge(run, what), lambda it: it.holds not in not_yet, until)
    except LabError as error:
        result = checks.unread(what, str(error))
    return _checked(result)


@step("check")
def alert_check(run: _Run, check: str, expected: list[dict[str, Any]]) -> Outcome:
    """Judge one of the checks that every experiment has."""
    alerts = [ExpectedAlert.model_validate(alert) for alert in expected]
    result = run.seams.alerts.result(check, alerts, run.broke_at or 0, run.settled_at)
    run.seams.lab.still_measuring()
    return _checked(result)


def _checked(result: CheckResult) -> Outcome:
    word = {True: "holds", False: "doesn't hold", None: "has no answer"}[result.holds]
    said = f"{result.id} {word}: {result.measured} ({result.limit})"
    return Outcome("check", result.holds is not None, said, result)


def _ask[T](run: _Run, question: Callable[[], T], enough: Callable[[T], bool], until: float) -> T:
    """Ask every few seconds until the answer will do, or the time is up. The last one counts.

    And only if the lab was measured up to then. Without traffic, nothing looks wrong.
    """
    while True:
        last = run.seams.clock.time() >= until
        try:
            answer = question()
            done = last or enough(answer)
        except LabError:
            if last:
                raise
            done = False
        run.seams.lab.still_measuring()
        if done:
            return answer
        run.seams.clock.sleep(LOOK_EVERY)


def _judge(run: _Run, check: SloCheck | MeasureCheck | RecoveredCheck) -> CheckResult:
    metrics, broke_at = run.seams.metrics, run.broke_at or 0
    match check:
        case SloCheck():
            window = checks.PEAK_WINDOW_SECONDS
            # One reading sooner, or the fault's very first seconds would be in none of them.
            start = broke_at + window - READ_EVERY_SECONDS
            # Not only until the repair began: it can take a while, and the fault is on.
            end = run.mended_at + checks.SHOWS_AFTER_SECONDS
            burns = _when_it_was(run, metrics.burn, check.slo, window, start, end)
            return checks.peak_burn(check, burns, broke_at)
        case RecoveredCheck():
            return checks.recovered(check, *_users(run))
    if not MEASURES[check.measure].query:
        # What began just after the repair can still be lost, so up to the end of the time in
        # which it was good again. Whatever comes later may only be on its way.
        end = min(run.settled_at + checks.SETTLED_SECONDS, run.seams.clock.time())
        return checks.counted(check, metrics.count(check.measure, run.clean[0], end))

    def read(start: float, end: float) -> Readings:
        return Readings(metrics.measure(check.measure, start, end), start, end)

    before = read(*run.clean)
    if check.back_within:
        return checks.back_within(check, read(run.mended_at, run.seams.clock.time()), before)
    # Only until the repair began. Somewhere in the middle of it, the fault is gone.
    return checks.at_worst(check, read(broke_at, run.mending_at or 0), before)


def _users(run: _Run) -> tuple[Mapping[str, Readings], Mapping[str, Readings]]:
    """How fast every SLO burned since the repair, and how many answers were bad."""
    metrics, window, start = run.seams.metrics, checks.SETTLED_SECONDS, run.mended_at
    # Up to now, or to the last moment that has been counted.
    ends = {slo: run.seams.clock.time() - late for slo, late in metrics.slos().items()}

    def read(ask: _AskSlo) -> Mapping[str, Readings]:
        return {s: _when_it_was(run, ask, s, window, start, max(start, ends[s])) for s in ends}

    return read(metrics.burn), read(metrics.bad_answers)


def _when_it_was(
    run: _Run, ask: _AskSlo, slo: str, window: float, start: float, end: float
) -> Readings:
    """What was read of an SLO, each reading at the time that it is about.

    By the time that it was counted at, a late order would come after the
    recovery, when nobody looks any more.
    """
    late = run.seams.metrics.slos()[slo]
    samples = ask(slo, window, start + late, end + late) if end > start else []
    return Readings([(at - late, value) for at, value in samples], start, end)


def bearable(
    name: str, slo: str, burn_above: float, lasting: float
) -> bool | dict[str, float | str | None]:
    """Whether an SLO burns no faster than an abort allows, over the last `lasting` seconds.

    No step, but a question that the engine's addon asks every few seconds, in a
    thread of its own, from the first step to the last. Any answer but True stops
    the run. It only looks at time with the fault on: what was before is not the
    fault's doing, and once the repair has begun, stopping would only cut it short.
    """
    run = _current()
    run.on_guard.setdefault(name, threading.Event()).set()
    # The addon goes on asking after it has stopped the run, and the journal gets the last
    # answer that wasn't True. It should have the first.
    if run.broke_at is None or run.mending_at is not None or run.stopping:
        return True
    now, metrics = run.seams.clock.time(), run.seams.metrics
    try:
        first = run.broke_at + lasting + metrics.slos()[slo]
        if now < first + LOOK_EVERY:
            return True
        # The last of a few: none may be from this very moment.
        burns = metrics.burn(slo, lasting, max(first, now - 2 * LOOK_EVERY), now)
        if not burns:
            raise LabError(f"nothing was read of {slo}")
        _, burn = burns[-1]
        if math.isnan(burn):
            raise LabError("nobody asked for anything, so nothing could go wrong")
    except Exception as error:
        # Whatever it is, the addon would end this watch over it and tell nobody.
        run.unanswered[name] = run.unanswered.get(name, 0) + 1
        if run.unanswered[name] < _ANSWERS_MISSED:
            return True
        reading = None
        said = f"no answer {_ANSWERS_MISSED} times in a row to whether {name}: {error}"
    else:
        run.unanswered[name] = 0
        if burn <= burn_above:
            return True
        reading = burn
        said = f"{slo} burned at {burn:.1f} over the last {spelled(lasting)}, above {burn_above:g}"
    run.stopping = True
    return {"reading": reading, "said": said}
