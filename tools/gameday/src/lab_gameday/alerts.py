"""Whether the alerts did their job in an experiment, by what reached the alert sink.

An alert that stays silent and one that rings for nothing are both failures, and
only one of them gets complaints. So we ask where a person's phone would be, and
ask Prometheus only what got lost on the way there.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from lab_gameday import sink
from lab_gameday.checks import HOLE_SECONDS, READ_EVERY_SECONDS
from lab_gameday.model import ExpectedAlert
from lab_gameday.outcome import CheckResult
from lab_gameday.seams import Clock, LabError
from lab_gameday.translate import ALERTS_END_SECONDS
from lab_load.lab import LoadError
from lab_load.prometheus import Prometheus
from repo_checks.runbooks import incomplete, published, runbook_problems, runbooks, wrong_runbook

# How long to go on asking, in seconds, when there was no answer.
_PATIENCE = 30
# How long before the break to begin reading. The end of an alert is no use without its
# beginning, which may have been delivered just before.
_JUST_BEFORE = 60

# Whether a check holds, what was measured, and the number in that, if there is one.
type _Answer = tuple[bool, str, float | None]


@dataclass(frozen=True)
class _Heard:
    """What is known of an experiment's alerts at a moment."""

    at: float
    rang: Sequence[sink.Ring]
    # Those that fired in Prometheus and that the sink knows nothing of, and when each was
    # last seen to fire.
    lost: Mapping[str, float]

    def still_on(self) -> list[str]:
        on = [ring.alert for ring in self.rang if ring.ended is None]
        return on + [name for name, last in self.lost.items() if self.at - last <= HOLE_SECONDS]


class SinkAlerts:
    """See `AlertChecks` in seams.py. `root` is the repository, where the runbooks are."""

    def __init__(self, root: Path, prometheus: Prometheus, clock: Clock) -> None:
        self._root = root
        self._prometheus = prometheus
        self._clock = clock

    def result(
        self, check: str, expected: Sequence[ExpectedAlert], broke_at: float, recovered_at: float
    ) -> CheckResult:
        limit = _limits(expected)[check]
        # Until when to wait for the last alert to end. The other checks come after it.
        due = recovered_at + ALERTS_END_SECONDS if check == "alerts-resolved" else 0
        give_up = max(self._clock.time(), due) + _PATIENCE
        while True:
            now = self._clock.time()
            try:
                heard = self._heard(broke_at, now)
                if now >= due or not heard.still_on():
                    break
            except LabError as error:
                # Not `now`: a question can take 20 s, and the step's own limit is near.
                if self._clock.time() >= give_up:
                    return CheckResult(check, None, limit, f"not known: {error}")
            self._clock.sleep(READ_EVERY_SECONDS)
        match check:
            case "alerts-resolved":
                answer = _resolved(heard, recovered_at)
            case "alerts-fired":
                answer = _fired(expected, heard, broke_at)
            case "no-unexpected-alerts":
                answer = _unexpected(expected, heard, broke_at)
            case "alerts-complete":
                answer = _all_of(heard.rang, lambda ring: incomplete(ring.delivery))
            case _:
                answer = _all_of(heard.rang, self._runbook)
        holds, said, value = answer
        return CheckResult(check, holds, limit, said, value)

    def _heard(self, broke_at: float, now: float) -> _Heard:
        """Every alert that was on after the break, whenever it began.

        One that was over by then doesn't count, even if only the news of it came later.
        """
        rang = [
            ring
            for ring in sink.rings(sink.records(broke_at - _JUST_BEFORE))
            if ring.over is None or ring.over >= broke_at
        ]
        # Alertmanager sends no end without a beginning. The record is gone with the sink's pod.
        if lost := [r.alert for r in rang if r.began >= broke_at and r.delivery["ends_at"]]:
            raise LabError(f"the sink knows that {', '.join(lost)} ended, and not that it began")
        try:
            fired = self._prometheus.series('ALERTS{alertstate="firing"}', since=broke_at)
        except LoadError as error:
            raise LabError(str(error)) from None
        known = {ring.alert for ring in rang}
        last_seen = {one["metric"]["alertname"]: one["values"][-1][0] for one in fired}
        return _Heard(now, rang, {a: at for a, at in last_seen.items() if a not in known})

    def _runbook(self, ring: sink.Ring) -> Iterable[str]:
        """What is wrong with the page that an alert leads to: read here, not on GitHub."""
        pages = {published(page): page for page in runbooks(self._root)}
        url = ring.delivery["annotations"].get("runbook_url")
        if not url:
            return ["there is no link"]
        wrong = [*wrong_runbook({**ring.delivery, "alert": ring.alert}, pages)]
        return wrong or runbook_problems(pages[url].read_text())


