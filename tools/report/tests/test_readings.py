"""Whether a recording gives the same numbers as the Prometheus that it was taken from."""

import gzip
import json
import math
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from itertools import product
from pathlib import Path
from types import SimpleNamespace

import pytest

from lab_gameday import metrics
from lab_gameday.measures import MEASURES
from lab_gameday.metrics import LabMetrics
from lab_load.prometheus import Prometheus
from lab_load.recording import opened
from lab_report.fakes import record
from lab_report.readings import Counted, Recording, can_be_read, recorded
from lab_report.run import ReportError
from lab_slos.files import Availability, Freshness, Latency, Slo

SLOS = [
    Slo("browse-availability", "browse", "", Availability(), 99.5),
    Slo("browse-latency", "browse", "", Latency(250), 99),
    Slo("process-order-freshness", "process-order", "", Freshness(30, 40), 99),
]
UP, SLOW, LATE = (slo.name for slo in SLOS)

# A full 5 s of the clock. Every reading comes 2.4 s after one.
T = 1_790_000_000
SECONDS = range(0, 1000, 5)
# Nobody looks beyond the last reading, although it would still count for a moment after it.
END = T + SECONDS[-1]

type Value = Callable[[int], float | None]


def series(name: str, value: Value, **labels: str) -> dict[str, object]:
    """One that has a value, or none, for the seconds after T at which it was read."""
    # Prometheus itself stood still for a minute.
    read = [(second, value(second)) for second in SECONDS if not 850 < second < 910]
    values = [[T + second + 2.4, f"{v:g}"] for second, v in read if v is not None]
    return {"metric": {"__name__": name, **labels}, "values": values}


def restarts(by: float, first: float = 0) -> Value:
    """A counter that climbs, and that begins again after 400 s, not quite at 0."""
    return lambda second: first + by * second if second < 400 else 3 + by * (second - 400)


def while_there(value: Value) -> Value:
    """Of the second worker: it can't be read twice in a row, then once, and then it is gone."""
    return lambda second: value(second) if _up(second) == 1 else None


def _up(second: int) -> float | None:
    if second in (200, 205, 300):
        return 0
    return None if 600 <= second < 700 else 1


def climbs(by: float, first: float = 0, since: int = 0) -> Value:
    return lambda second: first + by * (second - since) if second >= since else None


K6 = {"job": "k6", "journey": "browse"}
GATE = {"journey": "browse", "code": "200"}
WORKER = {"job": "worker", "container": "worker"}
CALLS = {"peer": "payments-sim"}
FAST, TIMED = (f"traefik_router_request_duration_seconds_{part}" for part in ("bucket", "count"))

