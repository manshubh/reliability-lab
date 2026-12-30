"""Draft a postmortem from an experiment's evidence, for a person to finish.

The draft is docs/postmortems/template.md with its parts filled in, so whoever
writes one by hand gets the same page. The headings and the open questions are
only there, not here.

A script knows what was measured. It doesn't know why, and doesn't guess: a cause
that sounds right ends the search for the real one.
"""

import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from lab_gameday.outcome import CheckResult
from lab_gameday.results import Step
from lab_gameday.sink import rings
from lab_load.recording import FILE as RECORDING
from lab_load.recording import whole
from lab_report import series
from lab_report.run import ReportError, Run, Shown, cut_short, lasting
from lab_report.words import clock, day, moment, number, percent, recovery, span
from lab_slos.alerts import RUNBOOKS

FILE = "postmortem.md"

# Whole addresses, so that a draft can become an issue, or move to docs/postmortems.
_DOCS = RUNBOOKS.removesuffix("runbooks")
_BURN_RATE = f"{_DOCS}slos.md#from-a-promise-to-an-alert"

# <!-- title -->...<!-- /title -->: comments, which GitHub doesn't show.
_PART = re.compile(r"<!-- ([a-z]+) -->.*?<!-- /\1 -->", re.DOTALL)

# The last line of a draft has the sum of everything above it. One letter more or less,
# and `save` keeps away.
_MARK = b"\n<!-- `make report` writes this page again until somebody changes it: "

# What the folder of an experiment has, for somebody who has never opened one.
_EVIDENCE = {
    "result.json": "the verdict, every check and every moment",
    "fault.json": "what was broken and repaired, step by step",
    "alerts.json": "every alert, as it was delivered",
    RECORDING: "everything that was measured",
    "logs": "what the services wrote",
    "k8s-events.json": "what Kubernetes noted",
    "cluster-state.json": "the pods before and after",
    "journal.json": "every step of the run, and what it said",
}

# Whether a check held, the bad news first.
_HELD = {False: "**No**", None: "Nobody knows", True: "Yes"}


class TemplateError(Exception):
    """The template can't be filled in, and why. One sentence for a person."""


def save(run: Run, shown: Shown, template: str) -> Path | None:
    """Write the draft for an experiment that failed. Return its postmortem, if it has one.

    Only a `fail` gets a draft: something should have held, and didn't. An `xfail` was
    foretold, and its reason is known. An `error` says nothing about the lab, and after a
    `skipped` or an `xpass` there is nothing that broke. A run can be judged again, and a
    draft from before would then tell of a failure that is none. So it goes, unless a person
    has written into it.
    """
    file = shown.folder / FILE
    if shown.folder.is_dir() and not by_a_person(file):
        if shown.result.verdict == "fail":
            content = _signed(draft(run, shown, template).encode())
            # Half a draft would have no sum, and pass for a person's from then on.
            with whole(file) as unfinished:
                unfinished.write_bytes(content)
        else:
            file.unlink(missing_ok=True)
    return file if file.is_file() else None


def by_a_person(file: Path) -> bool:
    """Whether anybody but `save` has written into it. If in doubt, yes."""
    try:
        content = file.read_bytes()
    except FileNotFoundError:
        return False
    except OSError:
        # A folder of that name, or a file that is locked.
        return True
    return content != _signed(content.rpartition(_MARK)[0])


def _signed(text: bytes) -> bytes:
    return text + _MARK + sha256(text).hexdigest().encode() + b" -->\n"


def draft(run: Run, shown: Shown, template: str) -> str:
    """The template, with what the evidence says in the place of what it can answer."""
    parts = [part[1] for part in _PART.finditer(template)]
    if sorted(parts) != sorted(_PARTS):
        raise TemplateError(
            "The postmortems' template must have each of these parts once, between "
            f"<!-- part --> and <!-- /part -->: {', '.join(_PARTS)}. "
            f"It has {', '.join(parts) or 'none of them'}."
        )
    # Not in today's words, if something else was counted at the time.
    shown = replace(shown, looked_at=series.looked_at(shown, run.slos))
    # The template links to its neighbors in docs/.
    text = template.replace("](../", f"]({_DOCS}")
    return _PART.sub(lambda part: _PARTS[part[1]](run, shown), text)


def _title(_: Run, shown: Shown) -> str:
    broke = shown.result.timeline.broke
    return _text(shown.name) + (f", {day(broke)}" if broke else "")


