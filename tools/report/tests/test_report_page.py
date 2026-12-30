"""What a stranger reads on the page, also after a run that went wrong."""

import gzip
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from jinja2 import UndefinedError

from lab_gameday.fakes import Fakes, refuse
from lab_gameday.outcome import CheckResult
from lab_gameday.results import Result
from lab_gameday.verdict import Word
from lab_report import page, series
from lab_report.fakes import FAST, SLOW, Bundle, rang, record, too_many_calls
from lab_report.page import make
from lab_report.run import Run, Shown, load
from lab_report.series import Spent
from lab_slos.files import Slo

ROOT = Path(__file__).parents[3]
# HTML's elements that have no end.
VOID = ("meta", "br")


class Seen(HTMLParser):
    """What a browser would make of the page, as far as a test asks for it."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.tags: list[str] = []
        self.ids: list[str] = []
        self.links: list[str] = []
        # The words that are there without opening anything, and all others.
        self.open: list[str] = []
        self.folded: list[str] = []
        self._inside: list[str] = []
        self.feed(html)
        self.close()
        assert self._inside == []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag)
        if tag not in VOID:
            self._inside.append(tag)
        for name, value in attrs:
            if name == "id":
                self.ids.append(str(value))
            # Whatever a browser would load, or go to.
            if name in ("href", "src", "srcset", "data", "action", "xlink:href"):
                self.links.append(str(value))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        assert self._inside.pop() == tag

    def handle_data(self, data: str) -> None:
        if self._inside and self._inside[-1] == "style":
            return
        (self.folded if "details" in self._inside else self.open).append(" ".join(data.split()))

    @property
    def text(self) -> str:
        return " ".join(filter(None, self.open))


@pytest.fixture(scope="module")
def run(tmp_path_factory: pytest.TempPathFactory) -> Run:
    """In the first experiment, a check fails and two alerts ring. The second one passes."""
    bundle = Bundle(tmp_path_factory.mktemp("runs") / "a-run", ROOT)
    bundle.add("e03", too_many_calls, alerts=[*rang(FAST, 780, 960), *rang(SLOW, 810, 1050)])
    bundle.add("e13")
    return load(bundle.finish(), bundle.slos, bundle.experiments)


def seen(run: Run) -> Seen:
    return Seen(make(run, {}).html)


def with_first(run: Run, **changes: Any) -> Run:
    """The run, with something else in the result of its first experiment."""
    first, *others = run.shown
    changed: Shown = replace(first, result=first.result.model_copy(update=changes))
    return replace(run, shown=[changed, *others])


def test_the_first_lines_say_what_came_out(run: Run) -> None:
    text = seen(run).text
    assert "1 of 2 experiments passed" in text
    assert "21 September 2026, 08:00:00 to" in text
    assert "commit 0123456789ab" in text
    assert make(run, {}).missing == []


def test_the_list_says_who_felt_it_and_what_failed_in_words(run: Run) -> None:
    """And no ids: those mean something only to whoever wrote the experiment."""
    failed = in_the_list(seen(run))
    passed = next(line for line in seen(run).open if line.endswith("All 6 checks held."))
    assert "orders weren't completed within 30 s. Not as expected: the number of calls" in failed
    assert "each second (9.7 a second all the time; the limit: 0.6 a second)." in failed
    assert "breaker" not in failed
    assert " orders weren't completed within 30 s." in passed


def test_a_failed_check_is_there_without_opening_anything(run: Run) -> None:
    page = seen(run)
    assert "breaker-limits-calls" in page.open
    assert "breaker-limits-calls" not in page.folded
    assert "9.7 a second all the time" in page.open
    assert "backlog-drains" in page.folded


def test_a_check_says_what_it_looks_at(run: Run) -> None:
    words = "the number of calls that the workers make to payments-sim each second, answered or not"
    assert words in seen(run).open


def failed_with(run: Run, checks: list[CheckResult]) -> Run:
    """The run, with other results in its first experiment, and the reason that they make."""
    failed = [check for check in checks if check.holds is False]
    listed = ", ".join(f"{check.id} ({check.limit}; {check.measured})" for check in failed)
    return with_first(run, checks=checks, reason=f"failed: {listed}")


def in_the_list(page: Seen) -> str:
    """What the list at the top says about the first experiment."""
    return next(line for line in page.open if "Not as expected:" in line)


def test_todays_words_are_not_put_next_to_a_number_that_was_counted_in_another_way(
    run: Run,
) -> None:
    """The recording says 9.7 a second. A run that found 3 didn't count what is counted now."""
    checks = [
        replace(check, value=3.0, measured="3 a second all the time")
        if check.id == "breaker-limits-calls"
        else check
        for check in run.shown[0].result.checks
    ]
    page = seen(failed_with(run, checks))
    assert "3 a second all the time" in page.open
    said = "The run measured 3 a second. Today's count gives 9.7 a second"
    assert f"{said}, and the check fails either way." in page.open
    assert f"Dependency outage, breaker limits calls: {said}" in page.text
    assert "that the workers make" not in " ".join(page.open[: page.open.index("Checks")])
    assert said not in seen(run).text
    # In the list, only if it would have changed the verdict.
    assert "Today's count" not in in_the_list(page)


