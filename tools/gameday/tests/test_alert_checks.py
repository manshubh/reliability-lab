"""An alert that is missing, late, lost, unexpected or still on is never taken for good news."""

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from lab_gameday import sink
from lab_gameday.alerts import SinkAlerts
from lab_gameday.files import load, read_names
from lab_gameday.model import STANDARD_CHECKS
from lab_gameday.outcome import CheckResult
from lab_gameday.seams import LabError
from lab_load.lab import LoadError
from lab_load.prometheus import Prometheus

ROOT = Path(__file__).parents[3]
NAMES = read_names(ROOT / "reliability/slos", ROOT / "reliability/alerts", ROOT / "app/deploy/base")
[E03] = load(ROOT / "experiments/e03-dependency-outage.yaml", NAMES)
FAST, SLOW = "ProcessOrderFreshnessFastBurn", "ProcessOrderFreshnessSlowBurn"

# What the sink got in a run of E03 that went well: FAST from 75 s after the break to
# 255 s, SLOW from 100 s to 329 s.
LINES = (Path(__file__).parent / "fixtures" / "sink-e03.jsonl").read_text()
BROKE = datetime(2027, 1, 15, 8, tzinfo=UTC).timestamp()
RECOVERED = BROKE + 185


def at(seconds: float) -> str:
    return datetime.fromtimestamp(BROKE + seconds, UTC).isoformat()


class Lab(Prometheus):
    """An alert sink, a Prometheus and a clock. What will come later can't be read yet."""

    def __init__(self) -> None:
        self.now = BROKE + 260
        self.deliveries = [json.loads(line) for line in LINES.splitlines()]
        # What fires in Prometheus, and until when.
        self.fires = {FAST: BROKE + 240, SLOW: BROKE + 320}
        self.trouble: Callable[[], object] = lambda: None

    def sink(self, _: str, __: str, path: str) -> str:
        self.trouble()
        since = datetime.fromisoformat(path.removeprefix("/alerts?since="))
        until = datetime.fromtimestamp(self.now, UTC)
        return "".join(
            json.dumps(record) + "\n"
            for record in self.deliveries
            if since <= datetime.fromisoformat(record["received_at"]) <= until
        )

    def series(self, selector: str, since: float) -> Any:
        assert (selector, since) == ('ALERTS{alertstate="firing"}', BROKE)
        return [
            {
                "metric": {"alertname": name},
                "values": [[BROKE + 95, "1"], [min(end, self.now), "1"]],
            }
            for name, end in self.fires.items()
        ]

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float, /) -> None:
        self.now += seconds

    def asked(self, check: str, **changes: Any) -> CheckResult:
        """What a check says of E03, with every alert in its file changed so."""
        expected = [alert.model_copy(update=changes) for alert in E03.alerts]
        return SinkAlerts(ROOT, self, self).result(check, expected, BROKE, RECOVERED)

    def loses(self, alert: str, *statuses: str) -> None:
        self.deliveries = [
            record
            for record in self.deliveries
            if record["labels"]["alertname"] != alert or record["status"] not in statuses
        ]


@pytest.fixture
def lab(monkeypatch: pytest.MonkeyPatch) -> Lab:
    lab = Lab()
    monkeypatch.setattr(sink, "service", lab.sink)
    return lab


def test_both_alerts_did_their_job(lab: Lab) -> None:
    ended = lab.asked("alerts-resolved")
    assert (ended.holds, ended.value) == (True, 144)
    assert ended.measured == f"the last, {SLOW}, 144 s after the recovery"
    assert lab.now < BROKE + 335, "it waits for the last end, and no longer"

    results = {check: lab.asked(check) for check in STANDARD_CHECKS}
    assert all(result.holds for result in results.values()), results
    assert results["alerts-fired"].measured == f"{FAST} after 75 s, {SLOW} after 100 s"
    assert results["alerts-fired"].value == 100
    assert results["no-unexpected-alerts"].value == 0


