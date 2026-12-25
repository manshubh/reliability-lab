"""What is on a run's page, on this machine and on GitHub's."""

from pathlib import Path

import pytest

from lab_load.page import Page, annotate


def test_a_page_grows_part_by_part_and_ends_with_the_outcome_on_top(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # An earlier run's page.
    file = tmp_path / "summary.md"
    file.write_text("# The lab kept its promises\n")
    page = Page(file)
    page.tell("On a machine.")
    unfinished = "# Not finished: it is still running, was stopped, or crashed\n\n"
    assert file.read_text() == f"{unfinished}On a machine.\n"
    page.tell("| A | table |")
    assert file.read_text() == f"{unfinished}On a machine.\n\n| A | table |\n"
    page.end("the lab broke its promises: a")
    assert file.read_text() == (
        "# The lab broke its promises: a\n\nOn a machine.\n\n| A | table |\n"
    )
    assert capsys.readouterr().out == "\nOn a machine.\n\n| A | table |\n"


def test_in_a_workflow_github_gets_the_same_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file, github = tmp_path / "summary.md", tmp_path / "step_summary"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(github))
    page = Page(file)
    page.tell("On a machine.")
    # At once: the rest may never come.
    assert github.read_text().endswith("\n\nOn a machine.\n")
    page.end("no verdict")
    assert github.read_text() == file.read_text() == "# No verdict\n\nOn a machine.\n"


def test_an_annotation_is_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", "/a/file")
    annotate("error", "100% of it:\nno space\r\nleft")
    assert capsys.readouterr().out == "::error::100%25 of it:%0Ano space%0D%0Aleft\n"


@pytest.mark.parametrize("value", [None, ""])
def test_elsewhere_there_is_only_the_file(
    value: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if value is not None:
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", value)
    monkeypatch.chdir(tmp_path)
    page = Page(tmp_path / "summary.md")
    page.tell("On a machine.")
    page.end("no verdict")
    annotate("error", "no verdict")
    assert [path.name for path in tmp_path.iterdir()] == ["summary.md"]
    assert "::" not in capsys.readouterr().out
