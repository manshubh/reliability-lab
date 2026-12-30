"""The draft of a postmortem: what it says, what it leaves open, and what it never touches."""

import gzip
import json
import re
import shutil
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import get_args

import pytest

from lab_gameday.fakes import Fakes
from lab_gameday.outcome import CheckResult
from lab_gameday.translate import Json
from lab_gameday.verdict import Word
from lab_load import recording
from lab_report import postmortem, series
from lab_report.fakes import BEGAN, FAST, SLOW, Bundle, nothing, rang, record, too_many_calls
from lab_report.postmortem import TemplateError, by_a_person, draft, save, severity
from lab_report.run import Run, Shown, load

ROOT = Path(__file__).parents[3]
TEMPLATE = (ROOT / "docs/postmortems/template.md").read_text(encoding="utf-8")
PUBLISHED = "https://github.com/manshubh/reliability-lab/blob/main/"

# E03 is broken 720 s after its start, when the 12 clean minutes are over, and for 180 s.
ALERTS = [*rang(FAST, 780, 960), *rang(SLOW, 805, 1040)]


def failed(
    tmp_path: Path,
    number: str = "e03",
    happens: Callable[[Fakes], object] = too_many_calls,
    alerts: Sequence[Json] | None = (),
) -> tuple[Run, Shown]:
    """A run of one experiment, which failed unless `happens` is harmless."""
    bundle = Bundle(tmp_path / "a-run", ROOT)
    bundle.add(number, happens, alerts=alerts)
    run = load(bundle.finish(), bundle.slos, bundle.experiments)
    return run, run.shown[0]


def stubborn(fakes: Fakes) -> None:
    """A container that was killed takes too long to be ready again."""
    fakes.counts["seconds-until-ready"] = 90


def moment(seconds: float) -> str:
    """So many seconds after the start of the fake run, as the sink writes it."""
    return datetime.fromtimestamp(BEGAN + seconds, UTC).isoformat(timespec="milliseconds")


def but(shown: Shown, **changes: object) -> Shown:
    """The same experiment with something else in its result."""
    return replace(shown, result=shown.result.model_copy(update=changes))


def repaired_after(shown: Shown, seconds: float) -> Shown:
    """The same experiment, repaired so long after the break."""
    line = shown.result.timeline
    assert line.broke
    repaired = line.broke + timedelta(seconds=seconds)
    return but(shown, timeline=line.model_copy(update={"repaired": repaired}))


def part(text: str, heading: str) -> str:
    """What is under one of the draft's headings."""
    _, found, rest = text.partition(f"\n## {heading}\n")
    assert found, f"there is no {heading}"
    return rest.partition("\n## ")[0]


def cells(line: str) -> list[str]:
    """The cells of a table's row, as GitHub sees them: a pipe behind a backslash is a letter."""
    return re.split(r"(?<!\\)(?:\\\\)*\|", line)[1:-1]


def outside_the_parts(template: str) -> list[str]:
    left = re.sub(r"<!-- ([a-z]+) -->.*?<!-- /\1 -->", "", template, flags=re.DOTALL)
    # The first line is the title, of which a part is filled in.
    return [line for line in left.splitlines()[1:] if line]


# The template


def test_a_draft_has_every_heading_and_every_open_question_of_the_template(tmp_path: Path) -> None:
    rest = iter(draft(*failed(tmp_path), TEMPLATE).splitlines())
    kept = outside_the_parts(TEMPLATE)
    # Each one is looked for behind the one before, so the order counts as well.
    assert [line for line in kept if line not in rest] == []
    assert sum("**Open:**" in line for line in kept) >= 7


def test_a_renamed_heading_is_renamed_in_the_draft(tmp_path: Path) -> None:
    text = draft(*failed(tmp_path), TEMPLATE.replace("## Timeline", "## Hour by hour"))
    assert "## Hour by hour" in text
    assert "## Timeline" not in text


