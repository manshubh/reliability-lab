"""What went wrong, in words for somebody who has never seen the lab.

Who felt it comes from the error budgets, and why the verdict is what it is from the
checks. A check's id and a burn rate mean something only to whoever wrote them down.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from lab_gameday.measures import MEASURES
from lab_gameday.outcome import CheckResult, is_number
from lab_report import promises, series, words
from lab_report.charts import Chart, highest
from lab_report.run import Shown, lasting
from lab_report.series import Spent
from lab_slos.alerts import allowed
from lab_slos.files import Slo

_UNITS = {"count": "", "per second": " a second", "share": "%", "seconds": " s"}


@dataclass(frozen=True)
class Told:
    """One check."""

    id: str
    holds: bool | None
    # What it looks at, such as "requests to browse that took over 250 ms".
    what: str
    # What it allowed and what it found, in its own words.
    limit: str
    measured: str
    # The same for a sentence that somebody reads who doesn't know the check.
    allowed: str
    found: str
    # A number that nobody has to work out, such as 0.6 a second. "": it is one already.
    limit_is: str = ""
    measured_is: str = ""
    # What it found, without when and how. "": the first words of `measured`.
    in_short: str = ""
    # What the run found and what today's count gives, if that is another number, and whether
    # it would have held with that. "" and None: the same as then, or nobody knows.
    then: str = ""
    today: str = ""
    held_today: bool | None = None

    @property
    def again(self) -> str:
        return f"{self.then} {self.today}".strip()

    @property
    def sentence(self) -> str:
        said = f"{upper(self.what)}: {self.found}. The limit: {self.allowed}."
        return f"{said} {self.again}" if self.again else said

    @property
    def short(self) -> str:
        """For a list of several experiments: the numbers, without when and how."""
        found = self.in_short or self.measured.partition(", ")[0]
        limit = self.limit_is or self.limit
        return f"{self.what.partition(', ')[0]} ({found}; the limit: {limit})"

    @property
    def is_turned(self) -> bool:
        """Whether today's count would have given another answer."""
        return self.held_today is not None and self.held_today is not self.holds


def tell(shown: Shown, check: CheckResult, chart: Chart | None, slos: Mapping[str, Slo]) -> Told:
    """Put a check into words. Its chart has the numbers that it doesn't say itself."""
    asked = shown.asked.get(check.id, {})
    limit, measured = check.limit, check.measured
    plain = Told(check.id, check.holds, _in_words(check.id), limit, measured, limit, measured)
    looked_at = shown.looked_at.get(check.id)
    if looked_at == series.OTHERWISE:
        # Today's words could be wrong for it, so it has only its name.
        return _again(plain, asked, check, chart)
    match asked:
        case {"slo": str(name), "burn_below": burn} if name in slos and is_number(burn):
            return _of_promise(plain, slos[name], check, burn)
        case {"back_within": _} if check.holds is False and check.value is None:
            plain = _never_back(plain, shown, asked, chart)
        case {"of": _} if chart and chart.limit:
            limit_is = f"{words.about(chart.limit[0])}{_unit(asked)}"
            plain = replace(plain, limit_is=limit_is, allowed=f"{limit}, which is {limit_is}")
    return replace(plain, what=looked_at or plain.what)


def _of_promise(plain: Told, slo: Slo, check: CheckResult, burn: float) -> Told:
    """A burn rate becomes the share that went wrong."""
    limit = f"under {words.percent(promises.share(slo, burn))}"
    told = replace(
        plain,
        what=f"{promises.asked(slo)} that {promises.broken(slo)}",
        limit_is=limit,
        allowed=limit,
    )
    if check.value is None:
        return told
    share = words.percent(promises.share(slo, check.value))
    found = f"{share} in the worst 2 minutes"
    return replace(told, measured_is=f"that is {share}", found=found, in_short=found)


