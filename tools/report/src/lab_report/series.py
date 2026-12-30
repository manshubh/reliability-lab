"""What is worth drawing of an experiment, and how much of the error budgets it used."""

import json
import math
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import pairwise
from typing import Any, Literal

from pydantic import TypeAdapter, ValidationError

from lab_gameday.checks import (
    HOLE_SECONDS,
    PEAK_WINDOW_SECONDS,
    READ_EVERY_SECONDS,
    SETTLED_SECONDS,
    SHOWS_AFTER_SECONDS,
)
from lab_gameday.measures import MEASURES
from lab_gameday.model import Check, ExpectedAlert, MeasureCheck, RecoveredCheck, SloCheck
from lab_gameday.outcome import CheckResult, is_number
from lab_load import recording
from lab_report.charts import Chart, Line, Mark, highest
from lab_report.promises import promise
from lab_report.readings import Counted, Side, can_be_read, moments, recorded
from lab_report.run import ReportError, Shown
from lab_report.words import number, since, span
from lab_slos.alerts import BURNS, allowed, rules
from lab_slos.counters import counters
from lab_slos.files import Freshness, Slo

# The error budgets are for a month of 30 days.
MONTH_MINUTES = 43_200

# In the place of what a check looked at, if its name seems to mean something else today.
OTHERWISE = "for which today's count gives another number"

# How much is drawn of the time before the break, to show what is normal. The clean
# minutes would fill most of a chart, and nothing happens in them.
_BEFORE_SECONDS = 60

_CHECK: TypeAdapter[SloCheck | MeasureCheck | RecoveredCheck] = TypeAdapter(Check)

# What a measure's values are. Of a count, the title says what is counted.
_UNITS = {"count": "", "per second": "a second", "share": "%", "seconds": "seconds"}


@dataclass(frozen=True)
class Spent:
    """What an experiment took from one SLO's error budget, from the break to the recovery.

    An order belongs to the moment at which it was placed. So the late ones are all in
    there, although it took 40 s until anybody knew that they were late.
    """

    slo: str
    minutes: float
    # False: nobody saw a recovery. Then these are the minutes up to the end of what was kept.
    recovered: bool
    # How many requests or orders were bad, out of how many, and who counted them: whoever saw
    # more of it, if the users and the gateway disagree. None: nobody knows.
    bad: int | None
    counted: int | None
    by: Literal["the users", "the gateway", "the database"] | None
    # The mean burn rate over all these minutes, and the share of a month's budget that it
    # took: burn x minutes / 43,200, where 0.01 is 1%. As if the traffic were always the same.
    burn: float | None
    share: float | None
    # The highest burn rate over 2 minutes, which is what a check of the SLO asks for, and when
    # those 2 minutes were over, in seconds after the break. It has no such moment if it was 0.
    peak_burn: float | None
    peak_at: float | None
    # True: the SLO's own check found another highest burn rate, and that one is in here. All
    # the rest goes by today's file, whose promise may not be the one of the run.
    disputed: bool


def charts(shown: Shown, slos: Mapping[str, Slo]) -> list[Chart]:
    """A chart for every check that has numbers over time. Those that failed come first.

    After them, what suffered without having a check: an SLO that burned, one whose alert
    should have rung, or one that the experiment was stopped for. There are no charts if
    nothing was broken, as all of them count from the break. Raise ReportError if the
    recording can't be read.
    """
    broke = shown.result.timeline.broke
    return [] if broke is None else [*_Story(shown, slos, broke).charts()]


def last_judged(chart: Chart) -> tuple[float, float] | None:
    """The last reading that was held against the limit: its time after the break, and its value.

    Of two lines, the worse one. A check that waits for something to come back to normal says
    only how long it waited, and this is how far it had come. The limit is `chart.limit[0]`.
    """
    start, end = chart.judged or chart.span
    known = [
        (at, value)
        for line in chart.lines
        for at, value in line.points
        if start <= at <= end and value is not None
    ]
    return max(known, default=None)


def looked_at(shown: Shown, slos: Mapping[str, Slo]) -> Mapping[str, str]:
    """What each check looked at, in words, but for one whose words may be wrong by now.

    A report is made with the SLOs and the measures as they are today, and a run keeps
    only their names. If the same recording gives another number today, one of them may
    have been changed, and today's words don't belong next to the number of then.
    """
    broke = shown.result.timeline.broke
    if broke is None:
        return shown.looked_at
    try:
        story = _Story(shown, slos, broke)
        differ = [check.id for check, chart in story.of_checks() if story.differs(check, chart)]
    except ReportError:
        return shown.looked_at
    return {**shown.looked_at, **dict.fromkeys(differ, OTHERWISE)}


