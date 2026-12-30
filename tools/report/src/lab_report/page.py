"""The page of a game day. It opens from the disk and asks nobody for anything.

Here, what a run knows is put into words. The template (templates/report.html.j2) says
where they go, and the charts come as they are from charts.py.

The same run always gives the same bytes: nothing here asks for the time, and nothing
goes through a set.
"""

import math
import re
import sys
import traceback
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from markupsafe import Markup

from lab_gameday.checks import SETTLED_SECONDS
from lab_gameday.model import Crash
from lab_gameday.results import Result
from lab_gameday.translate import CLEAN_MINUTES, only_a_try
from lab_gameday.verdict import Word
from lab_load import recording
from lab_report import promises, series, told, words
from lab_report.charts import Chart, svg
from lab_report.readings import recorded
from lab_report.run import Refused, ReportError, Run, Shown, cut_short, kills, lasting
from lab_report.series import Spent
from lab_report.told import Told, listed, upper
from lab_slos.alerts import BURNS
from lab_slos.files import Slo

FILE = "report.html"

_HERE = Path(__file__).parent

# What each verdict is called on the page, and what it means to somebody who sees one for
# the first time.
_VERDICTS: Mapping[Word, tuple[str, str]] = {
    "pass": ("Passed", "The shop did what we expected."),
    "fail": ("Failed", "The shop didn't do what we expected."),
    "xfail": ("Failed, as expected", "We expected it to fail, and it did."),
    "xpass": ("Passed, unexpectedly", "We expected it to fail, and every check held."),
    "skipped": ("Skipped", "Nothing was broken, because the lab wasn't clean to begin with."),
    "error": (
        "No verdict",
        "Something went wrong with the experiment itself. So it says nothing "
        "about how the shop copes.",
    ),
}


_BURNS = {burn.name: burn for burn in BURNS}

# What a verdict becomes if the files contradict each other.
_DOUBTED = "contradiction"

# Longer than this is no run, but a wrong time.
_DAY_SECONDS = 86_400

# What no page can show, or what turns the words after it around: control characters, halves
# of letters, and marks for the direction of a text.
_ODD = re.compile(
    "[\\x00-\\x08\\x0b-\\x1f\\x7f-\\x9f\\u202a-\\u202e\\u2066-\\u2069\\ud800-\\udfff]"
)


@dataclass(frozen=True)
class _Row:
    """One check, and the id of its chart, if it has one."""

    told: Told
    chart: str | None


@dataclass(frozen=True)
class _Fact:
    """One of the few numbers that a reader remembers."""

    label: str
    value: str
    about: str


@dataclass(frozen=True)
class _Event:
    since: str
    clock: str
    said: str
    # What it is about: the fault, the users or an alert.
    kind: str


@dataclass(frozen=True)
class _Card:
    """One experiment, in words."""

    anchor: str
    name: str
    # One of the six words, or _DOUBTED.
    verdict: str
    # By its own word, however much that is worth. Then a postmortem is begun.
    failed: bool
    badge: str
    meaning: str
    # How many checks held, or why there is a verdict all the same.
    gist: str
    # Who felt it.
    felt: str
    # What each check that failed looked at, found and allows.
    points: Sequence[str]
    # All of that in short, for a list of several experiments.
    brief: str
    broke: str
    without: str | None
    hypothesis: str | None
    contradictions: Sequence[str]
    flags: Sequence[str]
    missing: Sequence[str]
    facts: Sequence[_Fact]
    # Those that didn't hold or have no answer, and those that held.
    broken: Sequence[_Row]
    held: Sequence[_Row]
    events: Sequence[_Event]
    # What isn't in the timeline, and why.
    unseen: Sequence[str]
    # The charts of what held can wait. All others are there at once.
    figures: Sequence[Markup]
    folded: Sequence[Markup]
    # The promises whose budget was used, or may have been, and the names of the others.
    spent: Sequence[Mapping[str, str]]
    unspent: Sequence[str]
    # The least memory that the machine had left, in bytes. None: nobody knows.
    spare: float | None
    draft: str | None


