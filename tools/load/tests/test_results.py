"""What is read from a summary recorded in the lab, and when a run is refused."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lab_load.results import Latency, Seen, problems, read, table

# A minute of traffic, with the gateway scaled to 0 for 20 s of it. Only the
# metrics that are read, and the totals of two of them. preparedAt and endedAt
# were added by hand.
RECORDED = Path(__file__).parent / "fixtures" / "k6.json"


def test_each_journey_has_its_own_numbers() -> None:
    browse, place, view = read(RECORDED).journeys
    assert (browse.name, browse.planned, browse.sent) == ("browse", 1920, 1920)
    assert (place.name, place.planned, place.sent) == ("place-order", 360, 360)
    assert (view.name, view.planned, view.sent) == ("view-order", 120, 120)
    assert [j.failed for j in (browse, place, view)] == [461, 85, 29]
    assert browse.latency is not None
    assert browse.latency.p50 < browse.latency.p99 < browse.latency.slowest


def test_what_the_users_saw_in_the_terms_of_the_slos() -> None:
    run = read(RECORDED)
    browse, *_ = run.journeys
    # A third of those served had waited for the gateway to come back.
    assert browse.seen == Seen(requests=1920, errors=0, unanswered=461, in_time=859)
    assert (run.prepared, run.started, run.ended) == (1798120793.99, 1798120803.993, 1798120865.16)


def test_a_5xx_is_told_from_no_answer(tmp_path: Path) -> None:
    recorded = json.loads(RECORDED.read_text())
    recorded["metrics"]["http_reqs{scenario:browse,status:0}"]["values"]["count"] = 400
    summary = tmp_path / "k6.json"
    summary.write_text(json.dumps(recorded))
    browse, *_ = read(summary).journeys
    assert (browse.seen.errors, browse.seen.unanswered) == (61, 400)


def test_failed_requests_are_a_result() -> None:
    assert problems(read(RECORDED), minutes=1) == []


def test_one_dropped_request_makes_a_run_invalid() -> None:
    run = read(RECORDED)
    browse, place, view = run.journeys
    one_less = replace(place, dropped=1, sent=place.planned - 1)
    (problem,) = problems(replace(run, journeys=[browse, one_less, view]), minutes=1)
    assert problem.startswith("place-order: 1 due but never sent")


def test_a_journey_must_send_95_percent_of_its_plan() -> None:
    run = read(RECORDED)
    _, _, view = run.journeys
    assert problems(replace(run, journeys=[replace(view, sent=114)]), minutes=1) == []
    (problem,) = problems(replace(run, journeys=[replace(view, sent=113)]), minutes=1)
    assert problem == "view-order: 113 of 120 requests were sent, less than 95%"


def test_a_run_must_not_take_30_s_longer_than_planned() -> None:
    # A Mac slept for nine minutes in the middle of a run of one. k6 went on
    # afterwards, and sent every request.
    run = read(RECORDED)
    assert problems(replace(run, ended=run.started + 90), minutes=1) == []
    (problem,) = problems(replace(run, ended=run.started + 598.2), minutes=1)
    assert problem.startswith("it took 598 s instead of 60")
    assert "asleep" in problem
    # A long run gets no more time than a short one.
    assert problems(replace(run, ended=run.started + 1830), minutes=30) == []
    assert len(problems(replace(run, ended=run.started + 1831), minutes=30)) == 1


def test_no_latency_when_nothing_worked(tmp_path: Path) -> None:
    recorded = json.loads(RECORDED.read_text())
    recorded["metrics"]["http_req_failed{scenario:browse}"]["values"]["passes"] = 1920
    summary = tmp_path / "k6.json"
    summary.write_text(json.dumps(recorded))
    browse, *_ = read(summary).journeys
    assert browse.latency is None
    assert table([browse]).endswith("| browse | 1,920 | 1,920 | 1,920 | - | - | - |")


def test_a_row_of_the_table() -> None:
    browse, *_ = read(RECORDED).journeys
    row = table([replace(browse, latency=Latency(p50=1.84, p99=1015.0, slowest=15002.04))])
    assert row.endswith("| browse | 1,920 | 1,920 | 461 | 1.8 ms | 1,015.0 ms | 15,002.0 ms |")


def test_a_summary_without_a_journey_is_an_error(tmp_path: Path) -> None:
    recorded = json.loads(RECORDED.read_text())
    del recorded["metrics"]["dropped_iterations{scenario:browse}"]
    summary = tmp_path / "k6.json"
    summary.write_text(json.dumps(recorded))
    with pytest.raises(KeyError, match="dropped_iterations"):
        read(summary)