def test_a_verdict_that_today_would_be_another_one_says_so_at_the_top(run: Run) -> None:
    checks = [
        replace(check, value=9.0, holds=False) if check.id == "db-connections" else check
        for check in run.shown[0].result.checks
    ]
    first = in_the_list(seen(failed_with(run, checks)))
    # That the run found 9 is in the list of what failed, just before it.
    said = "Db connections: Today's count gives 2"
    assert f"{said}, and with that the check would have held." in first


def test_so_does_one_that_held(run: Run) -> None:
    """What the run found isn't in the list of what failed, so it is said here."""
    odd = {"db-connections": (False, 2.0), "breaker-limits-calls": (True, 0.5)}
    checks = [
        replace(check, holds=odd[check.id][0], value=odd[check.id][1]) if check.id in odd else check
        for check in run.shown[0].result.checks
    ]
    first = in_the_list(seen(failed_with(run, checks)))
    then, today = "The run measured 0.5 a second.", "Today's count gives 9.7 a second"
    said = f"Breaker limits calls: {then} {today}, and with that the check would have failed."
    assert said in first
    assert "Db connections: " not in first


def test_what_burn_rates_come_to_is_in_the_table(run: Run) -> None:
    page = seen(run)
    assert "that is under 0.5%" in page.folded
    assert "that is 0%" in page.folded


def test_when_it_happened(run: Run) -> None:
    text = seen(run).text
    assert "0:00 08:12:00 Broken" in text
    assert f"+1:02 08:13:02 {FAST} rang" in text
    assert "+3:00 08:15:00 Repaired" in text
    assert "\N{MINUS SIGN}12:00 08:00:00 The clean minutes began" in text


def test_alerts_that_do_not_fit_the_fault(tmp_path: Path) -> None:
    """One was on before it, one never ended, and one that was expected never came."""
    bundle = Bundle(tmp_path / "a-run", ROOT)
    early = "BrowseLatencyFastBurn"
    bundle.add("e03", alerts=[*rang(early, 719.5, 730), *rang(FAST, 780, None)])
    text = seen(load(bundle.finish(), bundle.slos, bundle.experiments)).text
    assert f"+0:01 08:12:01 {early} rang. It had begun before the fault" in text
    assert f"{FAST} rang. It had" not in text
    assert f"{FAST} was still on when nobody looked any more." in text
    assert f"{early} was still on" not in text
    assert f"Named in the experiment's file, and never rang: {SLOW}." in text


def test_what_failed_comes_before_what_nobody_knows(run: Run) -> None:
    checks = [
        replace(check, holds=None) if check.id == "browse-unaffected" else check
        for check in run.shown[0].result.checks
    ]
    page = seen(with_first(run, checks=checks))
    assert page.open.index("breaker-limits-calls") < page.open.index("browse-unaffected")


def test_the_page_needs_nothing_from_anywhere(run: Run) -> None:
    html = make(run, {}).html
    page = Seen(html)
    assert {"script", "link", "img", "iframe", "object", "use", "image"}.isdisjoint(page.tags)
    assert all(link.startswith("#") for link in page.links)
    policy = "default-src 'none'; style-src 'unsafe-inline'"
    assert f'<meta http-equiv="Content-Security-Policy" content="{policy}">' in html
    assert "url(" not in html
    assert "@import" not in html


