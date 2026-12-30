"""How times and numbers are written. Nothing else in a report rounds one.

A second here and a second there would be a contradiction on one page. So what the
checks have said already is rounded as they do it.
"""

_DAY_SECONDS = 86_400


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


def since(seconds: float) -> str:
    """How long before or after the break: -2:01, 0:00 or +3:38, with a real minus sign."""
    whole = round(seconds)
    minutes, rest = divmod(abs(whole), 60)
    sign = "+" if whole > 0 else "\N{MINUS SIGN}" if whole < 0 else ""
    return f"{sign}{minutes}:{rest:02}"


def number(value: float) -> str:
    """As the checks write one: 2.997, and 1,080."""
    if abs(value) >= 1e10:
        # No count comes this far, so a file is wrong. All its digits would fill the page.
        return f"{value:.3g}"
    # From 10,000 on, .4g writes 1.234e+04.
    return f"{value:,.0f}" if abs(value) >= 1000 else f"{value:.4g}"
