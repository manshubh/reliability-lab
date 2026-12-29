"""What a person sees, and the exit code that a script sees."""

import gzip
import json
import os
import signal
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from lab_budget import machine
from lab_load import counts, gateway, k6, lab, ran_on, recording
from lab_load.cli import main
from lab_load.compare import AGREED
from lab_load.prometheus import Prometheus
from lab_load.ran_on import Use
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


def load(directory: Path, *options: str, minutes: str = "2") -> int:
    slos = f"--slos={SLOS}"
    return main(["run", "baseline.js", str(directory), f"--minutes={minutes}", slos, *options])


@pytest.fixture(autouse=True)
def signals() -> Iterator[None]:
    """Puts back what the two signals do to the tests themselves, which main changes."""
    before = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGHUP)}
    # The tests may run under nohup. And if main didn't take this one, it would
    # end them all. As a Ctrl-C, it only fails the test.
    signal.signal(signal.SIGHUP, signal.default_int_handler)
    yield
    for number, handler in before.items():
        signal.signal(number, handler)


@pytest.mark.usefixtures("running_lab")
@pytest.mark.parametrize("value", ["", "Warn", "ignore", "0"])
def test_an_unknown_way_to_take_a_broken_promise_is_refused_before_the_traffic(
    value: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert load(tmp_path / "run", f"--on-broken={value}") == 1
    assert capsys.readouterr().err == f"error: ON_BROKEN must be fail or warn, got {value!r}\n"
    assert not (tmp_path / "run").exists()


@pytest.mark.parametrize("minutes", ["0", "abc", "-1", "1.5", ""])
def test_minutes_must_be_a_whole_number_above_0(
    minutes: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert load(tmp_path / "run", minutes=minutes) == 1
    assert capsys.readouterr().err == (
        f"error: MINUTES must be a whole number above 0, got {minutes!r}\n"
    )
    assert not (tmp_path / "run").exists()


def test_slo_files_that_cannot_be_read(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "browse-latency.yaml").write_text("name: browse-latency\n")
    assert main(["run", "baseline.js", str(tmp_path), "--minutes=1", f"--slos={tmp_path}"]) == 1
    assert "browse-latency.yaml: journey is missing" in capsys.readouterr().err


def seen(_: Prometheus, limits_ms: dict[str, int], run: Run) -> dict[str, Seen]:
    # The end is when k6 had its last answer, not when it was done.
    assert run.ended == RECORDED["endedAt"]
    return {journey: COUNTED[journey] for journey in limits_ms}


def count(monkeypatch: pytest.MonkeyPatch, bad: int, every: int) -> None:
    """From now on, this is what is counted for each SLO."""
    monkeypatch.setattr(counts, "counts", lambda *_: [Count("gateway", bad, every)])


def save(prometheus: Prometheus, file: Path, since: float) -> str:
    # From the pause before the start on.
    assert since == RECORDED["preparedAt"]
    file.write_bytes(b"recorded")
    return "4,812 series"


ON = {"cpu_model": "AMD EPYC 9V45", "cloud": "Azure", "cpus": 4, "memory_bytes": 16766038016}


@pytest.fixture
def running_lab(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine, "run", lambda: {"commit": "c787ef0b937d777cd00c", "dirty": False})
    monkeypatch.setattr(machine, "machine", lambda: ON)
    monkeypatch.setattr(ran_on, "use", lambda *_: Use(4, 1.83, 0.42, 9.4 * 2**30))
    monkeypatch.setattr(lab, "gateway", lambda: "127.0.0.1:8080")
    monkeypatch.setattr(lab, "prometheus", lambda: "127.0.0.1:9090")
    monkeypatch.setattr(Prometheus, "check", lambda _: None)
    monkeypatch.setattr(gateway, "seen", seen)
    monkeypatch.setattr(counts, "wait_for_the_last_orders", lambda *_: None)
    monkeypatch.setattr(recording, "save", save)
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
        # Before the traffic starts, it is known what it runs on.
        assert json.loads((directory / "run.json").read_text())["machine"] == ON
        assert "on AMD EPYC 9V45 (Azure)" in (directory / "summary.md").read_text()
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
    assert json.loads((tmp_path / "run" / "run.json").read_text())["minutes"] == 2
    assert "1.83 of the machine's 4 cores were busy on average, and 0.42 were stolen" in written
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
    assert "`metrics.jsonl.gz`: 4,812 series" in written
    assert (tmp_path / "run" / "metrics.jsonl.gz").read_bytes() == b"recorded"
    title, *rest = written.splitlines()
    assert title == "# The lab kept its promises"
    said = capsys.readouterr()
    assert [line for line in rest if line not in said.out.splitlines()] == []
    # Only when each promise was judged, and kept.
    assert said.err == ""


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
    assert written.startswith(
        "# The lab broke its promises: process-order-freshness (burn rate 3.0)\n"
    )
    assert "| process-order-freshness | database | 90 | 3,000 | 3.0 | **BROKEN** |" in written
    # It is kept above all when something went wrong.
    assert (tmp_path / "metrics.jsonl.gz").exists()


BROKEN = "the lab broke its promises: browse-availability (burn rate 4.0)"


@pytest.mark.usefixtures("running_lab")
@pytest.mark.parametrize("on_broken", ["fail", "warn"])
@pytest.mark.parametrize(
    ("browse", "orders", "saved", "said"),
    [
        # Nothing but a broken promise: only this one may pass.
        ((200, 10_000), (0, 10_000), True, BROKEN),
        (
            (200, 10_000),
            (0, 0),
            True,
            f"{BROKEN}; there is nothing to judge (NO DATA): process-order-freshness",
        ),
        (
            (200, 10_000),
            None,
            True,
            f"{BROKEN}; nobody can say (missing): process-order-freshness",
        ),
        ((200, 10_000), (0, 10_000), False, f"{BROKEN}; the recording is missing"),
        (
            (0, 10_000),
            (0, 0),
            True,
            "there is nothing to judge (NO DATA): process-order-freshness",
        ),
        ((0, 10_000), None, True, "nobody can say (missing): process-order-freshness"),
        (
            (0, 10_000),
            (0, 10_000),
            False,
            "the measurement failed, not the lab: the recording is missing",
        ),
    ],
)
def test_a_warning_is_for_a_broken_promise_and_nothing_else(
    on_broken: str,
    browse: tuple[int, int],
    orders: tuple[int, int] | None,
    saved: bool,
    said: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def counted(_: Prometheus, slo: Slo, __: Run) -> list[Count]:
        if slo.name == "process-order-freshness":
            if orders is None:
                raise lab.LoadError("Prometheus couldn't read it.")
            return [Count("database", *orders)]
        return [Count("gateway", *(browse if slo.name == "browse-availability" else (0, 10_000)))]

    def fail(*_: object, **__: object) -> str:
        raise lab.LoadError("No space left on device.")

    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "step_summary"))
    recorded_run(monkeypatch)
    monkeypatch.setattr(counts, "counts", counted)
    if not saved:
        monkeypatch.setattr(recording, "save", fail)
    passes = on_broken == "warn" and said == BROKEN
    assert load(tmp_path, f"--on-broken={on_broken}") == (0 if passes else 1)
    shown = capsys.readouterr()
    assert shown.err == f"{'warning' if passes else 'error'}: {said}\n"
    assert f"\n::{'warning' if passes else 'error'}::{said}\n" in shown.out
    # Whatever the exit code, the first line of the page is the same.
    title = (tmp_path / "step_summary").read_text().splitlines()[0]
    assert title.lower() == f"# {said}".lower()


@pytest.mark.usefixtures("running_lab")
@pytest.mark.parametrize("on_broken", ["fail", "warn"])
def test_a_failed_measurement_fails_the_run_in_any_case(
    on_broken: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Broken as it looks, under another load it might not have been.
    count(monkeypatch, 5_000, 10_000)
    recorded_run(monkeypatch, dropped=7)
    assert load(tmp_path, f"--on-broken={on_broken}") == 1


@pytest.mark.usefixtures("running_lab")
def test_in_a_workflow_the_run_s_page_has_it_all_and_the_reason_stands_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    github = tmp_path / "step_summary"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(github))
    recorded_run(monkeypatch)
    assert load(tmp_path) == 0
    assert github.read_text() == (tmp_path / "summary.md").read_text()
    assert "::" not in capsys.readouterr().out
    count(monkeypatch, 90, 9_000)
    assert load(tmp_path) == 1
    assert github.read_text() == (tmp_path / "summary.md").read_text()
    [annotation] = [s for s in capsys.readouterr().out.splitlines() if s.startswith("::")]
    assert annotation.startswith(
        "::error::the lab broke its promises: browse-availability (burn rate 2.0), browse-lat"
    )
    # Before there is a page, too.
    assert load(tmp_path, minutes="ten") == 1
    assert capsys.readouterr().out == "::error::MINUTES must be a whole number above 0, got 'ten'\n"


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
def test_a_run_too_short_to_say_anything_succeeds_but_not_in_silence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "step_summary"))
    recorded_run(monkeypatch)
    count(monkeypatch, 1, 120)
    assert load(tmp_path) == 0
    # The run recorded has 120 orders to view, taken here for two minutes' worth.
    written = (tmp_path / "summary.md").read_text()
    # Not that they were kept.
    short = "o promise was broken, but the run was too short to say for browse-availability, "
    assert written.startswith(f"# N{short}")
    said = capsys.readouterr()
    assert said.err.startswith(f"warning: n{short}")
    assert f"\n::warning::n{short}" in said.out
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
    said = capsys.readouterr()
    assert "No verdict on the lab: the first minute isn't judged" in said.out
    assert said.err.startswith("warning: no verdict: the first minute isn't judged")
    assert (tmp_path / "summary.md").read_text().startswith("# No verdict: the first minute isn't")
    assert (tmp_path / "metrics.jsonl.gz").exists()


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
@pytest.mark.parametrize(
    ("bad", "said"),
    [
        (0, "the measurement failed, not the lab: the recording is missing"),
        (99, "view-order-latency (burn rate 0.990); the recording is missing"),
    ],
)
def test_a_recording_that_cannot_be_saved_fails_the_run(
    bad: int,
    said: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(*_: object, **__: object) -> str:
        raise lab.LoadError("No space left on device.")

    recorded_run(monkeypatch)
    count(monkeypatch, bad, 10_000)
    monkeypatch.setattr(recording, "save", fail)
    assert load(tmp_path) == 1
    assert said in capsys.readouterr().err
    assert "isn't kept.** No space left on device." in (tmp_path / "summary.md").read_text()


@pytest.mark.usefixtures("running_lab")
def test_a_machine_that_nobody_measured_costs_no_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: object) -> Use:
        raise lab.LoadError("Prometheus has no data for: node_cpu_seconds_total.")

    recorded_run(monkeypatch)
    monkeypatch.setattr(ran_on, "use", fail)
    assert load(tmp_path) == 0
    written = (tmp_path / "summary.md").read_text()
    assert "Nobody knows how busy the machine was: Prometheus has no data for" in written
    assert "| place-order-latency | gateway | 0 | 10,000 | 0.000 | kept |" in written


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
    assert (tmp_path / "metrics.jsonl.gz").exists()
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
    assert (tmp_path / "metrics.jsonl.gz").exists()
    error = capsys.readouterr().err
    assert written.startswith("# The measurement failed, not the lab: the traffic wasn't sent as")
    assert "the measurement failed, not the lab" in error
    assert "promises" not in error


