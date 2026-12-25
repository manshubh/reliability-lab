"""Which requests and orders of a run are judged, and that each is counted once."""

import time

import pytest

from lab_load import prometheus
from lab_load.counts import counts, wait_for_the_last_orders
from lab_load.lab import LoadError
from lab_load.prometheus import Prometheus, Samples
from lab_load.results import Journey, Run, Seen
from lab_load.verdict import Answer, Count, worst
from lab_slos.files import Availability, Freshness, Latency, Slo


def journey(name: str, sent: int) -> Journey:
    return Journey(name, sent, sent, 0, 0, None, Seen(sent, 0, 0, sent))


# Three minutes. The first isn't judged, so the first reading that counts is
# from after 1060. The orders of its end are judged by 1220, and read by 1225.
RUN = Run(985.0, 1000.0, 1180.0, [journey("browse", 5_760), journey("place-order", 1_080)])

ANSWERED = Slo("browse-availability", "browse", "", Availability(), 99.5)
FAST = Slo("browse-latency", "browse", "", Latency(250), 99)
FRESH = Slo("process-order-freshness", "process-order", "", Freshness(30, 40), 99)

ALL = 'traefik_router_requests_total{journey="browse"}'
FAILED = 'traefik_router_requests_total{journey="browse",code=~"5.."}'
LEFT = 'traefik_router_requests_total{journey="browse",code="499"}'
COUNT = 'traefik_router_request_duration_seconds_count{journey="browse",code!~"5.."}'
IN_TIME = 'traefik_router_request_duration_seconds_bucket{journey="browse",code!~"5..",le="0.25"}'
SERVED = 'served_total{job="k6",journey="browse",condition="nonzero"}'
UNSERVED = 'served_total{job="k6",journey="browse",condition="zero"}'
DUE, LATE = "cnpg_orders_due_total", "cnpg_orders_late_total"


type Series = dict[str, list[Samples]]


class Stored(Prometheus):
    """Has these samples for each selector, and nothing for any other."""

    def __init__(self, stored: Series) -> None:
        super().__init__("127.0.0.1:9090")
        self.stored = stored

    def samples(self, selector: str, since: float) -> list[Samples]:
        # The last order to view was placed at 985, by a clock that may be a second behind.
        assert since == 986
        return self.stored.get(selector, [])


# Two pods. The numbers at 1000 are those of the orders to view, of other runs
# and other users.
GOOD_DAY: Series = {
    ALL: [
        [(998, 100), (1003, 150), (1058, 990), (1063, 1_070), (1178, 2_910), (1183, 2_940)],
        [(999, 7), (1059, 937), (1064, 1_017), (1179, 2_857), (1184, 2_867)],
    ],
    SERVED: [[(1001, 0), (1005, 160), (1062, 1_984), (1178, 5_700), (1180.2, 5_760)]],
}


def test_the_first_minute_is_not_judged() -> None:
    slow_start: Series = {
        # 9 failures at once, and one much later.
        FAILED: [[(1002, 0), (1003, 9), (1058, 9), (1063, 9), (1178, 9), (1183, 10)]],
        UNSERVED: [[(1001, 0), (1005, 9), (1062, 9), (1178, 9), (1180.2, 10)]],
        SERVED: [[(1001, 0), (1005, 151), (1062, 1_975), (1178, 5_691), (1180.2, 5_750)]],
    }
    assert counts(Stored(GOOD_DAY | slow_start), ANSWERED, RUN) == [
        # 1,870 and 1,850 requests.
        Count("gateway", bad=1, all=3_720),
        Count("users", bad=1, all=3_776),
    ]


def test_a_reading_from_the_first_minute_is_only_used_when_the_next_one_is_missing() -> None:
    # Too many is better than too few: no failure gets lost.
    readings: Samples = [(998, 0), (1058, 990), (1068, 1_150), (1183, 2_990)]
    [gateway, _] = counts(Stored(GOOD_DAY | {ALL: [readings]}), ANSWERED, RUN)
    assert gateway.all == 2_000


