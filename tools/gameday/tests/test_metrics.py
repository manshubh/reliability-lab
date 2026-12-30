"""Each way in which a number about the lab could be wrong without anybody noticing."""

import gzip
import json
import math
import re
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from lab_gameday import metrics
from lab_gameday.measures import MEASURES
from lab_gameday.metrics import LabMetrics
from lab_gameday.seams import LabError, Samples
from lab_load.prometheus import Prometheus
from lab_load.recording import opened
from lab_slos.files import Availability, Freshness, Latency, Slo

SLOS = [
    Slo("browse-availability", "browse", "", Availability(), 99.5),
    Slo("browse-latency", "browse", "", Latency(250), 99),
    Slo("process-order-freshness", "process-order", "", Freshness(30, 40), 99),
]
UP, SLOW, LATE = (slo.name for slo in SLOS)

# A full 5 s of the clock. Every reading comes 2 s after one.
T = 1_790_000_000
BEGAN = T - 200

type Series = dict[str, Samples]

SERVED = 'served_total{job="k6",journey="browse",condition="nonzero"}'
UNSERVED = 'served_total{job="k6",journey="browse",condition="zero"}'
IN_TIME = 'in_time_total{job="k6",journey="browse",condition="nonzero"}'
TOO_LATE = 'in_time_total{job="k6",journey="browse",condition="zero"}'
GATEWAY = 'traefik_router_requests_total{journey="browse",code="200",pod="a"}'
GATEWAY_B = 'traefik_router_requests_total{journey="browse",code="200",pod="b"}'
GATEWAY_5XX = 'traefik_router_requests_total{journey="browse",code="503",pod="a"}'
TIMED = 'traefik_router_request_duration_seconds_count{journey="browse",code="200"}'
FAST = 'traefik_router_request_duration_seconds_bucket{journey="browse",code="200",le="0.25"}'
DUE, DUE_B = 'cnpg_orders_due_total{pod="a"}', 'cnpg_orders_due_total{pod="b"}'
OVERDUE, OVERDUE_B = 'cnpg_orders_late_total{pod="a"}', 'cnpg_orders_late_total{pod="b"}'


def climbs(by: float, first: float = 0, start: float = BEGAN, end: float = T + 200) -> Samples:
    """A counter that is read every 5 s, and was at `first` then."""
    times = range(int(start) + 2, int(end), 5)
    return [(at, first + n * by) for n, at in enumerate(times)]


def cut(samples: Samples, start: float, end: float) -> Samples:
    return [(at, value) for at, value in samples if not start < at < end]


# 20 requests a second, and half as many through each of the gateway's pods. 6 orders.
GOOD_DAY: Series = {
    SERVED: climbs(100),
    IN_TIME: climbs(100),
    GATEWAY: climbs(50, first=9_000),
    GATEWAY_B: climbs(50, first=7_000),
    TIMED: climbs(100, first=16_000),
    FAST: climbs(100, first=15_000),
    DUE: climbs(30, first=80_000),
    OVERDUE: climbs(0, first=700),
}


class Stored(Prometheus):
    """Has these series, and understands enough of a selector to find them."""

    def __init__(self, series: Series) -> None:
        super().__init__("127.0.0.1:9090")
        self.series_kept = series

    def samples(self, selector: str, since: float) -> list[Samples]:
        name, _, matchers = selector.partition("{")
        return [
            found
            for series, samples in self.series_kept.items()
            if series.partition("{")[0] == name
            and all(_fits(series, *m) for m in re.findall(r'(\w+)(=~|!~|=)"([^"]*)"', matchers))
            and (found := [sample for sample in samples if sample[0] > since])
        ]


def _fits(series: str, label: str, how: str, wanted: str) -> bool:
    value = re.search(rf'\b{label}="([^"]*)"', series)
    fits = re.fullmatch(wanted if how != "=" else re.escape(wanted), value[1] if value else "")
    return bool(fits) != (how == "!~")


def lab(prometheus: Prometheus) -> LabMetrics:
    return LabMetrics(prometheus, SLOS, lambda: 17.0)


