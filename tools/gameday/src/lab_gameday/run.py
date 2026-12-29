"""A whole game day: experiments one after the other, in one lab and one stream of traffic.

One that went wrong doesn't keep the next from starting. Its first step sweeps
the lab and looks whether it answers, and nothing is broken before the clean
minutes are over. So a lab that is still broken makes an `error` or a `skipped`,
never a wrong verdict, and each start is one more try to repair it.

There is no time limit for the whole. Every step has one, and so has everything
that is done between two experiments, so it ends. What must not last is a fault,
and only a step's own limit can end that in time.
"""

import fcntl
import json
import math
import os
import sys
import threading
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, TextIO

from lab_gameday import engine, results, steps
from lab_gameday.evidence import look_for_private
from lab_gameday.model import Experiment
from lab_gameday.seams import Evidence, LabError, Seams
from lab_gameday.translate import Json
from lab_gameday.verdict import Verdict, decide
from lab_load import ran_on
from lab_load.lab import LoadError

# One for the machine, as the lab is. Not in the repository, of which there may be two
# clones, nor in $TMPDIR, which cron doesn't have.
_LOCK = Path("/tmp/reliability-lab-gameday.lock")
# How long an experiment's evidence may take, in seconds, before nobody waits for it any more.
_KEPT_WITHIN = 300
# How long a line may take to get to the screen, in seconds.
_SAID_WITHIN = 1

# Given the most minutes that the traffic may be needed for.
type OpenLab = Callable[[int], AbstractContextManager[tuple[Seams, Evidence]]]


def game_day(
    runs: Sequence[tuple[Experiment, Json]], folder: Path, alerts: Collection[str], lab: OpenLab
) -> int:
    """Do the translated runs, keep everything in `folder`, and return the exit code.

    0: every verdict is pass, xfail or xpass, and all evidence was kept. 130:
    somebody stopped it. 1: anything else. Which it was is in results.json.
    """
    with _only_one(), engine.Stops() as stops:
        if (folder / ran_on.FILE).exists():
            raise LabError(f"{folder} has a game day in it already: give it another LAB_RUN_ID")
        folder.mkdir(parents=True, exist_ok=True)
        limits = [
            step["provider"]["arguments"]["time_limit"]
            for _, run in runs
            for step in (*run["method"], *run["rollbacks"])
        ]
        minutes, start = math.ceil(sum(limits) / 60), time.time()
        say(ran_on.sentence(ran_on.write(folder / ran_on.FILE, minutes)))
        day = _Day(folder, stops)
        try:
            with lab(minutes) as (seams, evidence):
                for experiment, run in runs:
                    if not stops.asked:
                        day.do(experiment, run, seams, evidence)
                # Before the traffic ends: what comes then is no part of the experiment.
                day.wait_for_evidence()
        except (LabError, LoadError, OSError) as error:
            day.failures.append(str(error))
        day.end([_name(*each) for each in runs], start, alerts)
    if stops.asked:
        say(f"error: stopped by {stops.asked}", sys.stderr)
        return 130
    good = [verdict.verdict in ("pass", "xfail", "xpass") for verdict in day.verdicts.values()]
    return 0 if all(good) and len(good) == len(runs) and not day.failures else 1


