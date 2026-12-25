"""A run's recording, opened in a Prometheus of its own, gets the same verdicts as the run."""

import gzip
import json
from pathlib import Path

from lab_load.counts import counts
from lab_load.prometheus import Prometheus
from lab_load.recording import opened, save
from lab_load.results import Journey, Run, Seen
from lab_load.verdict import Answer, worst
from lab_slos.files import load

SLOS = Path(__file__).parents[3] / "reliability" / "slos"
# A run of three minutes, made up. Seconds below are counted from its start.
START = 1798120715


def journey(name: str, sent: int) -> Journey:
    return Journey(name, sent, sent, 0, 0, None, Seen(sent, 0, 0, sent))


RUN = Run(
    prepared=START - 15,
    started=START,
    ended=START + 180,
    journeys=[journey("browse", 7_200), journey("place-order", 1_800), journey("view-order", 360)],
)

# What was read of a counter, and when.
type Readings = list[tuple[float, int]]


def line(name: str, readings: Readings, **labels: str) -> str:
    samples = [[round(START + at + 0.123, 3), str(count)] for at, count in readings]
    return json.dumps({"metric": {"__name__": name, **labels}, "values": samples}) + "\n"


def gateway(journey: str, code: str, pod: str, answers: Readings, fast: Readings) -> str:
    limit = "0.5" if journey == "place-order" else "0.25"
    of = {"namespace": "gateway", "pod": pod, "journey": journey, "code": code}
    duration = "traefik_router_request_duration_seconds"
    return (
        line("traefik_router_requests_total", answers, **of)
        + line(f"{duration}_count", answers, **of)
        + line(f"{duration}_bucket", fast, le=limit, **of)
        + line(f"{duration}_bucket", answers, le="+Inf", **of)
    )


def users(journey: str, served: Readings, unserved: Readings) -> str:
    of = {"job": "k6", "journey": journey}
    return line("served_total", served, condition="nonzero", **of) + (
        line("served_total", unserved, condition="zero", **of) if unserved else ""
    )


def database(pod: str, due: Readings, late: Readings) -> str:
    of = {"namespace": "app", "pod": pod}
    return line("cnpg_orders_due_total", due, **of) + line("cnpg_orders_late_total", late, **of)


# 30 slow answers, all in the first minute.
A: Readings = [(-3, 0), (2, 40), (62, 1_240), (177, 3_540), (182, 3_600)]
A_FAST: Readings = [(-3, 0), (2, 10), (62, 1_210), (177, 3_510), (182, 3_570)]
# A pod that is replaced by another.
B: Readings = [(-1, 0), (64, 1_280), (99, 1_980)]
C: Readings = [(101.5, 0), (104, 40), (179, 1_540), (184, 1_580)]
# 57 users got no answer, and the gateway knows of 50 of them. The first came in
# the middle of the run, as did the first 503.
LEFT: Readings = [(124.9, 0), (127, 50), (182, 50)]
FAILED: Readings = [(121.5, 0), (122, 12), (182, 12)]

MADE_UP = [
    gateway("browse", "200", "a", A, A_FAST),
    gateway("browse", "200", "b", B, B),
    gateway("browse", "200", "c", C, C),
    gateway("browse", "499", "a", LEFT, LEFT),
    users("browse", [(1, 0), (62, 2_480), (180.2, 7_143)], [(1, 0), (127, 57), (180.2, 57)]),
    gateway(
        "place-order",
        "201",
        "a",
        [(-3, 20), (62, 640), (182, 1_808)],
        [(-3, 20), (62, 636), (182, 1_803)],
    ),
    gateway("place-order", "503", "a", FAILED, FAILED),
    users("place-order", [(1, 0), (62, 620), (180.2, 1_788)], [(1, 0), (122, 12), (180.2, 12)]),
    # Every answer is slow. The 100 are another run's.
    gateway("view-order", "200", "a", [(-3, 100), (62, 224), (182, 460)], [(-3, 0), (182, 0)]),
    users("view-order", [(1, 0), (62, 124), (180.2, 360)], []),
    # The primary fails, and the other pod goes on with the same table.
    database("1", [(-4, 9_000), (106, 9_660), (126, 9_860)], [(-4, 7), (106, 7), (126, 7)]),
    database("2", [(146, 10_060), (221, 10_800), (226, 10_800)], [(146, 7), (151, 11), (226, 11)]),
    # What a recording holds besides.
    line("slo:bad_ratio:rate2m", [(2, 0), (7, 0)], slo="browse-latency"),
    line("node_memory_MemTotal_bytes", [(-3, 10**10), (182, 10**10)], instance="a"),
    line("container_memory_working_set_bytes", [(-3, 10**8), (182, 10**8)], pod="etcd"),
]

# Worked out by hand, from the numbers above: from the last reading up to second
# 65 to the first after 181, and for the orders from 109 to 225.
EXPECTED = [
    ("browse-availability", "users", 57, 4_720, Answer.BROKEN),
    ("browse-latency", "gateway", 0, 4_690, Answer.KEPT),
    ("place-order-availability", "gateway", 12, 1_180, Answer.BROKEN),
    ("place-order-latency", "gateway", 1, 1_168, Answer.KEPT),
    ("process-order-freshness", "database", 4, 1_140, Answer.BROKEN),
    ("view-order-availability", "gateway", 0, 236, Answer.TOO_SHORT),
    ("view-order-latency", "gateway", 236, 236, Answer.BROKEN),
]


def verdicts(prometheus: Prometheus) -> list[tuple[str, str, int, int, Answer]]:
    judged = [worst(slo, counts(prometheus, slo, RUN)) for slo in load(SLOS)]
    return [(v.slo.name, v.count.by, v.count.bad, v.count.all, v.answer) for v in judged]


def test_a_recording_gets_the_verdicts_of_the_run(tmp_path: Path) -> None:
    file, again = tmp_path / "a.gz", tmp_path / "b.gz"
    file.write_bytes(gzip.compress("".join(MADE_UP).encode()))
    # The first Prometheus stands in for the lab's.
    with opened(file) as prometheus:
        assert verdicts(prometheus) == EXPECTED
        save(prometheus, again, since=RUN.prepared)
    with opened(again) as prometheus:
        assert verdicts(prometheus) == EXPECTED