def test_a_link_in_an_open_question_works_from_the_draft_too(tmp_path: Path) -> None:
    asks = TEMPLATE.replace(
        "## Cause\n", "## Cause\n\nSee [the levels](../policies/severity.md).\n"
    )
    text = draft(*failed(tmp_path), asks)
    assert f"See [the levels]({PUBLISHED}docs/policies/severity.md)." in part(text, "Cause")


def test_nothing_of_the_marks_or_of_the_answered_questions_is_left(tmp_path: Path) -> None:
    text = draft(*failed(tmp_path), TEMPLATE)
    assert "<!--" not in text
    assert "Copy this page" not in text
    assert "What was broken, from when to when?" not in text


@pytest.mark.parametrize(
    "broken",
    [
        "",
        TEMPLATE.replace("<!-- timeline -->", ""),
        TEMPLATE.replace("<!-- /timeline -->", ""),
        TEMPLATE.replace("<!-- /timeline -->", "<!-- /time -->"),
        TEMPLATE.replace("timeline -->", "times -->"),
        TEMPLATE + "<!-- timeline -->\n<!-- /timeline -->\n",
        TEMPLATE + "<!-- weather -->\n<!-- /weather -->\n",
    ],
    ids=["empty", "no start", "no end", "another end", "renamed", "twice", "unknown"],
)
def test_a_template_with_other_parts_is_refused_and_nothing_is_written(
    tmp_path: Path, broken: str
) -> None:
    run, shown = failed(tmp_path)
    with pytest.raises(TemplateError, match="timeline"):
        save(run, shown, broken)
    assert not (shown.folder / postmortem.FILE).exists()


# What it says


def test_the_summary_says_what_was_done_what_was_expected_and_what_failed(tmp_path: Path) -> None:
    summary = part(draft(*failed(tmp_path, alerts=ALERTS), TEMPLATE), "Summary")
    assert "Drop every packet between worker and payments-sim." in summary
    assert "was repaired after 3 min." in summary
    assert "Payments can't be reached for 3 minutes. Orders are still accepted" in summary
    assert "1 of 11 checks failed" in summary
    assert (
        "- `breaker-limits-calls`, the number of calls that the workers make to payments-sim each "
        "second, answered or not: 9.7 a second all the time" in summary
    )
    assert "SEV2, going by the alerts that came" in summary
    # The verdict's reason would only say it all again.
    assert "Why it counts" not in summary


def test_a_variant_says_what_was_switched_off(tmp_path: Path) -> None:
    run, shown = failed(tmp_path)
    assert "switched off" not in part(draft(run, shown, TEMPLATE), "Summary")
    variant = replace(shown, without="Restart worker with BREAKER=off")
    summary = part(draft(run, variant, TEMPLATE), "Summary")
    assert "**What was switched off for it:** Restart worker with BREAKER=off." in summary


def test_a_check_that_counted_something_else_is_not_told_in_the_words_of_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, shown = failed(tmp_path)
    monkeypatch.setattr(series, "looked_at", lambda *_: {"breaker-limits-calls": series.OTHERWISE})
    text = draft(run, shown, TEMPLATE)
    assert f"- `breaker-limits-calls`, {series.OTHERWISE}: 9.7 a second" in part(text, "Summary")
    assert "calls that the workers make" not in text


def test_the_worst_alert_gives_the_level(tmp_path: Path) -> None:
    alerts = [*rang("PlaceOrderLatencyFastBurn", 760, 900), *rang("RequestsUnanswered", 770, 900)]
    assert "SEV1, going by the alerts" in draft(*failed(tmp_path, alerts=alerts), TEMPLATE)


def test_without_an_alert_the_level_stays_open(tmp_path: Path) -> None:
    text = draft(*failed(tmp_path), TEMPLATE)
    assert "**Level: Open.**" in part(text, "Summary")
    assert "**No alert came,** so nobody would have been told." in part(text, "Detection")


