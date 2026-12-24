"""Every slip in an alert or a runbook is refused, with a message that helps to correct it."""

import shutil
from pathlib import Path

import pytest

from repo_checks.cli import main

FIXTURE = Path(__file__).parent / "fixtures" / "repository"
RULES = "platform/rules.yaml"
RUNBOOK = "docs/runbooks/OrdersFail.md"


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    """A copy of the fixture: a repository with three good alerts and their runbook."""
    shutil.copytree(FIXTURE, tmp_path, dirs_exist_ok=True)
    return tmp_path


def check(repository: Path, *files: str) -> int:
    paths = [str(repository / file) for file in files or (RULES,)]
    return main(["runbooks", *paths, "--repository", str(repository)])


def replace(file: Path, old: str, new: str) -> None:
    """Replace old where it comes first."""
    text = file.read_text()
    assert old in text
    file.write_text(text.replace(old, new, 1))


def test_good_alerts_and_their_runbook_pass(
    repository: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert check(repository) == 0
    assert "3 alert(s) in 1 file(s), 1 runbook(s)" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("severity: page", "severity: critical", "severity must be page or ticket, not critical"),
        ("severity: page", "team: orders", "severity must be page or ticket, not None"),
        ("summary: Orders are refused.", "summary:", "the annotation summary is missing"),
        ("summary: Orders are refused.", "summary: ' '", "the annotation summary is missing"),
        ("dashboard_url", "dashboard", "the annotation dashboard_url is missing"),
        ("http://localhost:3000/d/orders", "TODO", "dashboard_url is TODO. It must be a link"),
        ("runbook_url", "runbook", "the annotation runbook_url is missing"),
        # Links that lead to no runbook, or not for long
        ("OrdersFail.md", "OrdersFial.md", "OrdersFial.md, which leads to no runbook"),
        ("OrdersFail.md", "ordersfail.md", "ordersfail.md, which leads to no runbook"),
        ("blob/main", "blob/try-it", "It must be https://github.com/manshubh/reliability-lab/blob"),
        ("docs/runbooks/OrdersFail.md", "platform/rules.yaml", "which leads to no runbook"),
    ],
)
def test_a_slip_in_an_alert_is_refused(
    repository: Path, capsys: pytest.CaptureFixture[str], old: str, new: str, message: str
) -> None:
    replace(repository / RULES, old, new)
    assert check(repository) == 1
    (error,) = capsys.readouterr().err.splitlines()
    assert error.startswith(f"{repository / RULES}: alert OrdersFail: ")
    assert message in error