def asked(slo: str, changes: Series, start: float = T, end: float = T + 60) -> dict[float, Any]:
    """The bad answers and the burn rate over 30 s, by the seconds after T."""
    metrics = lab(Stored(GOOD_DAY | changes))
    bad = metrics.bad_answers(slo, 30, start, end)
    burns = metrics.burn(slo, 30, start, end)
    assert [at for at, _ in bad] == [at for at, _ in burns], "they must have the same moments"
    return {at - T: (n, burn) for (at, n), (_, burn) in zip(bad, burns, strict=True)}


ALL_MOMENTS = [*range(0, 61, 5)]


@pytest.mark.parametrize("slo", [UP, SLOW, LATE])
def test_a_healthy_lab_has_a_reading_every_5_seconds(slo: str) -> None:
    assert asked(slo, {}) == dict.fromkeys(ALL_MOMENTS, (0, 0))


def test_the_delay_of_each_slo() -> None:
    assert lab(Stored({})).slos() == {UP: 0, SLOW: 0, LATE: 40}


# What is different, for which SLO, and how many are bad 10 s after T, and at which burn rate.
WRONG: dict[str, tuple[str, Series, float, float]] = {
    # Before the first failure, k6 has no counter for it. rate() would see none of these.
    "the first failures ever": (UP, {UNSERVED: climbs(0, 6, start=T)}, 6, 6 / 606 / 0.005),
    # Counters that end: the gateway saw nothing, or can't say.
    "a gateway that is gone": (
        UP,
        {
            GATEWAY: climbs(50, 9_000, end=T),
            GATEWAY_B: climbs(50, 7_000, end=T),
            SERVED: [*climbs(100, end=T), (T + 2, 3_900), (T + 7, 3_900), (T + 12, 3_900)],
            UNSERVED: climbs(100, 100, start=T),
        },
        200,
        200 / 600 / 0.005,
    ),
    "failures that only the gateway counts": (
        UP,
        {GATEWAY_5XX: climbs(3, start=T - 5)},
        6,
        6 / 606 / 0.005,
    ),
    "a gateway whose counters begin again": (
        UP,
        {GATEWAY_5XX: [*climbs(0, 900, end=T), (T + 2, 1), (T + 7, 4)]},
        4,
        4 / 604 / 0.005,
    ),
    # Counted twice, 5 s apart, if its 0 were taken for a restart.
    "a birth that is stored in the wrong order": (
        UP,
        {GATEWAY_5XX: [(T - 3, 7), (T + 2, 0), (T + 7, 9)]},
        9,
        9 / 609 / 0.005,
    ),
    "answers that are only late for the users": (
        SLOW,
        {TOO_LATE: climbs(0, 40, start=T)},
        40,
        40 / 640 / 0.01,
    ),
    "answers that are late for the gateway, too": (
        SLOW,
        {FAST: [*climbs(100, 15_000, end=T), (T + 2, 18_950), (T + 7, 19_040)]},
        # It should be at 19,100.
        60,
        60 / 600 / 0.01,
    ),
    "late orders": (
        LATE,
        {OVERDUE: [(T - 23, 700), (T + 2, 705), (T + 7, 709)]},
        9,
        9 / 180 / 0.01,
    ),
    # They count the same table. The first answer of the new one is older than the last.
    "orders that another pod of the database counts from now on": (
        LATE,
        {
            DUE: climbs(30, 80_000, end=T),
            DUE_B: [(T + 2, 81_140), (T + 7, 81_230), (T + 12, 81_260)],
            OVERDUE: climbs(0, 700, end=T),
            OVERDUE_B: [(T + 2, 700), (T + 7, 703), (T + 12, 703)],
        },
        3,
        3 / 180 / 0.01,
    ),
}


@pytest.mark.parametrize("what", WRONG)
def test_what_went_wrong_is_counted_once_and_in_full(what: str) -> None:
    slo, changes, bad, burn = WRONG[what]
    assert asked(slo, changes)[10] == (bad, pytest.approx(burn))


