"""A lab that isn't there, to try a whole run without one, in no time.

`Fakes` keeps every promise in seams.py at once. It answers as a healthy lab does
whose fault works and is gone after the repair. A test changes that in two ways:
by the readings (`burns`, `measures`, `counts`, `alerts_wrong`), and by `trouble`,
which is called in place of a method's usual answer, whether it raises, hangs or
sends a signal.

It is part of the package, not of its tests, so that every tool's tests can
import it.
"""

import copy
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import NoReturn

from lab_gameday import engine, steps
from lab_gameday.model import ExpectedAlert, Fault
from lab_gameday.outcome import CheckResult
from lab_gameday.seams import LabError, Samples, Seams, Variables
from lab_gameday.translate import Json


class Fakes:
    """What the lab knows, what it was asked, and what goes wrong with it."""

    def __init__(self) -> None:
        self._now = 1_800_000_000.0
        # Each call of a method that does or looks at something, and when it came.
        self.calls: list[tuple[str, float]] = []
        # By the method's name.
        self.trouble: dict[str, Callable[[], object]] = {}
        # From when to when the lab was broken, the last time. None: not yet.
        self.broke_at: float | None = None
        self.mended_at: float | None = None
        # The burn rates while it is broken. They are 0 otherwise.
        self.burns: dict[str, float] = {}
        # What each measure is normally, and while the lab is broken.
        self.measures = {
            "payments-calls": (6.0, 0.2),
            "orders-pending": (2.0, 40.0),
            "db-connections-in-use": (1.0, 2.0),
            "db-pool-in-use": (0.25, 0.5),
        }
        self.counts = {"orders-lost": 0.0, "seconds-until-ready": 23.0}
        # What was counted, and from when to when.
        self.counted: list[tuple[str, float, float]] = []
        # The standard checks that don't hold.
        self.alerts_wrong: set[str] = set()
        # What a variant changed and didn't put back.
        self.changed: dict[str, dict[str, str]] = {}

    def seams(self) -> Seams:
        return Seams(self, self, self, self, self, self)

    def play(self, run: Json) -> Json:
        """Do a translated run with the real engine, and return its journal."""
        run = copy.deepcopy(run)
        for control in run["controls"]:
            for abort in control["provider"]["arguments"]["probes"]:
                # The engine's addon waits in real seconds.
                abort["frequency"] = 0.001
        with steps.at_work(self.seams()), engine.Stops() as stops:
            return engine.run(run, stops)

    def called(self, method: str) -> list[float]:
        """When a method was called, each time."""
        return [at for name, at in self.calls if name == method]

    def is_broken(self) -> bool:
        return self.broke_at is not None and self.mended_at is None

    def _asked(self, method: str) -> None:
        self.calls.append((method, self._now))
        if method in self.trouble:
            if self.trouble[method] is hang:
                # For the others, time goes on.
                self.sleep(60)
            self.trouble[method]()

    # Clock: sleeping takes no time. It is only later afterwards.

    def time(self) -> float:
        return self._now

    def sleep(self, seconds: float, /) -> None:
        self._now += seconds

    # Faults

    def get_ready(self, fault: Fault) -> str:
        self._asked("get_ready")
        return "ready to look"

    def apply(self, fault: Fault, turn: int) -> str:
        self._asked("apply")
        if not self.is_broken():
            # The first kill of several, or another experiment in the same lab.
            self.broke_at, self.mended_at = self._now, None
        return f"applied the {fault.type}"

    def took_effect(self, fault: Fault, turn: int) -> str:
        self._asked("took_effect")
        return f"the {fault.type} is on"

    def still_on(self, fault: Fault) -> str:
        self._asked("still_on")
        return f"the {fault.type} is still on"

    def remove(self, fault: Fault) -> str:
        self._asked("remove")
        if not self.is_broken():
            return "there was nothing to remove"
        self.mended_at = self._now
        return f"removed the {fault.type}"

    def is_gone(self, fault: Fault) -> str:
        self._asked("is_gone")
        if self.is_broken():
            raise LabError(f"the {fault.type} is still there")
        return f"the {fault.type} is gone"

    # Metrics

    def slos(self) -> Mapping[str, float]:
        return {
            "browse-availability": 0,
            "browse-latency": 0,
            "place-order-availability": 0,
            "process-order-freshness": 40,
        }

    def burn(self, slo: str, window: float, start: float, end: float) -> Samples:
        self._asked("burn")
        return self._read(0, self.burns.get(slo, 0), start, end, self.slos()[slo])

    def bad_answers(self, slo: str, window: float, start: float, end: float) -> Samples:
        self._asked("bad_answers")
        return self._read(0, self.burns.get(slo, 0), start, end, self.slos()[slo])

    def measure(self, name: str, start: float, end: float) -> Samples:
        self._asked("measure")
        return self._read(*self.measures[name], start, end)

    def count(self, name: str, start: float, end: float) -> float:
        self._asked("count")
        self.counted.append((name, start, end))
        return self.counts[name]

    def _read(
        self, normal: float, broken: float, start: float, end: float, late: float = 0
    ) -> Samples:
        """One reading every 5 s. The last one before a change still shows the old."""
        first = float("inf") if self.broke_at is None else self.broke_at + late
        last = float("inf") if self.mended_at is None else self.mended_at + late
        times = [start + n * 5 for n in range(int((end - start) / 5) + 1)]
        return [(at, broken if first < at <= last else normal) for at in times]

    # Toggles

    def set(self, variables: Variables) -> str:
        self.changed = {service: dict(to) for service, to in variables.items()}
        self._asked("set")
        return f"restarted {', '.join(variables)}"

    def put_back(self, variables: Variables) -> str:
        self._asked("put_back")
        self.changed = {}
        return f"{', '.join(variables)} as before"

    # AlertChecks

    def result(
        self, check: str, expected: Sequence[ExpectedAlert], broke_at: float, recovered_at: float
    ) -> CheckResult:
        self._asked(check)
        wrong = check in self.alerts_wrong
        return CheckResult(check, not wrong, "as it should", "not at all" if wrong else "just so")

    # Lab

    def sweep_and_look(self) -> str:
        self._asked("sweep_and_look")
        return "nothing was left over. Everything answers."

    def was_clean(self, seconds: float) -> str:
        self._asked("was_clean")
        return f"no SLO burned over the last {seconds:g} s, and no alert is on"

    def still_measuring(self) -> str:
        self._asked("still_measuring")
        return "the traffic flows"

    # Evidence

    def begin(self, folder: Path) -> str:
        self._asked("begin")
        return f"noted what the cluster looks like in {folder.name}"

    def keep(self, folder: Path, start: float, end: float) -> str:
        self._asked("keep")
        (folder / "alerts.json").write_text("[]")
        return f"kept {end - start:g} s in {folder.name}"


def refuse(why: str) -> Callable[[], NoReturn]:
    """For `trouble`: the method says that it couldn't."""

    def raises() -> NoReturn:
        raise LabError(why)

    return raises


def hang() -> NoReturn:
    """For `trouble`: the method never returns. Something else has to end it, and soon."""
    threading.Event().wait(5)
    raise AssertionError("nothing ended this in 5 seconds")
