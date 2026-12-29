"""When a check holds, when it doesn't, and when nobody can say."""

import math
import re
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from lab_gameday.checks import (
    PEAK_WINDOW_SECONDS,
    READ_EVERY_SECONDS,
    SHOWS_AFTER_SECONDS,
    Readings,
    at_worst,
    back_within,
    counted,
    peak_burn,
    recovered,
    recovery,
    unread,
)
from lab_gameday.model import MeasureCheck, RecoveredCheck, SloCheck
from lab_gameday.outcome import CheckResult

# The fault lasts from 1000 to 1180. Prometheus reads at 1002, 1007, 1012...
BROKE, MENDED = 1000.0, 1180.0
# The readings whose 2 minutes are of the fault.
PEAK = (BROKE + PEAK_WINDOW_SECONDS - READ_EVERY_SECONDS, MENDED + SHOWS_AFTER_SECONDS)
CLEAN = (280.0, BROKE)


def read(
    value: float | Callable[[float], float],
    start: float,
    end: float,
    without: Callable[[float], bool] = lambda at: False,
) -> Readings:
    """What Prometheus read every 5 s, except `without` some of it."""
    times = [at + 2.0 for at in range(0, 3000, 5) if start <= at + 2 <= end and not without(at + 2)]
    samples = [(at, value(at) if callable(value) else value) for at in times]
    return Readings(samples, start, end)


def without_value(result: CheckResult) -> CheckResult:
    """The result, once its value is the number in what it says."""
    # "87.5% all the time", "after 102 s". "at once" is a 0, and the rest is no number.
    number = re.match(r"(?:after )?([\d,.]+)", result.measured)
    said = float(number[1].replace(",", "")) if number else None
    assert result.value == pytest.approx(0 if result.measured == "at once" else said)
    return replace(result, value=None)


def between(first: float, last: float) -> Callable[[float], bool]:
    return lambda at: first <= at <= last


def until(moment: float, before: float, after: float) -> Callable[[float], float]:
    return lambda at: before if at < moment else after


EVERYTHING = between(0, 3000)


class Users:
    """Users who ask for something so many times a second, and get a bad answer at times."""

    def __init__(self, a_second: int, percent_allowed: float, bad: Callable[[float], bool]) -> None:
        self.asked = [n / a_second for n in range(3000 * a_second)]
        self.bad = [at for at in self.asked if bad(at)]
        self.allowed = percent_allowed / 100

    def count(self, moments: list[float], at: float, window: float) -> int:
        return bisect_right(moments, at) - bisect_right(moments, at - window)

    def burns(self, window: float, start: float, end: float) -> Readings:
        def burn(at: float) -> float:
            share = self.count(self.bad, at, window) / self.count(self.asked, at, window)
            return share / self.allowed

        return read(burn, start, end)

    def bad_answers(self, start: float, end: float) -> Readings:
        return read(lambda at: self.count(self.bad, at, 30), start, end)


BELOW_1 = SloCheck(id="browse-latency", slo="browse-latency", burn_below=1)
A_HOLE = "not known: readings are missing. As far as was seen, "