def test_nobody_asking_is_no_burn_rate_of_0() -> None:
    # k6 runs on and sends its numbers, but they stand still.
    still = {SERVED: [*climbs(100, end=T), *climbs(0, 3_900, start=T)]}
    gone = {GATEWAY: climbs(50, end=T), GATEWAY_B: climbs(50, end=T)}
    bad, burn = asked(UP, still | gone)[40]
    assert bad == 0
    assert math.isnan(burn)


# What can't be read, from which SLO's side, and which moments have no reading then.
MISSING: dict[str, tuple[str, Series, list[int]]] = {
    "one reading of k6's": (UP, {SERVED: cut(climbs(100), T + 11, T + 13)}, [15]),
    # And the gateway's numbers look as good as ever.
    "k6 for 30 s": (UP, {SERVED: cut(climbs(100), T + 11, T + 41)}, [15, 20, 25, 30, 35, 40]),
    "k6 from now on": (UP, {SERVED: climbs(100, end=T + 40)}, [45, 50, 55, 60]),
    "k6, for latency": (SLOW, {IN_TIME: climbs(100, end=T + 40)}, [45, 50, 55, 60]),
    "the database": (LATE, {DUE: cut(climbs(30, 80_000), T + 11, T + 21)}, [15, 20]),
    # Nobody knows what was in the windows that begin before.
    "what was before k6 began": (UP, {SERVED: climbs(100, start=T - 5)}, [0, 5, 10, 15, 20, 25]),
    "what was before Prometheus began": (
        LATE,
        {DUE: climbs(30, 80_000, start=T - 5), OVERDUE: climbs(0, 700, start=T - 5)},
        [0, 5, 10, 15, 20, 25],
    ),
    # They are from long ago. A pod that has just begun has a 0 first.
    "a pod of the gateway until now": (UP, {GATEWAY_5XX: climbs(0, 900, start=T)}, []),
    # k6 gets every answer that the gateway gives.
    "the gateway, while k6 is there": (UP, {GATEWAY: cut(climbs(50), T, T + 40)}, []),
}


@pytest.mark.parametrize("what", MISSING)
def test_what_was_not_read_is_a_hole(what: str) -> None:
    slo, changes, holes = MISSING[what]
    seen = asked(slo, changes)
    assert [moment for moment in ALL_MOMENTS if moment not in seen] == holes
    # And what came in the meantime isn't lost, nor taken for something bad.
    assert set(seen.values()) == {(0, 0)}


@pytest.mark.parametrize(
    ("slo", "gone", "said"),
    [
        (SLOW, FAST, "doesn't count by the limit"),
        (LATE, OVERDUE, "but not the late ones"),
    ],
)
def test_counters_that_should_be_there_are_not_taken_for_0(slo: str, gone: str, said: str) -> None:
    with pytest.raises(LabError, match=said):
        asked(slo, {gone: []})


def test_too_short_a_time_for_a_reading_has_none() -> None:
    assert asked(UP, {}, T + 1, T + 4) == {}
    assert lab(Stored({})).measure("orders-pending", T + 1, T + 4) == []


def test_a_prometheus_that_does_not_answer_is_the_labs_trouble() -> None:
    nobody = LabMetrics(Prometheus("127.0.0.1:1"), SLOS, lambda: 0)
    with pytest.raises(LabError, match=r"^browse-availability: Prometheus doesn't answer"):
        nobody.burn(UP, 30, T, T + 60)
    with pytest.raises(LabError, match=r"^orders-pending: Prometheus doesn't answer"):
        nobody.measure("orders-pending", T, T + 60)