def _about(run: Run, shown: Shown) -> str:
    result, twisted = shown.result, " ".join(map(_text, shown.contradictions))
    why = "Find out why before you trust a number on this page."
    paragraphs = [
        f"**This is a draft.** `make report` made it from the evidence of the run "
        f"{_name(run.folder.name)}. It says what was measured, and no more. "
        "Whatever is marked **Open** needs a person.",
        *([f"**The evidence contradicts itself.** {twisted} {why}"] if twisted else []),
        f"**The fault was planned.** The experiment {_name(result.experiment)} broke this lab on "
        "purpose, while simulated users went shopping, so no customer was hurt. Don't ask why the "
        "fault was there. Ask about what should have held and didn't: is a protection missing, or "
        "was too much expected?",
        *(f"**Careful:** {_text(flag)}." for flag in result.flags),
    ]
    return "\n>\n".join(f"> {paragraph}" for paragraph in paragraphs)


def _summary(_: Run, shown: Shown) -> str:
    result, line = shown.result, shown.result.timeline
    failed = [check for check in result.checks if check.holds is False]
    when = "Nobody knows when."
    if line.broke:
        when = f"It began on {day(line.broke)} at {clock(line.broke)} UTC, and "
        lasted = lasting(shown)
        when += (
            "nobody knows when it was repaired."
            if lasted is None
            else f"was repaired after {span(lasted)}."
        )
    paragraphs = [f"**What was done to the lab:** {_text(shown.broke or 'not known')}. {when}"]
    if short := cut_short(shown):
        paragraphs[0] += f" {_text(short)}"
    if shown.without:
        paragraphs.append(f"**What was switched off for it:** {_text(shown.without)}.")
    paragraphs.append(f"**What was expected:** {_text(shown.hypothesis or 'Not known.')}")
    if failed:
        paragraphs += [
            f"**What happened:** {len(failed)} of {len(result.checks)} checks failed.",
            # A stranger meets the word here for the first time.
            _bullets(_in_words(check, shown) for check in failed).replace(
                "the burn rate of", f"the [burn rate]({_BURN_RATE}) of"
            ),
        ]
    if not failed or _says_more(result.reason, failed):
        paragraphs.append(f"**Why it counts as failed:** {_text(result.reason)}.")
    return "\n\n".join([*paragraphs, _level(shown)])


def _kills(shown: Shown) -> Sequence[Step]:
    """The breaks that were made. Those that the run didn't get to are in fault.json as well."""
    return [step for step in shown.fault.broke if step.ok is True] if shown.fault else []


def _in_words(check: CheckResult, shown: Shown) -> str:
    looked_at = shown.looked_at.get(check.id)
    what = f", {_text(looked_at)}" if looked_at else ""
    return f"{_name(check.id)}{what}: {_text(check.measured)}. The limit: {_text(check.limit)}."


def _says_more(reason: str, failed: Iterable[CheckResult]) -> bool:
    """Whether the verdict has more to say than which checks failed, such as what it stopped for."""
    listed = ", ".join(f"{check.id} ({check.limit}; {check.measured})" for check in failed)
    return reason != f"failed: {listed}"


def severity(alert: str) -> int:
    """1 for SEV1 or 2 for SEV2, as docs/policies/severity.md has it for each alert."""
    down = alert == "RequestsUnanswered" or alert.endswith("AvailabilityFastBurn")
    return 1 if down else 2


def _level(shown: Shown) -> str:
    table = f"[the table]({_DOCS}policies/severity.md)"
    after = shown.result.numbers.seconds_to_alert or {}
    levels = [severity(alert) for alert, seconds in after.items() if seconds is not None]
    if not levels:
        return (
            f"**Level: Open.** The alerts don't say it. Take it from {table}, by what users felt."
        )
    return (
        f"**Level:** SEV{min(levels)}, going by the alerts that came. Correct it, by {table}, "
        "if users felt something else."
    )


def _impact(run: Run, shown: Shown) -> str:
    return f"{_served(shown)}\n\n{_spent(run, shown)}"


def _served(shown: Shown) -> str:
    """When users were served as before, and whom that leaves out."""
    took = shown.result.numbers.seconds_to_recovery
    if took is None:
        return "Nobody saw that users were served as before again."
    said = (
        f"Once it was repaired, users were served as before **{recovery(took)}**. That is about "
        "whoever came from then on."
    )
    # New orders can be in time while older ones still wait for their next try.
    for check in shown.result.checks:
        if shown.asked.get(check.id, {}).get("measure") == "orders-pending":
            said += (
                " Orders placed earlier can go on waiting all the same. Whether they were done in "
                f"time is what {_name(check.id)} checks: {_text(check.measured)}."
            )
    return said