def test_every_link_leads_somewhere(run: Run) -> None:
    page = seen(run)
    assert len(page.ids) == len(set(page.ids))
    assert {link.removeprefix("#") for link in page.links} <= set(page.ids)


HOSTILE = "<script>alert('x')</script> & \"quoted\" </style>"


def test_no_word_of_the_evidence_is_taken_for_html(run: Run) -> None:
    check = CheckResult(HOSTILE, False, HOSTILE, HOSTILE)
    hostile = with_first(run, reason=HOSTILE, flags=[HOSTILE], checks=[check])
    first, *others = hostile.shown
    first = replace(first, name=HOSTILE, hypothesis=HOSTILE, broke=HOSTILE, missing=[HOSTILE])
    results = run.results.model_copy(
        update={
            "failures": [HOSTILE],
            "without_result": [HOSTILE],
            "alerts_never_rung": [HOSTILE],
            "run": {"commit": HOSTILE, "dirty": True, "url": "javascript:alert(1)"},
            "machine": {"cpu_model": HOSTILE, "cloud": HOSTILE, "os": HOSTILE},
        }
    )
    page = make(replace(hostile, results=results, shown=[first, *others]), {})
    assert "<script" not in page.html
    assert "javascript:" not in page.html
    assert HOSTILE not in page.html
    assert escape(HOSTILE) in page.html.replace("&#34;", "&quot;").replace("&#39;", "&#x27;")
    # Its one style, and nothing that ends it early.
    assert page.html.count("</style>") == 1


NOTE = "Those who had ordered earlier still waited for theirs"


def backlog(run: Run, recovery: float | None, value: float | None, holds: bool | None) -> str:
    result = run.shown[0].result
    measured = "after 151 s" if value else "not in the 212 s that were looked at"
    checks = [
        replace(check, holds=holds, value=value, measured=measured)
        if check.id == "backlog-drains"
        else check
        for check in result.checks
    ]
    numbers = result.numbers.model_copy(update={"seconds_to_recovery": recovery})
    return seen(with_first(run, checks=checks, numbers=numbers)).text


@pytest.mark.parametrize(
    ("recovery", "value", "holds", "words"),
    [
        (7.9, None, False, f"New users were served as before 8 s after the repair. {NOTE}"),
        (0, 150.5, True, f"{NOTE}. The backlog was back to normal 2 min 31 s after the repair"),
    ],
)
def test_who_still_waits_is_told_where_the_number_looks_too_good(
    run: Run, recovery: float, value: float | None, holds: bool, words: str
) -> None:
    assert words in backlog(run, recovery, value, holds)


def test_how_many_still_waited(tmp_path: Path) -> None:
    """The last reading of the 30 s that were judged, and not the last one that there is."""
    bundle = Bundle(tmp_path / "a-run", ROOT)
    # Somebody looked for long enough: an alert was still on.
    bundle.add("e03", alerts=rang(SLOW, 810, 1200))
    run = load(bundle.finish(), bundle.slos, bundle.experiments)
    said = f"at once after the repair. {NOTE}: 2 orders were left 3 min 30 s after the repair"
    assert said in backlog(run, 0, None, False)


def test_who_still_waits_is_told_without_charts(tmp_path: Path) -> None:
    bundle = Bundle(tmp_path / "a-run", ROOT)
    folder = bundle.add("e03")
    run = load(bundle.finish(), bundle.slos, bundle.experiments)
    (folder / "metrics.jsonl.gz").unlink()
    said = f"{NOTE}. Nobody saw the backlog go (not in the 212 s that were looked at)"
    assert said in backlog(run, 0, None, False)


@pytest.mark.parametrize(
    ("recovery", "value", "holds"),
    [
        (0, 18, True),
        (140, 150, True),
        # Nobody knows the one or the other, so there is nothing to compare.
        (None, 150, True),
        (0, None, None),
    ],
)
def test_and_nowhere_else(
    run: Run, recovery: float | None, value: float | None, holds: bool | None
) -> None:
    assert NOTE not in backlog(run, recovery, value, holds)