def test_a_link_to_another_alerts_runbook_is_refused(
    repository: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    shutil.copy(repository / RUNBOOK, repository / "docs/runbooks/OrdersLate.md")
    replace(repository / RULES, "OrdersFail.md", "OrdersLate.md")
    assert check(repository) == 1
    (error,) = capsys.readouterr().err.splitlines()
    assert "alert OrdersFail: OrdersLate.md is another alert's runbook" in error


def test_every_problem_comes_at_once(repository: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Two slips in the first alert, and one in the last alert of the last group.
    rules = repository / RULES
    replace(rules, "severity: page", "severity: critical")
    replace(rules, "summary: Orders are refused.", "summary:")
    replace(rules, "http://localhost:3000/d/slow", "TODO")
    shutil.copy(rules, repository / "platform/copy.yaml")
    (repository / "platform/empty.yaml").touch()

    assert check(repository, "platform/empty.yaml", RULES, "platform/copy.yaml") == 1
    slips = [
        "alert OrdersFail: the label severity",
        "alert OrdersFail: the annotation summary",
        "alert OrdersFailSlowBurn: dashboard_url",
    ]
    expected = [
        "empty.yaml: there is no alert in it",
        *(f"rules.yaml: {slip}" for slip in slips),
        *(f"copy.yaml: {slip}" for slip in slips),
    ]
    errors = capsys.readouterr().err.splitlines()
    for error, start in zip(errors, expected, strict=True):
        assert error.startswith(f"{repository}/platform/{start}")


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("## Escalation\n", "", "the heading '## Escalation' is missing"),
        # The Mitigation in the code block doesn't stand in for the real one.
        ("\n## Mitigation\n\nUndo", "\nUndo", "the heading '## Mitigation' is missing"),
        ("## Escalation", "### Escalation", "has 3 #. Write it as '## Escalation'"),
        ("## Escalation", "## Mitigation\n\nWait.\n\n## Escalation", "'Mitigation' is there 2"),
        ("Undo the last change.\n", "", "nothing is under '## Mitigation'"),
        ("Undo the last change.", "<!-- to\ndo -->", "nothing is under '## Mitigation'"),
        ("Undo the last change.", "### Undo\n", "nothing is under '## Mitigation'"),
        ("Undo the last change.", "```sh\n```", "nothing is under '## Mitigation'"),
        ("\nNone.\n", "", "nothing is under '## Related experiments'"),
    ],
)
def test_a_slip_in_a_runbook_is_refused(
    repository: Path, capsys: pytest.CaptureFixture[str], old: str, new: str, message: str
) -> None:
    replace(repository / RUNBOOK, old, new)
    assert check(repository) == 1
    (error,) = capsys.readouterr().err.splitlines()
    assert error.startswith(f"{repository / RUNBOOK}: ")
    assert message in error


def test_a_runbook_without_an_alert_is_checked_too(
    repository: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repository / "docs/runbooks/Unused.md").write_text("# Unused\n")
    assert check(repository) == 1
    errors = capsys.readouterr().err.splitlines()
    assert len(errors) == 6
    assert all("Unused.md: the heading" in error for error in errors)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "there is no alert in it"),
        ("kind: PrometheusRule\nspec:\n  groups: []\n", "there is no alert in it"),
        ("kind: PrometheusRule\n---\nkind: ConfigMap\n", "isn't a PrometheusRule"),
        ("- alert: OrdersFail\n", "isn't a PrometheusRule"),
        ("kind: [PrometheusRule\n", "isn't valid YAML"),
    ],
)
def test_a_file_without_alerts_is_refused(
    repository: Path, capsys: pytest.CaptureFixture[str], text: str, message: str
) -> None:
    (repository / RULES).write_text(text)
    assert check(repository) == 1
    assert f"{repository / RULES}: {message}" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["app/base/more.yaml", "platform/more.yml", "reliability/a.yaml"])
def test_an_alert_in_a_file_that_is_not_named_is_refused(
    repository: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    (repository / name).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(repository / RULES, repository / name)
    assert check(repository) == 1
    assert f"{repository / name}: has an alert that nobody checks" in capsys.readouterr().err


def test_an_alert_among_a_charts_values_is_refused(
    repository: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    values = repository / "platform/values.yaml"
    values.write_text("extraRules:\n  orders: {groups: [{rules: [{alert: OrdersFail}]}]}\n")
    assert check(repository) == 1
    (error,) = capsys.readouterr().err.splitlines()
    assert error.startswith(f"{values}: has an alert that nobody checks")
    assert "An alert belongs in a PrometheusRule" in error


def test_a_file_that_only_mentions_an_alert_passes(repository: Path) -> None:
    (repository / "platform/experiment.yaml").write_text("expected:\n  - alert: OrdersFail\n")
    assert check(repository) == 0


def test_no_runbook_at_all_is_refused(repository: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (repository / RUNBOOK).unlink()
    assert check(repository) == 1
    errors = capsys.readouterr().err
    assert "docs/runbooks: there is no runbook here" in errors
    # The other problems come with it.
    assert "which leads to no runbook" in errors


def test_a_missing_rules_file_is_an_error(repository: Path) -> None:
    (repository / RULES).unlink()
    with pytest.raises(SystemExit) as excinfo:
        check(repository)
    assert excinfo.value.code == 2