def _spent(run: Run, shown: Shown) -> str:
    try:
        spent = series.budget(shown, run.slos)
    except ReportError as error:
        return f"Nobody knows how many requests and orders went wrong. {_text(str(error))}"
    if all(each.bad is None for each in spent):
        return "Nobody knows how many requests and orders went wrong."
    longest = span(max(each.minutes for each in spent) * 60)
    end = f"users were served as before, {longest} later"
    if not spent[0].recovered:
        # What is known about orders ends sooner than the rest, as they are judged later.
        end = f"the end of what was measured, {longest} later at most"
    paragraphs = [f"From the break until {end}:"]
    if hurt := sorted((e for e in spent if e.bad), key=lambda each: -(each.share or 0)):
        rows = []
        for each in hurt:
            slo = run.slos[each.slo]
            what = "orders" if slo.journey == "process-order" else "requests"
            peak = "" if each.peak_at is None else f", after {span(each.peak_at)}"
            rows.append(
                (
                    f"{_name(slo.name)}: {_text(slo.promise)}",
                    f"{each.bad:,} of {each.counted:,} {what}, as {each.by} counted",
                    "not known" if each.share is None else percent(each.share),
                    "not known" if each.peak_burn is None else f"{number(each.peak_burn)}{peak}",
                )
            )
        paragraphs += [
            _table(("Promise", "Went wrong", "Of a month's budget", "Highest burn rate"), rows),
            "The budget is what [the promise]"
            f"({_BURN_RATE}) allows to go wrong. At a burn rate of 1, a month's budget lasts a "
            "month. The highest is that of the worst 2 minutes, and the time is when they were "
            "over, counted from the break.",
        ]
    if fine := [each.slo for each in spent if each.bad == 0]:
        paragraphs.append(f"Nothing went wrong for {_listed(fine)}.")
    if unknown := [each.slo for each in spent if each.bad is None]:
        paragraphs.append(f"Nobody knows how many went wrong for {_listed(unknown)}.")
    if disputed := [each.slo for each in spent if each.disputed]:
        paragraphs.append(
            f"**Careful** with {_listed(disputed)}: the run's own check found another burn rate "
            "than today's count. The highest burn rate is the run's. All else here goes by today's "
            "promise, which may not be the one of the run."
        )
    return "\n\n".join(paragraphs)


def _timeline(_: Run, shown: Shown) -> str:
    line, fault = shown.result.timeline, shown.fault
    kills = _kills(shown)
    moments: list[tuple[datetime | None, str]]
    if len(kills) > 1:
        moments = [
            (step.at, f"**Broken**, {turn} of {len(kills)}: {_text(step.said)}")
            for turn, step in enumerate(kills, 1)
        ]
    else:
        moments = [(line.broke, f"**Broken:** {_text(shown.broke or 'nobody knows how')}")]
    moments += [
        (
            line.took_effect,
            f"The fault was seen to work{_said(fault.took_effect if fault else [])}",
        ),
        (line.repaired, f"**Repaired**{_said(fault.repaired if fault else [])}"),
        (line.seen_gone, f"The fault was seen to be gone{_said(fault.seen_gone if fault else [])}"),
        (line.recovered, "**Users are served as before** from here on"),
    ]
    for ring in line.alerts or []:
        before = line.broke is not None and ring.began < line.broke
        came = "came, for something that began before the break" if before else "came"
        moments.append((ring.reached, f"**Alert:** {_name(ring.alert)} {came}"))
        moments.append((ring.ended, f"The alert {_name(ring.alert)} was over"))
    rows = [
        (*(moment(at, line.broke) if line.broke else (clock(at), "not known")), what)
        for at, what in sorted(((at, w) for at, w in moments if at), key=lambda told: told[0])
    ]
    unseen = {
        "it was repaired": line.repaired is None,
        "users were served as before": line.recovered is None,
        "alerts came": line.alerts is None,
    }
    unseen |= {f"{ring.alert} was over": True for ring in line.alerts or [] if not ring.ended}
    paragraphs = [
        "All times in UTC.",
        _table(("Time", "Since it began", "What happened"), rows),
        *(f"Nobody saw when {_text(what)}." for what, is_so in unseen.items() if is_so),
    ]
    return "\n\n".join(paragraphs)


def _said(steps: Sequence[Step]) -> str:
    """What the first step that did it had to say."""
    return next((f": {_text(step.said)}" for step in steps if step.ok), "")


def _detection(_: Run, shown: Shown) -> str:
    if shown.result.timeline.alerts is None:
        return "Nobody knows which alerts came: what was delivered wasn't kept."
    after = shown.result.numbers.seconds_to_alert or {}
    came = sorted((seconds, alert) for alert, seconds in after.items() if seconds is not None)
    others = {ring.alert for ring in shown.result.timeline.alerts} - {alert for _, alert in came}
    paragraphs = ["**No alert came,** so nobody would have been told."]
    if others:
        paragraphs = ["**No alert came for this fault.**"]
    if came:
        seconds, alert = came[0]
        paragraphs = [
            f"**The first alert came after {span(seconds)}:** {_name(alert)}. That is the time "
            f"from the break until [the alert sink]({_DOCS}observability.md#alerts) had it. The "
            "sink stands for the phone of whoever is on call."
        ]
    if after:
        links = _runbooks(shown.folder)
        rows = [
            (_name(a), f"after {span(s)}", f"SEV{severity(a)}", links.get(a, "not known"))
            for s, a in came
        ]
        rows += [(_name(a), "never", "", "") for a, seconds in after.items() if seconds is None]
        paragraphs.append(_table(("Alert", "Came", "Level", "Runbook"), rows))
    if others:
        paragraphs.append(
            f"On as well, but not because of the fault: {_listed(sorted(others))}. That had begun "
            "before the break."
        )
    asked = {
        "alerts-fired": "Did those come that had to, and in time?",
        "no-unexpected-alerts": "Did others stay silent?",
    }
    for check in shown.result.checks:
        if question := asked.get(check.id):
            paragraphs.append(f"{question} {_HELD[check.holds]}. {_in_words(check, shown)}")
    return "\n\n".join(paragraphs)


