"""How numbers are written, so that a chart and the checks say the same."""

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