def test_every_runbook_gives_its_alerts_the_same_level() -> None:
    said = [
        found
        for page in sorted((ROOT / "docs/runbooks").glob("*.md"))
        for found in re.findall(r"`(\w+)` is \[SEV(\d)\]", page.read_text(encoding="utf-8"))
    ]
    assert len(said) >= 15
    assert [(alert, str(severity(alert))) for alert, _ in said] == said


def test_users_can_be_served_at_once_while_older_orders_still_wait(tmp_path: Path) -> None:
    run, shown = failed(tmp_path)
    slow = [
        replace(check, holds=False, measured="not in the 212 s that were looked at")
        if check.id == "backlog-drains"
        else check
        for check in shown.result.checks
    ]
    impact = part(draft(run, but(shown, checks=slow), TEMPLATE), "Impact")
    assert "users were served as before **at once**" in impact
    assert "Orders placed earlier can go on waiting all the same" in impact
    assert "`backlog-drains` checks: not in the 212 s that were looked at." in impact


def test_the_impact_names_the_promise_and_how_many_orders_were_late(tmp_path: Path) -> None:
    impact = part(draft(*failed(tmp_path), TEMPLATE), "Impact")
    [row] = [line for line in impact.splitlines() if line.startswith("| `")]
    assert row.startswith("| `process-order-freshness`: An order is charged and completed soon")
    assert re.search(r"\| [\d,]+ of [\d,]+ orders, as the database counted \| [\d.]+% \|", row)
    assert "From the break until users were served as before, 3 min later:" in impact
    assert "Nothing went wrong for `browse-availability`," in impact


def test_numbers_that_go_by_another_promise_than_the_run_are_marked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, shown = failed(tmp_path)
    assert "**Careful** with" not in draft(run, shown, TEMPLATE)
    spent = [
        replace(each, disputed=each.slo == "browse-latency")
        for each in series.budget(shown, run.slos)
    ]
    monkeypatch.setattr(series, "budget", lambda *_: spent)
    impact = part(draft(run, shown, TEMPLATE), "Impact")
    assert "**Careful** with `browse-latency`: the run's own check found another" in impact


def test_the_timeline_is_in_order_and_counts_from_the_break(tmp_path: Path) -> None:
    timeline = part(draft(*failed(tmp_path, alerts=ALERTS), TEMPLATE), "Timeline")
    rows = [cells(line) for line in timeline.splitlines() if line.startswith("| ")][2:]
    assert [row[0] for row in rows] == sorted(row[0] for row in rows)
    assert rows[0][1:] == [
        " 0:00 ",
        " **Broken:** Drop every packet between worker and payments-sim ",
    ]
    what = [row[2] for row in rows]
    assert f" **Alert:** `{FAST}` came " in what
    assert f" The alert `{SLOW}` was over " in what
    assert " **Repaired**: removed the partition " in what
    assert " **Users are served as before** from here on " in what


def test_every_kill_of_a_crash_is_in_the_timeline(tmp_path: Path) -> None:
    text = draft(*failed(tmp_path, "e01", stubborn), TEMPLATE)
    timeline = part(text, "Timeline")
    assert timeline.count("**Broken**") == 6
    assert "**Broken**, 6 of 6: applied the crash" in timeline
    # No alert has to ring for it, so there is no table of them either.
    assert "**No alert came,**" in part(text, "Detection")
    assert "| Alert |" not in text


def test_a_crash_that_was_stopped_tells_of_the_kills_that_were_done(tmp_path: Path) -> None:
    run, shown = failed(tmp_path, "e01", stubborn)
    assert shown.fault
    never = shown.fault.broke[0].model_copy(update={"at": None, "ok": None, "said": "not run"})
    fault = shown.fault.model_copy(update={"broke": [*shown.fault.broke[:2], *[never] * 4]})
    text = draft(run, repaired_after(replace(shown, fault=fault), 40), TEMPLATE)
    assert re.search(r"was repaired after 40 s\. .*\b2 of 6 kills\b", part(text, "Summary"))
    timeline = part(text, "Timeline")
    assert "**Broken**, 2 of 2: applied the crash" in timeline
    assert timeline.count("**Broken**") == 2
    assert "not run" not in text