@pytest.mark.parametrize(
    ("burns", "holds", "said"),
    [
        (read(0, *PEAK), True, "0 all the time"),
        # Exactly at the limit isn't below it.
        (read(1, *PEAK), False, "1 all the time"),
        (read(0.996, *PEAK), True, "0.996 all the time"),
        (
            read(lambda at: 3.4 if at == 1142 else 0.2, *PEAK),
            False,
            "3.4 at its worst, 142 s into the fault",
        ),
        # Readings from before and after don't count, and come in any order.
        (Readings([(1000, 9), *read(0, *PEAK).samples, (1192, 9)], *PEAK), True, "0 all the time"),
        (Readings(read(0, *PEAK).samples[::-1], *PEAK), True, "0 all the time"),
        # A single reading that is missing hides nothing: the next one looks back 2 minutes.
        (read(0, *PEAK, between(1142, 1142)), True, "0 all the time"),
        (read(lambda at: math.nan if at == 1142 else 0, *PEAK), True, "0 all the time"),
        # Two are a hole, in the middle and at both ends, and so is nobody asking for anything.
        (read(0, *PEAK, between(1142, 1147)), None, f"{A_HOLE}0 all the time"),
        (read(0, *PEAK, between(0, 1125)), None, f"{A_HOLE}0 all the time"),
        (read(0, *PEAK, between(1182, 1190)), None, f"{A_HOLE}0 all the time"),
        (
            read(lambda at: math.nan if 1142 <= at <= 1152 else 0.2, *PEAK),
            None,
            f"{A_HOLE}0.2 all the time",
        ),
        # What was in the hole can't make up for this.
        (
            read(lambda at: 3.4 if at == 1172 else 0.2, *PEAK, between(1142, 1147)),
            False,
            "3.4 at its worst, 172 s into the fault",
        ),
        (read(0, *PEAK, EVERYTHING), None, "not known: nothing was read"),
        (read(math.nan, *PEAK), None, "not known: nothing was read"),
        (Readings([], BROKE, BROKE), None, "not known: nothing was read"),
    ],
)
def test_the_peak_burn(burns: Readings, holds: bool | None, said: str) -> None:
    result = peak_burn(BELOW_1, burns, BROKE)
    assert without_value(result) == CheckResult("browse-latency", holds, "below 1", said)


@pytest.mark.parametrize(
    ("bad", "holds"),
    [
        (between(BROKE, BROKE + 3), False),
        # They show only after the fault's end.
        (between(MENDED - 3, MENDED), False),
        # What was before the fault isn't its doing.
        (between(BROKE - 60, BROKE - 6), True),
    ],
)
def test_every_second_of_the_fault_counts_and_no_other(
    bad: Callable[[float], bool], holds: bool
) -> None:
    assert peak_burn(BELOW_1, Users(4, 0.5, bad).burns(120, *PEAK), BROKE).holds is holds


def measure(name: str, **fields: Any) -> MeasureCheck:
    return MeasureCheck.model_validate({"id": "check", "measure": name, **fields})


CONNECTIONS = measure("db-connections-in-use", at_most=4)
POOL = measure("db-pool-in-use", below="90%")
# A rate over 30 s, so what counts begins 60 s after the fault.
CALLS = measure("payments-calls", below="10%", of="before", **{"from": "30s"})
OF_SIX = "below 10% of 6 a second before the fault"


@pytest.mark.parametrize(
    ("check", "values", "holds", "limit", "said"),
    [
        (CONNECTIONS, 4, True, "at most 4", "4 all the time"),
        (CONNECTIONS, 4.01, False, "at most 4", "4.01 all the time"),
        (
            CONNECTIONS,
            lambda at: 5 if at == 1177 else 1,
            False,
            "at most 4",
            "5 at its worst, 177 s into the fault",
        ),
        (POOL, 0.875, True, "below 90%", "87.5% all the time"),
        (POOL, 0.9, False, "below 90%", "90% all the time"),
        (POOL, math.nan, None, "below 90%", "not known: nothing was read"),
        # The breaker needs 25 s to open. The rate shows that for 30 s more.
        (CALLS, until(1055, 9.7, 0.3), True, OF_SIX, "0.3 a second all the time"),
        (CALLS, 9.7, False, OF_SIX, "9.7 a second all the time"),
    ],
)
def test_a_measure_while_the_fault_is_on(
    check: MeasureCheck,
    values: float | Callable[[float], float],
    holds: bool | None,
    limit: str,
    said: str,
) -> None:
    result = at_worst(check, read(values, BROKE, MENDED), read(6, *CLEAN))
    assert without_value(result) == CheckResult("check", holds, limit, said)


TOO_LITTLE = "not known: too little was read before the fault to say what is normal"


