"""Run a translated experiment with Chaos Toolkit. No other module imports it.

We use its library alone, inside this process. What its command line adds is a
question to its makers for a newer version at every start, and settings from the
user's home folder: neither can happen here.
"""

import copy
import logging
import signal
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Self

from chaoslib.exceptions import ChaosException  # type: ignore[import-untyped]
from chaoslib.experiment import (  # type: ignore[import-untyped]
    ensure_experiment_is_valid,
    run_experiment,
)
from chaoslib.run import RunEventHandler  # type: ignore[import-untyped]

# How the addon that watches the aborts stops a run.
_ABORT = signal.SIGUSR1
# How somebody does: Ctrl-C, Ctrl-\, a plain `kill`, and a terminal that is closed.
_FROM_OUTSIDE = (signal.SIGINT, signal.SIGQUIT, signal.SIGTERM, signal.SIGHUP)

# Is told of each step before it starts, and with what it returned once it is over.
type Tell = Callable[[Mapping[str, Any], Mapping[str, Any] | None], None]


def problem(run: Mapping[str, Any]) -> str | None:
    """What Chaos Toolkit has against a run: a step that isn't there, a wrong argument."""
    try:
        ensure_experiment_is_valid(copy.deepcopy(run))
    except ChaosException as error:
        return str(error)
    return None


class Stops(RunEventHandler):  # type: ignore[misc]
    """Hold the signals, for as long as the `with` lasts and for any number of runs.

    A signal ends the experiment that is going on, and starts its way back at
    once. It never cuts anything else short: not the way back, and nothing that
    happens between two runs. There it is only noted, in `asked`, and a run that
    starts all the same ends before its first step. Ctrl-Z gives the terminal
    back and doesn't stop the run: that would leave the fault on, with nobody
    watching.

    Chaos Toolkit alone runs no further rollback once a second Ctrl-C arrives,
    or an abort that comes late, and turns SIGTERM into an exception that any
    `except Exception` can swallow.
    """

    def __init__(self) -> None:
        # The first signal from outside, by its name. Nothing more should be started then.
        self.asked: str | None = None
        # What ended the last run: "abort", or the signal's name.
        self.stopped_by: str | None = None
        self._breaking = False
        self._last = float("-inf")

    def __enter__(self) -> Self:
        # One that is ignored stays so: nohup does that, to outlive the terminal.
        self._before = {
            number: handler
            for number in _FROM_OUTSIDE
            if (handler := signal.getsignal(number)) != signal.SIG_IGN
        }
        self._listen()
        self._suspend = signal.signal(signal.SIGTSTP, signal.SIG_IGN)
        return self

    def __exit__(self, *_: object) -> None:
        # An abort can still come a moment after the end. Left to its default, it
        # would kill this process, before anybody has seen the journal.
        signal.signal(_ABORT, signal.SIG_IGN)
        for number, handler in {**self._before, signal.SIGTSTP: self._suspend}.items():
            signal.signal(number, handler)

    def _listen(self) -> None:
        for number in (_ABORT, *self._before):
            signal.signal(number, self._stop)

    def started(self, experiment: Any, journal: Any) -> None:
        self.stopped_by, self._last = None, float("-inf")
        # Once more, because the library has just set handlers of its own.
        self._listen()

    def start_method(self, experiment: Any) -> None:
        self._breaking = True
        if self.asked:
            self._end(self.asked)

    def signal_exit(self) -> None:
        self._breaking = False

    def method_completed(self, experiment: Any, state: Any = None) -> None:
        self._breaking = False

    def _stop(self, number: int, _: object) -> None:
        name = "abort" if number == _ABORT else signal.Signals(number).name
        if number != _ABORT:
            self.asked = self.asked or name
        # Between catching a signal and starting the way back, Chaos Toolkit needs
        # a moment. A second signal in that moment would skip the way back, so the
        # first has a second to itself. If it had no effect by then, it got lost.
        if self._breaking and time.monotonic() >= self._last + 1:
            self._end(name)

    def _end(self, by: str) -> None:
        self._last = time.monotonic()
        self.stopped_by = by
        raise SystemExit(f"stopped by {by}")


class _Teller(RunEventHandler):  # type: ignore[misc]
    def __init__(self, tell: Tell) -> None:
        self._tell = tell

    def start_activity(self, activity: Any) -> None:
        self._tell(activity, None)

    def activity_completed(self, activity: Any, run: Any) -> None:
        # Without an output, it was stopped in the middle.
        if run["output"]:
            self._tell(activity, run["output"])


def run(run: Mapping[str, Any], stops: Stops, tell: Tell = lambda *_: None) -> dict[str, Any]:
    """Do everything that the run says, put it all back, and return the journal.

    Only the main thread can call this, as only it gets signals. The journal's
    field `stopped_by` says what ended the experiment early, if anything did.
    """
    if refused := problem(run):
        raise ValueError(f"this is no run for Chaos Toolkit: {refused}")
    journal: dict[str, Any] = run_experiment(
        copy.deepcopy(run),
        # It reads the strategy of the rollbacks here, and nowhere in the run:
        # copying it there is something that only its command line does.
        settings={"runtime": run["runtime"]},
        event_handlers=[stops, _Teller(tell)],
    )
    # The name of this machine, which is nobody's business in a published journal.
    del journal["node"]
    return journal | {"stopped_by": stops.stopped_by}


@contextmanager
def logged(file: Path) -> Iterator[None]:
    """Keep what Chaos Toolkit says in this file, and off the terminal.

    All of it: an error in one of its controls is nowhere else. On the terminal,
    it would warn in every run that the rollbacks will be played.
    """
    logger, handler = logging.getLogger("chaostoolkit"), logging.FileHandler(file)
    handler.setFormatter(_Formatter("%(asctime)s %(levelname)s %(message)s"))
    level, propagates = logger.level, logger.propagate
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    try:
        yield
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
        logger.propagate = propagates
        handler.close()


class _Formatter(logging.Formatter):
    """Tracebacks name files in this person's home folder, and evidence gets published."""

    def format(self, record: logging.LogRecord) -> str:
        return super().format(record).replace(str(Path.home()), "~")
