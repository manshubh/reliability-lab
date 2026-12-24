"""What the gateway counted during a run, exact to the last request.

PromQL's increase() is an estimate: it stretches what it sees to the edges of
its window, and gives 20.8 for 20 requests. So this reads the samples as they
are stored, and adds up each pod's own growth. Where a reading is missing, it
stops: a count with a hole in it would look like a gap.
"""

import time
from collections.abc import Mapping
from itertools import pairwise

from lab_load.lab import LoadError
from lab_load.prometheus import CLOCKS_APART_SECONDS, Prometheus, Samples
from lab_load.results import Run, Seen

_PATIENCE_SECONDS = 30


def seen(prometheus: Prometheus, limits_ms: Mapping[str, int], run: Run) -> dict[str, Seen]:
    """What the gateway counted of each journey, from the run's start to its end."""
    start = run.started - CLOCKS_APART_SECONDS
    end = run.ended + CLOCKS_APART_SECONDS
    _wait_for_a_reading_after(end, prometheus)
    # Back to the pause before the start, and no further: every reading from
    # then on has the orders to view in it.
    seconds = int(time.time() - run.prepared)

    def series(selector: str) -> list[Samples]:
        return prometheus.samples(selector, seconds)

    def count(selector: str) -> int:
        return sum(growth(samples, start, end) for samples in series(selector))

    if not series('traefik_router_requests_total{journey!=""}'):
        raise LoadError("Prometheus has none of the gateway's counters.")
    counted = {}
    for journey, limit_ms in limits_ms.items():
        requests = f'traefik_router_requests_total{{journey="{journey}"'
        # 499 is the gateway's code for a user who left before the answer.
        in_time = (
            f'traefik_router_request_duration_seconds_bucket{{journey="{journey}",'
            f'code!~"5..|499",le="{limit_ms / 1000}"}}'
        )
        counted[journey] = Seen(
            requests=count(f"{requests}}}"),
            errors=count(f'{requests},code=~"5.."}}'),
            unanswered=count(f'{requests},code="499"}}'),
            in_time=count(in_time),
        )
        if counted[journey].served and not series(in_time):
            raise LoadError(
                f"The running gateway doesn't count {journey}'s answers within {limit_ms} ms, "
                "the limit in the SLO file. 'make up' brings the two together."
            )
    return counted


def growth(samples: Samples, start: float, end: float) -> int:
    """How much a counter grew, from its last reading before `start` to its first after `end`."""
    before = [value for at, value in samples if at <= start]
    during = [value for at, value in samples if start < at <= end]
    after = [value for at, value in samples if at > end]
    readings = [*before[-1:], *during, *after[:1]]
    # A counter born since the start begins with the 0 that Prometheus stores
    # for its birth. When it is born in the milliseconds of a scrape, that 0 is
    # stored as the second reading.
    if not before and 0 not in readings[:2]:
        raise LoadError(
            "Prometheus didn't read all of the gateway's counters just before the run. "
            "Either it couldn't reach one of the gateway's pods, or its own pod was replaced "
            "since then, and its data went with it."
        )
    # It falls only when its process has restarted, and counts from 0 again.
    return int(sum(new - old if new >= old else new for old, new in pairwise(readings)))


def _wait_for_a_reading_after(end: float, prometheus: Prometheus) -> None:
    """Prometheus reads the gateway's counters every 5 s, so the last requests show late."""
    deadline = time.monotonic() + _PATIENCE_SECONDS
    # For each pod that is there now, when it was read, or 0 if that failed: up
    # is then 0. A pod that is gone has no more to say.
    read_at = 'up{job="gateway/traefik"} * timestamp(up{job="gateway/traefik"})'
    while True:
        try:
            if all(at > end for at in prometheus.latest(read_at)):
                return
            problem = "Prometheus couldn't read every pod of the gateway after the run."
        except LoadError as error:
            problem = str(error)
        if time.monotonic() > deadline:
            raise LoadError(problem)
        time.sleep(1)