@pytest.mark.parametrize(
    ("verdict", "badge"),
    [
        ("xfail", "Failed, as expected"),
        ("xpass", "Passed, unexpectedly"),
        ("skipped", "Skipped"),
        ("error", "No verdict"),
    ],
)
def test_every_verdict_has_its_words(run: Run, verdict: Word, badge: str) -> None:
    text = seen(with_first(run, verdict=verdict, reason="breaker-off: it is said here")).text
    assert text.count(badge) == 2
    assert "Breaker-off: it is said here." in text
    # None of these is a pass.
    assert "1 of 2 experiments passed" in text


def test_what_nobody_knows_is_said_and_never_zero(run: Run) -> None:
    result = run.shown[0].result
    timeline = result.timeline.model_copy(
        update={"recovered": None, "seen_gone": None, "alerts": None}
    )
    numbers = result.numbers.model_copy(
        update={"seconds_to_recovery": None, "seconds_to_alert": None}
    )
    checks = [replace(check, holds=None) for check in result.checks]
    results = run.results.model_copy(
        update={"run": None, "machine": None, "alerts_never_rung": None}
    )
    unknown = with_first(run, timeline=timeline, numbers=numbers, checks=checks)
    page = seen(replace(unknown, results=results))
    assert "New users were served as before nobody saw that" in page.text
    # The page explains it only where it uses the word.
    assert "Alert sink" in page.open
    assert "Alert sink" not in seen(run).open
    assert "The first alert rang nobody knows" in page.text
    assert "Nobody saw that everything was whole again." in page.text
    assert "Nobody saw that users were served as before." in page.text
    assert "Nobody knows which alerts rang" in page.text
    assert page.open.count("nobody knows") >= len(checks)
    assert "0 checks held" not in page.folded
    assert "commit not known" in page.text
    assert "Nobody noted which commit ran." in page.text
    assert "Nobody noted which machine it ran on." in page.text
    assert "None" not in page.text


def test_a_variant_is_told_from_the_experiment_itself(run: Run) -> None:
    first, *others = run.shown
    off = "Restart worker with BREAKER=off"
    result = first.result.model_copy(update={"variant": "breaker-off"})
    text = seen(replace(run, shown=[replace(first, result=result, without=off), *others])).text
    assert text.count("Dependency outage, breaker-off") >= 2
    assert "Dependency outage 1 of" not in text
    assert "With a protection switched off: Restart worker with BREAKER=off." in text


def test_a_run_of_one_experiment(tmp_path: Path) -> None:
    bundle = Bundle(tmp_path / "a-run", ROOT)
    bundle.add("e03", too_many_calls)
    text = seen(load(bundle.finish(), bundle.slos, bundle.experiments)).text
    assert "Dependency outage: failed Between the break and the recovery, 1" in text
    assert (
        "orders weren't completed within 30 s. What we didn't expect: The number of calls" in text
    )
    assert "The limit: below 10% of 6 a second before the fault, which is 0.6 a second." in text
    assert "experiments passed" not in text
    assert "The shop didn't do what we expected. 1 of 11 checks didn't hold. Between" in text


def test_one_experiment_that_passed(tmp_path: Path) -> None:
    bundle = Bundle(tmp_path / "a-run", ROOT)
    bundle.add("e13")
    run = load(bundle.finish(), bundle.slos, bundle.experiments)
    text = seen(run).text
    assert "within 30 s. All 6 checks held. In an experiment" in text
    assert "What we didn't expect" not in text
    assert 'class="overview"' not in make(run, {}).html
    assert 'That is what "passed" means here, and not that nobody noticed.' in text


def test_a_reason_that_is_more_than_the_checks_comes_first(tmp_path: Path) -> None:
    """Such as what an experiment was stopped for."""
    bundle = Bundle(tmp_path / "a-run", ROOT)
    bundle.add("e03", too_many_calls)
    run = load(bundle.finish(), bundle.slos, bundle.experiments)
    text = seen(with_first(run, reason="stopped: it burned at 60")).text
    assert "within 30 s. Stopped: it burned at 60. In an experiment" in text
    assert "What we didn't expect" not in text


def test_the_budget_that_cost_most_comes_first(tmp_path: Path) -> None:
    def slow_as_well(fakes: Fakes) -> None:
        fakes.burns["browse-latency"] = 3

    bundle = Bundle(tmp_path / "a-run", ROOT)
    bundle.add("e02", slow_as_well)
    text = seen(load(bundle.finish(), bundle.slos, bundle.experiments)).text
    table = text[text.index("The error budget it used") :]
    assert table.index("process-order-freshness") < table.index("browse-latency")