@pytest.mark.parametrize(
    ("clean", "holds", "said"),
    [
        (None, None, TOO_LITTLE),
        (read(math.nan, *CLEAN), None, TOO_LITTLE),
        # 10 of 12 minutes.
        (read(6, *CLEAN, between(0, 400)), None, TOO_LITTLE),
        # A variant's restart was just before, so the first rates are missing.
        (read(6, *CLEAN, between(0, 330)), True, "0.3 a second all the time"),
        (
            read(0, *CLEAN),
            None,
            "not known: it was 0 before the fault, and there is no share of that",
        ),
    ],
)
def test_what_was_before(clean: Readings | None, holds: bool | None, said: str) -> None:
    result = at_worst(CALLS, read(0.3, BROKE, MENDED), clean)
    assert (result.holds, result.measured) == (holds, said)


NONE_LOST = measure("orders-lost", equals=0)
READY = measure("seconds-until-ready", below="30s")


@pytest.mark.parametrize(
    ("check", "value", "holds", "limit", "said"),
    [
        (NONE_LOST, 0, True, "exactly 0", "0"),
        (NONE_LOST, 1, False, "exactly 0", "1"),
        (NONE_LOST, 12345, False, "exactly 0", "12,345"),
        (NONE_LOST, math.nan, None, "exactly 0", "not known: there is no number for it"),
        (READY, 23.42, True, "below 30s", "23.42 s"),
        (READY, 30, False, "below 30s", "30 s"),
    ],
)
def test_a_number_that_is_counted_once(
    check: MeasureCheck, value: float, holds: bool | None, limit: str, said: str
) -> None:
    assert without_value(counted(check, value)) == CheckResult("check", holds, limit, said)


BACKLOG = measure("orders-pending", back_within="3m")
TOO_SOON = "not known: it wasn't looked at for long enough. As far as was seen, "
UNREAD = "not known: readings are missing for orders-pending. As far as was seen, "


@pytest.mark.parametrize(
    ("values", "holds", "said"),
    [
        (read(3, MENDED, 1220), True, "at once"),
        (read(until(1280, 40, 3), MENDED, 1320), True, "after 102 s"),
        (read(until(1460, 40, 3), MENDED, 1500), False, "after 282 s"),
        # For a moment, it looks as if it was done.
        (
            read(lambda at: 3 if 1200 < at < 1225 or at > 1250 else 40, MENDED, 1290),
            True,
            "after 72 s",
        ),
        (read(40, MENDED, 1390), False, "not in the 210 s that were looked at"),
        # Nobody has waited long enough to say.
        (read(40, MENDED, 1389), None, f"{TOO_SOON}not in the 209 s that were looked at"),
        (read(3, MENDED, 1200), None, f"{TOO_SOON}not in the 20 s that were looked at"),
        # It may have been back in time, but nobody saw it.
        (
            read(until(1300, 40, 3), MENDED, 1500, between(1300, 1400)),
            None,
            f"{UNREAD}after 222 s",
        ),
        (
            read(3, MENDED, 1500, EVERYTHING),
            None,
            f"{UNREAD}not in the 320 s that were looked at",
        ),
        # This hole hides nothing that matters.
        (read(until(1300, 40, 3), MENDED, 1500, between(1200, 1250)), True, "after 122 s"),
    ],
)
def test_back_to_normal(values: Readings, holds: bool | None, said: str) -> None:
    result = back_within(BACKLOG, values, read(3, *CLEAN))
    words = "back within 180 s, to 3 or less"
    assert without_value(result) == CheckResult("check", holds, words, said)


