"""An exact count, or an error: never an estimate, nor a number made of missing data."""

import re
import time
from collections.abc import Callable

import pytest

from lab_load import gateway
from lab_load.gateway import growth, seen
from lab_load.lab import LoadError
from lab_load.prometheus import Prometheus, Samples
from lab_load.results import Run, Seen

# The clocks may be a second apart, so the last reading before the run is the
# last one up to 999, and the first after it is the first from 1061 on.
RUN = Run(prepared=985.0, started=1000.0, ended=1060.0, journeys=[])
START, END = 999.0, 1061.0


def test_only_the_run_counts() -> None:
    # 500 of somebody else's before it, and 70 after it.
    samples: Samples = [(990, 100), (995, 500), (1005, 560), (1062, 620), (1067, 690)]
    assert growth(samples, START, END) == 120


def test_a_reading_at_the_very_edge() -> None:
    # The first is from before the start. At the end, 9 more may still come.
    assert growth([(START, 500), (END, 560), (1066, 569)], START, END) == 69


def test_a_counter_born_during_the_run_begins_at_0() -> None:
    assert growth([(1003.2, 0), (1007, 20), (1012, 25)], START, END) == 25


def test_a_counter_born_in_the_middle_of_a_scrape() -> None:
    # Recorded from Prometheus: it has read a 1 already when it stores the 0.
    assert growth([(1002.187, 1), (1002.192, 0), (1007.187, 40)], START, END) == 40


def test_a_counter_with_no_reading_from_before_the_run_is_an_error() -> None:
    # Prometheus couldn't read this pod, or has forgotten what it read. Nobody
    # knows how many of the 51,000 are the run's.
    with pytest.raises(LoadError, match="didn't read all of the gateway's counters just before"):
        growth([(1007, 51000), (1012, 51040)], START, END)


def test_a_counter_that_restarts_adds_up() -> None:
    assert growth([(995, 100), (1005, 160), (1010, 30), (1015, 40)], START, END) == 100


def test_a_pod_that_goes_keeps_what_it_had_counted() -> None:
    assert growth([(995, 100), (1005, 160)], START, END) == 60


def test_a_pod_that_went_before_the_run_adds_nothing() -> None:
    assert growth([(990, 160)], START, END) == 0


class Recorded(Prometheus):
    """Has these series, and answers the two kinds of query that it is asked, as Prometheus does."""

    def __init__(self, series: dict[str, Samples]) -> None:
        super().__init__("127.0.0.1:9090")
        self.series = series

    def samples(self, selector: str, seconds: int) -> list[Samples]:
        return [samples for name, samples in self.series.items() if _matches(selector, name)]

    def latest(self, query: str) -> list[float]:
        """`a * b`, where each is a selector, or timestamp() of one."""
        found: dict[str, float] = {}
        for factor in query.split(" * "):
            selector = factor.removeprefix("timestamp(").removesuffix(")")
            for name, samples in self.series.items():
                if _matches(selector, name):
                    at, value = samples[-1]
                    found[name] = found.get(name, 1) * (at if selector != factor else value)
        return list(found.values())


def _matches(selector: str, series: str) -> bool:
    labels = dict(re.findall(r'(\w+)="([^"]*)"', series))
    tests: dict[str, Callable[[str, str], bool]] = {
        "=": lambda have, want: have == want,
        "!=": lambda have, want: have != want,
        "=~": lambda have, want: re.fullmatch(want, have) is not None,
        "!~": lambda have, want: re.fullmatch(want, have) is None,
    }
    return selector.partition("{")[0] == series.partition("{")[0] and all(
        tests[operator](labels.get(label, ""), want)
        for label, operator, want in re.findall(r'(\w+)(=~|!~|!=|=)"([^"]*)"', selector)
    )