def test_a_fault_that_was_over_before_its_time_was_cut_short(tmp_path: Path) -> None:
    run, shown = failed(tmp_path)
    assert "cut short" not in part(draft(run, shown, TEMPLATE), "Summary")
    summary = part(draft(run, repaired_after(shown, 40), TEMPLATE), "Summary")
    assert re.search(r"was repaired after 40 s\. .*\bcut short\b.*\b3 min\b", summary)


def test_a_repair_that_nobody_saw_is_said_to_be_unknown(tmp_path: Path) -> None:
    run, shown = failed(tmp_path)
    unseen = shown.result.timeline.model_copy(update={"repaired": None})
    text = draft(run, but(shown, timeline=unseen), TEMPLATE)
    assert "nobody knows when it was repaired." in part(text, "Summary")
    assert "Nobody saw when it was repaired." in part(text, "Timeline")


def test_a_repair_before_the_break_is_no_length_of_time(tmp_path: Path) -> None:
    run, shown = failed(tmp_path)
    result = repaired_after(shown, -10).result
    results = run.results.model_copy(update={"experiments": [result]})
    (shown.folder / "result.json").write_text(result.model_dump_json(), encoding="utf-8")
    (run.folder / "results.json").write_text(results.model_dump_json(), encoding="utf-8")
    twisted = load(run.folder, ROOT / "reliability/slos", ROOT / "experiments")
    text = draft(twisted, twisted.shown[0], TEMPLATE)
    assert "nobody knows when it was repaired." in part(text, "Summary")
    assert "**The evidence contradicts itself.**" in text
    assert not re.search(r"-\d+ (s|min)\b", text)


def test_an_alert_that_never_ended_is_said_to_be_on(tmp_path: Path) -> None:
    timeline = part(draft(*failed(tmp_path, alerts=rang(FAST, 780, None)), TEMPLATE), "Timeline")
    assert f"Nobody saw when {FAST} was over." in timeline


def test_the_detection_says_how_long_it_took_and_what_never_came(tmp_path: Path) -> None:
    def silent(fakes: Fakes) -> None:
        fakes.alerts_wrong.add("alerts-fired")

    alerts = rang(FAST, 780, 960)
    detection = part(draft(*failed(tmp_path, happens=silent, alerts=alerts), TEMPLATE), "Detection")
    assert re.search(rf"\*\*The first alert came after [\w ]+:\*\* `{FAST}`", detection)
    assert f"| `{SLOW}` | never | | |" in detection
    assert "Did those come that had to, and in time? **No**. `alerts-fired`:" in detection
    assert "Did others stay silent? Yes." in detection
    assert "On as well" not in detection


def test_an_alert_from_before_the_break_is_not_said_to_be_silence(tmp_path: Path) -> None:
    # It began 5 s before the break, and came 5 s after it.
    early = [each | {"received_at": moment(725)} for each in rang(FAST, 715, None)]
    text = draft(*failed(tmp_path, alerts=early), TEMPLATE)
    assert f"`{FAST}` came, for something that began before the break" in part(text, "Timeline")
    detection = part(text, "Detection")
    assert "**No alert came for this fault.**" in detection
    assert "nobody would have been told" not in detection
    assert f"On as well, but not because of the fault: `{FAST}`." in detection
    assert "**Level: Open.**" in text


def test_each_alert_that_came_has_its_own_link_to_a_runbook(tmp_path: Path) -> None:
    page = f"{PUBLISHED}docs/runbooks/ProcessOrderFreshness.md"
    alerts = [
        record | {"annotations": {"runbook_url": page}} if record["fingerprint"] == FAST else record
        for record in ALERTS
    ]
    detection = part(draft(*failed(tmp_path, alerts=alerts), TEMPLATE), "Detection")
    rows = {row.split("`")[1]: cells(row)[3] for row in detection.splitlines() if "| `" in row}
    assert rows == {FAST: f" [ProcessOrderFreshness]({page}) ", SLOW: " not known "}