def test_what_was_lost_is_a_key_figure_also_when_it_is_nothing(run: Run) -> None:
    text = seen(run).text
    said = "Orders lost 0 accepted up to 30 s after the recovery, and never completed"
    # Only the first one has a check for it.
    assert text.count(said) == 1
    checks = [
        replace(check, holds=None, value=None) if check.id == "no-orders-lost" else check
        for check in run.shown[0].result.checks
    ]
    assert "Orders lost nobody knows accepted" in seen(with_first(run, checks=checks)).text


def test_the_key_figures_need_no_burn_rate(run: Run) -> None:
    text = seen(run).text
    said = "of the orders weren't completed within 30 s. The promise allows 1%"
    assert f"In the worst 2 minutes 100% {said}" in text
    [budget] = [n for n, said in enumerate(seen(run).open) if said == "Most error budget used"][:1]
    value, about = seen(run).open[budget + 1 :][:2]
    assert value.endswith("%")
    assert about.startswith("of a month's: ")
    assert about.endswith("orders weren't completed within 30 s")


def test_the_charts_of_what_held_can_wait(run: Run) -> None:
    page = seen(run)
    # Each figure has its title three times: for the eye, for the ear, and for its box.
    assert any("each second, answered or not" in said for said in page.open)
    assert not any(said.startswith("db-connections:") for said in page.open)
    assert any(said.startswith("db-connections:") for said in page.folded)
    # This promise burned, and no check looked at it.
    assert any(said.startswith("process-order-freshness:") for said in page.open)
    assert "4 charts of what held" in page.folded


def test_a_phone_is_told_that_there_is_more_of_a_chart(run: Run) -> None:
    html = make(run, {}).html
    media = html.index("@media (max-width: 60rem)")
    assert "Move the chart sideways" in html[media : media + 200]


def test_the_words_are_explained_by_a_promise_of_this_page(run: Run) -> None:
    text = seen(run).text
    assert (
        "One of the shop's promises, process-order-freshness, says that 99% of all orders are "
        "completed within 30 s. The other 1%, over 30 days" in text
    )
    assert "burns at over 14.4 for the last 2m, and a slow one at over 6 for the last 12m" in text


def without(file: Path, *names: str, job: str | None = None) -> None:
    """Take series out of a recording."""
    with gzip.open(file, "rt", encoding="utf-8") as lines:
        every = [json.loads(line) for line in lines]
    record(
        file,
        (
            series
            for series in every
            if series["metric"]["__name__"] not in names and series["metric"].get("job") != job
        ),
    )


MEMORY = "node_memory_MemAvailable_bytes"


def test_the_least_memory_that_was_left(tmp_path: Path, run: Run) -> None:
    assert (
        "At every reading, the machine had 4.0 GiB of memory to spare, or more." in seen(run).text
    )
    bundle = Bundle(tmp_path / "a-run", ROOT)
    bundle.add("e03")
    without(bundle.add("e13") / "metrics.jsonl.gz", MEMORY)
    made = make(load(bundle.finish(), bundle.slos, bundle.experiments), {})
    text = Seen(made.html).text
    assert "As far as it was read, the machine had 4.0 GiB" in text
    assert "Nobody knows it for Gateway outage." in text
    assert "At every reading" not in text
    assert made.missing == [
        "Gateway outage: The recording says nothing about the machine's memory."
    ]


def test_a_budget_that_is_known_in_part_is_no_whole_one(tmp_path: Path) -> None:
    """Without the users' count, nobody knows what the outage cost."""
    bundle = Bundle(tmp_path / "a-run", ROOT)
    without(bundle.add("e03") / "metrics.jsonl.gz", job="k6")
    text = seen(load(bundle.finish(), bundle.slos, bundle.experiments)).text
    assert "Most error budget used at least 0." in text
    assert "within 30 s. Not known for browse-availability, browse-latency" in text
    assert "In the worst 2 minutes at least 100% of the orders" in text

    # And if what is known is nothing, it isn't "at least 0%".
    bundle = Bundle(tmp_path / "another", ROOT)
    folder = bundle.add("e03")
    without(folder / "metrics.jsonl.gz", "cnpg_orders_due_total", "cnpg_orders_late_total")
    text = seen(load(bundle.finish(), bundle.slos, bundle.experiments)).text
    assert "Most error budget used nobody knows not known for process-order-freshness" in text
    assert "In the worst 2 minutes nobody knows not known for process-order-freshness" in text


