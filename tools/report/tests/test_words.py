"""How numbers are written, so that the page and the checks say the same."""

from datetime import UTC, datetime, timedelta, timezone

import pytest

from lab_report import words


@pytest.mark.parametrize(
    ("seconds", "said"),
    [
        (0, "0 s"),
        (59.4, "59 s"),
        (59.6, "1 min"),
        (180, "3 min"),
        (211.7, "3 min 32 s"),
        (-1, "a time that can't be"),
        (86_401, "a time that can't be"),
    ],
)
def test_how_long(seconds: float, said: str) -> None:
    assert words.span(seconds) == said


@pytest.mark.parametrize(
    ("seconds", "said"),
    [
        (0, "at once"),
        # A limit of 90 s is broken then, and 90 would look as if it weren't.
        (90.2, "after 1 min 31 s"),
        (56.405, "after 57 s"),
        (-100, "before the repair, which can't be"),
    ],
)
def test_how_soon_after_the_repair(seconds: float, said: str) -> None:
    assert words.recovery(seconds) == said


def test_the_same_as_a_whole_answer() -> None:
    assert words.after_the_repair(0) == "at once after the repair"
    assert words.after_the_repair(7.9) == "8 s after the repair"
    assert words.after_the_repair(-5) == "before the repair, which can't be"


@pytest.mark.parametrize(
    ("seconds", "said"),
    [
        (-120.6, "\N{MINUS SIGN}2:01"),
        (-0.4, "0:00"),
        (0, "0:00"),
        (24.3, "+0:24"),
        (725, "+12:05"),
    ],
)
def test_how_long_since_the_break(seconds: float, said: str) -> None:
    assert words.since(seconds) == said


@pytest.mark.parametrize(
    ("value", "said"),
    [
        (0, "0"),
        (2.6062, "2.606"),
        (100, "100"),
        (1080, "1,080"),
        (12340.4, "12,340"),
        (1e300, "1e+300"),
    ],
)
def test_a_number(value: float, said: str) -> None:
    assert words.number(value) == said


@pytest.mark.parametrize(
    ("share", "said"),
    [
        (0, "0%"),
        (0.00002, "under 0.01%"),
        (0.00019, "0.019%"),
        (0.0069, "0.69%"),
        (0.034, "3.4%"),
        (0.256, "26%"),
    ],
)
def test_a_share(share: float, said: str) -> None:
    assert words.percent(share) == said


def test_a_moment_is_told_in_utc() -> None:
    at = datetime(2026, 12, 29, 1, 30, 5, 999_000, timezone(timedelta(hours=5, minutes=30)))
    assert (words.day(at), words.clock(at)) == ("28 December 2026", "20:00:05")
    assert words.clock(at.astimezone(UTC)) == "20:00:05"


def test_sizes() -> None:
    assert words.gib(4 * 2**30) == "4.0 GiB"
    assert words.minutes(3.127) == "3.13"


def test_a_limit_as_people_say_it() -> None:
    assert [words.about(value) for value in (0.5999, 5.999, 240.4, 1080)] == [
        *("0.6", "6", "240.4", "1,080"),
    ]


def test_the_two_times_of_a_moment_fit_each_other() -> None:
    """The clock of the first would be cut off to 05, and that of the second to 06."""
    broke = datetime(2026, 12, 29, 20, 0, 5, 900_000, UTC)
    rows = [words.moment(broke + timedelta(seconds=n), broke) for n in (-0.8, 0, 0.2, 60.4, 60.6)]
    assert rows == [
        ("20:00:04", "\N{MINUS SIGN}0:01"),
        ("20:00:05", "0:00"),
        ("20:00:05", "0:00"),
        ("20:01:05", "+1:00"),
        ("20:01:06", "+1:01"),
    ]
    first = datetime.min.replace(tzinfo=UTC)
    assert words.moment(first, broke)[0] == "00:00:00"