def test_what_failed_comes_before_what_held(tmp_path: Path) -> None:
    known = part(draft(*failed(tmp_path), TEMPLATE), "What we know")
    held = [cells(line)[1].strip() for line in known.splitlines() if line.startswith("| `")]
    assert held == ["**No**"] + ["Yes"] * 10


def test_a_quick_try_is_said_to_be_one_at_the_top(tmp_path: Path) -> None:
    bundle = Bundle(tmp_path / "a-run", ROOT)
    bundle.add("e03", too_many_calls, quiet=2)
    run = load(bundle.finish(), bundle.slos, bundle.experiments)
    top = draft(run, run.shown[0], TEMPLATE).partition("## ")[0]
    assert "> **Careful:** only 2 min of clean traffic" in top


def test_every_link_leads_somewhere(tmp_path: Path) -> None:
    run, shown = failed(tmp_path, alerts=ALERTS)
    links = re.findall(r"\]\(([^)]+)\)", draft(run, shown, TEMPLATE))
    assert len(links) > 5
    for link in links:
        if link.startswith(PUBLISHED):
            page, _, heading = link.removeprefix(PUBLISHED).partition("#")
            text = (ROOT / page).read_text(encoding="utf-8")
            headings = re.findall(r"^#+ (.*)$", text, flags=re.MULTILINE)
            assert not heading or heading in [h.lower().replace(" ", "-") for h in headings]
        else:
            assert link == "../report.html" or (shown.folder / link).exists()


# When something is missing


def test_a_run_that_was_stopped_says_why_and_that_nothing_was_judged(tmp_path: Path) -> None:
    run, shown = failed(tmp_path)
    stopped = but(
        shown,
        reason="stopped: browse-availability burned at 60",
        checks=[],
        timeline=shown.result.timeline.model_copy(update={"recovered": None}),
        numbers=shown.result.numbers.model_copy(update={"seconds_to_recovery": None}),
    )
    text = draft(run, stopped, TEMPLATE)
    assert "**Why it counts as failed:** stopped: browse-availability" in part(text, "Summary")
    assert "Nobody saw that users were served as before again." in part(text, "Impact")
    assert "From the break until the end of what was measured, " in part(text, "Impact")
    assert "Nobody saw when users were served as before." in part(text, "Timeline")
    assert "No check was judged." in part(text, "What we know")


def test_a_reason_that_says_more_than_the_checks_is_told_as_well(tmp_path: Path) -> None:
    run, shown = failed(tmp_path)
    reason = "breaker-off: db-connections should have failed, and held. What failed: more"
    summary = part(draft(run, but(shown, reason=reason), TEMPLATE), "Summary")
    assert "1 of 11 checks failed" in summary
    assert f"**Why it counts as failed:** {reason}." in summary


def test_a_lab_that_nobody_saw_recover_says_so_although_no_check_did(tmp_path: Path) -> None:
    run, shown = failed(tmp_path)
    reason = "failed: the recovery (users are served as before; not in the 300 s looked at)"
    held = [check for check in shown.result.checks if check.holds]
    text = draft(run, but(shown, reason=reason, checks=held), TEMPLATE)
    assert "**Why it counts as failed:** failed: the recovery (users" in text


def test_missing_evidence_is_named_and_the_rest_is_told_all_the_same(tmp_path: Path) -> None:
    bundle = Bundle(tmp_path / "a-run", ROOT)
    folder = bundle.add("e03", too_many_calls, alerts=None)
    bundle.finish("k6 stopped early.")
    for name in ("fault.json", "journal.json", recording.FILE):
        (folder / name).unlink()
    run = load(bundle.folder, bundle.slos, bundle.experiments)
    text = draft(run, run.shown[0], TEMPLATE)
    assert "**What was done to the lab:** not known." in text
    impact = part(text, "Impact")
    assert "Nobody knows how many requests and orders went wrong." in impact
    assert recording.FILE in impact
    assert "Nobody saw when alerts came." in part(text, "Timeline")
    assert "Nobody knows which alerts came" in part(text, "Detection")
    known = part(text, "What we know")
    for lost in ("fault.json", "journal.json", "alert sink", "k6 stopped early"):
        assert lost in known
    for lost in ("fault.json", "journal.json", recording.FILE, "alerts.json"):
        assert f"[{lost}]" not in part(text, "Evidence")