def test_every_highest_burn_rate_says_over_how_long(run: Run) -> None:
    """The charts of an SLO without a check are over 30 seconds, and peak elsewhere."""
    page = seen(run)
    named = [said for said in page.open if said.startswith("Highest burn rate")]
    assert len(named) == 2
    assert set(named) == {"Highest burn rate over 2 minutes"}


def test_what_was_never_broken(tmp_path: Path) -> None:
    def not_clean(fakes: Fakes) -> None:
        fakes.trouble["was_clean"] = refuse("an alert is on")

    bundle = Bundle(tmp_path / "a-run", ROOT)
    bundle.add("e03", not_clean)
    run = load(bundle.finish(never_began=["e13-gateway-outage"]), bundle.slos, bundle.experiments)
    text = seen(run).text
    assert "0 of 2 experiments passed" in text
    assert "Skipped" in text
    assert "an alert is on" in text
    assert "It never came to the checks." in text
    assert "e13-gateway-outage It was planned." in text
    assert "The first alert rang" not in text


def test_what_limits_the_numbers(tmp_path: Path, run: Run) -> None:
    text = seen(run).text
    assert "Everything ran on one machine: Apple M5, where Docker has 4 CPUs and 9.8 GiB" in text
    assert "a quick try" not in text
    assert "weren't committed" not in text

    bundle = Bundle(tmp_path / "a-try", ROOT)
    bundle.add("e13", quiet=2)
    tried = load(bundle.finish("k6: 7 requests were dropped"), bundle.slos, bundle.experiments)
    changed = tried.results.model_copy(update={"run": {"commit": "0" * 40, "dirty": True}})
    text = seen(replace(tried, results=changed)).text
    assert "only 2 min had to be clean, not 12" in text
    assert "It ran with changes that weren't committed." in text
    assert "k6: 7 requests were dropped" in text
    # Told once, among the limits, and not again as something to look at.
    assert "a try, and no evidence" not in text


def test_a_recording_that_is_missing_or_cut_off_leaves_the_rest_of_the_page(tmp_path: Path) -> None:
    bundle = Bundle(tmp_path / "a-run", ROOT)
    whole, cut, gone = (bundle.add(number) / "metrics.jsonl.gz" for number in ("e01", "e03", "e13"))
    cut.write_bytes(cut.read_bytes()[:2000])
    gone.unlink()
    made = make(load(bundle.finish(), bundle.slos, bundle.experiments), {})
    page = Seen(made.html)
    assert whole.exists()
    assert "3 of 3 experiments passed" in page.text
    assert page.text.count("Nobody knows who felt it.") == 2
    assert page.tags.count("svg") > 0
    assert [missing.partition(":")[0] for missing in made.missing] == [
        "Dependency outage",
        "Gateway outage",
    ]
    assert all(missing in page.text for missing in made.missing)


def test_a_run_that_was_killed_is_not_said_to_have_gone_well(tmp_path: Path) -> None:
    bundle = Bundle(tmp_path / "a-run", ROOT)
    bundle.add("e03")
    bundle.add("e13")
    made = make(load(bundle.folder, bundle.slos, bundle.experiments), {})
    text = Seen(made.html).text
    assert "This run didn't come to its end, or its results are lost" in text
    assert "Nobody knows how many experiments were planned. 2 of the 2 that are known" in text
    assert "experiments passed" not in text
    assert "Nobody knows what went wrong beside the experiments" in text
    assert "Nothing went wrong" not in text
    assert "Nobody knows. What the alert sink got" in text
    assert len(made.missing) == 1
    assert made.missing[0] in text


def kills(run: Run, done: int, seconds: float) -> str:
    """What the page says about a crash that was stopped after so many kills."""
    first = run.shown[0]
    assert first.fault is not None
    assert first.result.timeline.broke is not None
    broke = [
        step if n < done else step.model_copy(update={"at": None, "ok": None})
        for n, step in enumerate(first.fault.broke)
    ]
    repaired = first.result.timeline.broke + timedelta(seconds=seconds)
    timeline = first.result.timeline.model_copy(update={"repaired": repaired})
    result = first.result.model_copy(update={"timeline": timeline})
    fault = first.fault.model_copy(update={"broke": broke})
    return seen(replace(run, shown=[replace(first, result=result, fault=fault)])).text


