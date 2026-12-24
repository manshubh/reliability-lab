"""What a person sees, and the exit code that a script sees."""

import json
import os
import signal
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from lab_load import gateway, k6, lab
from lab_load.cli import main
from lab_load.compare import AGREED
from lab_load.prometheus import Prometheus
from lab_load.results import Run, Seen

RECORDED = json.loads((Path(__file__).parent / "fixtures" / "k6.json").read_text())
SLOS = Path(__file__).parents[3] / "reliability" / "slos"
COUNTED = {
    "browse": Seen(requests=1559, errors=0, unanswered=141, in_time=1418),
    "place-order": Seen(requests=293, errors=0, unanswered=0, in_time=293),
    "view-order": Seen(requests=98, errors=0, unanswered=0, in_time=98),
}


def load(directory: Path, minutes: str = "1") -> int:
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


@pytest.fixture
def running_lab(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lab, "gateway", lambda: "127.0.0.1:8080")
    monkeypatch.setattr(lab, "prometheus", lambda: "127.0.0.1:9090")
    monkeypatch.setattr(Prometheus, "check", lambda _: None)
    monkeypatch.setattr(gateway, "seen", seen)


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
    # A gap is a result, so the command succeeds.
    assert load(tmp_path / "run") == 0
    written = (tmp_path / "run" / "summary.md").read_text()
    assert "| view-order | 120 | 120 | 29 |" in written
    assert "| view-order | requests | 120 | 98 | **+22** |" in written
    assert "| place-order | in time (500 ms) | 58.54% | 100.00% | **-41.46** |" in written
    assert "From 2026-12-24T14:00:03+00:00 to 2026-12-24T14:01:05+00:00." in written
    assert "Not valid" not in written
    assert written in capsys.readouterr().out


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
    assert load(tmp_path) == 1
    assert "browse: 7 due but never sent" in (tmp_path / "summary.md").read_text()
    assert "the measurement failed, not the lab" in capsys.readouterr().err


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