RECORDED = [
    # The users' first failures ever: no counter was there before, and there is no 0.
    series("served_total", climbs(32), condition="nonzero", **K6),
    series("served_total", climbs(0.4, 7, since=310), condition="zero", **K6),
    series("in_time_total", climbs(31), condition="nonzero", **K6),
    series("in_time_total", lambda s: s * s / 2000, condition="zero", **K6),
    # One pod of the gateway begins again, and another begins in the middle.
    series("traefik_router_requests_total", restarts(16, 9_000), pod="a", **GATE),
    series("traefik_router_requests_total", climbs(16, since=500), pod="b", **GATE),
    series("traefik_router_requests_total", restarts(0.2), pod="a", journey="browse", code="502"),
    series(TIMED, restarts(16, 9_000), pod="a", **GATE),
    series(FAST, restarts(15.5, 8_000), pod="a", le="0.25", **GATE),
    series(FAST, restarts(16, 9_000), pod="a", le="0.5", **GATE),
    series("cnpg_orders_due_total", climbs(6, 80_000), pod="db-1"),
    series("cnpg_orders_late_total", lambda s: 700 + s * s / 500, pod="db-1"),
    series("up", lambda _: 1, pod="one", **WORKER),
    series("up", _up, pod="two", **WORKER),
    series("up", lambda _: 1, pod="three", job="api"),
    series(
        "http_client_requests_total", restarts(3, 500), pod="one", code="200", **WORKER, **CALLS
    ),
    series(
        "http_client_requests_total",
        while_there(climbs(2)),
        pod="two",
        code="200",
        **WORKER,
        **CALLS,
    ),
    # It is there from the first time-out on.
    series(
        "http_client_requests_total",
        climbs(5, 23, since=450),
        **{"pod": "one", "code": "timeout", **WORKER, **CALLS},
    ),
    series("http_client_requests_total", climbs(9), pod="three", job="api", peer="orders"),
    series("cnpg_orders_pending_count", lambda s: math.nan if s < 50 else s % 70, pod="db-1"),
    series("db_pool_connections", lambda s: s % 4, pod="one", state="in_use", **WORKER),
    series("db_pool_connections", lambda s: 7, pod="one", state="idle", **WORKER),
    series("db_pool_connections", while_there(lambda s: 5), pod="two", state="in_use", **WORKER),
    series("db_pool_connections_max", lambda _: 8, pod="one", **WORKER),
    series("db_pool_connections_max", while_there(lambda _: 8), pod="two", **WORKER),
    series("db_pool_connections", lambda s: s % 7, pod="three", state="in_use", job="api"),
    series("db_pool_connections_max", lambda _: 8, pod="three", job="api"),
]


@dataclass(frozen=True)
class Both:
    """The same questions, for a real Prometheus and for its recording."""

    asked: LabMetrics
    kept: Counted
    prometheus: Prometheus
    recording: Recording


@pytest.fixture(scope="module")
def both(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Both]:
    file = tmp_path_factory.mktemp("run") / "metrics.jsonl.gz"
    record(file, RECORDED)
    recording = Recording(file)
    with opened(file) as prometheus:
        asked = LabMetrics(prometheus, SLOS, lambda: 0)
        yield Both(asked, Counted(recording, SLOS), prometheus, recording)


IN_PROMETHEUS = [name for name, measure in MEASURES.items() if measure.query]


@pytest.mark.parametrize("name", IN_PROMETHEUS)
def test_a_measure_has_the_same_values_and_the_same_holes(both: Both, name: str) -> None:
    real, kept = (
        {at - T: value for at, value in who.measure(name, T, END) if not math.isnan(value)}
        for who in (both.asked, both.kept)
    )
    assert [*kept] == [*real]
    # A rate is divided by the time between two readings. Prometheus has whole milliseconds
    # there, and here they are fractions of a second.
    assert kept == pytest.approx(real, rel=1e-6)
    # There are some of both, or this shows nothing.
    assert 100 < len(real) < 200
    assert len({*real.values()}) > 3


@pytest.mark.parametrize("name", MEASURES)
def test_every_measure_with_a_query_can_be_drawn(name: str) -> None:
    # If this fails for a new one, its query needs a shape in lab_report.readings.
    assert can_be_read(MEASURES[name]) == (name in IN_PROMETHEUS)


@pytest.mark.parametrize("window", [30, 120])
@pytest.mark.parametrize("slo", [UP, SLOW, LATE])
def test_an_slo_burns_as_fast_as_the_checks_say(both: Both, slo: str, window: float) -> None:
    late = both.kept.slos()[slo]
    start, end = T + 200, END - late
    real = dict(both.asked.burn(slo, window, start + late, end + late))
    allowed = {UP: 0.005, SLOW: 0.01, LATE: 0.01}[slo]
    sides = both.kept.sides(slo, window, start, end)
    worse = {
        at + late: max(bad / every / allowed for bad, every in known)
        for at, known in sides
        if known
    }
    assert worse == pytest.approx(real, rel=1e-9)
    assert len({*real.values()}) > 1
    # Every moment is there, and those that nobody can say anything about are empty.
    assert [at for at, _ in sides] == [*range(start, int(end) + 1, 5)]
    assert not all(known for _, known in sides)


