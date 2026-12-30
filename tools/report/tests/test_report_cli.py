"""The command: which files it leaves behind, and what its exit code means."""

import getpass
import json
from pathlib import Path

import pytest

from lab_report import page
from lab_report.cli import main
from lab_report.fakes import Bundle, too_many_calls

ROOT = Path(__file__).parents[3]
OUTAGE = "e03-dependency-outage"


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    bundle = Bundle(tmp_path / "a-run", ROOT)
    bundle.add("e03", too_many_calls)
    return bundle.finish()


def report(folder: Path) -> int:
    where = ["--slos", str(ROOT / "reliability/slos"), "--experiments", str(ROOT / "experiments")]
    return main([str(folder), *where])


def test_a_report_about_a_failure_is_a_good_report(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert report(folder) == 0
    page = (folder / "report.html").read_text(encoding="utf-8")
    assert "<h1>Dependency outage: failed</h1>" in page
    assert capsys.readouterr().out == f"Written to {folder}/report.html\n"


def test_doing_it_again_changes_nothing(folder: Path) -> None:
    report(folder)
    before = (folder / "report.html").read_bytes()
    report(folder)
    assert (folder / "report.html").read_bytes() == before


def test_half_a_page_never_takes_the_place_of_a_whole_one(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report(folder)
    before = (folder / "report.html").read_bytes()
    # Half a letter can't be written.
    monkeypatch.setattr(page, "make", lambda *_: page.Page("<p>half a \ud800", []))
    with pytest.raises(UnicodeEncodeError):
        report(folder)
    assert (folder / "report.html").read_bytes() == before
    assert not list(folder.glob("*.unfinished"))


def test_a_report_with_a_hole_is_written_and_fails_the_command(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (folder / OUTAGE / "metrics.jsonl.gz").unlink()
    assert report(folder) == 1
    assert (folder / "report.html").exists()
    assert "error: Dependency outage: metrics.jsonl.gz" in capsys.readouterr().err


def test_nothing_to_report_about(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert report(tmp_path) == 1
    assert capsys.readouterr().err.startswith("error: results.json is missing.")
    assert list(tmp_path.iterdir()) == []


def test_nothing_is_written_outside_of_the_run(folder: Path, tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.mkdir()
    everything = json.loads((folder / "results.json").read_text())
    everything["experiments"][0]["experiment"] = "../victim"
    (folder / "results.json").write_text(json.dumps(everything))
    assert report(folder) == 1
    assert list(victim.iterdir()) == []
    page = (folder / "report.html").read_text(encoding="utf-8")
    assert "../victim" in page
    assert 'href="../victim' not in page


def test_a_run_that_contradicts_itself_fails_the_command(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    everything = json.loads((folder / "results.json").read_text())
    everything["experiments"][0]["verdict"] = "pass"
    (folder / "results.json").write_text(json.dumps(everything))
    assert report(folder) == 1
    assert "Its verdict is pass, and it has checks that didn't hold" in capsys.readouterr().err


def test_a_page_that_names_this_machine_fails_the_command(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(getpass, "getuser", lambda: "breaker-limits-calls")
    assert report(folder) == 1
    assert "whose machine it was: report.html" in capsys.readouterr().err