@pytest.fixture
def slept(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """It is T + 60, and this is how long somebody slept."""
    naps: list[float] = []
    monkeypatch.setattr(metrics, "time", SimpleNamespace(time=lambda: T + 60, sleep=naps.append))
    return naps


@pytest.mark.parametrize(("end", "wait"), [(60, 1), (59.75, 0.75), (59, 0), (0, 0)])
def test_the_last_reading_gets_a_moment_to_arrive(
    slept: list[float], end: float, wait: float
) -> None:
    lab(Stored(GOOD_DAY)).burn(UP, 30, T - 5, T + end)
    assert slept == [wait]


# Two workers, each read every 5 s, that each make 3 calls a second and hold a connection
# or two. Something happens to the second one every 200 s.
WORKER = {"job": "worker", "container": "worker"}
TIMES = [T + n * 5 + 2 for n in range(200)]


def _second_worker(at: float) -> str:
    """Whether it can be read then."""
    since = at - T
    if 200 <= since < 240 or 405 <= since < 410:
        return "0"
    return "gone" if 600 <= since < 780 else "1"


@pytest.fixture(scope="module")
def recorded(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Prometheus]:
    def line(name: str, value: Callable[[int, float], str | None], **labels: str) -> str:
        # Prometheus itself stood still for a minute.
        read = [(at, value(n, at)) for n, at in enumerate(TIMES) if not 900 < at - T < 960]
        values = [[at, v] for at, v in read if v is not None]
        return json.dumps({"metric": {"__name__": name, **labels}, "values": values}) + "\n"

    def while_read(value: Callable[[int], str]) -> Callable[[int, float], str | None]:
        return lambda n, at: value(n) if _second_worker(at) == "1" else None

    one, two = WORKER | {"pod": "one"}, WORKER | {"pod": "two"}
    api = {"job": "api", "container": "api", "pod": "three"}
    calls, pool = "http_client_requests_total", "db_pool_connections"
    file = tmp_path_factory.mktemp("run") / "a.gz"
    with gzip.open(file, "wt", encoding="utf-8") as text:
        text.writelines(
            [
                line("up", lambda *_: "1", **one),
                line("up", lambda _, at: None if (s := _second_worker(at)) == "gone" else s, **two),
                line(calls, lambda n, _: str(n * 15), peer="payments-sim", **one),
                line(calls, while_read(lambda n: str(n * 15)), peer="payments-sim", **two),
                line(pool, lambda *_: "1", state="in_use", **one),
                line(pool, while_read(lambda _: "2"), state="in_use", **two),
                line(f"{pool}_max", lambda *_: "8", **one),
                line(f"{pool}_max", while_read(lambda _: "8"), **two),
                line("up", lambda *_: "1", **api),
                line(pool, lambda *_: "1", state="in_use", **api),
                line(f"{pool}_max", lambda *_: "8", **api),
                line("cnpg_orders_pending_count", lambda *_: "3", job="app/postgres"),
            ]
        )
    with opened(file) as prometheus:
        yield prometheus


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("payments-calls", 6),
        ("orders-pending", 3),
        ("db-connections-in-use", 2),
        # The second worker's 2 of 8 don't count.
        ("db-pool-in-use", 0.125),
    ],
)
def test_a_measure(recorded: Prometheus, name: str, value: float) -> None:
    seen = lab(recorded).measure(name, T + 100, T + 150)
    assert [at for at, _ in seen] == [*range(T + 100, T + 151, 5)]
    assert [reading for _, reading in seen] == pytest.approx([value] * 11)


def test_every_measure_with_a_query_is_tried_above() -> None:
    assert len([name for name in MEASURES if MEASURES[name].query]) == 4


@pytest.mark.parametrize(
    ("name", "around", "holes", "value"),
    [
        # Without it, the highest number would be the other one's.
        ("db-connections-in-use", 200, (205, 240), 2),
        # And half of the calls would be gone. A rate needs its 30 s again, but for one reading.
        ("payments-calls", 200, (205, 260), 6),
        ("payments-calls", 400, (410, 410), 6),
        # Prometheus goes on showing what it read last. It must not.
        ("orders-pending", 900, (905, 960), 3),
        ("payments-calls", 900, (905, 980), 6),
    ],
)
def test_a_pod_that_can_not_be_read_is_a_hole(
    recorded: Prometheus, name: str, around: int, holes: tuple[int, int], value: float
) -> None:
    start, end = T + around - 50, T + min(around + 99, 995)
    seen = dict(lab(recorded).measure(name, start, end))
    missing = [at - T for at in range(start, end + 1, 5) if at not in seen]
    assert missing == [*range(holes[0], holes[1] + 1, 5)]
    # Without that one, rate() comes out up to 15% lower.
    assert [*seen.values()] == pytest.approx([value] * len(seen), rel=0.16)


