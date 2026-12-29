"""How the users fared over a stretch of time, and what else an experiment measures.

Burn rates are worked out here, from the readings that Prometheus stored. Its own
rate() and increase() guess: they stretch what they see to the whole window, and
leave out a counter's first value. k6 has no counter of failures before the first
one, so the first five seconds of an outage would be missing.

There is a reading at every full 5 s of the clock, so any two answers about the
same time have the same moments. Where the count wasn't read in the 6 s before
one, that one is left out.
"""

import math
import time
from bisect import bisect_right
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import accumulate, pairwise

from lab_gameday.checks import HOLE_SECONDS, READ_EVERY_SECONDS
from lab_gameday.kubectl import kubectl
from lab_gameday.measures import FRESH_SECONDS, MEASURES, Measure
from lab_gameday.seams import LabError, Samples
from lab_load.counts import one_table
from lab_load.lab import LoadError
from lab_load.prometheus import Prometheus
from lab_slos.alerts import allowed
from lab_slos.counters import counters
from lab_slos.files import Freshness, Latency, Slo

# Prometheus stores a reading under the time at which it began. 99 of 100 take less than
# 0.15 s, and its clock may be a second behind this machine's.
_STORED_AFTER_SECONDS = 1

# When k6 has surely told how an order ended, after it was sent: it waits for 20 s
# (load/baseline.js), and sends its numbers every 5 s. The rest is for the clocks.
_ANSWER_TOLD_SECONDS = 26

# k6's orders between two moments: how many the database has, how many of those aren't
# completed, and how many it doesn't have. k6 counts its orders, and ends each one's key
# with its number (load/baseline.js), so one that is missing between two others was
# refused or is lost. Its neighbour may have been placed a moment before `start` or after
# `end`, as they don't arrive in exactly the order of their numbers.
_ORDERS = """
WITH orders AS (
    SELECT status,
        created_at BETWEEN to_timestamp({start:.3f}) AND to_timestamp({end:.3f}) AS asked,
        split_part(idempotency_key, '-', 2) AS run,
        split_part(idempotency_key, '-', 3)::bigint AS n
    FROM orders
    WHERE created_at > to_timestamp({start:.3f}) - interval '1 minute'
        AND idempotency_key ~ '^baseline-[0-9]+-[0-9]+$'
), runs AS (
    SELECT run, min(n) AS first, max(n) AS last FROM orders WHERE asked GROUP BY run
)
SELECT count(*) FILTER (WHERE asked), count(*) FILTER (WHERE asked AND status <> 'completed'),
    (SELECT coalesce(sum(last - first + 1), 0) FROM runs) - count(*)
FROM orders JOIN runs USING (run) WHERE n BETWEEN first AND last
"""


@dataclass(frozen=True)
class _Count:
    """What one side counted: all there was, and the bad or the good part of it.

    Each series in it only climbs, see `_climbing`.
    """

    every: Sequence[Samples]
    part: Sequence[Samples]
    part_is: str
    # Nobody knows what was counted before this moment.
    known_from: float

    def knows(self, moment: float) -> bool:
        return self.known_from <= moment

    def between(self, start: float, end: float) -> tuple[float, float]:
        """How many were bad, and how many there were."""
        every, part = (
            sum(_total(samples, end) - _total(samples, start) for samples in series)
            for series in (self.every, self.part)
        )
        return part if self.part_is == "bad" else every - part, every

    def read_just_before(self, moment: float) -> bool:
        return any(
            moment - FRESH_SECONDS < at <= moment for samples in self.every for at, _ in samples
        )