def missing(shown: Shown, slos: Mapping[str, Slo]) -> list[str]:
    """What the recording should have and hasn't, and what can't be counted: in sentences.

    There are none if nobody can read it at all: charts() raises that one.
    """
    broke = shown.result.timeline.broke
    try:
        return [] if broke is None else [*_Story(shown, slos, broke).missing()]
    except ReportError:
        return []


def budget(shown: Shown, slos: Mapping[str, Slo]) -> list[Spent]:
    """What every SLO lost, by their names. It is there to be shown: no check judges it."""
    broke = shown.result.timeline.broke
    if broke is None:
        return []
    story = _Story(shown, slos, broke)
    return [story.spent(slos[name]) for name in sorted(slos)]


class _Story:
    """What happened when, in seconds after the break, and what was measured in the meantime."""

    def __init__(self, shown: Shown, slos: Mapping[str, Slo], broke: datetime) -> None:
        self._result, self._slos = shown.result, slos
        self._folder = shown.folder.name
        self._broke = broke.timestamp()
        self._kept = recorded(shown.folder / recording.FILE)
        self._last = self._kept.last - self._broke
        if self._last <= 0:
            raise ReportError(f"{recording.FILE} ends before anything was broken.")
        if self._kept.first > self._broke:
            raise ReportError(f"{recording.FILE} begins only after everything was broken.")
        self._counted = Counted(self._kept, slos.values())

        timeline = shown.result.timeline
        # Nothing can be repaired before it is broken. Then nobody knows when it was.
        self._mended, self._recovered = (
            at if at is not None and at > 0 else None
            for at in map(self._after, (timeline.repaired, timeline.recovered))
        )
        self._rang = [
            (ring.alert, self._after(ring.reached) or 0, self._after(ring.ended))
            for ring in timeline.alerts or []
        ]
        self._alerts = {
            rule["alert"]: (slo.name, rule["labels"]["burn"])
            for slo in slos.values()
            for rule in rules(slo)
            if "alert" in rule
        }
        self._results = {result.id: result for result in shown.result.checks}
        self._journal = _journal(shown)
        # By their ids, as a damaged journal can have one of them twice.
        self._checks = [
            *{check.id: check for check in self._planned() if check.id in self._results}.values()
        ]
        # An alert that never ended is drawn for as long as anybody looked.
        ends = [self._last] if any(ended is None for _, _, ended in self._rang) else []
        until = max(*ends, self._went_on_until() + SETTLED_SECONDS, SETTLED_SECONDS)
        self._span = (max(-_BEFORE_SECONDS, self._kept.first - self._broke), min(self._last, until))

    def charts(self) -> Iterator[Chart]:
        yield from (chart for _, chart in self.of_checks())
        yield from self._of_the_rest()

    def of_checks(self) -> Iterator[tuple[SloCheck | MeasureCheck, Chart]]:
        order = (False, None, True)
        # Those that are alike stay in the order of the experiment's file.
        for check in sorted(self._checks, key=lambda c: order.index(self._results[c.id].holds)):
            result = self._results[check.id]
            match check:
                case SloCheck() if check.slo in self._slos:
                    chart = self._of_slo_check(check)
                case MeasureCheck() if can_be_read(MEASURES.get(check.measure)):
                    chart = self._of_measure(check, result)
                case _:
                    continue
            yield check, replace(chart, note=self._note(check, chart))

    def _note(self, check: SloCheck | MeasureCheck, chart: Chart) -> str:
        """What somebody has to know who sees another number in the chart than in the check."""
        found, peak = self._found(check), highest(chart)
        if found is None or _same(found, peak):
            return ""
        if holes := self._holes(check, chart):
            return f"Readings are missing {_when(holes)}. The check found {number(found)}."
        again = f"it is {number(peak[1])} at most" if peak else "nobody knows it"
        return (
            f"Counted again from the recording, {again}, and the check found {number(found)}. "
            "Either it is counted in another way today, or a part of the recording is missing."
        )

    def differs(self, check: SloCheck | MeasureCheck, chart: Chart) -> bool:
        """Whether today's count gives another number, although nothing seems to be missing."""
        return bool(chart.note) and not self._holes(check, chart)

    def _found(self, check: SloCheck | MeasureCheck) -> float | None:
        """The highest value, by the check itself. One with back_within has found a time."""
        value = self._results[check.id].value
        timed = isinstance(check, MeasureCheck) and check.back_within
        return value if is_number(value) and not timed else None

    def _holes(self, check: SloCheck | MeasureCheck, chart: Chart) -> list[tuple[float, float]]:
        """Where nothing was read of what the check looked at."""
        if chart.judged is None:
            return []
        if isinstance(check, SloCheck):
            return self._unread(self._slos[check.slo], PEAK_WINDOW_SECONDS, chart.judged)
        start, end = (self._broke + at for at in chart.judged)
        read = [at - self._broke for at, _ in self._counted.measure(check.measure, start, end)]
        return _holes(read, chart.judged)

    def _unread(
        self, slo: Slo, window: float, stretch: tuple[float, float]
    ) -> list[tuple[float, float]]:
        return _holes([at for at, sides in self._sides(slo, window, stretch) if sides], stretch)

    def missing(self) -> Iterator[str]:
        until = self._went_on_until()
        if until - self._last > HOLE_SECONDS:
            yield (
                f"The recording ends at {since(self._last)}, counted from the break, and the "
                f"experiment went on until {since(until)} at least."
            )
        unread: dict[str, list[str]] = {}
        for name, slo in sorted(self._slos.items()):
            # An order is judged some time after it was placed.
            end = min(until, self._last - self._counted.slos()[name])
            if end > 0 and (holes := self._unread(slo, SETTLED_SECONDS, (0, end))):
                unread.setdefault(_when(holes), []).append(name)
        for check, chart in self.of_checks():
            holds = self._results[check.id].holds
            # A check that couldn't read them itself says so in its result.
            noticed = isinstance(check, MeasureCheck) and (holds or chart.note)
            if noticed and (holes := self._holes(check, chart)):
                unread.setdefault(_when(holes), []).append(check.id)
        for when, names in unread.items():
            yield f"Nothing was read {when} for {', '.join(names)}."
        gateway = [counters(slo).all for slo in self._slos.values() if len(_who(slo)) > 1]
        if not any(True for selector in gateway for _ in self._kept.matching(selector)):
            yield "The recording has nothing of what the gateway counted, only the users' side."
        for asked in self._checks:
            match asked:
                case SloCheck(slo=gone) if gone not in self._slos:
                    what = f"There is no SLO called {gone} any more"
                case MeasureCheck(measure=gone) if gone not in MEASURES:
                    what = f"Nothing that is measured is called {gone} any more"
                case _:
                    continue
            yield f"{what}. So {asked.id} has no chart, and only its result says what it found."

    def _of_the_rest(self) -> Iterator[Chart]:
        """The SLOs that suffered, and of which no check shows it."""
        missed, stopped = self._missed_alerts(), self._stopped()
        # Without a recovery, somebody will ask which SLO it was that didn't recover.
        settled = self._mended is None or self._recovered is not None
        have_one = {check.slo for check in self._checks if isinstance(check, SloCheck) and settled}
        for name in sorted(self._slos):
            slo = self._slos[name]
            id, title = f"{self._folder}-slo-{name}", f"{name}: {promise(slo)}"
            if name in stopped:
                window, limit = stopped[name]
                judged = _stretch(window, self._mending())
                label = (limit, f"at {number(limit)}, it is stopped")
                yield self._of_slo(id, title, slo, window, label, judged)
            elif name in missed:
                rate = missed[name]
                label = (rate, f"above {number(rate)}, it should ring")
                yield self._of_slo(id, title, slo, PEAK_WINDOW_SECONDS, label, None)
            elif name not in have_one and self._burned(slo):
                # The recovery goes by the same: 30 s, and a burn rate of 1.
                yield self._of_slo(id, title, slo, SETTLED_SECONDS, (1, "allowed: 1"), None)

    def spent(self, slo: Slo) -> Spent:
        # Without a recovery, up to the last moment about which there can be an answer.
        until = self._last - self._counted.slos()[slo.name]
        if self._recovered is not None:
            until = self._recovered
        minutes = max(until, 0) / 60
        bad = counted = by = burn = share = None
        if sides := self._counts(slo, until):
            worse = max(range(len(sides)), key=lambda n: _share(sides[n]))
            if round(sides[worse][1]):
                bad, counted = map(round, sides[worse])
                by = _who(slo)[worse]
                burn = bad / counted / float(allowed(slo))
                share = burn * minutes / MONTH_MINUTES
        again, found = self._peak(slo, until), self._result.numbers.peak_burn.get(slo.name)
        disputed = found is not None and again is not None and not _same(found, again)
        return Spent(
            slo=slo.name,
            minutes=minutes,
            recovered=self._recovered is not None,
            bad=bad,
            counted=counted,
            by=by,
            burn=burn,
            share=share,
            peak_burn=again[1] if again and found is None else found,
            # It has no moment if it was 0 all the time.
            peak_at=again[0] if again and again[1] and not disputed else None,
            disputed=disputed,
        )

    def _counts(self, slo: Slo, until: float) -> list[Side]:
        """What each side counted from the break up to then. Nothing, if nobody knows.

        A hole in the middle takes nothing away, as these are counters: what was counted in
        it is in the next reading. But there has to be one at each end.
        """
        every = READ_EVERY_SECONDS
        first = math.floor(self._broke / every) * every
        last = math.ceil((self._broke + until) / every) * every
        # If just the reading at the end is missing, the next one has to do.
        for end in (last, last + every, last + 2 * every):
            for _, sides in self._counted.sides(slo.name, end - first, end, end):
                if sides:
                    return sides
        return []

    def _peak(self, slo: Slo, until: float) -> tuple[float, float] | None:
        """The highest burn rate over 2 minutes, if nothing hides a higher one, and its moment."""
        stretch = self._peaks_in() or (0, until + SHOWS_AFTER_SECONDS)
        if self._unread(slo, PEAK_WINDOW_SECONDS, stretch):
            return None
        burns = self._burns(slo, PEAK_WINDOW_SECONDS, stretch)
        return max(burns, key=lambda reading: reading[1], default=None)

    def _of_slo_check(self, check: SloCheck) -> Chart:
        slo = self._slos[check.slo]
        title = f"{check.id}: {promise(slo)}"
        limit = (check.burn_below, f"below {number(check.burn_below)}")
        id = f"{self._folder}-{check.id}"
        return self._of_slo(id, title, slo, PEAK_WINDOW_SECONDS, limit, self._peaks_in())

    def _of_slo(
        self,
        id: str,
        title: str,
        slo: Slo,
        window: float,
        limit: tuple[float, str],
        judged: tuple[float, float] | None,
    ) -> Chart:
        """An SLO's burn rate, with the alerts that are about it, or about no SLO at all."""
        budget = float(allowed(slo))
        names = _who(slo)
        points: list[list[tuple[float, float | None]]] = [[] for _ in names]
        for at, sides in self._sides(slo, window, self._span):
            for n, line in enumerate(points):
                line.append((at, _burn(sides[n], budget) if n < len(sides) else None))
        unit = f"burn rate of {slo.name} over {span(window)}"
        if isinstance(slo.indicator, Freshness):
            unit += ", by the time the orders were placed"
        marks = []
        for alert, reached, _ in self._rang:
            of, burn = self._alerts.get(alert, (slo.name, ""))
            if of == slo.name:
                marks.append(Mark(f"{burn} alert" if burn else f"{alert} alert", reached))
        lines = [
            Line(name.removeprefix("the "), line)
            for name, line in zip(names, points, strict=True)
            # The gateway's, if it was never read. The first one stays, and shows its holes.
            if name == names[0] or any(value is not None for _, value in line)
        ]
        return self._chart(id, title, unit, lines, limit, judged, marks)

    def _of_measure(self, check: MeasureCheck, result: CheckResult) -> Chart:
        what = MEASURES[check.measure]
        times = 100 if what.unit == "share" else 1
        start, end = (self._broke + at for at in self._span)
        read = dict(self._counted.measure(check.measure, start, end))
        points = [
            (at - self._broke, read[at] * times if at in read else None)
            for at in moments(start, end)
        ]
        marks = []
        if check.back_within and self._mended is not None:
            back = self._back_after(check)
            marks = [Mark("back to normal", self._mended + back)] if back < math.inf else []
            # The 30 s that were found to be good, or the first ones after the time is up.
            begins = self._mended + min(back, check.back_within)
            judged = _stretch(begins, begins + SETTLED_SECONDS)
        else:
            judged = _stretch((check.start or 0) + what.looks_back, self._mending())
        title = f"{check.id}: {what.description}"
        lines, limit = [Line(check.measure, points)], _limit(check, result, times)
        id, unit = f"{self._folder}-{check.id}", _UNITS[what.unit]
        if what.looks_back:
            # Or a burst looks lower and longer than it was, and nobody knows why.
            unit += f", on average over the {span(what.looks_back)} before"
        return self._chart(id, title, unit, lines, limit, judged, marks)

    def _chart(
        self,
        id: str,
        title: str,
        unit: str,
        lines: Sequence[Line],
        limit: tuple[float, str] | None,
        judged: tuple[float, float] | None,
        marks: Sequence[Mark],
    ) -> Chart:
        happened = {
            "broken": 0.0,
            "fault seen": self._after(self._result.timeline.took_effect),
            "repaired": self._mended,
            "users recovered": self._recovered,
        }
        every = [*(Mark(label, at) for label, at in happened.items() if at is not None), *marks]
        return Chart(
            id=id,
            title=title,
            unit=unit,
            lines=lines,
            limit=limit,
            fault=None if self._mended is None else (0, self._mended),
            marks=sorted(every, key=lambda mark: mark.at),
            span=self._span,
            judged=judged,
        )

    def _after(self, at: datetime | None) -> float | None:
        return None if at is None else at.timestamp() - self._broke

    def _went_on_until(self) -> float:
        """The last moment that a check or an alert is about, as far as is known."""
        mended = self._mended or 0
        ends = [mended, *(ended for _, _, ended in self._rang if ended is not None)]
        if self._recovered is not None:
            ends.append(self._recovered + SETTLED_SECONDS)
        for check in self._checks:
            if isinstance(check, MeasureCheck) and check.back_within:
                back = min(self._back_after(check), check.back_within)
                ends.append(mended + back + SETTLED_SECONDS)
        return max(ends)

    def _back_after(self, check: MeasureCheck) -> float:
        """How long after the repair it was back to normal. Endless, if nobody saw that."""
        value = self._results[check.id].value
        return value if is_number(value) and value is not None else math.inf

    def _peaks_in(self) -> tuple[float, float] | None:
        """Where a check looks for the highest burn rate: see `_judge` in lab_gameday.steps."""
        first = PEAK_WINDOW_SECONDS - READ_EVERY_SECONDS
        return None if self._mended is None else _stretch(first, self._mended + SHOWS_AFTER_SECONDS)

    def _sides(
        self, slo: Slo, window: float, stretch: tuple[float, float]
    ) -> Iterator[tuple[float, list[Side]]]:
        start, end = (self._broke + at for at in stretch)
        for at, sides in self._counted.sides(slo.name, window, start, end):
            yield at - self._broke, sides

    def _burns(
        self, slo: Slo, window: float, stretch: tuple[float, float]
    ) -> Iterator[tuple[float, float]]:
        """The worse side's burn rate, wherever one is known, as the checks see it."""
        budget = float(allowed(slo))
        for at, sides in self._sides(slo, window, stretch):
            if known := [burn for side in sides if (burn := _burn(side, budget)) is not None]:
                yield at, max(known)

    def _burned(self, slo: Slo) -> bool:
        """Whether its users weren't served as usual: see `recovery` in lab_gameday.checks."""
        burns = dict(self._burns(slo, SETTLED_SECONDS, (0, self._span[1])))
        return any(
            burns.get(at, 0) >= 1 and max(bad for bad, _ in sides) >= 2
            for at, sides in self._sides(slo, SETTLED_SECONDS, (0, self._span[1]))
        )

    def _missed_alerts(self) -> dict[str, float]:
        """The SLOs whose alert didn't ring in time, and the burn rate above which it should."""
        fired = self._results.get("alerts-fired")
        if fired is None or fired.holds is not False:
            return {}
        took = self._result.numbers.seconds_to_alert or {}
        rates = {burn.name: float(burn.rate) for burn in BURNS}
        missed: dict[str, float] = {}
        for expected in self._expected():
            seconds = took.get(expected.alert)
            late = seconds is None or seconds > expected.within
            if late and not expected.optional and expected.alert in self._alerts:
                slo, burn = self._alerts[expected.alert]
                missed[slo] = min(rates[burn], missed.get(slo, math.inf))
        return missed

    # What the journal has is read with suspicion: a run that was stopped is the one that
    # people want to read about, and what is damaged is just not there.

    def _arguments(self) -> Iterator[Any]:
        """What each step was told."""
        try:
            told = [step["provider"]["arguments"] for step in self._journal["experiment"]["method"]]
        except LookupError, TypeError:
            return
        yield from (arguments for arguments in told if isinstance(arguments, dict))

    def _planned(self) -> Iterator[SloCheck | MeasureCheck | RecoveredCheck]:
        """The checks of the experiment's own file, as it was then."""
        for arguments in self._arguments():
            try:
                yield _CHECK.validate_python(arguments["check"])
            except LookupError, TypeError, ValidationError:
                # Another step, or a check that every experiment has.
                continue

    def _expected(self) -> list[ExpectedAlert]:
        for arguments in self._arguments():
            if arguments.get("check") == "alerts-fired":
                try:
                    return [ExpectedAlert.model_validate(alert) for alert in arguments["expected"]]
                except LookupError, TypeError, ValidationError:
                    break
        return []

    def _stopped(self) -> dict[str, tuple[float, float]]:
        """The SLO that the experiment was stopped for: over how long, and what was too much."""
        try:
            said = str(self._journal["safeguards"]["run"]["output"]["said"])
            [aborts] = self._journal["experiment"]["controls"]
            asked = [
                probe["provider"]["arguments"]
                for probe in aborts["provider"]["arguments"]["probes"]
            ]
            return {
                each["slo"]: (each["lasting"], each["burn_above"])
                for each in asked
                if said.startswith(f"{each['slo']} burned at ")
                and all(is_number(each[key]) and each[key] > 0 for key in ("lasting", "burn_above"))
            }
        except LookupError, TypeError, ValueError:
            return {}

    def _mending(self) -> float:
        """When the repair began. The checks look no further, as the fault may be gone by then."""
        mended = self._last if self._mended is None else self._mended
        try:
            [began] = [
                step["start"]
                for step in self._journal["run"]
                if step["activity"]["kind"] == "repair" and "start" in step
            ]
            moment = datetime.fromisoformat(began)
        except LookupError, TypeError, ValueError:
            return mended
        # Without a zone, it would be another moment on every machine.
        at = 0 if moment.tzinfo is None else self._after(moment) or 0
        return at if 0 < at < mended else mended


