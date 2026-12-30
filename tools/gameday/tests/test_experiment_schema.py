"""The committed schemas can't fall behind the code, or behind the names they offer."""

import json
from pathlib import Path

import pytest

from lab_gameday.cli import main
from lab_gameday.measures import MEASURES

REPO = Path(__file__).parents[3]
FOLDERS = [
    f"--slos={REPO / 'reliability/slos'}",
    f"--alerts={REPO / 'reliability/alerts'}",
    f"--manifests={REPO / 'app/deploy/base'}",
]


@pytest.fixture
def written(tmp_path: Path) -> Path:
    assert main(["write-schemas", str(tmp_path), *FOLDERS]) == 0
    return tmp_path / "experiment.schema.json"


def test_what_is_written_passes_the_check(written: Path) -> None:
    assert main(["check-schemas", str(written.parent), *FOLDERS]) == 0


def test_the_schema_offers_the_names_there_are(written: Path) -> None:
    known = json.loads(written.read_text())["$defs"]
    assert "browse-availability" in known["SloName"]["enum"]
    assert "RequestsUnanswered" in known["AlertName"]["enum"]
    assert known["ServiceName"]["enum"] == ["api", "orders", "payments-sim", "worker"]
    assert [measure["const"] for measure in known["MeasureName"]["oneOf"]] == list(MEASURES)


def test_a_schema_that_was_changed_by_hand_is_refused(
    written: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    written.write_text(written.read_text().replace('"browse-latency"', '"browse-speed"'))
    assert main(["check-schemas", str(written.parent), *FOLDERS]) == 1
    assert f"{written} isn't what the code makes" in capsys.readouterr().err


@pytest.mark.parametrize(
    "name", ["experiment.schema.json", "plan.schema.json", "results.schema.json"]
)
def test_a_schema_that_is_gone_is_refused(written: Path, name: str) -> None:
    (written.parent / name).unlink()
    assert main(["check-schemas", str(written.parent), *FOLDERS]) == 1


@pytest.mark.parametrize("file", sorted((REPO / "experiments").glob("*.yaml")))
def test_every_experiment_names_the_schema_first(file: Path) -> None:
    [first, *_] = file.read_text().splitlines()
    schema = first.removeprefix("# yaml-language-server: $schema=")
    assert (file.parent / schema).resolve() == REPO / "schemas/experiment.schema.json"
