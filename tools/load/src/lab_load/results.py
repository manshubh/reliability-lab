"""What a run's summary says: each journey's numbers, and whether they can be trusted."""

import json
from dataclasses import dataclass
from pathlib import Path

# A run that sent less than this share of a journey's requests measured a
# lighter load than the one it is named after.
MIN_SENT = 0.95

# A healthy run takes its time to the millisecond, and up to 20 s more when its
# last requests hang until k6 gives up on them. On a machine that falls asleep,
# it takes longer still: k6 goes on afterwards and sends every request, but
# there was a gap in the traffic.
MAX_SECONDS_OVER = 30


@dataclass(frozen=True)
class Latency:
    """In milliseconds, of the requests that worked."""

    p50: float
    p99: float
    slowest: float


@dataclass(frozen=True)
class Seen:
    """One side's account of a journey: the users', or the gateway's."""

    requests: int
    # Answered with a 5xx.
    errors: int
    # Not answered at all, for the users. For the gateway, those whose user had
    # left before the answer. It never knows of a request that didn't reach it.
    unanswered: int
    # Of those served, the ones within the limit of the journey's latency SLO.
    in_time: int

    @property
    def served(self) -> int:
        return self.requests - self.errors - self.unanswered


@dataclass(frozen=True)
class Journey:
    name: str
    planned: int
    sent: int
    # Due, but never sent: every virtual user was still waiting for an answer.
    dropped: int
    # Answered with a 4xx or 5xx, or not at all.
    failed: int
    # None when no request worked.
    latency: Latency | None
    seen: Seen


@dataclass(frozen=True)
class Run:
    # By this machine's clock: when the last order to view was placed, when the
    # traffic began, after a pause, and when it had ended.
    prepared: float
    started: float
    ended: float
    journeys: list[Journey]


def read(summary: Path) -> Run:
    """What is in the file that load/baseline.js has k6 write."""
    recorded = json.loads(summary.read_text())

    def values(metric: str, tags: str) -> dict[str, float]:
        found: dict[str, float] = recorded["metrics"][f"{metric}{{{tags}}}"]["values"]
        return found

    journeys = []
    for name, planned in recorded["planned"].items():
        scenario = f"scenario:{name}"
        sent = int(values("http_reqs", scenario)["count"])
        # http_req_failed is the rate of "yes" to "did it fail?", so its
        # passes are the failures.
        failed = int(values("http_req_failed", scenario)["passes"])
        times = values("http_req_duration", f"{scenario},expected_response:true")
        # Rates too, of served to not served, and of in time to late.
        unserved = int(values("served", scenario)["fails"])
        in_time = int(values("in_time", scenario)["passes"])
        unanswered = int(values("http_reqs", f"{scenario},status:0")["count"])
        journeys.append(
            Journey(
                name=name,
                planned=planned,
                sent=sent,
                dropped=int(values("dropped_iterations", scenario)["count"]),
                failed=failed,
                # k6 writes 0 ms when there is nothing to measure.
                latency=Latency(times["med"], times["p(99)"], times["max"])
                if sent > failed
                else None,
                seen=Seen(
                    requests=sent,
                    errors=unserved - unanswered,
                    unanswered=unanswered,
                    in_time=in_time,
                ),
            )
        )
    return Run(recorded["preparedAt"], recorded["startedAt"], recorded["endedAt"], journeys)


def problems(run: Run, minutes: int) -> list[str]:
    """Why the run isn't valid, one sentence each. A valid run has none.

    This is about the measurement, not the lab: failed requests were sent as
    planned, so they are a result.
    """
    found = []
    planned, took = minutes * 60, run.ended - run.started
    if took > planned + MAX_SECONDS_OVER:
        found.append(
            f"it took {took:,.0f} s instead of {planned:,}. This machine may have fallen asleep "
            "in the middle, or its clock was set"
        )
    for journey in run.journeys:
        if journey.dropped:
            found.append(
                f"{journey.name}: {journey.dropped:,} due but never sent, "
                "for want of a free virtual user"
            )
        elif journey.sent < MIN_SENT * journey.planned:
            found.append(
                f"{journey.name}: {journey.sent:,} of {journey.planned:,} requests were sent, "
                f"less than {MIN_SENT:.0%}"
            )
    return found


def table(journeys: list[Journey]) -> str:
    rows = [
        f"| {j.name} | {j.planned:,} | {j.sent:,} | {j.failed:,} | {_times(j.latency)} |"
        for j in journeys
    ]
    return "\n".join(
        [
            "| Journey | Planned | Sent | Failed | p50 | p99 | Slowest |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
            *rows,
        ]
    )


def _times(latency: Latency | None) -> str:
    if latency is None:
        return "- | - | -"
    return " | ".join(f"{ms:,.1f} ms" for ms in (latency.p50, latency.p99, latency.slowest))