def test_what_was_broken_is_what_was_done(tmp_path: Path) -> None:
    """And not what was planned: an experiment can be stopped in the middle."""
    bundle = Bundle(tmp_path / "a-run", ROOT)
    bundle.add("e01")
    run = load(bundle.finish(), bundle.slos, bundle.experiments)
    kill = "Kill the container of one api pod, in turns"
    assert f"{kill}, 6 times in 3 min." in kills(run, 6, 180.3)
    text = kills(run, 2, 40)
    assert f"{kill}. It was cut short: 2 of 6 kills were done, in 40 s instead of 3 min." in text
    assert "6 times" not in text


def test_an_outage_that_was_cut_short(run: Run) -> None:
    first = run.shown[0]
    assert first.result.timeline.broke is not None

    def told(repaired: datetime | None) -> str:
        timeline = first.result.timeline.model_copy(update={"repaired": repaired})
        return seen(with_first(run, timeline=timeline)).text

    drop = "Drop every packet between worker and payments-sim"
    assert f"{drop}, for 3 min." in seen(run).text
    after = first.result.timeline.broke + timedelta(seconds=41)
    assert f"{drop}. It was cut short: it lasted 41 s instead of 3 min." in told(after)
    assert f"{drop}. Nobody knows for how long." in told(None)