def _runbooks(folder: Path) -> Mapping[str, str]:
    """A link to the runbook of each alert that came, as whoever got it had it."""
    links = {}
    try:
        for ring in rings(json.loads((folder / "alerts.json").read_bytes())):
            url = str((ring.delivery.get("annotations") or {}).get("runbook_url"))
            if re.fullmatch(r"https?://[\w./:#?=&%~-]+", url):
                page = url.rpartition("/")[2].removesuffix(".md")
                links[ring.alert] = f"[{_text(page)}]({url})"
    except OSError, ValueError, LookupError, TypeError, AttributeError:
        # Damaged since, as somebody could still read it when the results were written.
        return {}
    return links


def _known(run: Run, shown: Shown) -> str:
    rows = []
    for check in sorted(shown.result.checks, key=lambda check: [*_HELD].index(check.holds)):
        looked_at = shown.looked_at.get(check.id)
        what = _name(check.id) + (f", {_text(looked_at)}" if looked_at else "")
        rows.append((what, _HELD[check.holds], _text(check.limit), _text(check.measured)))
    paragraphs = [
        _table(("Check", "Held", "Limit", "Measured"), rows) if rows else "No check was judged."
    ]
    unread = series.missing(shown, run.slos)
    if missing := [*shown.missing, *unread, *run.missing, *run.results.failures]:
        paragraphs += [
            "**What is missing, or went wrong beside the experiment:**",
            _bullets(map(_text, missing)),
        ]
    return "\n\n".join(paragraphs)


def _evidence(run: Run, shown: Shown) -> str:
    facts = run.results.run or {}
    commit = _name(str(facts.get("commit") or "not known")[:9])
    broke = shown.result.timeline.broke
    # The day in UTC, as in the title.
    date = f"{broke.astimezone(UTC):%Y-%m-%d}" if broke else "YYYY-MM-DD"
    changes = ", with changes that nobody had committed" if facts.get("dirty") else ""
    links = ["[The run's report](../report.html): this experiment's charts, and the others"]
    links += [
        f"[{name}]({name}): {what}"
        for name, what in _EVIDENCE.items()
        if (shown.folder / name).exists()
    ]
    return "\n\n".join(
        [
            f"The run {_name(run.folder.name)}, of the commit {commit}{changes}. The files are "
            "beside this page, and aren't published. When you are done, move the page to "
            f"`docs/postmortems/`, as {_name(f'{date}-{shown.folder.name}.md')}, and take the "
            "links to them out.",
            _bullets(links),
        ]
    )


_PARTS: Mapping[str, Callable[[Run, Shown], str]] = {
    "title": _title,
    "about": _about,
    "summary": _summary,
    "impact": _impact,
    "timeline": _timeline,
    "detection": _detection,
    "known": _known,
    "evidence": _evidence,
}


def _seconds(start: datetime, end: datetime) -> float:
    return (end - start).total_seconds()


def _table(head: Sequence[str], rows: Iterable[Sequence[str]]) -> str:
    lines = [head, ["---"] * len(head), *rows]
    return "\n".join(
        "|" + "".join(f" {cell} |" if cell else " |" for cell in line) for line in lines
    )


def _bullets(sentences: Iterable[str]) -> str:
    return "\n".join(f"- {sentence}" for sentence in sentences)


def _listed(names: Iterable[str]) -> str:
    return ", ".join(map(_name, names))


def _text(said: str) -> str:
    """Words from the evidence, on one line, and nothing but words: no table, tag or link."""
    # Such as a new line, a sign that turns the text around, or half a letter, which no file
    # can hold.
    seen = "".join(letter if letter.isprintable() else " " for letter in said)
    return re.sub(r"([\\`*_~\[\]<>|&])", r"\\\1", " ".join(seen.split()))


def _name(name: str) -> str:
    """A name as code, if it looks like one. Between backticks, nothing can be escaped."""
    return f"`{name}`" if re.fullmatch(r"[\w.-]+", name) else _text(name)