@pytest.mark.parametrize("content", ["", "{", "[1]", "null", '[{"fingerprint": "x"}]'])
def test_damaged_alerts_cost_only_the_links(tmp_path: Path, content: str) -> None:
    run, shown = failed(tmp_path, alerts=ALERTS)
    (shown.folder / "alerts.json").write_text(content, encoding="utf-8")
    assert f"| `{FAST}` | after 1 min | SEV2 | not known |" in re.sub(
        r"after 1 min[^|]*", "after 1 min ", draft(run, shown, TEMPLATE)
    )


def test_a_recording_that_ends_early_does_not_pass_for_the_whole_story(tmp_path: Path) -> None:
    run, shown = failed(tmp_path)
    file = shown.folder / recording.FILE
    with gzip.open(file, "rt", encoding="utf-8") as lines:
        kept = [json.loads(line) for line in lines]
    for each in kept:
        each["values"] = [value for value in each["values"] if value[0] < BEGAN + 780]
    record(file, kept)
    text = draft(run, shown, TEMPLATE)
    assert "Nobody knows how many requests and orders went wrong." in part(text, "Impact")
    assert "Nothing went wrong" not in text
    sentences = series.missing(shown, run.slos)
    assert sentences
    for sentence in sentences:
        assert sentence in part(text, "What we know").replace("\\", "")


def test_what_nobody_counted_is_not_said_to_be_fine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, shown = failed(tmp_path)
    late = "process-order-freshness"
    spent = [
        replace(each, bad=None, counted=None, by=None, burn=None, share=None)
        if each.slo == late
        else each
        for each in series.budget(shown, run.slos)
    ]
    monkeypatch.setattr(series, "budget", lambda *_: spent)
    impact = part(draft(run, shown, TEMPLATE), "Impact")
    assert f"Nobody knows how many went wrong for `{late}`." in impact
    [fine] = [line for line in impact.splitlines() if line.startswith("Nothing went wrong for")]
    assert late not in fine


def test_the_evidence_is_linked_only_if_it_is_there(tmp_path: Path) -> None:
    run, shown = failed(tmp_path)
    before = part(draft(run, shown, TEMPLATE), "Evidence")
    shutil.rmtree(shown.folder / "logs")
    (shown.folder / "cluster-state.json").unlink()
    after = part(draft(run, shown, TEMPLATE), "Evidence")
    for name in ("logs", "cluster-state.json"):
        assert f"]({name})" in before
        assert f"]({name})" not in after


def test_what_is_missing_of_the_whole_run_and_what_was_not_committed_is_said(
    tmp_path: Path,
) -> None:
    run, shown = failed(tmp_path)
    assert "nobody had committed" not in draft(run, shown, TEMPLATE)
    facts = {"commit": "0123456789abcdef", "dirty": True}
    results = run.results.model_copy(update={"run": facts})
    lost = replace(run, results=results, missing=["results.json is missing."])
    text = draft(lost, shown, TEMPLATE)
    assert "- results.json is missing." in part(text, "What we know")
    changes = "of the commit `012345678`, with changes that nobody had committed."
    assert changes in part(text, "Evidence")


def test_evidence_that_contradicts_itself_is_not_to_be_trusted(tmp_path: Path) -> None:
    run, shown = failed(tmp_path)
    twisted = replace(shown, contradictions=["It recovered before it was repaired."])
    top = draft(run, twisted, TEMPLATE).partition("## ")[0]
    assert "> **The evidence contradicts itself.** It recovered before it was repaired." in top
    assert "contradicts" not in draft(run, shown, TEMPLATE)


# Words that look like Markdown

