"""What a person sees, and the exit code that a script sees."""

import json
import os
import signal
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from lab_load import counts, gateway, k6, lab
from lab_load.cli import main
from lab_load.compare import AGREED
from lab_load.prometheus import Prometheus
from lab_load.results import Run, Seen
from lab_load.verdict import Count
from lab_slos.files import Freshness, Slo

RECORDED = json.loads((Path(__file__).parent / "fixtures" / "k6.json").read_text())
SLOS = Path(__file__).parents[3] / "reliability" / "slos"
COUNTED = {
    "browse": Seen(requests=1559, errors=0, unanswered=141, in_time=1418),
    "place-order": Seen(requests=293, errors=0, unanswered=0, in_time=293),
    "view-order": Seen(requests=98, errors=0, unanswered=0, in_time=98),
}


def load(directory: Path, minutes: str = "2") -> int:
    return main(["baseline.js", str(directory), f"--minutes={minutes}", f"--slos={SLOS}"])


@pytest.fixture(autouse=True)
def sigterm() -> Iterator[None]:
    """Puts back what a SIGTERM does to the tests themselves, which main changes."""
    before = signal.getsignal(signal.SIGTERM)
    yield
    signal.signal(signal.SIGTERM, before)


@pytest.mark.parametrize("minutes", ["0", "abc", "-1", "1.5", ""])
def test_minutes_must_be_a_whole_number_above_0(
    minutes: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert load(tmp_path / "run", minutes) == 1
    assert capsys.readouterr().err == (
        f"error: MINUTES must be a whole number above 0, got {minutes!r}\n"
    )
    assert not (tmp_path / "run").exists()


def test_slo_files_that_cannot_be_read(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "browse-latency.yaml").write_text("name: browse-latency\n")
    assert main(["baseline.js", str(tmp_path), "--minutes=1", f"--slos={tmp_path}"]) == 1
    assert "browse-latency.yaml: journey is missing" in capsys.readouterr().err


def seen(_: Prometheus, limits_ms: dict[str, int], run: Run) -> dict[str, Seen]:
    # The end is when k6 had its last answer, not when it was done.
    assert run.ended == RECORDED["endedAt"]
    return {journey: COUNTED[journey] for journey in limits_ms}


def count(monkeypatch: pytest.MonkeyPatch, bad: int, every: int) -> None:
    """From now on, this is what is counted for each SLO."""
    monkeypatch.setattr(counts, "counts", lambda *_: [Count("gateway", bad, every)])


@pytest.fixture
def running_lab(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lab, "gateway", lambda: "127.0.0.1:8080")
    monkeypatch.setattr(lab, "prometheus", lambda: "127.0.0.1:9090")
    monkeypatch.setattr(Prometheus, "check", lambda _: None)
    monkeypatch.setattr(gateway, "seen", seen)
    monkeypatch.setattr(counts, "wait_for_the_last_orders", lambda *_: None)
    # A healthy lab, and enough traffic for every SLO.
    count(monkeypatch, 0, 10_000)


def recorded_run(monkeypatch: pytest.MonkeyPatch, dropped: int = 0) -> None:
    metrics = {
        **RECORDED["metrics"],
        "dropped_iterations{scenario:browse}": {"values": {"count": dropped}},
    }

    def run(*arguments: object) -> Path:
        directory = arguments[-1]
        assert isinstance(directory, Path)
        summary = directory / "k6.json"
        summary.write_text(json.dumps({**RECORDED, "metrics": metrics}))
        return summary

    monkeypatch.setattr(k6, "run", run)


@pytest.mark.usefixtures("running_lab")
def test_a_valid_run_shows_both_sides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    recorded_run(monkeypatch)
    # A gap is a result, so the command succeeds if every promise was kept.
    assert load(tmp_path / "run") == 0
    written = (tmp_path / "run" / "summary.md").read_text()
    assert "| view-order | 120 | 120 | 29 |" in written
    assert "| view-order | requests | 120 | 98 | **+22** |" in written
    assert "| place-order | in time (500 ms) | 58.54% | 100.00% | **-41.46** |" in written
    assert "From 2026-12-24T14:00:03+00:00 to 2026-12-24T14:01:05+00:00." in written
    assert "Not valid" not in written
    assert "| place-order-latency | gateway | 0 | 10,000 | 0.000 | kept |" in written
    # The gateway was away for a while in the run that was recorded. It measured
    # nothing slow, and the page must not read as if all had been well.
    assert (
        "slower for the users than for the gateway: browse, place-order, view-order.**" in written
    )
    shown = capsys.readouterr().out.splitlines()
    assert [line for line in written.splitlines() if line not in shown] == []


@pytest.mark.usefixtures("running_lab")
def test_on_a_good_day_it_was_not_slower_for_the_users(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def agrees(_: Prometheus, __: dict[str, int], run: Run) -> dict[str, Seen]:
        return {journey.name: journey.seen for journey in run.journeys}

    recorded_run(monkeypatch)
    monkeypatch.setattr(gateway, "seen", agrees)
    assert load(tmp_path) == 0
    assert "slower for the users" not in (tmp_path / "summary.md").read_text()


@pytest.mark.usefixtures("running_lab")
def test_a_broken_promise_fails_the_run_and_is_not_called_a_failed_measurement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def counted(_: Prometheus, slo: Slo, run: Run) -> list[Count]:
        assert run.ended == RECORDED["endedAt"]
        return [Count("database", 90 if slo.name == "process-order-freshness" else 0, 3_000)]

    recorded_run(monkeypatch)
    monkeypatch.setattr(counts, "counts", counted)
    assert load(tmp_path) == 1
    assert capsys.readouterr().err == (
        "error: the lab broke its promises: process-order-freshness (burn rate 3.0)\n"
    )
    written = (tmp_path / "summary.md").read_text()
    assert "| process-order-freshness | database | 90 | 3,000 | 3.0 | **BROKEN** |" in written


@pytest.mark.usefixtures("running_lab")
def test_nothing_to_judge_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    recorded_run(monkeypatch)
    count(monkeypatch, 0, 0)
    assert load(tmp_path) == 1
    error = capsys.readouterr().err
    assert error.startswith("error: there is nothing to judge (NO DATA): browse-availability, ")
    assert "broke" not in error


@pytest.mark.usefixtures("running_lab")
def test_a_run_too_short_to_say_anything_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded_run(monkeypatch)
    count(monkeypatch, 1, 120)
    assert load(tmp_path) == 0
    # The run recorded has 120 orders to view, taken here for two minutes' worth.
    written = (tmp_path / "summary.md").read_text()
    assert "| 1 | 120 | 1.6 | too short to say (try `MINUTES=35`) |" in written
    # Each order placed is one to process, and there were 360.
    late = "| process-order-freshness | gateway | 1 | 120 | 0.833 |"
    assert f"{late} too short to say (try `MINUTES=7`) |" in written


@pytest.mark.usefixtures("running_lab")
def test_a_run_of_one_minute_has_no_verdict_and_waits_for_no_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(*_: object) -> None:
        raise AssertionError("it waited, or counted")

    recorded_run(monkeypatch)
    monkeypatch.setattr(counts, "wait_for_the_last_orders", fail)
    monkeypatch.setattr(counts, "counts", fail)
    assert load(tmp_path, minutes="1") == 0
    assert "No verdict on the lab: the first minute isn't judged" in capsys.readouterr().out


@pytest.mark.usefixtures("running_lab")
def test_it_says_what_it_waits_for_and_shows_the_other_tables_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    said = []

    def wait(_: Prometheus, indicator: Freshness, run: Run) -> None:
        assert (indicator.judged_after_seconds, run.ended) == (40, RECORDED["endedAt"])
        said.append(capsys.readouterr().out)

    recorded_run(monkeypatch)
    monkeypatch.setattr(counts, "wait_for_the_last_orders", wait)
    assert load(tmp_path) == 0
    [before] = said
    assert "| view-order | requests | 120 | 98 |" in before
    assert before.endswith("each is judged 40 s after it was placed.\n")


@pytest.mark.usefixtures("running_lab")
@pytest.mark.parametrize(
    ("bad", "said"),
    [
        (0, "error: nobody can say (missing): process-order-freshness\n"),
        (99, "view-order-latency (burn rate 0.990); nobody can say (missing): process-order-fr"),
    ],
)
def test_a_database_that_is_gone_hides_no_other_verdict(
    bad: int,
    said: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(*_: object) -> None:
        raise lab.LoadError("Prometheus couldn't read the database's counts.")

    recorded_run(monkeypatch)
    count(monkeypatch, bad, 10_000)
    monkeypatch.setattr(counts, "wait_for_the_last_orders", fail)
    assert load(tmp_path) == 1
    error = capsys.readouterr().err
    assert said in error
    # It may well be the lab's doing.
    assert "not the lab" not in error
    written = (tmp_path / "summary.md").read_text()
    assert "| process-order-freshness | - | - | - | - | **missing** |" in written
    assert "missing:** Prometheus couldn't read the database's counts." in written
    assert f"| view-order-latency | gateway | {bad} | 10,000 |" in written


@pytest.mark.usefixtures("running_lab")
def test_without_the_gateways_side_the_users_side_is_kept_and_the_run_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(*_: object) -> dict[str, Seen]:
        raise lab.LoadError("Prometheus doesn't answer.")

    recorded_run(monkeypatch)
    monkeypatch.setattr(gateway, "seen", fail)
    assert load(tmp_path) == 1
    written = (tmp_path / "summary.md").read_text()
    assert "| view-order | 120 | 120 | 29 |" in written
    assert "Missing" in written
    assert "Prometheus doesn't answer." in written
    assert AGREED not in written
    assert "No verdict on the lab: the gateway's side is missing." in written
    assert "**BROKEN**" not in written
    assert "the measurement failed, not the lab" in capsys.readouterr().err


def test_without_a_prometheus_no_traffic_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def run(*_: object) -> Path:
        raise AssertionError("k6 was started")

    monkeypatch.setattr(lab, "gateway", lambda: "127.0.0.1:8080")
    # Nothing listens on port 0.
    monkeypatch.setattr(lab, "prometheus", lambda: "127.0.0.1:0")
    monkeypatch.setattr(k6, "run", run)
    assert load(tmp_path) == 1
    assert "Prometheus doesn't answer" in capsys.readouterr().err


@pytest.mark.usefixtures("running_lab")
def test_an_invalid_run_fails_and_says_so_in_its_file_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    recorded_run(monkeypatch, dropped=7)
    # Even if the lab broke every promise: under another load, it might not have.
    count(monkeypatch, 5_000, 10_000)
    assert load(tmp_path) == 1
    written = (tmp_path / "summary.md").read_text()
    assert "browse: 7 due but never sent" in written
    assert "No verdict on the lab: the traffic wasn't sent as planned." in written
    assert "**BROKEN**" not in written
    error = capsys.readouterr().err
    assert "the measurement failed, not the lab" in error
    assert "promises" not in error


@pytest.mark.usefixtures("running_lab")
def test_a_failed_run_removes_the_page_of_an_earlier_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: object) -> Path:
        raise lab.LoadError("k6 left no result")

    recorded_run(monkeypatch)
    assert load(tmp_path) == 0
    monkeypatch.setattr(k6, "run", fail)
    assert load(tmp_path) == 1
    assert not (tmp_path / "summary.md").exists()


@pytest.mark.usefixtures("running_lab")
def test_a_sigterm_leaves_no_k6_behind(
    stand_in: Callable[[str, str], None], tmp_path: Path
) -> None:
    # The pause: see test_ctrl_c_leaves_no_k6_behind.
    stand_in(
        "k6", f'echo $$ >"{tmp_path}/pid"\n/bin/sleep 0.2\nkill -TERM $PPID\nexec /bin/sleep 60'
    )
    with pytest.raises(SystemExit, match="stopped before the end"):
        load(tmp_path)
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)


@pytest.mark.usefixtures("running_lab")
def test_a_second_sigterm_leaves_no_k6_behind_either(
    stand_in: Callable[[str, str], None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kill = subprocess.Popen.kill

    def told_again(process: subprocess.Popen[bytes]) -> None:
        # In the moment before the clean-up reaches k6.
        os.kill(os.getpid(), signal.SIGTERM)
        kill(process)

    monkeypatch.setattr(subprocess.Popen, "kill", told_again)
    stand_in(
        "k6", f'echo $$ >"{tmp_path}/pid"\n/bin/sleep 0.2\nkill -TERM $PPID\nexec /bin/sleep 60'
    )
    with pytest.raises(SystemExit, match="stopped before the end"):
        load(tmp_path)
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)


@pytest.mark.usefixtures("running_lab")
def test_a_sigterm_while_it_waits_for_the_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded_run(monkeypatch)
    monkeypatch.setattr(
        counts, "wait_for_the_last_orders", lambda *_: os.kill(os.getpid(), signal.SIGTERM)
    )
    with pytest.raises(SystemExit, match="stopped before the end"):
        load(tmp_path)
    # What was known by then is on the page.
    assert "What the users saw" in (tmp_path / "summary.md").read_text()