def test_the_two_sides_are_told_apart(both: Both) -> None:
    [(_, [users, gateway])] = both.kept.sides(UP, 30, T + 300, T + 300)
    assert users == (0, 32 * 30)
    assert [*gateway] == pytest.approx([0.2 * 30, 16.2 * 30])
    [(_, [orders])] = both.kept.sides(LATE, 30, T + 300, T + 300)
    # Those that were judged 40 s later: up to the readings at 305 s and 335 s.
    assert [*orders] == pytest.approx([(335**2 - 305**2) / 500, 6 * 30], abs=0.01)


@pytest.mark.parametrize(
    "selector",
    [
        "cnpg_orders_due_total",
        'traefik_router_requests_total{journey="browse",code=~"5.."}',
        f'{TIMED}{{journey="browse",code!~"5.."}}',
        # It has to be all of it.
        'traefik_router_requests_total{code=~"5"}',
        'http_client_requests_total{job!="worker"}',
        # A label that a series doesn't have is empty.
        'up{container=""}',
        'up{container!=""}',
        'up{job="nobody"}',
        "nothing_of_that_name",
    ],
)
def test_a_selector_finds_the_same_samples(both: Both, selector: str) -> None:
    since = T + 452.4
    real = both.prometheus.samples(selector, since)
    assert sorted(both.recording.samples(selector, since)) == sorted(real)


def test_a_file_that_counts_by_another_limit_leaves_holes_and_no_crash(both: Both) -> None:
    slower = Slo(SLOW, "browse", "", Latency(400), 99)
    counted = Counted(both.recording, [slower])
    assert [known for _, known in counted.sides(SLOW, 30, T + 300, T + 310)] == [[], [], []]


# What can be wrong with a recording.
DAMAGED: Mapping[str, tuple[bytes, str]] = {
    "cut off": (gzip.compress(json.dumps(RECORDED[0]).encode() * 9)[:-20], "damaged"),
    "half a line": (gzip.compress(json.dumps(RECORDED[0]).encode()[:-20]), "damaged"),
    "not compressed": (json.dumps(RECORDED[0]).encode(), "damaged"),
    "something else": (gzip.compress(b'["metric"]\n'), "damaged"),
    "no labels": (gzip.compress(b'{"metric": {}, "values": [[1, "2"]]}\n'), "damaged"),
    "a series without samples": (
        gzip.compress(b'{"metric": {"__name__": "up"}, "values": []}\n'),
        "damaged",
    ),
    "no text": (gzip.compress(b"\xff\xfe\n"), "damaged"),
    "no series": (gzip.compress(b""), "empty"),
    "nothing": (b"", "empty"),
}


@pytest.mark.parametrize("what", DAMAGED)
def test_a_recording_that_cannot_be_read_says_so(tmp_path: Path, what: str) -> None:
    content, word = DAMAGED[what]
    file = tmp_path / "metrics.jsonl.gz"
    file.write_bytes(content)
    with pytest.raises(ReportError, match=rf"^metrics\.jsonl\.gz is {word}"):
        Recording(file)


def test_a_recording_is_read_again_only_if_somebody_wrote_to_it(tmp_path: Path) -> None:
    file = tmp_path / "metrics.jsonl.gz"
    with pytest.raises(ReportError, match="is missing"):
        recorded(file)
    record(file, RECORDED)
    first = recorded(file)
    assert recorded(file) is first
    record(file, RECORDED[:1])
    assert recorded(file).samples("cnpg_orders_due_total", 0) == []


DAY, TODAY = 86_400, time.time()


@pytest.mark.parametrize("times", [(T, T + DAY + 1), (5, T), (T, 1e300), (TODAY, TODAY + 9999)])
def test_times_that_no_run_can_have_are_refused(tmp_path: Path, times: tuple[float, float]) -> None:
    file = tmp_path / "metrics.jsonl.gz"
    record(file, [{"metric": {"__name__": "up"}, "values": [[at, "1"] for at in times]}])
    with pytest.raises(ReportError, match="more than a day apart, or still to come"):
        Recording(file)