NASTY = "a | b ` c <script>x</script> <!-- title -->\n## Cause\n[y](https://z) *w* \\| end"


def test_nothing_from_the_evidence_can_break_a_table_or_add_a_heading(tmp_path: Path) -> None:
    run, shown = failed(tmp_path, alerts=ALERTS)
    check = CheckResult("bad `id` | <b>", False, NASTY, NASTY)
    nasty = but(shown, checks=[check, *shown.result.checks], reason=NASTY, flags=[NASTY])
    nasty = replace(nasty, name=NASTY, hypothesis=NASTY, broke=NASTY)
    text = draft(run, nasty, TEMPLATE)
    plain = draft(run, shown, TEMPLATE)
    for each in (text, plain):
        width = None
        for line in each.splitlines():
            now = len(cells(line)) if line.startswith("|") else None
            assert width is None or now is None or now == width
            width = now
    headings = [line for line in plain.splitlines() if line.startswith("## ")]
    assert [line for line in text.splitlines() if line.startswith("## ")] == headings
    # No tag, comment or link of its own: each has a backslash before it.
    assert not re.search(r"(?<!\\)<", text)
    assert not re.search(r"(?<!\\)\]\(https://z", text)


def test_the_name_of_a_folder_cannot_break_out_of_the_text(tmp_path: Path) -> None:
    run, shown = failed(tmp_path)
    evil = "e`><x-evil>|"
    named = replace(shown, folder=shown.folder.with_name(evil))
    evidence = part(draft(replace(run, folder=Path(evil)), named, TEMPLATE), "Evidence")
    escaped = r"e\`\>\<x-evil\>\|"
    assert f"The run {escaped}, of the commit" in evidence
    assert f"-{escaped}.md, and take" in evidence
    assert evidence.count("x-evil") == 2


@pytest.mark.parametrize("letter", ["\ud800", "\x00", "\u202e", "\x1b", "\u2028"])
def test_letters_that_cannot_be_shown_become_spaces(tmp_path: Path, letter: str) -> None:
    run, shown = failed(tmp_path)
    file = save(run, replace(shown, hypothesis=f"One{letter}two", broke=letter), TEMPLATE)
    assert file
    text = file.read_text(encoding="utf-8")
    assert "**What was expected:** One two" in text
    assert letter not in text


def test_the_day_is_that_of_utc_wherever_the_time_was_written(tmp_path: Path) -> None:
    run, shown = failed(tmp_path)
    line = shown.result.timeline
    assert line.broke
    elsewhere = line.broke.astimezone(timezone(timedelta(hours=23)))
    ahead = but(shown, timeline=line.model_copy(update={"broke": elsewhere}))
    text = draft(run, ahead, TEMPLATE)
    assert f"`{line.broke:%Y-%m-%d}-e03-dependency-outage.md`" in text
    assert text == draft(run, shown, TEMPLATE)


def test_a_runbook_link_that_is_no_address_is_left_out(tmp_path: Path) -> None:
    bad = {"annotations": {"runbook_url": "javascript:alert(1)) | <b>"}}
    text = draft(*failed(tmp_path, alerts=[record | bad for record in ALERTS]), TEMPLATE)
    assert "javascript" not in text
    assert "| not known |" in part(text, "Detection")


# The file


def test_the_same_evidence_gives_the_same_bytes(tmp_path: Path) -> None:
    run, shown = failed(tmp_path, alerts=ALERTS)
    file = save(run, shown, TEMPLATE)
    assert file == shown.folder / "postmortem.md"
    first = file.read_bytes()
    assert save(run, shown, TEMPLATE) == file
    assert file.read_bytes() == first
    assert first.decode().startswith(draft(run, shown, TEMPLATE))


@pytest.mark.parametrize("word", get_args(Word.__value__))
def test_only_a_failure_gets_a_draft(tmp_path: Path, word: Word) -> None:
    run, shown = failed(tmp_path)
    file = save(run, but(shown, verdict=word), TEMPLATE)
    assert (file is not None) == (word == "fail")
    assert (shown.folder / postmortem.FILE).exists() == (word == "fail")


