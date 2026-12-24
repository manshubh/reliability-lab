"""What a person sees, and the exit code that a script sees."""

import json
import os
import signal
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from lab_load import k6, lab
from lab_load.cli import main

RECORDED = json.loads((Path(__file__).parent / "fixtures" / "k6.json").read_text())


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
    assert main(["baseline.js", str(tmp_path / "run"), f"--minutes={minutes}"]) == 1
    assert capsys.readouterr().err == (
        f"error: MINUTES must be a whole number above 0, got {minutes!r}\n"
    )
    assert not (tmp_path / "run").exists()


def recorded_run(monkeypatch: pytest.MonkeyPatch, dropped: int) -> None:
    metrics = {
        **RECORDED["metrics"],
        "dropped_iterations{scenario:browse}": {"values": {"count": dropped}},
    }

    def run(script: Path, gateway: str, prometheus: str, minutes: int, directory: Path) -> Path:
        summary = directory / "k6.json"
        summary.write_text(json.dumps({**RECORDED, "metrics": metrics}))
        return summary

    monkeypatch.setattr(lab, "gateway", lambda: "127.0.0.1:8080")
    monkeypatch.setattr(lab, "prometheus", lambda: "127.0.0.1:9090")
    monkeypatch.setattr(k6, "run", run)


def test_a_valid_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    recorded_run(monkeypatch, dropped=0)
    assert main(["baseline.js", str(tmp_path / "run"), "--minutes=2"]) == 0
    written = (tmp_path / "run" / "summary.md").read_text()
    assert "| view-order | 240 | 240 | 42 |" in written
    assert "Not valid" not in written
    assert written in capsys.readouterr().out


def test_an_invalid_run_fails_and_says_so_in_its_file_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    recorded_run(monkeypatch, dropped=7)
    assert main(["baseline.js", str(tmp_path), "--minutes=2"]) == 1
    assert "browse: 7 due but never sent" in (tmp_path / "summary.md").read_text()
    assert "the measurement failed, not the lab" in capsys.readouterr().err


def test_a_failed_run_removes_the_page_of_an_earlier_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: object) -> Path:
        raise lab.LoadError("k6 left no result")

    recorded_run(monkeypatch, dropped=0)
    assert main(["baseline.js", str(tmp_path), "--minutes=2"]) == 0
    monkeypatch.setattr(k6, "run", fail)
    assert main(["baseline.js", str(tmp_path), "--minutes=2"]) == 1
    assert not (tmp_path / "summary.md").exists()


def test_a_sigterm_leaves_no_k6_behind(
    stand_in: Callable[[str, str], None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lab, "gateway", lambda: "127.0.0.1:8080")
    monkeypatch.setattr(lab, "prometheus", lambda: "127.0.0.1:9090")
    # The pause: see test_ctrl_c_leaves_no_k6_behind.
    stand_in(
        "k6", f'echo $$ >"{tmp_path}/pid"\n/bin/sleep 0.2\nkill -TERM $PPID\nexec /bin/sleep 60'
    )
    with pytest.raises(SystemExit, match="stopped before the end"):
        main(["baseline.js", str(tmp_path), "--minutes=2"])
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)


def test_a_second_sigterm_leaves_no_k6_behind_either(
    stand_in: Callable[[str, str], None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kill = subprocess.Popen.kill

    def told_again(process: subprocess.Popen[bytes]) -> None:
        # In the moment before the clean-up reaches k6.
        os.kill(os.getpid(), signal.SIGTERM)
        kill(process)

    monkeypatch.setattr(subprocess.Popen, "kill", told_again)
    monkeypatch.setattr(lab, "gateway", lambda: "127.0.0.1:8080")
    monkeypatch.setattr(lab, "prometheus", lambda: "127.0.0.1:9090")
    stand_in(
        "k6", f'echo $$ >"{tmp_path}/pid"\n/bin/sleep 0.2\nkill -TERM $PPID\nexec /bin/sleep 60'
    )
    with pytest.raises(SystemExit, match="stopped before the end"):
        main(["baseline.js", str(tmp_path), "--minutes=2"])
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)