@pytest.mark.usefixtures("running_lab")
def test_a_failed_run_removes_the_page_and_the_recording_of_an_earlier_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: object) -> Path:
        raise lab.LoadError("k6 left no result")

    recorded_run(monkeypatch)
    assert load(tmp_path) == 0
    monkeypatch.setattr(k6, "run", fail)
    assert load(tmp_path) == 1
    # Only how it ended, and what was known before the traffic.
    assert (tmp_path / "summary.md").read_text() == (
        "# No verdict: k6 left no result\n\n"
        "Commit `c787ef0b937d`, on AMD EPYC 9V45 (Azure), where Docker has 4 CPUs and "
        "15.6 GiB of memory.\n"
    )
    assert not (tmp_path / "metrics.jsonl.gz").exists()


# A closed terminal sends a SIGHUP.
@pytest.mark.usefixtures("running_lab")
@pytest.mark.parametrize("stop", ["TERM", "HUP"])
def test_a_stop_signal_leaves_no_k6_behind(
    stop: str, stand_in: Callable[[str, str], None], tmp_path: Path
) -> None:
    # The pause: see test_ctrl_c_leaves_no_k6_behind.
    stand_in(
        "k6", f'echo $$ >"{tmp_path}/pid"\n/bin/sleep 0.2\nkill -{stop} $PPID\nexec /bin/sleep 60'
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
def test_a_sigterm_while_it_waits_for_the_orders_leaves_no_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded_run(monkeypatch)
    monkeypatch.setattr(
        counts, "wait_for_the_last_orders", lambda *_: os.kill(os.getpid(), signal.SIGTERM)
    )
    with pytest.raises(SystemExit, match="stopped before the end"):
        load(tmp_path)
    # What was known by then is on the page.
    written = (tmp_path / "summary.md").read_text()
    assert "What the users saw" in written
    assert written.startswith("# Not finished: it is still running, was stopped, or crashed\n")
    assert not list(tmp_path.glob("metrics*"))


def test_under_nohup_a_closed_terminal_stops_nothing(tmp_path: Path) -> None:
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    assert load(tmp_path / "run", minutes="0") == 1
    assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN


@pytest.mark.usefixtures("running_lab")
def test_ctrl_c_after_the_verdict_does_not_deny_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupted(*_: object, **__: object) -> str:
        raise KeyboardInterrupt

    recorded_run(monkeypatch)
    count(monkeypatch, 99, 10_000)
    monkeypatch.setattr(recording, "save", interrupted)
    assert load(tmp_path) == 130
    said = capsys.readouterr()
    assert "**BROKEN**" in said.out
    assert said.err == "error: stopped before the end\n"


def recorded_in(directory: Path) -> str:
    """Puts a recording there that goes on after RECORDED's traffic, and returns the directory."""
    metric = {"__name__": "up", "namespace": "app"}
    values = [[RECORDED["startedAt"], "1"], [RECORDED["endedAt"] + 60, "1"]]
    directory.mkdir()
    with gzip.open(directory / "metrics.jsonl.gz", "wt") as file:
        file.write(json.dumps({"metric": metric, "values": values}))
    return str(directory)


def opened_at(said: str) -> Prometheus:
    return Prometheus(said.split("http://")[1].split("/")[0])


@pytest.mark.parametrize(
    ("kind", "span", "shown"),
    [
        (
            "baseline",
            "13:59:53+00:00 to 2026-12-24T14:01:05",
            "71s&g0.end_input=2026-12-24+14%3A01",
        ),
        (
            "e01-crash",
            "14:00:03+00:00 to 2026-12-24T14:02:05",
            "121s&g0.end_input=2026-12-24+14%3A02",
        ),
    ],
)
def test_a_recording_is_open_until_ctrl_c(
    kind: str,
    span: str,
    shown: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    said = []

    def look() -> None:
        # Where a person would open it in a browser, then press Ctrl-C.
        said.append(capsys.readouterr().out)
        assert opened_at(said[0]).names('{namespace="app"}', since=0) == ["up"]
        raise KeyboardInterrupt

    monkeypatch.setattr(signal, "pause", look)
    recording = recorded_in(tmp_path / kind)
    if kind == "baseline":
        # It has k6's summary beside it. Whoever opens it names the run.
        (tmp_path / kind / "k6.json").write_text(json.dumps(RECORDED))
        recording = str(tmp_path)
    assert main(["open", recording]) == 0
    assert span in said[0]
    assert f"&g0.range_input={shown}%3A05\n" in said[0]


def test_a_closed_terminal_leaves_no_prometheus_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(signal, "pause", lambda: os.kill(os.getpid(), signal.SIGHUP))
    recording = recorded_in(tmp_path / "run")
    with pytest.raises(SystemExit, match="stopped before the end"):
        main(["open", recording])
    with pytest.raises(lab.LoadError, match="doesn't answer"):
        opened_at(capsys.readouterr().out).check()


def test_a_folder_without_a_run_or_a_recording_cannot_be_opened(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["open", str(tmp_path)]) == 1
    assert "there is no recording (metrics.jsonl.gz) in" in capsys.readouterr().err
    (tmp_path / "baseline").mkdir()
    assert main(["open", str(tmp_path)]) == 1
    assert "there is no run in" in capsys.readouterr().err
    (tmp_path / "baseline" / "k6.json").write_text(json.dumps(RECORDED))
    assert main(["open", str(tmp_path)]) == 1
    assert "has no recording (metrics.jsonl.gz)" in capsys.readouterr().err