@dataclass(frozen=True)
class Page:
    html: str
    # What it can't tell, or what can't be true: a sentence for each.
    missing: Sequence[str]


def make(run: Run, drafts: Mapping[str, str]) -> Page:
    """The whole page. `drafts` are the names of the postmortems' files, by their folders."""
    results = run.results
    cards, refused = [], [*run.refused]
    for shown in run.shown:
        try:
            cards.append(_card(run, shown, drafts.get(shown.folder.name)))
        except Exception as error:
            # Something that nobody thought of. The others are worth telling all the same.
            refused.append(Refused(shown.folder.name, _untold("It", error)))
    missing = [*run.missing, *(f"{each.name}: {each.why}" for each in refused)]
    for card in cards:
        missing += [f"{card.name}: {what}" for what in (*card.contradictions, *card.missing)]
    headline, lead, only = _headline(run, cards, len(refused))
    environment = Environment(
        loader=FileSystemLoader(_HERE / "templates"),
        # Not select_autoescape(): that goes by the ending, and .j2 isn't one that it knows.
        autoescape=True,
        # A name that is wrong in the template raises. By default, it would be an empty space.
        undefined=StrictUndefined,
        finalize=_printable,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    style = "".join((_HERE / name).read_text(encoding="utf-8") for name in _STYLES)
    facts = results.run or {}
    html = environment.get_template("report.html.j2").render(
        style=Markup(style),
        name=run.folder.name,
        is_a_try=any(_is_a_try(shown) for shown in run.shown),
        headline=headline,
        lead=lead,
        only=only,
        when=_when(run),
        commit=str(facts.get("commit") or "")[:12],
        dirty=facts.get("dirty"),
        url=_link(facts.get("url")),
        cards=cards,
        refused=refused,
        without_result=results.without_result,
        limits=[*_limits(run), *_otherwise(cards), *missing],
        # Without results.json, there may have been some.
        failures=results.failures if run.whole else None,
        complete=not missing,
        odd=list(_odd(run)),
        silent=results.alerts_never_rung,
        spare=_spare_memory(cards, len(refused)),
        example=_example(run, cards),
        burns=_BURNS,
        # Only then does the page talk about the alert sink.
        has_no_alerts=any(shown.result.timeline.alerts is None for shown in run.shown),
    )
    return Page(html, missing)


def _headline(
    run: Run, cards: Sequence[_Card], refused: int
) -> tuple[str, str | None, _Card | None]:
    """What came out, a sentence more, and the only experiment, if there is just one.

    That one is told at the top. Several are in a list there, a line for each.
    """
    total = len(cards) + refused + len(run.results.without_result)
    passed = sum(card.verdict == "pass" for card in cards)
    if not run.whole:
        # Never "2 of 2 passed": there may have been four.
        said = f"{passed} of the {total} that are known passed"
        if total == 1:
            said = "Only one is known" + (", and it passed" if passed else "")
        return (
            "This run didn't come to its end, or its results are lost",
            f"Nobody knows how many experiments were planned. {said}.",
            None,
        )
    if not total:
        return "This run has no experiments", None, None
    if total == 1 and cards:
        # Not "1 of 1".
        [card] = cards
        return f"{card.name}: {card.badge[:1].lower()}{card.badge[1:]}", None, card
    return f"{passed} of {total} experiments passed", None, None


def _example(run: Run, cards: Sequence[_Card]) -> Mapping[str, str]:
    """A promise that this page is about, to say what an error budget is."""
    named = [spent["slo"] for card in cards for spent in card.spent]
    slo = run.slos[named[0] if named else min(run.slos)]
    return {
        "name": slo.name,
        "says": f"{slo.target_percent:g}% of all {promises.asked(slo)} {promises.kept(slo)}",
        "rest": told.budget(slo),
    }


def _when(run: Run) -> str:
    if run.began is None or run.ended is None:
        return "Nobody knows when it ran"
    try:
        said = f"{words.day(run.began)}, {words.clock(run.began)} to {words.clock(run.ended)} UTC"
    except OverflowError:
        # The first or the last year that there is, in another zone.
        return "Nobody knows when it ran"
    took = (run.ended - run.began).total_seconds()
    return f"{said} ({words.span(took)})" if 0 <= took <= _DAY_SECONDS else said


def _untold(what: str, error: Exception) -> str:
    """Say that this is missing, and leave the rest for whoever can mend it."""
    traceback.print_exception(error, file=sys.stderr)
    return f"{what} can't be told: {type(error).__name__}."


def _printable(value: Any) -> Any:
    """What every text goes through on its way to the page, and also what charts.py has drawn."""
    if not isinstance(value, str):
        return value
    shown = _ODD.sub("\N{REPLACEMENT CHARACTER}", value)
    return Markup(shown) if isinstance(value, Markup) else shown


_STYLES = ("page.css", "charts.css")


def _link(url: object) -> str | None:
    """It is about to be a link, so it must be nothing that runs when it is clicked."""
    return url if isinstance(url, str) and url.startswith("https://") else None


# What limits these numbers


def _limits(run: Run) -> Iterator[str]:
    """What a careful reader would ask about first."""
    results = run.results
    yield (
        "It is one run in one lab. Another one would give somewhat different numbers, and nobody "
        "can tell from this page by how much."
    )
    yield _machine(results.machine or {})
    tries = [shown for shown in run.shown if _is_a_try(shown)]
    if tries:
        minutes = sorted({f"{shown.result.quiet_minutes:g}" for shown in tries}, key=float)
        whose = _names(tries)
        if len(tries) == len(run.shown):
            whose = "each fault" if len(tries) > 1 else "the fault"
        yield (
            f"It is a quick try, which proves nothing. Before {whose}, only {' or '.join(minutes)} "
            f"min had to be clean, not {CLEAN_MINUTES}. So an alert may have rung for what came "
            "before the fault, or too early."
        )
    unknown = [shown for shown in run.shown if _quiet(shown) is None]
    if unknown:
        yield f"Nobody knows how many minutes were clean before {_names(unknown)}."
    if results.run is None:
        yield "Nobody noted which commit ran."
    elif results.run.get("dirty"):
        yield "It ran with changes that weren't committed. So the commit doesn't tell all of it."


def _otherwise(cards: Sequence[_Card]) -> Iterator[str]:
    """The checks whose words today would be wrong next to the numbers of the run."""
    for card in cards:
        for row in (*card.broken, *card.held):
            if row.told.again:
                yield (
                    f"{card.name}, {row.told.what}: {row.told.again} Either it is counted in "
                    "another way today, or a part of the recording is missing. The verdict is the "
                    "run's own, and the chart shows today's count."
                )


def _machine(on: Mapping[str, Any]) -> str:
    if not on:
        return "Nobody noted which machine it ran on. A slow one makes everything slower."
    name = on.get("cpu_model") or on.get("architecture") or "an unknown processor"
    said = f"Everything ran on one machine: {name}"
    if on.get("cloud"):
        said += f" ({on['cloud']})"
    cpus, size = on.get("cpus"), on.get("memory_bytes")
    share = [f"{cpus} CPUs"] if isinstance(cpus, int) and cpus > 0 else []
    if isinstance(size, int) and size > 0:
        share.append(f"{words.gib(size)} of memory")
    if share:
        said += f", where Docker has {' and '.join(share)}"
    systems = [str(on[key]) for key in ("os", "docker_os") if on.get(key)]
    # On Linux, both are the same.
    said += f", with {' and '.join(dict.fromkeys(systems))}" if systems else ""
    return (
        f"{said}. The users are a program on the same machine, which asks at the same pace all "
        "the time. No real network lies between them and the lab. Payments are a program, too, "
        "and no money moves."
    )


def _title(shown: Shown) -> str:
    """With its variant, as the experiment itself may be in the same run."""
    variant = shown.result.variant
    return f"{shown.name}, {variant}" if variant else shown.name


def _quiet(shown: Shown) -> float | None:
    """How many minutes were clean. None: nobody knows, or its numbers contradict each other."""
    return None if shown.contradictions else shown.result.quiet_minutes


def _is_a_try(shown: Shown) -> bool:
    quiet = _quiet(shown)
    return quiet is not None and quiet < CLEAN_MINUTES


def _names(shown: Sequence[Shown]) -> str:
    return listed([_title(each) for each in shown])


def _spare_memory(cards: Sequence[_Card], refused: int) -> str:
    """What a lab on one machine runs out of first."""
    known = [card.spare for card in cards if card.spare is not None]
    if not known:
        return "Nobody knows how much memory the machine had to spare."
    least = f"the machine had {words.gib(min(known))} of memory to spare, or more"
    unknown = [card.name for card in cards if card.spare is None]
    if refused or unknown:
        whose = listed(unknown) if unknown else "the experiments that can't be shown"
        return f"As far as it was read, {least}. Nobody knows it for {whose}."
    return f"At every reading, {least}."


def _odd(run: Run) -> Iterator[tuple[str, str]]:
    """The flags, without the one that says that it was a try: that is told already."""
    for shown in run.shown:
        for flag in _flags(shown):
            yield _title(shown), flag


def _flags(shown: Shown) -> list[str]:
    if not _is_a_try(shown):
        return list(shown.result.flags)
    told = only_a_try(f"{shown.result.quiet_minutes:g}")
    return [flag for flag in shown.result.flags if flag != told]


# One experiment


@dataclass(frozen=True)
class _Measured:
    """What the recording tells. Everything in here can be missing, and the rest be told."""

    looked_at: Mapping[str, str]
    # By their ids, in their order: the charts, and what they look like.
    charts: Mapping[str, Chart] = field(default_factory=dict)
    figures: Mapping[str, Markup] = field(default_factory=dict)
    spent: Sequence[Spent] = ()
    spare: float | None = None
    missing: Sequence[str] = ()


def _measured(run: Run, shown: Shown) -> _Measured:
    try:
        drawn = series.charts(shown, run.slos)
        spare = _least_memory(shown)
        missing = [*series.missing(shown, run.slos)]
        if spare is None:
            missing.append("The recording says nothing about the machine's memory.")
        return _Measured(
            looked_at=series.looked_at(shown, run.slos),
            charts={chart.id: chart for chart in drawn},
            figures={chart.id: svg(chart) for chart in drawn},
            spent=series.budget(shown, run.slos),
            spare=spare,
            missing=missing,
        )
    except ReportError as error:
        said = f"{error} So there are no charts, and nobody knows what budget was used."
    except Exception as error:
        said = _untold("What was measured", error)
    return _Measured(looked_at=shown.looked_at, missing=[said])


def _least_memory(shown: Shown) -> float | None:
    kept = recorded(shown.folder / recording.FILE)
    # Each node says what the one machine has that all of them run on.
    every = [
        value
        for _, samples in kept.matching("node_memory_MemAvailable_bytes")
        for _, value in samples
        if math.isfinite(value)
    ]
    return min(every, default=None)


def _card(run: Run, shown: Shown, draft: str | None) -> _Card:
    result, measured = shown.result, _measured(run, shown)
    shown = replace(shown, looked_at=measured.looked_at)
    verdict: str = result.verdict
    badge, meaning = _VERDICTS[result.verdict]
    rows = []
    for check in result.checks:
        chart = measured.charts.get(f"{shown.folder.name}-{check.id}")
        rows.append(_Row(told.tell(shown, check, chart, run.slos), chart.id if chart else None))
    # First those that failed, then those without an answer.
    broken = sorted((row for row in rows if not row.told.holds), key=lambda r: r.told.holds is None)
    held = [row for row in rows if row.told.holds]
    gist, felt = _gist(result), told.felt(measured.spent, run.slos, most=3)
    if not felt and result.timeline.broke:
        felt = "Nobody knows who felt it."
    points = [row.told.sentence for row in broken] if _is_told_by_its_checks(result) else []
    brief = " ".join([told.felt(measured.spent, run.slos, most=1), _brief(result, rows)]).strip()
    facts = list(_facts(shown, measured, run.slos))
    if shown.contradictions:
        gist = brief = (
            f'Its files say "{badge.lower()}", but they contradict each other. Nobody should '
            "believe that before somebody has found out why."
        )
        meaning = "There is no verdict."
        verdict, badge = _DOUBTED, "Contradicts itself"
        # They could be just the numbers that are wrong.
        felt, points, facts = "", [], []
    can_wait = [row.chart for row in held]
    return _Card(
        anchor=shown.folder.name,
        name=_title(shown),
        verdict=verdict,
        failed=result.verdict == "fail",
        badge=badge,
        meaning=meaning,
        gist=gist,
        felt=felt,
        points=points,
        brief=brief,
        broke=_broke(shown),
        without=shown.without,
        hypothesis=shown.hypothesis,
        contradictions=shown.contradictions,
        flags=_flags(shown),
        missing=[*shown.missing, *measured.missing],
        facts=facts,
        broken=broken,
        held=held,
        events=_events(shown),
        unseen=list(_unseen(result)),
        figures=[figure for id, figure in measured.figures.items() if id not in can_wait],
        folded=[figure for id, figure in measured.figures.items() if id in can_wait],
        # The one that cost most comes first.
        spent=[
            _spent(each)
            for each in sorted(measured.spent, key=lambda each: -(each.share or 0))
            if each.share != 0
        ],
        unspent=[each.slo for each in measured.spent if each.share == 0],
        spare=measured.spare,
        draft=draft and f"{shown.folder.name}/{draft}",
    )


def _is_told_by_its_checks(result: Result) -> bool:
    """Whether the reason is just the list of the checks that failed, in the runner's one line."""
    failed = [check for check in result.checks if check.holds is False]
    listing = ", ".join(f"{check.id} ({check.limit}; {check.measured})" for check in failed)
    return bool(failed) and result.reason == f"failed: {listing}"


def _gist(result: Result) -> str:
    if _is_told_by_its_checks(result):
        failed = [check for check in result.checks if check.holds is False]
        return f"{len(failed)} of {len(result.checks)} checks didn't hold."
    return f"{upper(result.reason)}."


def _brief(result: Result, rows: Sequence[_Row]) -> str:
    """Why, in a line, and what today's count would have changed about it."""
    failed = [row.told.short for row in rows if row.told.holds is False]
    said = f"Not as expected: {'; '.join(failed)}." if _is_told_by_its_checks(result) else ""
    turned = [
        # What the run found is in the list of what failed already.
        f"{upper(row.told.what)}: {row.told.again if row.told.holds else row.told.today}"
        for row in rows
        if row.told.is_turned
    ]
    return " ".join([said or _gist(result), *turned])


def _broke(shown: Shown) -> str:
    """What was done, which can be less than what was planned."""
    fault = shown.fault.fault if shown.fault else None
    what = shown.broke or (f"A fault of the kind {fault.type}" if fault else None)
    if what is None:
        return "Nobody knows any more what it was."
    if shown.result.timeline.broke is None:
        return f"Nothing, as far as is known. This was to come: {what}."
    if short := cut_short(shown):
        return f"{what}. {short}"
    lasted = lasting(shown)
    if lasted is None:
        return f"{what}. Nobody knows for how long."
    if shown.fault and isinstance(fault, Crash):
        return f"{what}, {kills(shown.fault)} times in {words.span(lasted)}."
    return f"{what}, for {words.span(lasted)}."


def _facts(shown: Shown, measured: _Measured, slos: Mapping[str, Slo]) -> Iterator[_Fact]:
    """How long the users suffered, what is lost, how soon somebody knew, and what it cost."""
    timeline, numbers, spent = shown.result.timeline, shown.result.numbers, measured.spent
    if timeline.broke is None:
        return
    took = numbers.seconds_to_recovery
    label = "New users were served as before"
    if took is None:
        yield _Fact(label, "nobody saw that", "")
    else:
        waits = _who_still_waits(shown, measured)
        value = words.recovery(took).removeprefix("after ")
        yield _Fact(label, value, f"after the repair. {waits}" if waits else "after the repair")
    yield from _lost(shown)
    if numbers.seconds_to_alert is None:
        yield _Fact("The first alert rang", "nobody knows", "what the alert sink got wasn't kept")
    elif rang := [(at, name) for name, at in numbers.seconds_to_alert.items() if at is not None]:
        at, name = min(rang)
        yield _Fact("The first alert rang", f"after {words.span(at)}", name)
    else:
        yield _Fact("The first alert rang", "never", "no alert began after the fault did")
    if spent:
        yield _worst_minutes(spent, slos)
        yield _budget_used(spent, slos)


def _lost(shown: Shown) -> Iterator[_Fact]:
    """Late is bad, and lost is worse. So this is told also when it is 0."""
    for check in shown.result.checks:
        if shown.asked.get(check.id, {}).get("measure") == "orders-lost":
            known = check.holds is not None and check.value is not None
            until = f" up to {SETTLED_SECONDS} s after the recovery"
            yield _Fact(
                "Orders lost",
                words.number(check.value or 0) if known else "nobody knows",
                f"accepted{until if shown.result.timeline.recovered else ''}, and never completed",
            )


def _worst_minutes(spent: Sequence[Spent], slos: Mapping[str, Slo]) -> _Fact:
    label = "In the worst 2 minutes"
    unknown = [each.slo for each in spent if each.peak_burn is None]
    worst = max(spent, key=lambda each: each.peak_burn or 0)
    if not worst.peak_burn:
        if unknown:
            return _Fact(label, "nobody knows", f"not known for {listed(unknown)}")
        return _Fact(label, "0%", "nothing went wrong")
    slo = slos[worst.slo]
    value = words.percent(promises.share(slo, worst.peak_burn))
    about = f"of the {promises.asked(slo)} {promises.broken(slo)}"
    about += f". The promise allows {told.budget(slo)}"
    if worst.disputed:
        about += ", if it is still the one of the run"
    return _known_in_part(_Fact(label, value, about), unknown)


def _budget_used(spent: Sequence[Spent], slos: Mapping[str, Slo]) -> _Fact:
    label = "Most error budget used"
    unknown = [each.slo for each in spent if each.share is None]
    most = max(spent, key=lambda each: each.share or 0)
    if not most.share:
        if unknown:
            return _Fact(label, "nobody knows", f"not known for {listed(unknown)}")
        return _Fact(label, "0%", "nothing went wrong")
    about = f"of a month's: {told.how_many(most, slos[most.slo])}"
    return _known_in_part(_Fact(label, words.percent(most.share), about), unknown)


def _known_in_part(fact: _Fact, unknown: Sequence[str]) -> _Fact:
    """One that nobody knows may be worse."""
    if not unknown:
        return fact
    about = f"{fact.about}. Not known for {listed(unknown)}"
    return replace(fact, value=f"at least {fact.value}", about=about)


def _who_still_waits(shown: Shown, measured: _Measured) -> str | None:
    """Why new users can be fine while the backlog isn't.

    Whoever sees both numbers on one page takes one of them for a mistake.
    """
    recovered, repaired = shown.result.numbers.seconds_to_recovery, lasting(shown)
    if recovered is None:
        return None
    for check in shown.result.checks:
        match shown.asked.get(check.id):
            case {"measure": "orders-pending", "back_within": _} if check.holds is not None:
                waited = "Those who had ordered earlier still waited for theirs"
                if check.value is not None:
                    if check.value <= recovered + _MUCH_LATER_SECONDS:
                        continue
                    done = words.after_the_repair(check.value)
                    return f"{waited}. The backlog was back to normal {done}"
                # It wasn't back for as long as anybody looked.
                chart = measured.charts.get(f"{shown.folder.name}-{check.id}")
                left = told.left_over(chart)
                if left is None or repaired is None:
                    return f"{waited}. Nobody saw the backlog go ({check.measured})"
                at, value = left
                when = words.after_the_repair(at - repaired)
                return f"{waited}: {words.number(value)} orders were left {when}"
    return None


# Below this, nobody stumbles.
_MUCH_LATER_SECONDS = 30


def _events(shown: Shown) -> list[_Event]:
    timeline = shown.result.timeline
    happened: list[tuple[datetime | None, str, str]] = [
        (
            timeline.clean_from,
            "The clean minutes began. If anything is wrong in them, nothing gets broken",
            "lab",
        ),
        (timeline.clean_to, "They were over, and nothing was wrong", "lab"),
        (timeline.broke, "Broken", "fault"),
        (timeline.took_effect, "Seen to be broken, by a probe of the runner's own", "fault"),
        (timeline.repaired, "Repaired", "fault"),
        (timeline.seen_gone, "Seen to be whole again", "fault"),
        (timeline.recovered, "Users were served as before, from here on", "users"),
    ]
    for ring in timeline.alerts or []:
        before = timeline.broke and ring.began < timeline.broke
        since = ". It had begun before the fault" if before else ""
        happened.append((ring.reached, f"{ring.alert} rang{since}", "alert"))
        happened.append((ring.ended, f"{ring.alert} was over", "alert"))
    # What came at the same moment stays in the order from above.
    known = sorted(((at, said, kind) for at, said, kind in happened if at), key=lambda it: it[0])
    broke = timeline.broke
    events = []
    for at, said, kind in known:
        clock, since = words.moment(at, broke) if broke else (words.clock(at), "")
        events.append(_Event(since, clock, said, kind))
    return events


def _unseen(result: Result) -> Iterator[str]:
    """What has no time. It is never left out, or it would look as if nobody had asked."""
    timeline = result.timeline
    if timeline.broke is None:
        yield "Nothing was broken, or nobody knows when."
    else:
        for at, what in (
            (timeline.took_effect, "that the fault took effect"),
            (timeline.repaired, "that the repair worked"),
            (timeline.seen_gone, "that everything was whole again"),
            (timeline.recovered, "that users were served as before"),
        ):
            if at is None:
                yield f"Nobody saw {what}."
    if timeline.alerts is None:
        yield "Nobody knows which alerts rang: what the alert sink got wasn't kept."
    for ring in timeline.alerts or []:
        if ring.ended is None:
            yield f"{ring.alert} was still on when nobody looked any more."
    silent = [name for name, at in (result.numbers.seconds_to_alert or {}).items() if at is None]
    if silent:
        yield (
            f"Named in the experiment's file, and never rang: {listed(silent)}. The checks say "
            "whether that is all right."
        )


def _spent(spent: Spent) -> dict[str, str]:
    """A row of the budget's table. Every number that nobody knows says so."""

    def known(value: float | None, write: Any) -> str:
        return "not known" if value is None else write(value)

    of = "" if spent.counted is None or spent.bad is None else f"{spent.bad:,} of {spent.counted:,}"
    return {
        "slo": spent.slo,
        "bad": of or "not known",
        "by": spent.by or "",
        "burn": known(spent.burn, words.number),
        "disputed": "the run found another one" if spent.disputed else "",
        "minutes": words.minutes(spent.minutes),
        "until": "" if spent.recovered else "nobody saw a recovery",
        "share": known(spent.share, words.percent),
        "peak": known(spent.peak_burn, words.number),
    }
