"""Whether a check of an experiment held, worked out from what was read of the lab.

Readings come in, and an answer goes out: there is no clock here and no network,
so every answer can be tried out, and worked out again from a run's evidence.

Prometheus reads every 5 s. If two readings in a row are missing, that is a hole.
Whatever was in it, good or bad, a check that holds either way holds, and one that
fails either way has failed. Otherwise nobody knows: `holds` is None.
"""

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from itertools import pairwise
from statistics import mean

from lab_gameday.measures import MEASURES, Unit
from lab_gameday.model import MeasureCheck, RecoveredCheck, SloCheck
from lab_gameday.outcome import CheckResult
from lab_gameday.seams import Samples

READ_EVERY_SECONDS = 5
# One reading may be missing, and the next one a little late.
HOLE_SECONDS = 12
# A bad answer shows in a burn rate this much later at most: up to 5 s until
# Prometheus reads the counter, and up to 5 s until its rule looks at that.
SHOWS_AFTER_SECONDS = 10
# The window of the burn rate that is held against a check's limit. Over 30 s,
# a single failed order would already be a burn rate of 1.1.
PEAK_WINDOW_SECONDS = 120
# How long it must stay good to count as good again. The burn rates that say so
# look back as long.
SETTLED_SECONDS = 30
# How much of the clean minutes must have been read to say what is normal. Not
# all: a pod that was just restarted has no rates for its first seconds.
ENOUGH_OF_BEFORE = 0.9

_UNITS: dict[Unit, str] = {"count": "", "per second": " a second", "share": "%", "seconds": " s"}

_NO_NORMAL = "too little was read before the fault to say what is normal"

# Times, and what was read then. None: a hole begins here.
type _Seen[T] = list[tuple[float, T | None]]


@dataclass(frozen=True)
class Readings:
    """What was read, and between which two moments it was asked for.

    Without the moments, a series that starts late or ends early would look whole.
    """

    samples: Samples
    start: float
    end: float


def peak_burn(check: SloCheck, burns: Readings, broke_at: float) -> CheckResult:
    """The highest burn rate over 2 minutes, all of them with the fault on.

    So `burns` begins 2 minutes after the fault: any sooner, a reading would also
    show what was wrong before. It ends SHOWS_AFTER_SECONDS after the repair.
    """
    holds, said, peak = _highest(
        burns, broke_at, lambda burn: burn < check.burn_below, "{:.4g}".format
    )
    return CheckResult(check.id, holds, _limit_words(check), said, peak)


def at_worst(check: MeasureCheck, values: Readings, clean: Readings | None = None) -> CheckResult:
    """The highest value while the fault is on, held against `below` or `at_most`.

    `values` begins and ends with the fault. What counts begins `from` later, and
    later still if the measure looks back: a rate over 30 s goes on showing what
    was before a moment for 30 s. With `of: before`, the limit is a share of the
    mean of the `clean` minutes.
    """
    normal = None
    if check.of:
        if not (before := _before(check, clean)):
            return unread(check, _NO_NORMAL)
        if not (normal := mean(before)):
            return unread(check, "it was 0 before the fault, and there is no share of that")
    skipped = (check.start or 0) + MEASURES[check.measure].looks_back
    holds, said, worst = _highest(
        replace(values, start=values.start + skipped),
        values.start,
        lambda value: _holds(check, value, normal),
        lambda value: _say(check, value),
    )
    value = None if worst is None else _in_its_unit(check, worst)
    return CheckResult(check.id, holds, _limit_words(check, normal), said, value)


def counted(check: MeasureCheck, value: float) -> CheckResult:
    """A measure that is one number for the whole experiment."""
    if not math.isfinite(value):
        return unread(check, "there is no number for it")
    said, shown = _say(check, value), _in_its_unit(check, value)
    return CheckResult(check.id, _holds(check, value), _limit_words(check), said, shown)