def test_a_draft_that_nobody_touched_follows_the_evidence_and_the_template(tmp_path: Path) -> None:
    run, shown = failed(tmp_path)
    file = save(run, shown, TEMPLATE)
    assert file
    assert not by_a_person(file)
    save(run, shown, TEMPLATE.replace("## Lessons", "## What we learned"))
    assert "## What we learned" in file.read_text(encoding="utf-8")


def answered(text: str) -> str:
    return text.replace("- **Open:** What went well?", "- The orders were safe.")


@pytest.mark.parametrize(
    "edit",
    [
        answered,
        lambda text: text.replace("3 min", "4 min", 1),
        lambda text: text + "One more thought.\n",
        lambda text: text.rstrip("\n"),
        lambda text: text.replace("\n", "\r\n"),
        lambda text: text.rpartition("<!--")[0],
        lambda text: "All my own words.\n",
        lambda text: "",
        lambda text: text + "Mine.\n" + text[text.rindex("<!--") :],
    ],
    ids=["answer", "digit", "below", "end", "windows", "no mark", "new", "emptied", "two marks"],
)
def test_what_a_person_has_changed_is_never_written_over(
    tmp_path: Path, edit: Callable[[str], str]
) -> None:
    run, shown = failed(tmp_path)
    file = save(run, shown, TEMPLATE)
    assert file
    theirs = edit(file.read_bytes().decode()).encode()
    assert theirs != file.read_bytes()
    file.write_bytes(theirs)
    assert by_a_person(file)
    assert save(run, shown, TEMPLATE) == file
    assert file.read_bytes() == theirs


def test_an_old_draft_goes_when_the_run_is_judged_again_and_did_not_fail(tmp_path: Path) -> None:
    run, shown = failed(tmp_path)
    file = save(run, shown, TEMPLATE)
    assert file
    assert save(run, but(shown, verdict="error"), TEMPLATE) is None
    assert not file.exists()


def test_what_a_person_wrote_stays_when_the_run_is_judged_again(tmp_path: Path) -> None:
    run, shown = failed(tmp_path)
    file = save(run, shown, TEMPLATE)
    assert file
    theirs = answered(file.read_text(encoding="utf-8"))
    file.write_text(theirs, encoding="utf-8")
    assert save(run, but(shown, verdict="error"), TEMPLATE) == file
    assert file.read_text(encoding="utf-8") == theirs


def test_a_folder_in_the_place_of_the_file_is_left_alone(tmp_path: Path) -> None:
    run, shown = failed(tmp_path)
    (shown.folder / postmortem.FILE).mkdir()
    assert save(run, shown, TEMPLATE) is None
    assert (shown.folder / postmortem.FILE).is_dir()


def test_an_experiment_whose_folder_is_gone_gets_no_draft(tmp_path: Path) -> None:
    run, shown = failed(tmp_path)
    shutil.rmtree(shown.folder)
    assert save(run, shown, TEMPLATE) is None
    assert not shown.folder.exists()


def test_a_postmortem_that_a_person_wrote_is_found_whatever_the_verdict(tmp_path: Path) -> None:
    run, shown = failed(tmp_path, happens=nothing)
    assert shown.result.verdict == "pass"
    assert save(run, shown, TEMPLATE) is None
    (shown.folder / postmortem.FILE).write_text("Mine.\n", encoding="utf-8")
    assert save(run, shown, TEMPLATE) == shown.folder / postmortem.FILE


def test_a_draft_that_is_cut_off_while_it_is_written_leaves_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, shown = failed(tmp_path)

    def full(self: Path, content: bytes) -> int:
        with self.open("wb") as file:
            file.write(content[:100])
        raise OSError("no space left")

    monkeypatch.setattr(Path, "write_bytes", full)
    with pytest.raises(OSError, match="no space"):
        save(run, shown, TEMPLATE)
    assert not [*shown.folder.glob("postmortem*")]
