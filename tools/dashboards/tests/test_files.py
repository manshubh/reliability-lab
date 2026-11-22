"""The committed JSON and the code can't drift apart without `check` saying so."""

from pathlib import Path

import pytest

from lab_dashboards.cli import main
from lab_dashboards.generate import check, write


@pytest.fixture
def generated(tmp_path: Path) -> Path:
    write(tmp_path)
    return tmp_path


def test_what_write_wrote_passes_the_check(
    generated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["check", str(generated)]) == 0
    assert "2 files match the code" in capsys.readouterr().out


def test_writing_again_changes_nothing(generated: Path) -> None:
    before = {path: path.read_bytes() for path in generated.iterdir()}
    write(generated)
    assert {path: path.read_bytes() for path in generated.iterdir()} == before


def test_check_shows_what_was_edited_by_hand(
    generated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    file = generated / "journeys.json"
    file.write_text(file.read_text().replace('"now-15m"', '"now-6h"'))
    assert main(["check", str(generated)]) == 1
    message = capsys.readouterr().err
    assert "journeys.json differs" in message
    assert '-    "from": "now-6h"' in message
    assert '+    "from": "now-15m"' in message
    assert "run 'make dashboards'" in message
    assert "services.json" not in message


def test_check_finds_a_missing_file(generated: Path) -> None:
    (generated / "services.json").unlink()
    (problem,) = check(generated)
    assert "services.json is missing" in problem


def test_check_finds_a_file_the_code_does_not_write(generated: Path) -> None:
    (generated / "exported.json").write_text("{}")
    # Only the JSON files are generated; others may share the folder.
    (generated / "kustomization.yaml").touch()
    (problem,) = check(generated)
    assert "exported.json" in problem


def test_a_missing_folder_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["check", str(tmp_path / "nowhere")])
    assert excinfo.value.code == 2


def test_queries_are_one_line_each_with_three_fields(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["queries"]) == 0
    for line in capsys.readouterr().out.splitlines():
        dashboard, panel, expr = line.split("\t")
        assert all([dashboard, panel, expr])
