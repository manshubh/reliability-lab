"""What an experiment can measure beside the SLOs.

A file names a measure and never holds a query: "calls to payments" has to mean
the same in every experiment, and whoever changes a query changes it here, once.
"""

from dataclasses import dataclass
from typing import Literal

type Unit = Literal["count", "per second", "share", "seconds"]

# How old a reading may be. One comes every 5 s. Left alone, Prometheus goes back for
# up to 5 minutes, and an old value looks like a new one.
FRESH_SECONDS = 6


@dataclass(frozen=True)
class Measure:
    # In the words of a report: "the highest <description>" must make sense.
    description: str
    unit: Unit
    # PromQL with one series as its answer. None: Prometheus can't know it, so the
    # runner counts it, once, for the whole experiment. It has no value "before".
    query: str | None = None
    # Which pods it is read from, as labels of `up`. While one of them is there and can't
    # be read, there is no answer. "": from one pod, without which the query has none.
    pods: str = ""
    # How far back a reading looks, in seconds. One that is taken any sooner after
    # a moment also shows what was before that moment.
    looks_back: int = 0
    # The most it can be. No limit over it can be broken, and no `at_most` that says
    # just this. A `below` that does can: a full pool isn't below 100%.
    highest: float | None = None


MEASURES = {
    # Counted by the caller, once a call has ended. With payments cut off, these are
    # the timeouts, of which payments-sim itself knows nothing.
    "payments-calls": Measure(
        "number of calls that the workers make to payments-sim each second, answered or not",
        "per second",
        'sum(rate(http_client_requests_total{job="worker",peer="payments-sim"}[30s]))',
        pods='job="worker"',
        looks_back=30,
    ),
    # From the database: a gauge of the worker's would be gone when the worker is.
    "orders-pending": Measure(
        "number of orders placed and not completed yet",
        "count",
        f"max(last_over_time(cnpg_orders_pending_count[{FRESH_SECONDS}s]))",
    ),
    "orders-lost": Measure(
        "number of orders that a user was told are accepted and that never completed, "
        "and of jobs that were thrown away",
        "count",
    ),
    # A pool belongs to one pod, so it is full when that pod's is, however many
    # connections the other pods have left.
    "db-connections-in-use": Measure(
        "number of database connections in use at once by one worker pod",
        "count",
        f'max(last_over_time(db_pool_connections{{job="worker",state="in_use"}}[{FRESH_SECONDS}s]))',
        pods='job="worker"',
        # DB_MAX_CONNS, for as long as no Deployment sets it.
        highest=8,
    ),
    # Without the worker's: its jobs may wait for a connection, as no user waits for
    # them. A worker that is busy with ten orders can have all 8 in use for a moment.
    "db-pool-in-use": Measure(
        "share of a pod's database connections in use at once, in api or orders",
        "share",
        f'max(last_over_time(db_pool_connections{{job=~"api|orders",state="in_use"}}[{FRESH_SECONDS}s])'
        f" / ignoring(state) last_over_time(db_pool_connections_max[{FRESH_SECONDS}s]))",
        pods='job=~"api|orders"',
        highest=1,
    ),
    "seconds-until-ready": Measure(
        "time from a crash to the container being ready again",
        "seconds",
    ),
}
