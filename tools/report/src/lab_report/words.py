"""How times and shares are written. Nothing else in a report rounds a number.

A second here and a second there would be a contradiction on one page. So what the
checks have said already is rounded as they do it.
"""

import math
from datetime import UTC, datetime, timedelta

_DAY_SECONDS = 86_400


def day(at: datetime) -> str:
    """28 December 2026"""
    at = at.astimezone(UTC)
    return f"{at.day} {at:%B %Y}"


def clock(at: datetime) -> str:
    """07:29:46, in UTC, and cut off as a clock does it."""
    return f"{at.astimezone(UTC):%H:%M:%S}"


def span(seconds: float) -> str:
    """How long it took: 24 s, or 3 min 32 s. Nothing takes longer than a day, as no run does."""
    whole = round(seconds)
    if not 0 <= whole <= _DAY_SECONDS:
        # Out of a file that says something wrong. Written as a number, it would be believed.
        return "a time that can't be"
    minutes, rest = divmod(whole, 60)
    if not minutes:
        return f"{rest} s"
    return f"{minutes} min {rest} s" if rest else f"{minutes} min"


def recovery(seconds: float) -> str:
    """Rounded up, as the check does: 90.2 s aren't within 90."""
    if seconds < 0:
        return "before the repair, which can't be"
    return f"after {span(math.ceil(seconds))}" if seconds else "at once"


def after_the_repair(seconds: float) -> str:
    """The same as a whole answer: 8 s after the repair."""
    said = recovery(seconds)
    return f"{said.removeprefix('after ')} after the repair" if seconds >= 0 else said


def since(seconds: float) -> str:
    """How long before or after the break: -2:01, 0:00 or +3:38, with a real minus sign."""
    whole = round(seconds)
    minutes, rest = divmod(abs(whole), 60)
    sign = "+" if whole > 0 else "\N{MINUS SIGN}" if whole < 0 else ""
    return f"{sign}{minutes}:{rest:02}"


def moment(at: datetime, broke: datetime) -> tuple[str, str]:
    """A time by the clock, and since the break.

    If each were rounded by itself, two rows of a table could be a second further apart by
    the one than by the other.
    """
    seconds = round((at - broke).total_seconds())
    try:
        return clock(broke + timedelta(seconds=seconds)), since(seconds)
    except OverflowError:
        # A file says the first moment that there is, and this would be just before it.
        return clock(at), since(seconds)


def number(value: float) -> str:
    """As the checks write one: 2.997, and 1,080."""
    if abs(value) >= 1e10:
        # No count comes this far, so a file is wrong. All its digits would fill the page.
        return f"{value:.3g}"
    # From 10,000 on, .4g writes 1.234e+04.
    return f"{value:,.0f}" if abs(value) >= 1000 else f"{value:.4g}"


def about(value: float) -> str:
    """As people say it: 0.6, for a limit that was worked out to be 0.5999."""
    return number(value) if abs(value) >= 100 else f"{value:.2g}"


def minutes(length: float) -> str:
    """3.13, so that whoever does the sums of the error budget gets the same."""
    return f"{length:.2f}"


def gib(size: float) -> str:
    """So much memory: 9.8 GiB, from a number of bytes."""
    return f"{size / 2**30:.1f} GiB"


def percent(share: float) -> str:
    """A share as people write it: 0.0032 is 0.32%. A little is never written as nothing."""
    if 0 < share < 0.0001:
        return "under 0.01%"
    return f"{share * 100:.2g}%" if share < 0.1 else f"{share * 100:.0f}%"