def test_what_the_recording_has_not_is_missing(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    def tells(shown: Shown, _: object) -> list[str]:
        return ["It ends too early."] if shown.result.experiment.startswith("e13") else []

    monkeypatch.setattr(series, "missing", tells)
    made = make(run, {})
    assert made.missing == ["Gateway outage: It ends too early."]
    assert "Missing: It ends too early." in Seen(made.html).text


def test_a_promise_that_was_another_one_at_the_time(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    budget, said = series.budget, "by today's SLO file, and the run found another one"
    assert said not in seen(run).text

    def disputed(shown: Shown, slos: Mapping[str, Slo]) -> list[Spent]:
        return [replace(each, disputed=True) for each in budget(shown, slos)]

    monkeypatch.setattr(series, "budget", disputed)
    text = seen(run).text
    assert said in text
    assert "The promise allows 1%, if it is still the one of the run" in text
    assert "weren't completed within 30 s, by today's SLO file" in text


def test_when_it_ran(run: Run) -> None:
    assert run.began is not None
    assert "(1 min 40 s) · commit" in told_when(run, 100)
    # No run is longer than a day, or ends before it begins.
    assert "21 September 2026, 08:00:00 to 09:00:00 UTC · commit" in told_when(run, 90_000)
    assert "08:00:00 to 07:59:00 UTC · commit" in told_when(run, -60)
    assert "Nobody knows when it ran · commit" in seen(replace(run, ended=None)).text
    first = datetime.min.replace(tzinfo=timezone(timedelta(hours=5)))
    assert "Nobody knows when it ran · commit" in seen(replace(run, began=first)).text


def told_when(run: Run, seconds: float) -> str:
    assert run.began is not None
    return seen(replace(run, ended=run.began + timedelta(seconds=seconds))).text


def test_files_that_contradict_each_other_make_no_verdict(run: Run) -> None:
    gateway = replace(run.shown[1], contradictions=["Its verdict is pass, and it isn't."])
    made = make(replace(run, shown=[run.shown[0], gateway]), {})
    page = Seen(made.html)
    assert "0 of 2 experiments passed" in page.text
    assert page.text.count("Contradicts itself Gateway outage") == 2
    assert "Contradiction: Its verdict is pass, and it isn't." in page.text
    assert "Passed" not in page.open
    # The numbers may be what is wrong.
    assert page.open.count("The first alert rang") == 1
    assert "Nobody knows how many minutes were clean before Gateway outage." in page.text
    assert made.missing == ["Gateway outage: Its verdict is pass, and it isn't."]


def test_what_goes_wrong_in_the_charts_costs_only_them(
    run: Run, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def breaks(shown: Shown, _: object) -> list[object]:
        raise RuntimeError("nobody thought of that")

    monkeypatch.setattr(series, "charts", breaks)
    made = make(run, {})
    page = Seen(made.html)
    assert "1 of 2 experiments passed" in page.text
    assert "breaker-limits-calls" in page.open
    assert made.missing == [
        f"{name}: What was measured can't be told: RuntimeError."
        for name in ("Dependency outage", "Gateway outage")
    ]
    assert "nobody thought of that" in capsys.readouterr().err


def test_an_experiment_that_cannot_be_told_costs_only_itself(
    run: Run, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def breaks(result: Result) -> list[str]:
        if result.experiment.startswith("e03"):
            raise RuntimeError("nobody thought of that")
        return []

    monkeypatch.setattr(page, "_unseen", breaks)
    made = make(run, {})
    text = Seen(made.html).text
    assert "1 of 2 experiments passed" in text
    assert "Not shown e03-dependency-outage It can't be told: RuntimeError." in text
    assert "Passed Gateway outage" in text
    assert made.missing == ["e03-dependency-outage: It can't be told: RuntimeError."]
    assert "nobody thought of that" in capsys.readouterr().err


def test_a_wrong_name_in_the_template_is_no_empty_space(
    run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    here = Path(shutil.copytree(page._HERE, tmp_path / "lab_report"))
    template = here / "templates/report.html.j2"
    template.write_text(template.read_text().replace("{{ headline }}", "{{ headlin }}"))
    monkeypatch.setattr(page, "_HERE", here)
    with pytest.raises(UndefinedError, match="headlin"):
        make(run, {})


def test_a_letter_that_no_page_can_show(run: Run) -> None:
    odd = "half \ud800 and \x00 and \u202e turned"
    first = replace(run.shown[0], hypothesis=odd, broke=odd)
    # An alert's name is written into a chart, too.
    timeline = first.result.timeline
    alerts = [ring.model_copy(update={"alert": odd}) for ring in timeline.alerts or []]
    changes = {"timeline": timeline.model_copy(update={"alerts": alerts})}
    first = replace(first, result=first.result.model_copy(update=changes))
    html = make(replace(run, shown=[first]), {}).html
    html.encode()
    assert "half \N{REPLACEMENT CHARACTER} and \N{REPLACEMENT CHARACTER} and" in html
    assert not {"\ud800", "\x00", "\u202e"} & set(html)


def test_what_is_missing_is_not_said_to_be_there(tmp_path: Path, run: Run) -> None:
    said = "The evidence is in the folder e13-gateway-outage next to this page."
    assert said in seen(run).text
    bundle = Bundle(tmp_path / "a-run", ROOT)
    (bundle.add("e13") / "logs/worker.jsonl.gz").unlink()
    text = seen(load(bundle.finish(), bundle.slos, bundle.experiments)).text
    assert said not in text
    assert "The evidence, as far as it is there, is in the folder e13-gateway-outage" in text
    assert "But something is missing or can't be true: see what limits these numbers" in text


def test_a_postmortem_is_linked_from_its_card(run: Run) -> None:
    page = Seen(make(run, {"e03-dependency-outage": "postmortem.md"}).html)
    assert page.links.count("e03-dependency-outage/postmortem.md") == 1
    assert "There is a postmortem , for a person to finish." in page.text
    # A person may have begun one for a run that passed.
    text = Seen(make(run, {"e13-gateway-outage": "postmortem.md"}).html).text
    assert "There is a postmortem as well, although it didn't fail." in text


def test_the_same_run_gives_the_same_bytes(run: Run) -> None:
    """In processes of their own, as a set has another order in each of them."""
    code = (
        "import sys; from pathlib import Path; from lab_report.page import make;"
        "from lab_report.run import load;"
        "sys.stdout.buffer.write(make(load(*map(Path, sys.argv[1:])), {}).html.encode())"
    )
    folders = (run.folder, ROOT / "reliability/slos", ROOT / "experiments")
    command = [sys.executable, "-c", code, *map(str, folders)]
    pages = [
        subprocess.run(
            command,
            env={**os.environ, "PYTHONHASHSEED": seed, "TZ": zone},
            capture_output=True,
            check=True,
        ).stdout
        for seed, zone in (("1", "UTC"), ("2", "Asia/Kolkata"))
    ]
    assert pages[0] == pages[1]
    assert pages[0].decode() == make(run, {}).html
