"""How many answers were bad during a run, for each SLO, exact to the last one.

Which of the gateway's answers and of the database's orders are bad isn't decided
here: those counters come from the SLO files' own tool, and the alerts watch the
same ones. For the users, k6 decides it (load/baseline.js, "judge").
"""

from collections.abc import Callable, Iterable, Sequence
from itertools import accumulate, chain

from lab_load.gateway import growth
from lab_load.lab import LoadError
from lab_load.prometheus import CLOCKS_APART_SECONDS, Prometheus, Samples
from lab_load.results import Run
from lab_load.verdict import Count, Missing, Verdict, worst
from lab_slos.counters import counters
from lab_slos.files import Availability, Freshness, Latency, Slo

# The first minute isn't judged, as nothing is warm yet then: the first order of a
# trial took 407 ms. The count begins with the last reading before this time.
# There is one every 5 s, so it is from after the minute, too.
NOT_JUDGED_SECONDS = 60 + 5

# How long the database's exporter goes on giving the same answer
# (metricsQueriesTTL in platform/data/orders-db.yaml).
ANSWER_KEPT_SECONDS = 4


def limits_ms(slos: Sequence[Slo]) -> dict[str, int]:
    """How soon each journey must be answered, in milliseconds."""
    return {
        slo.journey: slo.indicator.threshold_ms
        for slo in slos
        if isinstance(slo.indicator, Latency)
    }


def judge(prometheus: Prometheus, slo: Slo, run: Run) -> Verdict | Missing:
    """Whatever can't be read for one SLO, the others still get their verdict."""
    try:
        if isinstance(slo.indicator, Freshness):
            wait_for_the_last_orders(prometheus, slo.indicator, run)
        return worst(slo, counts(prometheus, slo, run))
    except LoadError as error:
        return Missing(slo, str(error))


def counts(prometheus: Prometheus, slo: Slo, run: Run) -> list[Count]:
    """What was counted for this SLO, by each side that has a say in it."""
    which = counters(slo)

    def read(selector: str) -> list[Samples]:
        # From the pause before the start on, as in gateway.py.
        return prometheus.samples(selector, since=run.prepared + CLOCKS_APART_SECONDS)

    by, delay = "gateway", 0
    if isinstance(slo.indicator, Freshness):
        by, delay = "database", settled_after(slo.indicator)

    def count(selector: str) -> int:
        series = read(selector)
        if by == "database":
            series = [one_table(series)]
        return _grown(series, run, f"the {by}'s", delay)

    every, part = count(which.all), count(which.part)
    if isinstance(slo.indicator, Latency) and every and not read(which.part):
        # Not "all of them were late".
        raise LoadError(
            f"the gateway didn't count {slo.journey}'s answers within "
            f"{slo.indicator.threshold_ms} ms, the limit in the SLO file."
        )
    found = [Count(by, part if which.part_is == "bad" else every - part, every)]
    if isinstance(slo.indicator, Availability):
        found.append(_users(slo.journey, run, read))
    return found


def _users(journey: str, run: Run, read: Callable[[str], list[Samples]]) -> Count:
    """What k6 counted. The gateway can't count a request that never reached it.

    Every request without an answer is bad here. The gateway writes some of them
    down as 499, "the user left", which the SLO takes for good. But nobody
    closes a tab in this run: k6 leaves only after 20 s without an answer.
    """

    def answers(condition: str) -> list[Samples]:
        # k6 begins with the run, so before the first request, each of its counters
        # is at 0. Prometheus stores that too, but not for a first failure that
        # comes over an hour later.
        series = read(f'served_total{{job="k6",journey="{journey}",condition="{condition}"}}')
        return [[(run.prepared, 0.0), *samples] for samples in series]

    served, unserved = answers("nonzero"), answers("zero")
    sent = sum(j.sent for j in run.journeys if j.name == journey)
    arrived = sum(samples[-1][1] for samples in [*served, *unserved])
    if arrived != sent:
        raise LoadError(
            f"k6 sent {sent:,} requests for {journey}, and Prometheus knows of {arrived:,.0f}."
        )
    bad = _grown(unserved, run, "k6's")
    return Count("users", bad, bad + _grown(served, run, "k6's"))


def _grown(series: Iterable[Samples], run: Run, whose: str, delay: int = 0) -> int:
    """How much these counters grew, taken together, in the part of the run that is judged."""
    start = run.started + NOT_JUDGED_SECONDS + delay
    end = run.ended + CLOCKS_APART_SECONDS + delay
    return sum(growth(samples, start, end, whose) for samples in series)


def settled_after(indicator: Freshness) -> int:
    """How long after an order was placed a reading surely says whether it was late."""
    return indicator.judged_after_seconds + ANSWER_KEPT_SECONDS


def wait_for_the_last_orders(prometheus: Prometheus, indicator: Freshness, run: Run) -> None:
    """Wait until the orders placed at the very end are judged, and Prometheus has read it."""
    due = run.ended + CLOCKS_APART_SECONDS + settled_after(indicator)
    # Whichever of the database's pods it is: they all count the same table.
    read_at = "timestamp(cnpg_orders_due_total)"
    prometheus.wait_until(
        lambda: any(at > due for at in prometheus.latest(read_at)),
        "Prometheus couldn't read the database's counts of orders after the run.",
        due=due,
    )


def one_table(series: Iterable[Samples]) -> Samples:
    """Put what all of the database's pods counted in one line, by time.

    They count the same table. So after a failover, the same totals come from
    another pod, with no 0 before them. And the table only grows: a number that
    is lower than an earlier one is an old answer, not a counter that restarted.
    """
    by_time = sorted(chain.from_iterable(series))
    highest = accumulate((value for _, value in by_time), max)
    return [(at, value) for (at, _), value in zip(by_time, highest, strict=True)]