def test_an_alert_that_the_file_does_not_name(lab: Lab) -> None:
    lab.now += 100
    only_fast = [alert for alert in E03.alerts if alert.alert == FAST]
    checks = SinkAlerts(ROOT, lab, lab)
    found = checks.result("no-unexpected-alerts", only_fast, BROKE, RECOVERED)
    assert (found.holds, found.value) == (False, 1)
    assert found.measured == f"1 rang that nobody expected: {SLOW} after 100 s"


def test_an_optional_alert_may_ring_and_does_not_have_to(lab: Lab) -> None:
    assert lab.asked("no-unexpected-alerts", optional=True).holds
    lab.deliveries.clear()
    # Nobody else would tell that it got lost.
    assert not lab.asked("no-unexpected-alerts", optional=True).holds
    lab.fires.clear()
    assert lab.asked("alerts-fired", optional=True).holds


@pytest.mark.parametrize(
    ("fires", "said"),
    [(True, "fired in Prometheus, and never reached the sink"), (False, "didn't start to ring")],
)
def test_an_alert_that_nobody_was_told_of_is_missing(lab: Lab, fires: bool, said: str) -> None:
    lab.now += 100
    lab.loses(SLOW, "firing", "resolved")
    if not fires:
        del lab.fires[SLOW]
    found = lab.asked("alerts-fired")
    assert (found.holds, found.value) == (False, None)
    assert found.measured == f"{FAST} after 75 s, {SLOW} {said}"


def test_a_sink_that_lost_its_record_knows_nothing(lab: Lab) -> None:
    """Its pod was replaced. The end that comes later must not pass for the first delivery."""
    lab.now += 100
    lab.loses(FAST, "firing")
    found = lab.asked("alerts-fired")
    assert found.holds is None
    assert found.measured == f"not known: the sink knows that {FAST} ended, and not that it began"


def test_an_unexpected_alert_that_got_lost_is_noticed_too(lab: Lab) -> None:
    lab.fires["BrowseLatencyFastBurn"] = BROKE + 100
    found = lab.asked("no-unexpected-alerts")
    assert (found.holds, found.value) == (False, 1)
    assert "BrowseLatencyFastBurn, which never reached the sink" in found.measured


def test_too_late_is_not_in_time(lab: Lab) -> None:
    found = lab.asked("alerts-fired", within=99)
    assert (found.holds, found.value) == (False, 100)


def test_what_was_on_before_the_break(lab: Lab) -> None:
    fast, slow, *_ = lab.deliveries
    # Over by then, and only the news came later: it isn't the experiment's.
    ended = fast | {"status": "resolved", "starts_at": at(-300), "ends_at": at(-2)}
    lab.deliveries = [ended | {"received_at": at(5)}]
    lab.fires.clear()
    assert lab.asked("alerts-resolved").measured == "no alert rang"
    # Still on: it is, but no fault rings an alert before it is there.
    lab.deliveries = [slow | {"received_at": at(-3), "starts_at": at(-8)}]
    assert f"{SLOW} didn't start to ring" in lab.asked("alerts-fired").measured
    checks = SinkAlerts(ROOT, lab, lab)
    found = checks.result("no-unexpected-alerts", [], BROKE, RECOVERED)
    assert found.measured == f"1 rang that nobody expected: {SLOW} since before"


def end_heard(seconds: float) -> Callable[[Lab], None]:
    return lambda lab: lab.deliveries[-1].update(received_at=at(seconds))


def end_lost(lab: Lab) -> None:
    lab.loses(SLOW, "resolved")


def fast_rings_again(lab: Lab) -> None:
    lab.deliveries.insert(3, lab.deliveries[0] | {"received_at": at(300), "starts_at": at(295)})


def goes_on_and_nobody_knows(lab: Lab) -> None:
    lab.loses(SLOW, "firing", "resolved")
    lab.fires[SLOW] = BROKE + 900


@pytest.mark.parametrize(
    ("happens", "holds", "value", "said"),
    [
        (end_heard(260), True, 75, f"the last, {SLOW}, 75 s after the recovery"),
        (end_heard(185 + 180), True, 180, "180 s after the recovery"),
        (end_heard(185 + 182), False, None, f"still on 180 s after the recovery: {SLOW}"),
        (end_lost, False, None, f"still on 180 s after the recovery: {SLOW}"),
        (fast_rings_again, False, None, f"still on 180 s after the recovery: {FAST}"),
        (goes_on_and_nobody_knows, False, None, f"still on 180 s after the recovery: {SLOW}"),
    ],
)
def test_the_last_alert_has_to_end(
    lab: Lab, happens: Callable[[Lab], None], holds: bool, value: float | None, said: str
) -> None:
    happens(lab)
    found = lab.asked("alerts-resolved")
    assert (found.holds, found.value) == (holds, value), found
    assert re.search(said, found.measured)