class LabMetrics:
    """`Metrics` (seams.py), from the lab's Prometheus and its database.

    It keeps nothing between two calls, so two threads can ask at once. An answer
    takes four queries at most, one after the other. With a `prometheus` that waits
    for 2.5 s, one that has gone silent is given up on in time.
    """

    def __init__(
        self,
        prometheus: Prometheus,
        slos: Sequence[Slo],
        seconds_until_ready: Callable[[], float],
    ) -> None:
        self._prometheus = prometheus
        self._slos = {slo.name: slo for slo in slos}
        self._seconds_until_ready = seconds_until_ready

    def slos(self) -> Mapping[str, float]:
        return {
            name: slo.indicator.judged_after_seconds if isinstance(slo.indicator, Freshness) else 0
            for name, slo in self._slos.items()
        }

    def burn(self, slo: str, window: float, start: float, end: float) -> Samples:
        """Not a number, if nobody asked for anything in a window. That is no burn rate of 0."""
        budget = float(allowed(self._slos[slo]))
        return [
            (at, max((bad / every / budget for bad, every in sides if every), default=math.nan))
            for at, sides in self._counted(slo, window, start, end)
        ]

    def bad_answers(self, slo: str, window: float, start: float, end: float) -> Samples:
        return [
            (at, max(bad for bad, _ in sides))
            for at, sides in self._counted(slo, window, start, end)
        ]

    def measure(self, name: str, start: float, end: float) -> Samples:
        if not (moments := _moments(start, end)):
            return []
        _wait_until_stored(end)
        # A subquery looks at every full 5 s of the clock, too.
        length = moments[-1] - moments[0] + READ_EVERY_SECONDS
        query = f"({_guarded(MEASURES[name])})[{length}s:{READ_EVERY_SECONDS}s]"
        with _asking_for(name):
            series = self._prometheus.at(query, moments[-1])
        if len(series) > 1:
            raise LabError(f"{name}: its query gave {len(series)} answers, and only one can count")
        return [(at, float(value)) for one in series for at, value in one["values"]]

    def count(self, name: str, start: float, end: float) -> float:
        if name == "seconds-until-ready":
            return self._seconds_until_ready()
        if name == "orders-lost":
            return self._orders_lost(start, end)
        raise LabError(f"nobody counts {name}")

    def _counted(
        self, name: str, window: float, start: float, end: float
    ) -> list[tuple[float, list[tuple[float, float]]]]:
        """What each side counted in the `window` seconds before each moment.

        For a journey, the users' side has to be there. They see every answer that
        the gateway gives, and every one that never comes. So when the gateway is
        gone or can't be read, nothing is missing. When k6 can't be, an outage
        might be, however well the gateway says it goes.
        """
        slo, moments = self._slos[name], _moments(start, end)
        if not moments:
            return []
        _wait_until_stored(end)
        # The last reading before the first window, and the one before that, if it failed.
        since = moments[0] - window - HOLE_SECONDS
        with _asking_for(name):
            if isinstance(slo.indicator, Freshness):
                sides = [self._due(slo, since)]
            else:
                sides = [self._answered(slo, since), self._served(slo, since)]
        return [
            (at, [side.between(at - window, at) for side in sides if side.knows(at - window)])
            for at in moments
            if sides[0].read_just_before(at) and sides[0].knows(at - window)
        ]

    def _answered(self, slo: Slo, since: float) -> _Count:
        """The users' side, by what k6 asks of each answer (load/baseline.js, "judge")."""
        asked = "in_time_total" if isinstance(slo.indicator, Latency) else "served_total"
        return self._k6(f'{asked}{{job="k6",journey="{slo.journey}"', 'condition="nonzero"', since)

    def _k6(self, answers: str, good: str, since: float) -> _Count:
        """k6 sends all its counters at once. So one that comes after the others was at 0 before."""
        every, part = self._read(f"{answers}}}", since), self._read(f"{answers},{good}}}", since)
        begun = min((samples[0][0] for samples in every), default=math.inf)
        return _Count(every, part, "good", begun)

    def _served(self, slo: Slo, since: float) -> _Count:
        """The gateway's side, by the same counters as the alerts."""
        which = counters(slo)
        every, part = self._read(which.all, since), self._read(which.part, since)
        if which.part_is == "good" and every and not part:
            raise LabError(f"{slo.name}: the gateway doesn't count by the limit in the SLO's file")
        # A counter that is born begins with a 0. One that doesn't was there before, unread.
        unread = [samples[0][0] for samples in (*every, *part) if samples[0][1]]
        return _Count(every, part, which.part_is, max(unread, default=-math.inf))

    def _due(self, slo: Slo, since: float) -> _Count:
        """The orders', by the database, whichever of its pods is the primary by then."""
        which = counters(slo)
        every, late = (
            one_table(self._prometheus.samples(selector, since))
            for selector in (which.all, which.part)
        )
        if every and not late:
            raise LabError(f"{slo.name}: the database counts the orders, but not the late ones")
        return _Count([every], [late], which.part_is, every[0][0] if every else math.inf)

    def _read(self, selector: str, since: float) -> list[Samples]:
        return [_climbing(samples) for samples in self._prometheus.samples(selector, since)]

    def _orders_lost(self, start: float, end: float) -> float:
        """k6's orders that aren't completed, and those that the database doesn't have.

        A job that was thrown away leaves its order waiting forever, so that one is
        in there. Of the orders that the database doesn't have, those for which k6 got
        an error, or nothing, don't count: nobody was told that they are accepted.

        What this can't see: an order can be stored although k6 got an error. Each of
        those hides one that the database has lost, if there is one. Nor can it see
        those that came after the last order that is there: only a later number shows
        that one is missing.
        """
        said = kubectl(
            *("-n", "app", "exec", "service/orders-db-rw", "-c", "postgres", "--"),
            *("env", "PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=5s"),
            *("psql", "-d", "orders", "-XAt", "-c", _ORDERS.format(start=start, end=end)),
        )
        try:
            stored, waiting, missing = (int(number) for number in said.split("|"))
        except ValueError:
            raise LabError(f"orders-lost: this is no answer from the database: {said!r}") from None
        if not stored:
            raise LabError("orders-lost: the database has none of k6's orders from that time")
        now = time.time()
        with _asking_for("orders-lost"):
            sent = self._k6(
                'http_reqs_total{job="k6",journey="place-order"',
                'expected_response="true"',
                start - HOLE_SECONDS,
            )
        if not (sent.read_just_before(now) and sent.knows(start)):
            raise LabError("orders-lost: k6's count of its orders can't be read")
        # Those that were refused later say nothing about these orders.
        refused, _ = sent.between(start, min(now, end + _ANSWER_TOLD_SECONDS))
        return waiting + max(0, missing - refused)