UP_A, UP_B = (f'up{{job="gateway/traefik",pod="{pod}"}}' for pod in "ab")
REQUESTS = "traefik_router_requests_total"
BUCKET = "traefik_router_request_duration_seconds_bucket"
# The gateway has two pods. api is away for a while, and some users give up.
# place-order's 20 are the orders that the run places before its start.
SERIES: dict[str, Samples] = {
    UP_A: [(1057.0, 1), (1062.0, 1)],
    UP_B: [(1058.0, 1), (1063.0, 1)],
    'up{job="another",pod="c"}': [(1057.0, 1)],
    f'{REQUESTS}{{journey="browse",code="200",pod="a"}}': [(995, 1000), (1062, 1090)],
    f'{REQUESTS}{{journey="browse",code="200",pod="b"}}': [(995, 10), (1063, 20)],
    f'{REQUESTS}{{journey="browse",code="503",pod="a"}}': [(1005, 0), (1062, 7)],
    f'{REQUESTS}{{journey="browse",code="404",pod="a"}}': [(995, 3), (1062, 4)],
    f'{REQUESTS}{{journey="browse",code="499",pod="a"}}': [(1005, 0), (1062, 5)],
    f'{REQUESTS}{{journey="place-order",code="201",pod="a"}}': [(995, 20), (1062, 50)],
    f'{BUCKET}{{journey="browse",code="200",le="0.25",pod="a"}}': [(995, 900), (1062, 980)],
    f'{BUCKET}{{journey="browse",code="200",le="0.5",pod="a"}}': [(995, 1000), (1062, 1090)],
    f'{BUCKET}{{journey="browse",code="200",le="0.25",pod="b"}}': [(995, 10), (1063, 20)],
    f'{BUCKET}{{journey="browse",code="503",le="0.25",pod="a"}}': [(1005, 0), (1062, 7)],
    f'{BUCKET}{{journey="browse",code="404",le="0.25",pod="a"}}': [(995, 3), (1062, 4)],
    f'{BUCKET}{{journey="browse",code="499",le="0.25",pod="a"}}': [(1005, 0), (1062, 5)],
    f'{BUCKET}{{journey="place-order",code="201",le="1.0",pod="a"}}': [(995, 20), (1062, 49)],
}


@pytest.fixture
def impatient(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway, "_PATIENCE_SECONDS", 0)


def test_each_journey_is_counted() -> None:
    limits_ms = {"browse": 250, "place-order": 1000, "view-order": 250}
    assert seen(Recorded(SERIES), limits_ms, RUN) == {
        "browse": Seen(requests=113, errors=7, unanswered=5, in_time=91),
        "place-order": Seen(requests=30, errors=0, unanswered=0, in_time=29),
        "view-order": Seen(requests=0, errors=0, unanswered=0, in_time=0),
    }


def test_no_counters_at_all_is_an_error() -> None:
    up_and_another_route = {UP_A: SERIES[UP_A], f'{REQUESTS}{{code="200"}}': [(995.0, 1.0)]}
    with pytest.raises(LoadError, match="none of the gateway's counters"):
        seen(Recorded(up_and_another_route), {"browse": 250}, RUN)


def test_a_limit_that_the_running_gateway_does_not_know_is_an_error() -> None:
    with pytest.raises(LoadError, match=r"browse's answers within 300 ms.*make up"):
        seen(Recorded(SERIES), {"browse": 300}, RUN)


@pytest.mark.usefixtures("impatient")
@pytest.mark.parametrize(
    ("what", "last"),
    [
        ("the scrape after the end failed", (1063.0, 0.0)),
        ("the last scrape was before the end", (1058.0, 1.0)),
        # By clocks that may be a second apart, this isn't surely after it.
        ("the last scrape was at the end", (1060.5, 1.0)),
    ],
)
def test_every_pod_must_be_read_after_the_end(what: str, last: tuple[float, float]) -> None:
    with pytest.raises(LoadError, match="couldn't read every pod of the gateway after the run"):
        seen(Recorded({**SERIES, UP_B: [last]}), {"browse": 250}, RUN)


def test_it_waits_for_that_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    prometheus = Recorded({**SERIES, UP_B: [(1058.0, 1.0)]})
    monkeypatch.setattr(time, "sleep", lambda _: prometheus.series.update({UP_B: SERIES[UP_B]}))
    assert seen(prometheus, {"browse": 250}, RUN)["browse"].requests == 113


def test_a_gateway_with_no_pod_left_has_no_more_to_say() -> None:
    left = {name: samples for name, samples in SERIES.items() if name not in (UP_A, UP_B)}
    assert seen(Recorded(left), {"browse": 250}, RUN)["browse"].requests == 113


def test_the_reading_from_before_must_be_surely_before() -> None:
    # Read half a second before the start, it may have some of the run in it.
    name = f'{REQUESTS}{{journey="browse",code="200",pod="a"}}'
    prometheus = Recorded({UP_A: SERIES[UP_A], name: [(999.5, 1000), (1062, 1090)]})
    with pytest.raises(LoadError, match="just before the run"):
        seen(prometheus, {"browse": 250}, RUN)


def test_it_looks_back_to_the_pause_and_no_further(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = set()

    class Watched(Recorded):
        def samples(self, selector: str, seconds: int) -> list[Samples]:
            asked.add(seconds)
            return super().samples(selector, seconds)

    monkeypatch.setattr(time, "time", lambda: 1065.0)
    seen(Watched(SERIES), {"browse": 250}, RUN)
    assert asked == {80}