def test_in_time_to_the_second() -> None:
    # The repair is at the moment of a reading, so there is one after exactly 180 s.
    def back_at(moment: float) -> CheckResult:
        return back_within(BACKLOG, read(until(moment, 40, 3), 1182, 1500), read(3, *CLEAN))

    assert (back_at(1362).holds, back_at(1362).measured) == (True, "after 180 s")
    assert (back_at(1367).holds, back_at(1367).measured) == (False, "after 185 s")
    # 180.2 s is too late, and "after 180 s" would look as if it weren't.
    values = read(until(1362, 40, 3), 1181.8, 1500)
    late = back_within(BACKLOG, values, read(3, *CLEAN))
    assert (late.holds, late.measured, late.value) == (False, "after 181 s", 180.2)


@pytest.mark.parametrize(
    ("clean", "normal"),
    [
        (read(3, *CLEAN), "3"),
        # Orders were stuck for 30 seconds. That isn't normal, or what stays would be, too.
        (read(lambda at: 91 if 500 < at < 530 else 3, *CLEAN), "3"),
        (read(lambda at: 91 if 500 < at < 535 else 3, *CLEAN), "91"),
        # The one order that is on its way was never there when somebody looked.
        (read(0, *CLEAN), "1"),
    ],
)
def test_what_is_normal(clean: Readings, normal: str) -> None:
    result = back_within(BACKLOG, read(1, MENDED, 1500), clean)
    assert (result.holds, result.limit) == (True, f"back within 180 s, to {normal} or less")


def test_back_to_what() -> None:
    result = back_within(BACKLOG, read(3, MENDED, 1500), read(1, *CLEAN, between(0, 700)))
    assert result == CheckResult("check", None, "back within 180 s", TOO_LITTLE)


# The baseline's traffic, and what each SLO allows, in percent.
BROWSE, VIEW = "browse-availability", "view-order-availability"
WITHIN_90 = RecoveredCheck.model_validate({"id": "recovery", "recovered": {"within": "90s"}})
FAULT = between(BROKE, MENDED)
type Read = dict[str, Readings]


def users(
    browse: Callable[[float], bool], view: Callable[[float], bool], until: float = 1500
) -> tuple[Read, Read]:
    """What Prometheus knows since the repair, when these moments were bad for browse and view."""
    both = {BROWSE: Users(32, 0.5, browse), VIEW: Users(2, 0.5, view)}
    return (
        {slo: u.burns(30, MENDED, until) for slo, u in both.items()},
        {slo: u.bad_answers(MENDED, until) for slo, u in both.items()},
    )


def never(at: float) -> bool:
    return False


def only(*moments: float) -> Callable[[float], bool]:
    return lambda at: at in moments


@pytest.mark.parametrize(
    ("browse", "view", "holds", "said"),
    [
        (never, never, True, "at once"),
        # One failed view-order among 60 in 30 s is a burn rate of 3.3, and still fine.
        (never, only(1190), True, "at once"),
        # Two are too many, until the first of them is over 30 s ago.
        (never, only(1190, 1192), True, f"after 42 s (the last: {VIEW})"),
        # The last bad answer stays in the 30 s, so this is the best that a fault can do
        # that hurts until its repair.
        (FAULT, never, True, f"after 32 s (the last: {BROWSE})"),
        (FAULT, FAULT, True, f"after 32 s (the last: {BROWSE}, {VIEW})"),
        # In the fault's last 30 s, nothing was bad any more.
        (between(BROKE, MENDED - 30), never, True, "at once"),
        # Requests that hang fail up to 20 s after the repair.
        (between(BROKE, MENDED + 20), never, True, f"after 52 s (the last: {BROWSE})"),
        (between(BROKE, MENDED + 57), never, True, f"after 87 s (the last: {BROWSE})"),
        (between(BROKE, MENDED + 62), never, False, f"after 92 s (the last: {BROWSE})"),
        (EVERYTHING, never, False, f"not in the 320 s that were looked at (the last: {BROWSE})"),
        # It was good for 20 s in between.
        (
            lambda at: at < MENDED or 1230 < at < 1235,
            never,
            True,
            f"after 87 s (the last: {BROWSE})",
        ),
    ],
)
def test_the_recovery(
    browse: Callable[[float], bool], view: Callable[[float], bool], holds: bool, said: str
) -> None:
    result = recovered(WITHIN_90, *users(browse, view))
    assert without_value(result) == CheckResult("recovery", holds, "within 90 s", said)


