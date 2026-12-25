"""Every slip in an SLO file is refused, with a message that helps to correct it."""

import shutil
from pathlib import Path

import pytest

from lab_slos.cli import main
from lab_slos.files import Availability, Freshness, Latency, Slo, load

FIXTURES = Path(__file__).parent / "fixtures"
LATENCY = (FIXTURES / "slos" / "browse-latency.yaml").read_text()
FRESHNESS = (FIXTURES / "slos" / "process-order-freshness.yaml").read_text()
QUERIES = (FIXTURES / "queries.yaml").read_text()


@pytest.fixture
def slos(tmp_path: Path) -> Path:
    """A copy of the fixtures: a folder of three good SLOs, and the files they must fit."""
    shutil.copytree(FIXTURES, tmp_path, dirs_exist_ok=True)
    return tmp_path / "slos"


def check(slos: Path) -> int:
    files = [f"--{name}={slos.parent / name}.yaml" for name in ("routes", "gateway", "queries")]
    return main(["check", str(slos), *files])


def test_good_files_pass(slos: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert check(slos) == 0
    assert "3 files" in capsys.readouterr().out


def test_load_returns_typed_fields_sorted_by_name(slos: Path) -> None:
    assert load(slos) == [
        Slo(
            name="browse-availability",
            journey="browse",
            promise="The catalog can be browsed.",
            indicator=Availability(),
            target_percent=99.5,
        ),
        Slo(
            name="browse-latency",
            journey="browse",
            promise="The catalog is fast.",
            indicator=Latency(threshold_ms=250),
            target_percent=99,
        ),
        Slo(
            name="process-order-freshness",
            journey="process-order",
            promise="An order is completed soon.",
            indicator=Freshness(threshold_seconds=30, judged_after_seconds=40),
            target_percent=99,
        ),
    ]


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        # Fields
        ("promise:", "promises:", "unknown field promises"),
        ("promise: The catalog is fast.\n", "", "promise is missing"),
        ("The catalog is fast.", "", "promise must be text, not None"),
        ("percent: 99", 'percent: "99"', "target_percent must be a number, not '99'"),
        ("percent: 99", "percent: true", "target_percent must be a number, not True"),
        ("  type: latency\n  threshold_ms: 250", "  latency", "must be a group of fields"),
        # Fields of the indicator
        ("threshold_ms", "tresholds_ms", "unknown field indicator.tresholds_ms"),
        ("threshold_ms", "tresholds_ms", "indicator.threshold_ms is missing"),
        ("250", "250.5", "indicator.threshold_ms must be a whole number, not 250.5"),
        ("latency\n  t", "availability\n  t", "unknown field indicator.threshold_ms"),
        ("type: latency", "type: speed", "one of availability, latency, freshness, not speed"),
        ("  type: latency\n", "", "one of availability, latency, freshness, not None"),
        # Name and target
        ("name: browse-latency", "name: browse-speed", "the name in it is 'browse-speed'"),
        ("percent: 99", "percent: 100", "target_percent is 100. It must be from 95 to 99.7"),
        ("percent: 99", "percent: 0.99", "target_percent is 0.99. It must be from 95 to 99.7"),
        ("percent: 99", "percent: 94.9", "target_percent is 94.9. It must be from 95 to 99.7"),
        ("percent: 99", "percent: 99.8", "target_percent is 99.8. It must be from 95 to 99.7"),
        # What the gateway can measure
        ("journey: browse", "journey: brwose", "The journeys are browse, view-order\n"),
        ("250", "300", "edges, in ms, are 5, 250, 500, 1000"),
        # Files that hold no SLO
        (LATENCY, "", "has no fields. It needs name, journey"),
        (LATENCY, "The catalog is fast.\n", "has no fields. It needs name, journey"),
        (LATENCY, "name: [browse\n", "isn't valid YAML"),
    ],
)
def test_a_slip_is_refused(
    slos: Path, capsys: pytest.CaptureFixture[str], old: str, new: str, message: str
) -> None:
    assert old in LATENCY
    (slos / "browse-latency.yaml").write_text(LATENCY.replace(old, new))
    assert check(slos) == 1
    errors = capsys.readouterr().err
    assert message in errors
    # Every message starts with the file it is about, and the good one has none.
    assert errors.startswith(str(slos / "browse-latency.yaml"))
    assert "browse-availability.yaml" not in errors


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("type: freshness", "type: freshnes", "freshness, not freshnes"),
        ("  judged_after_seconds: 40\n", "", "indicator.judged_after_seconds is missing"),
        ("seconds: 30", "seconds: 30.0", "indicator.threshold_seconds must be a whole number"),
        ("seconds: 40", "seconds: 30", "judged_after_seconds is 30. It must be more than"),
        # No route has this name either, but no request is made for it.
        ("journey: process-order", "journey: proces-order", "it must be 'process-order'"),
        # What the database counts
        ("seconds: 30", "seconds: 20", "It has: 30 seconds"),
        ("seconds: 40", "seconds: 45", "It has: 40 seconds"),
    ],
)
def test_a_slip_about_orders_is_refused(
    slos: Path, capsys: pytest.CaptureFixture[str], old: str, new: str, message: str
) -> None:
    assert FRESHNESS.count(old) == 1
    (slos / "process-order-freshness.yaml").write_text(FRESHNESS.replace(old, new))
    assert check(slos) == 1
    (error,) = capsys.readouterr().err.splitlines()
    assert error.startswith(str(slos / "process-order-freshness.yaml"))
    assert message in error