def _journal(shown: Shown) -> Any:
    try:
        return json.loads((shown.folder / "journal.json").read_bytes())
    except OSError, ValueError:
        return None


def _who(slo: Slo) -> tuple[Literal["the users", "the gateway", "the database"], ...]:
    """Who counts for an SLO, in the order in which the counts come."""
    if isinstance(slo.indicator, Freshness):
        return ("the database",)
    return ("the users", "the gateway")


def _burn(side: Side, budget: float) -> float | None:
    """None if nobody asked for anything: that is no burn rate of 0."""
    bad, every = side
    return bad / every / budget if every else None


def _share(side: Side) -> float:
    """To find the worse side: one that nobody asked for anything can't be it."""
    bad, every = side
    return bad / every if every else -1


def _stretch(start: float, end: float) -> tuple[float, float] | None:
    return (start, end) if start < end else None


def _same(found: float, again: tuple[float, float] | None) -> bool:
    """Whether a check and today's count have found the same highest value."""
    return again is not None and math.isclose(found, again[1], abs_tol=1e-6)


def _holes(read: Sequence[float], stretch: tuple[float, float]) -> list[tuple[float, float]]:
    """Where readings are missing: the checks can do without one, but not without two in a row."""
    start, end = stretch
    every = READ_EVERY_SECONDS
    around = [start - every, *(at for at in read if start <= at <= end), end + every]
    return [
        (max(at, start), min(then, end))
        for at, then in pairwise(around)
        if then - at > HOLE_SECONDS
    ]


def _when(holes: Sequence[tuple[float, float]]) -> str:
    """When that was. Many holes, as when it was read too seldom, are one long story."""
    if len(holes) > 3:
        return f"{len(holes)} times between {since(holes[0][0])} and {since(holes[-1][1])}"
    return " and ".join(f"from {since(start)} to {since(end)}" for start, end in holes)


def _limit(check: MeasureCheck, result: CheckResult, times: float) -> tuple[float, str] | None:
    """What the values were held against, which may depend on what was normal before the fault.

    That number is only in the words of the check's result, and is taken from there:
    worked out once more, it might come out differently.
    """
    normal = re.search(r"\b(?:of|to) ([\d.,]*\d)", result.limit)
    try:
        before = float(normal[1].replace(",", "")) if normal else None
    except ValueError:
        before = None
    if check.back_within:
        return None if before is None else (before, f"{number(before)} or less")
    if check.limit is None or (check.of and before is None):
        return None
    value = check.limit.value * (before if check.of and before is not None else times)
    written = f"{number(value)}{'%' if times == 100 else ''}"
    return value, f"{'below' if check.below else 'at most'} {written}"