def _limits(expected: Sequence[ExpectedAlert]) -> Mapping[str, str]:
    """What each check asks for, in words."""
    must = [f"{alert.alert} within {alert.within:g} s" for alert in expected if not alert.optional]
    may = [alert.alert for alert in expected if alert.optional]
    return {
        "alerts-resolved": f"each ended within {ALERTS_END_SECONDS} s of the recovery",
        "alerts-fired": ", ".join(must) or "none has to ring",
        "no-unexpected-alerts": f"no other, only {', '.join(may)} may" if may else "no other",
        "alerts-complete": "each has severity, summary, runbook and dashboard",
        "runbook-resolves": "the link of each leads to a complete runbook",
    }


def _resolved(heard: _Heard, recovered_at: float) -> _Answer:
    """An alert has ended when the sink hears so, up to 10 s after Prometheus knew.

    For whoever was woken, it is over then, and an end that never arrives is none. Of an
    alert that rings again, the last end counts.
    """
    if on := heard.still_on():
        after = heard.at - recovered_at
        return False, f"still on {after:.0f} s after the recovery: {', '.join(on)}", None
    if not heard.rang:
        return True, "no alert rang", None
    ended, alert = max((ring.ended or 0, ring.alert) for ring in heard.rang)
    # In whole seconds: the lab's clock and this one are up to one apart.
    took = max(0, round(ended - recovered_at))
    said = f"the last, {alert}, {took} s after the recovery" if took else "0 s: all had ended by it"
    return took <= ALERTS_END_SECONDS, said, took


def _fired(expected: Sequence[ExpectedAlert], heard: _Heard, broke_at: float) -> _Answer:
    """Whether each that has to ring was delivered in time. No fault rings one before it began."""
    in_time, said, times = True, [], []
    for must in expected:
        if must.optional:
            continue
        rang = [r for r in heard.rang if r.alert == must.alert and r.began >= broke_at]
        if rang:
            times.append(round(rang[0].reached - broke_at))
            in_time &= times[-1] <= must.within
            said.append(f"{must.alert} after {times[-1]} s")
        else:
            in_time = False
            lost, silent = "fired in Prometheus, and never reached the sink", "didn't start to ring"
            said.append(f"{must.alert} {lost if must.alert in heard.lost else silent}")
    if not said:
        return True, "nothing to wait for", None
    return in_time, ", ".join(said), max(times) if len(times) == len(said) else None


def _unexpected(expected: Sequence[ExpectedAlert], heard: _Heard, broke_at: float) -> _Answer:
    known = {alert.alert for alert in expected}
    others = [
        f"{ring.alert} "
        + (f"after {ring.reached - broke_at:.0f} s" if ring.began >= broke_at else "since before")
        for ring in heard.rang
        if ring.alert not in known
    ]
    # `_fired` tells of the ones that have to ring.
    must = {alert.alert for alert in expected if not alert.optional}
    others += [f"{name}, which never reached the sink" for name in heard.lost if name not in must]
    if not others:
        return True, "no other rang", 0
    return False, f"{len(others)} rang that nobody expected: {'; '.join(others)}", len(others)


def _all_of(rang: Sequence[sink.Ring], problems: Callable[[sink.Ring], Iterable[str]]) -> _Answer:
    """Whether none of the alerts has a problem. Nothing was tried if none rang, and it says so."""
    if not rang:
        return True, "nothing to look at: no alert rang", None
    # An alert that rang twice is looked at twice, and named once.
    if wrong := dict.fromkeys(f"{r.alert}: {problem}" for r in rang for problem in problems(r)):
        return False, "; ".join(wrong), None
    return True, f"so it is for {', '.join(dict.fromkeys(r.alert for r in rang))}", None
