"""When the two accounts differ, nobody can overlook it, and nothing is claimed about the cause."""

from dataclasses import replace

import pytest

from lab_load.compare import AGREED, DIFFERENT, page, slower_for_users
from lab_load.results import Journey, Seen

USERS = Seen(requests=1920, errors=0, unanswered=0, in_time=1919)
BROWSE = Journey(
    name="browse", planned=1920, sent=1920, dropped=0, failed=0, latency=None, seen=USERS
)


def compared(users: Seen, gateway: Seen) -> str:
    text = page([replace(BROWSE, seen=users)], {"browse": gateway}, {"browse": 250})
    assert (AGREED in text) == ("| **" not in text)
    assert (DIFFERENT in text) == ("| **" in text)
    return text


def test_a_good_day() -> None:
    text = compared(USERS, replace(USERS, in_time=1920))
    assert "| browse | requests | 1,920 | 1,920 | 0 |" in text
    assert "| browse | 5xx answers | 0 | 0 | 0 |" in text
    assert "| browse | no answer | 0 | 0 | 0 |" in text
    # 1,919 of 1,920 is 99.948%. The gateway is nearer, so it may see more.
    assert "| browse | in time (250 ms) | 99.94% | 100.00% | -0.06 |" in text
    assert AGREED in text


def test_every_kind_of_request_has_a_gap_of_its_own() -> None:
    # The gateway was away, and lost the last counts of its old pods.
    text = compared(Seen(1920, 0, 461, 859), Seen(1559, 0, 141, 1418))
    assert "| browse | requests | 1,920 | 1,559 | **+361** |" in text
    assert "| browse | 5xx answers | 0 | 0 | 0 |" in text
    assert "| browse | no answer | 461 | 141 | **+320** |" in text
    assert "| browse | in time (250 ms) | 58.87% | 100.00% | **-41.13** |" in text


@pytest.mark.parametrize(
    "gateway",
    [
        replace(USERS, requests=1872, in_time=1871),
        replace(USERS, requests=1957, in_time=1956),
        replace(USERS, errors=5, in_time=1914),
        replace(USERS, unanswered=5, in_time=1914),
        Seen(0, 0, 0, 0),
    ],
)
def test_any_count_that_differs_is_a_gap(gateway: Seen) -> None:
    assert DIFFERENT in compared(USERS, gateway)


def test_one_journey_does_not_make_up_for_another() -> None:
    text = page(
        [BROWSE, replace(BROWSE, name="view-order")],
        {"browse": replace(USERS, requests=1910), "view-order": replace(USERS, requests=1930)},
        {"browse": 250, "view-order": 250},
    )
    assert "| browse | requests | 1,920 | 1,910 | **+10** |" in text
    assert "| view-order | requests | 1,920 | 1,930 | **-10** |" in text
    assert DIFFERENT in text


@pytest.mark.parametrize(
    ("in_time", "gap", "verdict"),
    [
        (9901, "-0.99", AGREED),
        (9900, "**-1.00**", DIFFERENT),
    ],
)
def test_a_share_counts_as_a_gap_from_one_point_on(in_time: int, gap: str, verdict: str) -> None:
    all_in_time = Seen(10_000, 0, 0, 10_000)
    text = compared(replace(all_in_time, in_time=in_time), all_in_time)
    assert f"| 100.00% | {gap} |" in text
    assert verdict in text


def test_a_share_that_is_better_for_the_users_is_a_gap_too() -> None:
    assert "| **+49.94** |" in compared(USERS, replace(USERS, in_time=960))


def test_the_journeys_that_were_slower_for_the_users() -> None:
    fast = Seen(10_000, 0, 0, 10_000)
    in_time = {"browse": 9_900, "place-order": 9_901, "view-order": 5_000}
    journeys = [replace(BROWSE, name=n, seen=replace(fast, in_time=i)) for n, i in in_time.items()]
    assert slower_for_users(journeys, dict.fromkeys(in_time, fast)) == ["browse", "view-order"]
    # Faster for the users is a gap as well, but no news about how long they waited.
    late = replace(fast, in_time=0)
    assert slower_for_users([replace(BROWSE, seen=fast)], {"browse": late}) == []
    # Nobody was served, so nobody can say.
    nobody = Seen(10_000, 0, 10_000, 0)
    assert slower_for_users([replace(BROWSE, seen=nobody)], {"browse": fast}) == []


def test_no_share_in_time_when_nothing_was_served() -> None:
    text = compared(Seen(1920, 0, 1920, 0), USERS)
    assert "| browse | in time (250 ms) | - | 99.94% |  |" in text