def _moments(start: float, end: float) -> range:
    every = READ_EVERY_SECONDS
    return range(math.ceil(start / every) * every, math.floor(end / every) * every + 1, every)


def _wait_until_stored(end: float) -> None:
    time.sleep(max(0, min(end - time.time(), 0) + _STORED_AFTER_SECONDS))


def _climbing(samples: Samples) -> Samples:
    """A counter's growth since its first reading, whose value counts as growth, too.

    It falls only when its process has restarted, and counts from 0 again.
    """
    if len(samples) > 1 and not samples[1][1]:
        # The 0 of its birth can be stored second (see growth() in lab_load.gateway).
        samples = samples[1:]
    grown = (
        new - old if new >= old else new for (_, old), (_, new) in pairwise([(0, 0.0), *samples])
    )
    return [(at, total) for (at, _), total in zip(samples, accumulate(grown), strict=True)]


def _total(samples: Samples, moment: float) -> float:
    """What a counter had come to by then, as last read. It was at 0 before its first reading."""
    index = bisect_right(samples, moment, key=lambda sample: sample[0])
    return samples[index - 1][1] if index else 0


def _guarded(measure: Measure) -> str:
    """The query, with no answer for any moment at which it would miss something.

    Prometheus drops a pod's series as soon as it can't read the pod, and a sum is
    then smaller, without a word. A pod that is gone has no `up` any more.
    """
    query = f"({measure.query})"
    if pods := measure.pods:
        query += f" and on() min(last_over_time(up{{{pods}}}[{FRESH_SECONDS}s])) == 1"
        if back := measure.looks_back:
            # A rate gets over one failed reading. It is up to 15% lower then.
            read = f"up{{{pods}}}[{back}s]"
            query += f" and on() max(count_over_time({read}) - sum_over_time({read})) <= 1"
            # The same, if it was Prometheus itself that stood still.
            due = back // READ_EVERY_SECONDS - 1
            query += f" and on() max(count_over_time(up[{back}s])) >= {due}"
    return query


@contextmanager
def _asking_for(name: str) -> Iterator[None]:
    try:
        yield
    except LoadError as error:
        raise LabError(f"{name}: {error}") from None