def test_a_reading_half_a_second_after_the_end_may_be_from_before_it() -> None:
    # By clocks that may be a second apart. The next one has the last requests.
    readings: Samples = [(998, 0), (1063, 1_000), (1180.5, 2_900), (1185.5, 3_000)]
    [gateway, _] = counts(Stored(GOOD_DAY | {ALL: [readings]}), ANSWERED, RUN)
    assert gateway.all == 2_000


def test_who_got_no_answer_is_bad_even_if_the_gateway_says_that_they_left() -> None:
    # The gateway was away for a while, and has no 5xx. Of 461 without an
    # answer, it saw 395 when it came back: they had just left.
    away: Series = {
        LEFT: [[(1101, 0), (1103, 300), (1183, 300)], [(1101, 0), (1104, 95), (1184, 95)]],
        UNSERVED: [[(1001, 0), (1082, 200), (1102, 461), (1180.2, 461)]],
        SERVED: [[(1001, 0), (1062, 1_984), (1180.2, 5_299)]],
    }
    gateway, users = counts(Stored(GOOD_DAY | away), ANSWERED, RUN)
    assert (gateway.bad, users) == (0, Count("users", bad=461, all=3_776))


def test_a_gateway_frozen_for_five_minutes_of_thirty_breaks_the_promise() -> None:
    # It wrote every one of the 8,960 users without an answer down as 499, and
    # by its own count, nothing went wrong.
    run = Run(985.0, 1000.0, 2800.0, [journey("browse", 57_600)])
    frozen: Series = {
        ALL: [[(998, 0), (1063, 2_016), (1799, 25_568), (2801.5, 57_600)]],
        LEFT: [[(1520, 0), (1525, 160), (1799, 8_960), (2801.5, 8_960)]],
        UNSERVED: [[(1001, 0), (1525, 160), (1799, 8_960), (2800.2, 8_960)]],
        SERVED: [[(1001, 0), (1062, 1_984), (2800.2, 48_640)]],
    }
    gateway, users = counts(Stored(frozen), ANSWERED, run)
    assert gateway == Count("gateway", bad=0, all=55_584)
    assert users == Count("users", bad=8_960, all=55_616)
    verdict = worst(ANSWERED, [gateway, users])
    assert (verdict.count.by, verdict.answer) == ("users", Answer.BROKEN)


def test_a_first_failure_late_in_a_long_run() -> None:
    # Prometheus stores no 0 for a counter that k6 says is over an hour old.
    late: Series = {
        UNSERVED: [[(1105, 9), (1180.2, 10)]],
        SERVED: [[(1001, 0), (1062, 1_984), (1180.2, 5_750)]],
    }
    [_, users] = counts(Stored(GOOD_DAY | late), ANSWERED, RUN)
    assert users == Count("users", bad=10, all=3_776)


def test_there_are_never_fewer_than_no_failures() -> None:
    # Somebody else used the lab as well, and left.
    somebody_else: Series = {LEFT: [[(1101, 0), (1103, 5), (1183, 5)]]}
    [_, users] = counts(Stored(GOOD_DAY | somebody_else), ANSWERED, RUN)
    assert users.bad == 0


def test_what_k6_sent_and_prometheus_does_not_have() -> None:
    # The last five seconds never arrived.
    short: Series = {SERVED: [[(1001, 0), (1062, 1_984), (1178, 5_600)]]}
    with pytest.raises(LoadError, match=r"sent 5,760 requests for browse, and .* knows of 5,600"):
        counts(Stored(GOOD_DAY | short), ANSWERED, RUN)
    with pytest.raises(LoadError, match=r"knows of 0\."):
        counts(Stored({ALL: GOOD_DAY[ALL]}), ANSWERED, RUN)