@pytest.mark.parametrize(("name", "left"), [("payments-calls", 3), ("db-connections-in-use", 1)])
def test_a_pod_that_is_gone_is_not_a_hole(recorded: Prometheus, name: str, left: float) -> None:
    seen = lab(recorded).measure(name, T + 550, T + 770)
    assert [at for at, _ in seen] == [*range(T + 550, T + 771, 5)]
    assert seen[-1][1] == pytest.approx(left)


# How many of k6's orders the database has, how many of those aren't completed, and how
# many it doesn't have. Then how many times k6 got an error since. And what that makes.
@pytest.mark.parametrize(
    ("database", "refused", "lost"),
    [
        ("900|0|0", 0, 0),
        ("900|4|0", 0, 4),
        # Nobody was told that these are accepted.
        ("893|0|7", 7, 0),
        # Of these, two were.
        ("893|0|7", 5, 2),
        ("893|4|7", 5, 6),
        # Some were stored, and k6 got an error all the same. That is no loss.
        ("893|0|7", 9, 0),
    ],
)
@pytest.mark.usefixtures("slept")
def test_orders_that_are_lost(
    monkeypatch: pytest.MonkeyPatch, database: str, refused: int, lost: int
) -> None:
    monkeypatch.setattr(metrics, "kubectl", lambda *_: f"{database}\n")
    orders = 'http_reqs_total{job="k6",journey="place-order"'
    sent = {f'{orders},expected_response="true"}}': climbs(30)}
    if refused:
        # Those from before don't count.
        failed: Samples = [(T - 102, 3), (T - 7, 3), *climbs(0, 3 + refused, start=T)]
        sent[f'{orders},expected_response="false"}}'] = failed
    assert lab(Stored(sent)).count("orders-lost", T - 100, T + 30) == lost


@pytest.mark.parametrize(
    ("at", "lost"),
    [
        # The last order was sent at 10. After 20 s, k6 gave up on it, and told 5 s later.
        (32, 0),
        # That was another order. It can't be why one from before isn't there.
        (42, 1),
    ],
)
@pytest.mark.usefixtures("slept")
def test_an_order_refused_later_does_not_hide_one_that_is_lost(
    monkeypatch: pytest.MonkeyPatch, at: int, lost: int
) -> None:
    monkeypatch.setattr(metrics, "kubectl", lambda *_: "893|0|1")
    orders = 'http_reqs_total{job="k6",journey="place-order"'
    sent: Series = {
        f'{orders},expected_response="true"}}': climbs(30),
        f'{orders},expected_response="false"}}': climbs(0, 1, start=T + at),
    }
    assert lab(Stored(sent)).count("orders-lost", T - 100, T + 10) == lost


@pytest.mark.parametrize(
    ("database", "k6", "said"),
    [
        # As if nothing had been lost, because nothing was there.
        ("0|0|0", climbs(30), "none of k6's orders"),
        ("", climbs(30), "no answer from the database"),
        ("893|0|7", [], "k6's count"),
        ("893|0|7", climbs(30, end=T + 40), "k6's count"),
        ("893|0|7", climbs(30, start=T - 50), "k6's count"),
    ],
)
@pytest.mark.usefixtures("slept")
def test_no_loss_is_no_answer_when_nobody_could_see_one(
    monkeypatch: pytest.MonkeyPatch, database: str, k6: Samples, said: str
) -> None:
    monkeypatch.setattr(metrics, "kubectl", lambda *_: database)
    sent = 'http_reqs_total{job="k6",journey="place-order",expected_response="true"}'
    with pytest.raises(LabError, match=said):
        lab(Stored({sent: k6})).count("orders-lost", T - 100, T + 30)


def test_the_time_until_a_pod_is_ready_comes_from_whoever_broke_it() -> None:
    assert lab(Stored({})).count("seconds-until-ready", T, T + 60) == 17


def test_only_what_has_no_query_is_counted() -> None:
    with pytest.raises(LabError, match="nobody counts orders-pending"):
        lab(Stored({})).count("orders-pending", T, T + 60)
    # A new one can't be forgotten in `count`.
    assert {name for name in MEASURES if not MEASURES[name].query} == {
        "orders-lost",
        "seconds-until-ready",
    }