@pytest.mark.parametrize(
    ("old", "new", "messages"),
    [
        ("'30 seconds'", "'60 seconds'", ["threshold_seconds is 30"]),
        ("'40 seconds'", "'30 seconds'", ["judged_after_seconds is 40"]),
        # The number is there, but the query asks for something else.
        ("- created_at > interval", "- created_at < interval", ["threshold_seconds is 30"]),
        (
            "    orders:\n",
            "    others:\n",
            ["threshold_seconds is 30", "judged_after_seconds is 40"],
        ),
    ],
)
def test_a_query_with_other_numbers_is_refused(
    slos: Path, capsys: pytest.CaptureFixture[str], old: str, new: str, messages: list[str]
) -> None:
    assert QUERIES.count(old) == 1
    (slos.parent / "queries.yaml").write_text(QUERIES.replace(old, new))
    assert check(slos) == 1
    errors = capsys.readouterr().err.splitlines()
    for message, error in zip(messages, errors, strict=True):
        assert message in error
        assert "queries.yaml" in error


def test_all_the_files_problems_come_at_once(
    slos: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    file = slos / "browse-availability.yaml"
    file.write_text(file.read_text().replace("99.5", "995"))
    (slos / "browse-latency.yaml").write_text("")
    assert check(slos) == 1
    assert len(capsys.readouterr().err.splitlines()) == 2


def test_two_files_cannot_promise_the_same(slos: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # As when a copied file gets a new name, and its journey is forgotten.
    copy = LATENCY.replace("name: browse-latency", "name: view-order-latency")
    (slos / "view-order-latency.yaml").write_text(copy)
    assert check(slos) == 1
    assert "browse-latency.yaml has the same journey" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["view-order-latency.yml", "view-order-latency.yaml.bak", "old"])
def test_a_file_that_would_not_be_read_is_refused(
    slos: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    (slos / name).write_text(LATENCY)
    assert check(slos) == 1
    assert f"{name}: only .yaml files belong here" in capsys.readouterr().err


def test_hidden_files_are_left_alone(slos: Path) -> None:
    (slos / ".DS_Store").touch()
    assert check(slos) == 0


def test_an_empty_folder_is_refused(slos: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for file in slos.iterdir():
        file.unlink()
    assert check(slos) == 1
    assert "there is no SLO file here" in capsys.readouterr().err


@pytest.mark.parametrize("missing", ["slos", "routes.yaml", "gateway.yaml", "queries.yaml"])
def test_a_missing_path_is_an_error(slos: Path, missing: str) -> None:
    (slos.parent / missing).rename(slos.parent / "elsewhere")
    with pytest.raises(SystemExit) as excinfo:
        check(slos)
    assert excinfo.value.code == 2