def test_a_recovery_that_is_too_late_whatever_nobody_saw() -> None:
    """With the gateway away nobody gets an answer, so there is no share of slow ones."""

    def late(until: float) -> CheckResult:
        burns, bad = users(between(BROKE, MENDED + until), never)
        nobody = [(at, burn if at > 1260 else math.nan) for at, burn in burns[VIEW].samples]
        return recovered(WITHIN_90, burns | {VIEW: Readings(nobody, MENDED, 1500)}, bad)

    assert late(until=20).holds is True
    result = late(until=110)
    assert (result.holds, result.value) == (False, 142)
    assert result.measured == f"after 142 s (the last: {BROWSE})"


def test_a_burn_rate_of_1_is_not_good() -> None:
    result = recovered(WITHIN_90, {BROWSE: read(1, MENDED, 1500)}, {BROWSE: read(5, MENDED, 1500)})
    assert result.holds is False


def test_the_recovery_is_known_after_30_good_seconds() -> None:
    def after(end: float) -> tuple[bool | None, float]:
        holds, _, seconds = recovery(90, *users(FAULT, never, until=end))
        return holds, seconds

    # Good from 1212 on.
    assert after(1240) == (None, math.inf)
    assert after(1242) == (True, 32)
    assert after(1500) == (True, 32)


def test_a_recovery_that_somebody_did_not_see() -> None:
    burns, bad = users(FAULT, never)
    seen = burns[VIEW].samples
    unseen = f"not known: readings are missing for {VIEW}. As far as was seen, "
    for samples, said in [
        ([], f"{unseen}not in the 320 s that were looked at (the last: {VIEW})"),
        # Nobody viewed an order, which says nothing about whether they could.
        (
            [(at, math.nan) for at, _ in seen],
            f"{unseen}not in the 320 s that were looked at (the last: {VIEW})",
        ),
        (
            [(at, burn) for at, burn in seen if not 1200 < at < 1290],
            f"{unseen}after 112 s (the last: {VIEW})",
        ),
    ]:
        gaps = burns | {VIEW: Readings(samples, MENDED, 1500)}
        assert recovered(WITHIN_90, gaps, bad) == CheckResult("recovery", None, "within 90 s", said)
    # A hole after the recovery hides nothing.
    gaps = burns | {VIEW: Readings([it for it in seen if it[0] < 1260], MENDED, 1500)}
    assert recovered(WITHIN_90, gaps, bad).holds is True
    assert recovered(WITHIN_90, {}, {}).measured == "not known: no SLO was looked at"


@pytest.mark.parametrize(
    ("bad", "holds"),
    # increase() makes 1.2 of one, and 2.4 of two.
    [(1.2, True), (2.4, False), (math.nan, None), (None, None)],
)
def test_a_burn_that_may_be_a_single_bad_answer(bad: float | None, holds: bool | None) -> None:
    counts = {} if bad is None else {VIEW: read(bad, MENDED, 1500)}
    assert recovered(WITHIN_90, {VIEW: read(3.3, MENDED, 1500)}, counts).holds is holds


@pytest.mark.parametrize(
    ("check", "limit"),
    [
        (BELOW_1, "below 1"),
        (POOL, "below 90%"),
        (CALLS, "below 10% of what it was before the fault"),
        (NONE_LOST, "exactly 0"),
        (BACKLOG, "back within 180 s"),
        (WITHIN_90, "within 90 s"),
    ],
)
def test_a_lab_that_does_not_answer(
    check: SloCheck | MeasureCheck | RecoveredCheck, limit: str
) -> None:
    result = unread(check, "Prometheus doesn't answer")
    assert result == CheckResult(check.id, None, limit, "not known: Prometheus doesn't answer")
