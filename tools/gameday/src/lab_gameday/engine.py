"""Run a translated experiment with Chaos Toolkit. No other module imports it.

We use its library alone, inside this process. What its command line adds is a
question to its makers for a newer version at every start, and settings from the
user's home folder: neither can happen here.
"""

import copy
import signal
import time
from collections.abc import Mapping
from typing import Any

from chaoslib.exceptions import ChaosException  # type: ignore[import-untyped]
from chaoslib.experiment import (  # type: ignore[import-untyped]
    ensure_experiment_is_valid,
    run_experiment,
)
from chaoslib.run import RunEventHandler  # type: ignore[import-untyped]

# Who may stop a run, by signal. The addon that watches the aborts sends SIGUSR1.
_STOPPED_BY = {
    signal.SIGUSR1: "abort",
    signal.SIGINT: "SIGINT",
    signal.SIGTERM: "SIGTERM",
    # The terminal was closed.
    signal.SIGHUP: "SIGHUP",
}


def problem(run: Mapping[str, Any]) -> str | None:
    """What Chaos Toolkit has against a run: a step that isn't there, a wrong argument."""
    try:
        ensure_experiment_is_valid(copy.deepcopy(run))
    except ChaosException as error:
        return str(error)
    return None


def run(run: Mapping[str, Any]) -> dict[str, Any]:
    """Do everything that the run says, put it all back, and return the journal.

    Only the main thread can call this, as only it gets signals. A signal ends
    the experiment and starts the way back at once, and the journal's field
    `stopped_by` says whose it was: "abort", or the signal's name. No signal
    ends the way back.
    """
    if refused := problem(run):
        raise ValueError(f"this is no run for Chaos Toolkit: {refused}")
    stops = _Stops()
    # An abort can still come a moment after the end. Left to its default, it
    # would kill this process, before anybody has seen the journal.
    signal.signal(signal.SIGUSR1, signal.SIG_IGN)
    before = {number: signal.getsignal(number) for number in _STOPPED_BY}
    try:
        journal: dict[str, Any] = run_experiment(
            copy.deepcopy(run),
            # It reads the strategy of the rollbacks here, and nowhere in the run:
            # copying it there is something that only its command line does.
            settings={"runtime": run["runtime"]},
            event_handlers=[stops],
        )
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)
    # The name of this machine, which is nobody's business in a published journal.
    del journal["node"]
    return journal | {"stopped_by": stops.stopped_by}


class _Stops(RunEventHandler):  # type: ignore[misc]
    """Let a signal end the experiment, but not the way back.

    Chaos Toolkit alone runs no further rollback once a second Ctrl-C arrives,
    or an abort that comes late, and turns SIGTERM into an exception that any
    `except Exception` can swallow.
    """

    def __init__(self) -> None:
        self.stopped_by: str | None = None
        self._going_back = False
        self._last = float("-inf")

    def started(self, experiment: Any, journal: Any) -> None:
        # Only now, because the library has just set handlers of its own. One that
        # is ignored stays so: nohup does that, to outlive the terminal.
        for number in _STOPPED_BY:
            if signal.getsignal(number) != signal.SIG_IGN:
                signal.signal(number, self._stop)

    def signal_exit(self) -> None:
        self._going_back = True

    def method_completed(self, experiment: Any, state: Any = None) -> None:
        self._going_back = True

    def _stop(self, number: int, _: object) -> None:
        # Between catching a signal and starting the way back, Chaos Toolkit needs
        # a moment. A second signal in that moment would skip the way back, so the
        # first has a second to itself. If it had no effect by then, it got lost.
        if self._going_back or time.monotonic() < self._last + 1:
            return
        self._last = time.monotonic()
        self.stopped_by = _STOPPED_BY[signal.Signals(number)]
        raise SystemExit(f"stopped by {self.stopped_by}")