def _never_back(plain: Told, shown: Shown, asked: Mapping[str, Any], chart: Chart | None) -> Told:
    """The check says only that nobody saw it come back, and not how far it had come."""
    found = plain.measured.replace("not in ", "not back to normal in ", 1)
    left, lasted = left_over(chart), lasting(shown)
    if left is None or lasted is None:
        return replace(plain, found=found)
    at, value = left
    still = f"still {words.number(value)}{_unit(asked)}, {words.after_the_repair(at - lasted)}"
    return replace(plain, measured_is=still, found=f"{found}, and {still}", in_short=still)


def left_over(chart: Chart | None) -> tuple[float, float] | None:
    """When a check looked for the last time, and what it saw. None: nobody knows."""
    left = series.last_judged(chart) if chart else None
    return left if left and is_number(left[1]) else None


def _again(plain: Told, asked: Mapping[str, Any], check: CheckResult, chart: Chart | None) -> Told:
    """What the same recording gives today, and what the check would have said to it."""
    if check.value is None or chart is None:
        return plain
    rate, unit = "a burn rate of " if "slo" in asked else "", _unit(asked)
    then = f"The run measured {rate}{words.number(check.value)}{unit}."
    if (peak := highest(chart)) is None:
        return replace(plain, then=then, today="Today, nobody can count it again.")
    now = f"Today's count gives {words.number(peak[1])}{unit}"
    held = None
    if chart.limit:
        # The others look at something else than the highest value, and have no such answer.
        if "below" in asked or "burn_below" in asked:
            held = peak[1] < chart.limit[0]
        elif "at_most" in asked:
            held = peak[1] <= chart.limit[0]
    if held is None:
        said = f"{now}."
    elif held is check.holds:
        said = f"{now}, and the check {'holds' if held else 'fails'} either way."
    else:
        said = f"{now}, and with that the check would have {'held' if held else 'failed'}."
    return replace(plain, then=then, today=said, held_today=held)


def _unit(asked: Mapping[str, Any]) -> str:
    known = MEASURES.get(str(asked.get("measure")))
    return _UNITS[known.unit] if known else ""


def _in_words(id: str) -> str:
    """no-orders-lost is made of words already."""
    return id.replace("-", " ")


def felt(spent: Sequence[Spent], slos: Mapping[str, Slo], most: int) -> str:
    """Who felt it, the worst first, and `most` of them at most. "": nothing was broken.

    A single one is for a list of experiments, where every line would say from when to when.
    """
    if not spent:
        return ""
    hurt = sorted((each for each in spent if each.bad), key=lambda each: -(each.share or 0))
    if not hurt:
        if any(each.bad is None for each in spent):
            return "Nobody knows who felt it."
        return "Nobody felt it: every request and every order was served as promised."
    until = "Between the break and the recovery" if hurt[0].recovered else "From the break on"
    said = f"{listed([how_many(each, slos[each.slo]) for each in hurt[:most]])}."
    if most > 1:
        said = f"{until}, {said}"
    # Those that cost more than their promise allows. A handful of others is no news.
    if len([each for each in hurt[most:] if (each.burn or 0) >= 1]):
        said += " Other promises suffered, too."
    return said


def how_many(spent: Spent, slo: Slo) -> str:
    """912 of 1,140 orders weren't completed within 30 s"""
    if spent.bad is None or spent.counted is None:
        return f"nobody knows how many {promises.asked(slo)} {promises.broken(slo)}"
    said = f"{spent.bad:,} of {spent.counted:,} {promises.asked(slo)} {promises.broken(slo)}"
    return f"{said}, by today's SLO file" if spent.disputed else said


def budget(slo: Slo) -> str:
    """The share that a promise lets go wrong: 1%."""
    return words.percent(float(allowed(slo)))


def listed(things: Sequence[str]) -> str:
    """a, b and c"""
    *others, last = things
    return f"{', '.join(others)} and {last}" if others else last


def upper(text: str) -> str:
    return f"{text[:1].upper()}{text[1:]}"
