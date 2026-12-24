"""What is read from a summary recorded in the lab, and when a run is refused."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lab_load.results import Latency, problems, read, table

# Two minutes of traffic, with api scaled to 0 for 20 s of them. Only the
# metrics that are read, and the totals of two of them.
RECORDED = Path(__file__).parent / "fixtures" / "k6.json"


def test_each_journey_has_its_own_numbers() -> None:
    browse, place, view = read(RECORDED)
    assert (browse.name, browse.planned, browse.sent) == ("browse", 3840, 3840)
    assert (place.name, place.planned, place.sent) == ("place-order", 720, 720)
    assert (view.name, view.planned, view.sent) == ("view-order", 240, 240)
    assert [j.failed for j in (browse, place, view)] == [676, 128, 42]
    assert browse.latency is not None
    assert browse.latency.p50 < browse.latency.p99 < browse.latency.slowest


def test_failed_requests_are_a_result() -> None:
    assert problems(read(RECORDED)) == []


def test_one_dropped_request_makes_a_run_invalid() -> None:
    browse, place, view = read(RECORDED)
    (problem,) = problems([browse, replace(place, dropped=1, sent=place.planned - 1), view])
    assert problem.startswith("place-order: 1 due but never sent")


def test_a_journey_must_send_95_percent_of_its_plan() -> None:
    _, _, view = read(RECORDED)
    assert problems([replace(view, sent=228)]) == []
    (problem,) = problems([replace(view, sent=227)])
    assert problem == "view-order: 227 of 240 requests were sent, less than 95%"


def test_no_latency_when_nothing_worked(tmp_path: Path) -> None:
    recorded = json.loads(RECORDED.read_text())
    recorded["metrics"]["http_req_failed{scenario:browse}"]["values"]["passes"] = 3840
    summary = tmp_path / "k6.json"
    summary.write_text(json.dumps(recorded))
    browse, *_ = read(summary)
    assert browse.latency is None
    assert table([browse]).endswith("| browse | 3,840 | 3,840 | 3,840 | - | - | - |")


def test_a_row_of_the_table() -> None:
    browse, *_ = read(RECORDED)
    row = table([replace(browse, latency=Latency(p50=1.84, p99=1015.0, slowest=15002.04))])
    assert row.endswith("| browse | 3,840 | 3,840 | 676 | 1.8 ms | 1,015.0 ms | 15,002.0 ms |")


def test_a_summary_without_a_journey_is_an_error(tmp_path: Path) -> None:
    recorded = json.loads(RECORDED.read_text())
    del recorded["metrics"]["dropped_iterations{scenario:browse}"]
    summary = tmp_path / "k6.json"
    summary.write_text(json.dumps(recorded))
    with pytest.raises(KeyError, match="dropped_iterations"):
        read(summary)