GOOD = [[T, "1"], [T + 5, "2"], [T + 10, "3"]]
# What one reading, or the whole series, can't be.
ODD: Mapping[str, object] = {
    "null": [T + 5, None],
    "a word": [T + 5, "abc"],
    "no text": [T + 5, ""],
    "a list": [T + 5, []],
    "a number": [T + 5, 2],
    "endless": [T + 5, "+Inf"],
    "more than can be counted": [T + 5, "1e308"],
    "below 0": [T + 5, "-5"],
    "without a time": [None, "2"],
    "at a time in words": ["now", "2"],
    "at no time": [math.nan, "2"],
    "from before the last one": [T - 5, "2"],
    "at the same time as the last one": [T, "2"],
    "of three things": [T + 5, "2", "3"],
}


@pytest.mark.parametrize("what", ODD)
def test_a_reading_that_prometheus_would_not_write_is_refused(tmp_path: Path, what: str) -> None:
    file = tmp_path / "metrics.jsonl.gz"
    broken = {"metric": {"__name__": "served_total"}, "values": [GOOD[0], ODD[what], GOOD[2]]}
    record(file, [broken, {"metric": {"__name__": "up"}, "values": GOOD}])
    kept = Recording(file)
    # Whoever doesn't ask for that one isn't bothered.
    assert kept.samples("up", 0) == [[(T, 1), (T + 5, 2), (T + 10, 3)]]
    with pytest.raises(ReportError, match="what it has of served_total isn't what Prometheus"):
        kept.samples("served_total", 0)


@pytest.mark.parametrize("labels", [{"job": 5}, {"job": None}, {"job": "k6"}])
def test_a_series_that_is_there_twice_or_has_odd_labels_is_refused(
    tmp_path: Path, labels: dict[str, object]
) -> None:
    file = tmp_path / "metrics.jsonl.gz"
    one = {"metric": {"__name__": "up", "job": "k6"}, "values": GOOD}
    record(file, [one, {"metric": {"__name__": "up", **labels}, "values": GOOD}])
    with pytest.raises(ReportError, match="what it has of up isn't"):
        Recording(file).samples("up", 0)


def test_a_share_of_nothing_is_a_number(tmp_path: Path) -> None:
    file = tmp_path / "metrics.jsonl.gz"
    record(file, [{"metric": {"__name__": "up"}, "values": [[T, "NaN"], [T + 5, "2"]]}])
    [[(_, first), (_, second)]] = Recording(file).samples("up", 0)
    assert math.isnan(first)
    assert second == 2


def test_nobody_looks_beyond_the_recording_or_waits(
    both: Both, monkeypatch: pytest.MonkeyPatch
) -> None:
    naps: list[float] = []
    clock = SimpleNamespace(time=time.time, sleep=naps.append)
    monkeypatch.setattr(metrics, "time", clock)
    # From the year 1 to the year 9999. In steps of 5 s, that would take for ever.
    start, end = -62_135_596_800, 253_402_300_799
    first, last = both.recording.first, both.recording.last
    for slo, until in product((UP, LATE), (end, last + 600)):
        asked = [at + both.kept.slos()[slo] for at, _ in both.kept.sides(slo, 30, start, until)]
        assert 0 <= asked[0] - first < 5
        assert 0 <= last - asked[-1] < 5
    read = both.kept.measure("orders-pending", start, end)
    assert first <= read[0][0] < read[-1][0] <= last
    assert {*naps} == {0}


def test_a_recording_that_is_not_there_says_so(tmp_path: Path) -> None:
    with pytest.raises(ReportError, match=r"^metrics\.jsonl\.gz is missing\.$"):
        Recording(tmp_path / "metrics.jsonl.gz")