def test_the_slow_answers_are_those_that_were_not_fast() -> None:
    answers: Series = {
        COUNT: [[(998, 100), (1063, 1_070), (1183, 2_940)], [(999, 7), (1064, 17), (1184, 27)]],
        # 40 slow ones in the first minute, and 3 later.
        IN_TIME: [[(998, 100), (1063, 1_030), (1183, 2_897)], [(999, 7), (1064, 17), (1184, 27)]],
    }
    # The users have no say: k6 shares its machine with everything else on it.
    assert counts(Stored(answers), FAST, RUN) == [Count("gateway", bad=3, all=1_880)]


def test_an_outage_leaves_no_answer_that_could_be_fast_or_slow() -> None:
    assert counts(Stored({}), FAST, RUN) == [Count("gateway", bad=0, all=0)]


# An order placed at 1060 is due at 1100. The database's answers can be 4 s old.
ORDERS: Series = {
    DUE: [[(1097, 9_330), (1102, 9_355), (1107, 9_390), (1222, 10_085), (1227, 10_100)]],
    LATE: [[(1097, 40), (1102, 44), (1107, 50), (1222, 52), (1227, 53)]],
}


def test_orders_are_judged_later_than_requests() -> None:
    assert counts(Stored(ORDERS), FRESH, RUN) == [Count("database", bad=3, all=710)]


def test_a_new_primary_goes_on_with_the_same_counts() -> None:
    # Prometheus sorts its answer by the pods' names, not by time.
    failover: Series = {
        DUE: [
            [(1147, 9_600), (1152, 9_630), (1227, 10_100)],
            [(1097, 9_330), (1107, 9_390), (1122, 9_480)],
        ],
        LATE: [[(1147, 61), (1152, 62), (1227, 62)], [(1097, 40), (1107, 50), (1122, 50)]],
    }
    assert counts(Stored(failover), FRESH, RUN) == [Count("database", bad=12, all=710)]


def test_an_old_answer_is_not_a_counter_that_restarted() -> None:
    # The old primary is read once more after the new one, and is behind.
    overlap: Series = {
        DUE: [
            [(1097, 9_330), (1107, 9_390), (1122, 9_480), (1127, 9_480)],
            [(1126, 9_498), (1131, 9_530), (1227, 10_100)],
        ],
        LATE: [[(1097, 0), (1107, 0), (1127, 0)], [(1126, 1), (1131, 1), (1227, 1)]],
    }
    assert counts(Stored(overlap), FRESH, RUN) == [Count("database", bad=1, all=710)]


@pytest.mark.parametrize("missing", [DUE, LATE])
def test_orders_that_nobody_counted_are_not_orders_in_time(missing: str) -> None:
    with pytest.raises(LoadError, match="didn't read all of the database's counters"):
        counts(Stored(ORDERS | {missing: []}), FRESH, RUN)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """A clock that shows the end of the run, and moves only while somebody waits."""
    now = [1181.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda seconds: now.append(now.pop() + seconds))
    return now


class ReadEvery5s(Prometheus):
    """Its last reading of the database was at 1222, 1227, ..., up to the last one ever."""

    def __init__(self, clock: list[float], last: float) -> None:
        super().__init__("127.0.0.1:9090")
        self.clock, self.last = clock, last

    def latest(self, query: str) -> list[float]:
        assert query == "timestamp(cnpg_orders_due_total)"
        at = 1222 + (self.clock[0] - 1222) // 5 * 5
        return [at] if at <= self.last else []


def test_it_waits_until_the_last_orders_are_judged(clock: list[float]) -> None:
    # 40 s after the end, 4 s in the exporter, and 1 s between the clocks.
    wait_for_the_last_orders(ReadEvery5s(clock, last=9_999), Freshness(30, 40), RUN)
    assert clock == [1227.0]


def test_it_does_not_wait_forever(clock: list[float]) -> None:
    with pytest.raises(LoadError, match="couldn't read the database's counts of orders"):
        wait_for_the_last_orders(ReadEvery5s(clock, last=1222), Freshness(30, 40), RUN)
    assert 1225 + prometheus.PATIENCE_SECONDS <= clock[0] <= 1227 + prometheus.PATIENCE_SECONDS