def back_within(check: MeasureCheck, values: Readings, clean: Readings) -> CheckResult:
    """How soon after the repair the measure is back to normal, and stays so for 30 s.

    `values` begins with the repair, and the time counts to the first reading of
    those 30 s. Normal is anything up to the highest value of the `clean` minutes,
    without their worst 30 seconds: a healthy lab gets stuck for a moment, too,
    and a backlog that stays must not pass because it isn't higher than that.
    """
    if not (before := _before(check, clean)):
        return unread(check, _NO_NORMAL)
    normal = sorted(before)[: -SETTLED_SECONDS // READ_EVERY_SECONDS][-1]
    if MEASURES[check.measure].unit == "count":
        # One order at a time is on its way anyway. Whether the readings ever meet
        # it depends on the moment at which Prometheus happens to look.
        normal = max(normal, 1)
    good = [(at, None if value is None else value <= normal) for at, value in _seen(values)]
    within = check.back_within or 0
    holds, said, took = _in_time({check.measure: good}, values.start, values.end, within)
    words = f"{_limit_words(check)}, to {_say(check, normal)} or less"
    return CheckResult(check.id, holds, words, said, _seconds(holds, took))


def recovered(
    check: RecoveredCheck, burns: Mapping[str, Readings], bad: Mapping[str, Readings]
) -> CheckResult:
    """How soon after the repair the users are served as before: see `recovery`."""
    holds, said, took = recovery(check.recovered.within, burns, bad)
    return CheckResult(check.id, holds, _limit_words(check), said, _seconds(holds, took))


def recovery(
    within: float, burns: Mapping[str, Readings], bad: Mapping[str, Readings]
) -> tuple[bool | None, str, float]:
    """Whether the users are served as before in time, that in words, and after how long.

    They are from the first moment on, counted from the repair, after which every
    reading of every SLO is good for 30 s. A reading is good if, in the 30 s
    before it, the burn rate was below 1 or at most one answer was bad: one failed
    view-order among 60 is a burn rate of 3.3 already.

    So a recovery isn't known before the end of 30 good seconds. The last bad
    answer stays in the readings for 30 s and shows up to 10 s late, so a fault
    that hurts until its repair takes some 35 s at best. It is 0 only if nothing
    was wrong in the fault's last 30 s.

    Both have a key for every SLO, and begin with the repair. `burns` has the burn
    rates over 30 s, `bad` the number of bad answers in the same 30 s, read at the
    same moments. An SLO that couldn't be read belongs in there without samples:
    one that is left out is not missed here.
    """
    if not burns:
        return None, "not known: no SLO was looked at", math.inf

    def good(burn: float | None, bad_answers: float) -> bool | None:
        if burn is None:
            return None
        if burn < 1:
            return True
        # Under 2 is one: increase() stretches what it sees to its whole window,
        # and makes 1.2 of it.
        return None if math.isnan(bad_answers) else bad_answers < 2

    counts = {slo: dict(readings.samples) for slo, readings in bad.items()}
    served = {
        slo: [(at, good(burn, counts.get(slo, {}).get(at, math.nan))) for at, burn in _seen(read)]
        for slo, read in burns.items()
    }
    start = min(read.start for read in burns.values())
    return _in_time(served, start, min(read.end for read in burns.values()), within)


def unread(check: SloCheck | MeasureCheck | RecoveredCheck, why: str) -> CheckResult:
    """No answer: something that the check needs couldn't be read."""
    return CheckResult(check.id, None, _limit_words(check), f"not known: {why}")


def _seen(readings: Readings) -> _Seen[float]:
    """The readings in their order, and a None wherever a hole begins."""
    known = sorted(
        (at, value)
        for at, value in readings.samples
        # A share of no answers at all is 0/0, which isn't a number.
        if readings.start <= at <= readings.end and math.isfinite(value)
    )
    seen: _Seen[float] = []
    # As if there were a reading just outside, so that a hole at an end is found, too.
    before = (readings.start - READ_EVERY_SECONDS, 0.0)
    after = (readings.end + READ_EVERY_SECONDS, 0.0)
    for (at, _), (then, value) in pairwise([before, *known, after]):
        if then - at > HOLE_SECONDS:
            seen.append((at + READ_EVERY_SECONDS, None))
        seen.append((then, value))
    return seen[:-1]


def _highest(
    values: Readings, broke_at: float, holds: Callable[[float], bool], say: Callable[[float], str]
) -> tuple[bool | None, str, float | None]:
    """Whether the highest value holds, that in words, and the value, if nothing hides a higher."""
    seen = _seen(values)
    known = [(at, value) for at, value in seen if value is not None]
    if not known:
        return None, "not known: nothing was read", None
    at, worst = max(known, key=lambda reading: reading[1])
    said = f"{say(worst)} at its worst, {at - broke_at:.0f} s into the fault"
    if all(value == worst for _, value in known):
        said = f"{say(worst)} all the time"
    # What was seen is enough to fail. To hold, all of it must have been seen.
    if len(known) < len(seen) and holds(worst):
        return None, f"not known: readings are missing. As far as was seen, {said}", None
    return holds(worst), said, worst


def _before(check: MeasureCheck, clean: Readings | None) -> list[float]:
    """What was read in the clean minutes. Nothing, if that isn't enough to say what is normal."""
    if clean is None:
        return []
    start = clean.start + MEASURES[check.measure].looks_back
    known = [value for _, value in _seen(replace(clean, start=start)) if value is not None]
    due = (clean.end - start) / READ_EVERY_SECONDS
    return known if len(known) >= ENOUGH_OF_BEFORE * due else []


def _in_time(
    series: Mapping[str, _Seen[bool]], start: float, end: float, within: float
) -> tuple[bool | None, str, float]:
    """Whether everything was good for 30 s in time, and if not, or not at once, what came last."""

    def stays_good(seen: _Seen[bool], moment: float) -> bool:
        # A reading speaks for the time until the next one.
        since = max((at for at, _ in seen if at <= moment), default=moment)
        return all(good for at, good in seen if since <= at <= moment + SETTLED_SECONDS)

    def after(names: Mapping[str, _Seen[bool]]) -> float:
        moments = sorted({start, *(at for seen in names.values() for at, _ in seen)})
        settled = (
            moment - start
            for moment in moments
            if moment + SETTLED_SECONDS <= end
            and all(stays_good(seen, moment) for seen in names.values())
        )
        return next(settled, math.inf)

    took = after(series)
    if math.isinf(took):
        said = f"not in the {end - start:.0f} s that were looked at"
    else:
        # Rounded up, so that one that is just too late doesn't look as if it were in time.
        said = f"after {math.ceil(took)} s" if took else "at once"
    if len(series) > 1 and took:
        alone = {name: after({name: seen}) for name, seen in series.items()}
        slowest = [name for name, time in alone.items() if time == max(alone.values())]
        said += f" (the last: {', '.join(slowest)})"

    if took <= within:
        return True, said, took
    why = "it wasn't looked at for long enough" if end < start + within + SETTLED_SECONDS else ""
    holes = [name for name, seen in series.items() if None in (good for _, good in seen)]
    # Even if all was well in the holes, it can be too late. With the gateway gone, there
    # always is one: nobody gets an answer, so nobody can say how many were slow.
    at_best: dict[str, _Seen[bool]] = {
        name: [(at, good is not False) for at, good in seen] for name, seen in series.items()
    }
    if holes and after(at_best) <= within:
        why = f"readings are missing for {', '.join(holes)}"
    if why:
        return None, f"not known: {why}. As far as was seen, {said}", took
    return False, said, took


def _seconds(holds: bool | None, took: float) -> float | None:
    """The time that `_in_time` found, if it is known and there was an end to it."""
    return None if holds is None or math.isinf(took) else round(took, 3)


def _holds(check: MeasureCheck, value: float, normal: float | None = None) -> bool:
    """Whether the value is within the limit, which is a share of `normal` if that is given."""
    limit = check.limit.value if check.limit else math.nan
    if normal is not None:
        limit *= normal
    if check.below:
        return value < limit
    return value <= limit if check.at_most else value == limit


def _limit_words(
    check: SloCheck | MeasureCheck | RecoveredCheck, normal: float | None = None
) -> str:
    match check:
        case SloCheck():
            return f"below {check.burn_below:g}"
        case RecoveredCheck():
            return f"within {check.recovered.within:g} s"
        case MeasureCheck(back_within=float(within)):
            return f"back within {within:g} s"
    words = f"{'below' if check.below else 'at most' if check.at_most else 'exactly'} {check.limit}"
    if check.of:
        words += f" of {'what it was' if normal is None else _say(check, normal)} before the fault"
    return words


def _in_its_unit(check: MeasureCheck, value: float) -> float:
    """The number that goes with the unit: Prometheus says 0.87, and a file 87%."""
    return value * 100 if MEASURES[check.measure].unit == "share" else value


def _say(check: MeasureCheck, value: float) -> str:
    """The value with its unit, such as 0.4 a second or 87%."""
    unit, shown = MEASURES[check.measure].unit, _in_its_unit(check, value)
    # From 10,000 on, .4g writes 1.234e+04.
    return f"{shown:,.0f}{_UNITS[unit]}" if shown >= 1000 else f"{shown:.4g}{_UNITS[unit]}"