def test_an_end_that_is_known_but_came_too_late(lab: Lab) -> None:
    lab.now += 200
    end_heard(185 + 182)(lab)
    found = lab.asked("alerts-resolved")
    assert (found.holds, found.value) == (False, 182)


def test_all_had_ended_before_the_recovery(lab: Lab) -> None:
    lab.now += 200
    found = SinkAlerts(ROOT, lab, lab).result("alerts-resolved", E03.alerts, BROKE, BROKE + 400)
    assert (found.holds, found.value) == (True, 0)


@pytest.mark.parametrize("check", STANDARD_CHECKS)
@pytest.mark.parametrize("silent", ["the sink", "Prometheus"])
def test_no_answer_is_not_no_alert(lab: Lab, check: str, silent: str) -> None:
    def refuse(*_: object, **__: object) -> None:
        # As long as it can take until both have been given up on.
        lab.now += 20
        raise LabError("no answer") if silent == "the sink" else LoadError("no answer")

    if silent == "the sink":
        lab.trouble = refuse
    else:
        lab.series = refuse  # type: ignore[method-assign]
    began = lab.now = RECOVERED
    found = lab.asked(check)
    assert (found.holds, found.value) == (None, None)
    assert found.measured == "not known: no answer"
    # The step's own limit is a minute, and three more for the one that waits.
    assert lab.now - began < (240 if check == "alerts-resolved" else 60)


def test_one_missing_answer_is_asked_for_again(lab: Lab) -> None:
    def once() -> None:
        lab.trouble = lambda: None
        raise LabError("no answer")

    lab.trouble = once
    assert lab.asked("alerts-fired").holds


@pytest.mark.parametrize(
    ("field", "value", "check", "said"),
    [
        ("labels", {"severity": "loud"}, "alerts-complete", "severity must be page or ticket"),
        ("annotations", {"summary": ""}, "alerts-complete", "annotation summary is missing"),
        ("annotations", {"dashboard_url": ""}, "alerts-complete", "dashboard_url is missing"),
        ("annotations", {"runbook_url": ""}, "alerts-complete", "runbook_url is missing"),
        ("annotations", {"runbook_url": ""}, "runbook-resolves", "there is no link"),
        ("annotations", {"runbook_url": "https://example.com"}, "runbook-resolves", "no runbook"),
    ],
)
def test_an_alert_that_leaves_somebody_alone(
    lab: Lab, field: str, value: dict[str, str], check: str, said: str
) -> None:
    lab.deliveries[0][field] |= value
    found = lab.asked(check)
    assert found.holds is False
    assert found.measured.startswith(f"{FAST}: ")
    assert said in found.measured
    assert SLOW not in found.measured


def test_a_runbook_without_a_heading(lab: Lab, tmp_path: Path) -> None:
    pages = tmp_path / "docs/runbooks"
    pages.mkdir(parents=True)
    page = (ROOT / "docs/runbooks/ProcessOrderFreshness.md").read_text()
    (pages / "ProcessOrderFreshness.md").write_text(page.replace("## Mitigation", "## Fix"))
    checks = SinkAlerts(tmp_path, lab, lab)
    found = checks.result("runbook-resolves", E03.alerts, BROKE, RECOVERED)
    assert found.holds is False
    assert "the heading '## Mitigation' is missing" in found.measured


@pytest.mark.parametrize("check", ["alerts-complete", "runbook-resolves"])
def test_without_an_alert_nothing_was_tried_and_it_says_so(lab: Lab, check: str) -> None:
    lab.deliveries.clear()
    lab.fires.clear()
    found = lab.asked(check)
    assert (found.holds, found.measured) == (True, "nothing to look at: no alert rang")
