"""What a run needs from the lab, as promises that something else keeps.

The steps of a run (steps.py) know these protocols and nothing of what is behind
them, so a run can be tried without a lab, and each can be built on its own.

One rule holds for all of them: a method that did what it promises returns, most
of them with one sentence for the journal that says what was done or seen. One
that couldn't raises `LabError`, whose message says why. Nothing in between: a
fault that may or may not be there is an error.

A program that one of them starts needs a process group of its own. A Ctrl-C goes
to the whole group of the terminal, and would end a repair in the middle.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from lab_gameday.model import ExpectedAlert, Fault
from lab_gameday.outcome import CheckResult

# A time, in seconds since 1970, and the value then.
type Samples = list[tuple[float, float]]
# For each service, its variables and what they are set to.
type Variables = Mapping[str, Mapping[str, str]]


class LabError(Exception):
    """The lab isn't, or didn't do, what was promised. The message says what, for a person."""


class Faults(Protocol):
    """Break the lab, and put it back.

    `get_ready` comes first, in a lab that is whole: it makes what the others need
    to look with, and breaks nothing. A probe has to be there before the fault, or
    the fault doesn't reach it.

    `apply` starts the fault and returns once that is done, not when its time is
    over: nothing here waits for the end, the run calls `remove`. A crash is
    applied once for each kill, and `turn` counts them from 0, so that the pods
    can take turns; for the others it is always 0. `took_effect` and `still_on`
    look with a probe of their own, never at what the tool that made the fault
    says about itself. `took_effect` may wait for it to show, but not for long:
    the next kill has to come on time. `still_on` is asked every few seconds
    until the repair, and must answer within one; it is there for a pod that was
    replaced and that the fault no longer reaches. After a crash, there is
    nothing to look for.

    `remove` and `is_gone` must also work, and say so, when there is nothing to
    remove, when `apply` was cut off in the middle, and a second time: a run
    ends with both, whatever happened before. `is_gone` waits until the part
    that was broken is whole again, its pods ready included, but not until the
    users see it.
    """

    def get_ready(self, fault: Fault) -> str: ...
    def apply(self, fault: Fault, turn: int) -> str: ...
    def took_effect(self, fault: Fault, turn: int) -> str: ...
    def still_on(self, fault: Fault) -> str: ...
    def remove(self, fault: Fault) -> str: ...
    def is_gone(self, fault: Fault) -> str: ...


class Metrics(Protocol):
    """What Prometheus, and the runner's own counting, know about a stretch of time.

    Times are in seconds since 1970. Samples come in the order of time, one for
    every scrape (5 s) between `start` and `end`; a hole in the data is a hole in
    them, never filled with a zero. A target that can't be read is such a hole,
    and not a pod that is gone. An answer that isn't there yet, as the end is
    only just over, is waited for. Every query has a time limit of its own, 10 s
    at most: the abort asks from another thread, where the steps' limit doesn't
    reach, and a call that hangs there keeps the run from ending.
    """

    def slos(self) -> Mapping[str, float]:
        """Every SLO's name, and how many seconds after the fact it is counted.

        That is 0 for what the gateway counts, and `judged_after_seconds` for
        freshness: until then, nobody knows whether an order is late.
        """

    def burn(self, slo: str, window: float, start: float, end: float) -> Samples:
        """How fast the SLO burned, at each moment over the `window` seconds before it.

        By the gateway's count or the users' (k6), whichever is worse: a gateway
        that is gone counts nothing. The times are those of the count. Who asks
        takes the seconds off that `slos` says.
        """

    def bad_answers(self, slo: str, window: float, start: float, end: float) -> Samples:
        """How many answers were bad in the same windows, at the same moments as `burn`."""

    def measure(self, name: str, start: float, end: float) -> Samples:
        """A measure that has a query (measures.py)."""

    def count(self, name: str, start: float, end: float) -> float:
        """One that has none: what has become, by now, of all that began between the two.

        For `orders-lost`, that is every order that was accepted then. One that
        hasn't completed yet counts, too, and the run asks again a little later.
        For `seconds-until-ready`, a pod that isn't ready yet counts with its
        time so far.
        """


class Toggles(Protocol):
    """Switch a pattern off for a variant, and on again.

    `set` returns when every pod runs with the variables and the old ones are
    gone. `put_back` takes the same variables and leaves the Deployments as they
    are in the repository; like `remove`, it works twice, and also when `set`
    never ran or stopped half-way.
    """

    def set(self, variables: Variables) -> str: ...
    def put_back(self, variables: Variables) -> str: ...


class AlertChecks(Protocol):
    """Whether the alerts did their job, by what reached the alert sink.

    `result` answers one of `model.STANDARD_CHECKS`. `broke_at` is when the
    fault began. `recovered_at` is when the users were served as before; if that
    never came, it is when the run stopped waiting for it. "alerts-resolved" is
    asked first and waits, up to 3 minutes from `recovered_at`, for the last
    alert to end, so that the others see all there is to see.
    """

    def result(
        self, check: str, expected: Sequence[ExpectedAlert], broke_at: float, recovered_at: float
    ) -> CheckResult: ...


class Lab(Protocol):
    """The lab as a whole, and the traffic that runs through it from before the first step on.

    `sweep_and_look` removes what an earlier run may have left broken, faults
    and variants, then sees whether the lab, its Prometheus and its alert sink
    answer. `was_clean` looks back over the last `seconds`: no SLO burned at 1
    or more over them, nor over the last 2 minutes or the last 30 seconds, no
    alert is on, and the traffic ran all the time. Raising means "not yet", and
    it is asked again.

    `still_measuring` says that the traffic runs as it should and Prometheus
    reads, now and ever since it was last asked, so what is seen counts. It is
    asked every few seconds, from the first break until the last check has its
    answer: when nobody asks for anything any more, every alert ends, and nothing
    looks wrong. It must not take the fault for its own trouble: the gateway may
    be gone.
    """

    def sweep_and_look(self) -> str: ...
    def was_clean(self, seconds: float) -> str: ...
    def still_measuring(self) -> str: ...


class Evidence(Protocol):
    """Keep what the lab knows about a stretch of time.

    `begin` notes what can't be asked for later: what the cluster looks like
    before anything is done to it. `keep` writes the metrics, logs, events and
    alerts between `start` and `end` into the same `folder`, and the cluster as it
    is by then, under the same names for every experiment. It raises if any is
    missing, once it has kept the rest. No step calls them: `keep` takes a while,
    so the runner does it during the next experiment's clean minutes.
    """

    def begin(self, folder: Path) -> str: ...
    def keep(self, folder: Path, start: float, end: float) -> str: ...


class Clock(Protocol):
    """The time, in seconds since 1970, and a way to let it pass. Python's `time` is one."""

    def time(self) -> float: ...
    def sleep(self, seconds: float, /) -> None: ...


@dataclass(frozen=True)
class Seams:
    """Everything that a run's steps work with."""

    faults: Faults
    metrics: Metrics
    toggles: Toggles
    alerts: AlertChecks
    lab: Lab
    clock: Clock