class _Day:
    """What has come out so far, and the evidence that is still being kept."""

    def __init__(self, folder: Path, stops: engine.Stops) -> None:
        self._folder = folder
        self._stops = stops
        self._keeping: threading.Thread | None = None
        self.verdicts: dict[str, Verdict] = {}
        # What went wrong beside the experiments. It fails the command and changes no verdict.
        self.failures: list[str] = []

    def do(self, experiment: Experiment, run: Json, seams: Seams, evidence: Evidence) -> None:
        name, clock = _name(experiment, run), seams.clock
        folder, start = self._folder / name, clock.time()
        folder.mkdir()
        say(f"\n{name}: {run['title']}")
        self._try(name, lambda: evidence.begin(folder))

        def tell(step: Mapping[str, Any], output: Mapping[str, Any] | None) -> None:
            minutes, seconds = divmod(int(clock.time() - start), 60)
            always = step["provider"]["arguments"].get("always")
            if output is None and (always or not steps.over()):
                say(f"{minutes:4}:{seconds:02}  {step['name']}")
            elif output and output["ok"] is not None:
                say(f"{minutes:4}:{seconds:02}    {output['said']}")

        journal = None
        try:
            with engine.logged(folder / "engine.log"), steps.at_work(seams):
                journal = engine.run(run, self._stops, tell)
        except Exception as error:
            # Then nobody knows what was done. The next sweep puts back whatever it was.
            self.failures.append(f"{name}: the engine crashed: {type(error).__name__}: {error}")
        variant = run["extensions"][0]["variant"]
        verdict = self.verdicts[name] = decide(experiment, variant, journal)
        say(_in_words(name, verdict))

        def write() -> None:
            result = results.write(folder, experiment, variant, journal, verdict)
            # For the last words on the screen: it may have a flag more.
            self.verdicts[name] = replace(verdict, flags=result.flags)

        def keep() -> None:
            self._try(name, lambda: evidence.keep(folder, start, end))
            # Once more: now the alerts are there, and the cluster as it is afterwards.
            self._try(name, write)

        end = clock.time()
        text = json.dumps(journal, indent=2, default=str) + "\n"
        self._try(name, lambda: (folder / "journal.json").write_text(text, encoding="utf-8"))
        self._try(name, write)
        self.wait_for_evidence()
        # Beside the next one's clean minutes. A daemon, so that it can't hold up the end.
        self._keeping = threading.Thread(target=keep, name=name, daemon=True)
        self._keeping.start()

    def wait_for_evidence(self) -> None:
        if self._keeping:
            if self._keeping.is_alive():
                most = f"{_KEPT_WITHIN // 60} minutes at most"
                say(f"Keeping the evidence of {self._keeping.name}, {most}")
            self._keeping.join(_KEPT_WITHIN)
            if self._keeping.is_alive():
                self.failures.append(f"{self._keeping.name}: not kept within {_KEPT_WITHIN} s")
            self._keeping = None

    def end(self, planned: Sequence[str], start: float, alerts: Collection[str]) -> None:
        """Write results.json, and say once more what came out."""
        say("")
        for name in planned:
            verdict = self.verdicts.get(name)
            say(_in_words(name, verdict) if verdict else f"{'-':8} {name}: never began")
        write = partial(
            results.write_all, self._folder, planned, start, time.time(), alerts, self.failures
        )
        if written := self._try("results.json", write):
            silent = written.alerts_never_rung
            say(
                "Nobody knows which alerts never rang: some of what the sink got wasn't kept."
                if silent is None
                else f"{len(silent)} of the {len(alerts)} alerts never rang: the list is in "
                "results.json"
            )
        self._try("evidence", lambda: look_for_private(self._folder))
        if written and len(self.failures) > len(written.failures):
            # The file has to say that, too.
            self._try("results.json", write)
        say(f"Written to {self._folder}")
        for failure in self.failures:
            say(f"error: {failure}", sys.stderr)

    def _try[T](self, name: str, do: Callable[[], T]) -> T | None:
        try:
            return do()
        except Exception as error:
            self.failures.append(f"{name}: {error}")
            return None


def say(text: str, to: TextIO | None = None) -> None:
    """Print it, if anybody can still see it. No terminal must stop a repair.

    A closed one raises, and one that is paused (Ctrl-S) takes nothing until it
    goes on. What it didn't take comes with the next line that it does. Only the
    main thread can call this, as only it gets signals.
    """
    with suppress(OSError, ValueError, steps.OutOfTimeError), steps.alarm(_SAID_WITHIN):
        print(text, file=to or sys.stdout, flush=True)


def _name(experiment: Experiment, run: Json) -> str:
    """What its folder is called."""
    variant = run["extensions"][0]["variant"]
    return f"{experiment.id}--{variant}" if variant else experiment.id


def _in_words(name: str, verdict: Verdict) -> str:
    flags = "".join(f"\n{'':9}Look: {flag}" for flag in verdict.flags)
    return f"{verdict.verdict.upper():8} {name}: {verdict.reason}{flags}"


@contextmanager
def _only_one() -> Iterator[None]:
    """One game day at a time on this machine, because there is one lab.

    The lock is the system's. It ends with this process, however that ends.
    """
    # Only to read: the file may be another user's.
    file = os.open(_LOCK, os.O_RDONLY | os.O_CREAT, 0o644)
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    except BlockingIOError:
        raise LabError("a game day is going on already, and there is only one lab") from None
    finally:
        os.close(file)
