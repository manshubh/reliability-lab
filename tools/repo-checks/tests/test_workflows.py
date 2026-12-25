from pathlib import Path

import pytest

from repo_checks.cli import main
from repo_checks.workflows import check_rehearsals, check_workflow, is_make_call

FIXTURES = Path(__file__).parent / "fixtures"
# Any will do for a workflow that makes no lab.
MAKEFILE = f"--makefile={__file__}"


@pytest.mark.parametrize(
    "command",
    [
        "make pr",
        "make gameday GROUP=app-faults",
        "make gameday GROUP=app-faults EXP=e02",
        "  make lint\n",
        "make nightly REUSE_CLUSTER=1",
    ],
)
def test_allows_a_single_make_call(command: str) -> None:
    assert is_make_call(command)


@pytest.mark.parametrize(
    "command",
    [
        "yamllint .",
        "make",
        "make lint && make test",
        "make lint; make test",
        "make lint\nmake test",
        "make gameday GROUP=${{ matrix.group }}",
        "make gameday GROUP=$(whoami)",
        "make lint | tee lint.log",
        "make -C app test",
        "sudo make lint",
    ],
)
def test_rejects_anything_else(command: str) -> None:
    assert not is_make_call(command)


def test_good_workflow_has_no_violations() -> None:
    assert list(check_workflow(FIXTURES / "good.yml")) == []


@pytest.mark.parametrize(
    ("fixture", "command"),
    [
        ("bad-shell.yml", "yamllint ."),
        ("bad-chained.yml", "make lint && make test"),
        ("bad-expression.yml", "make gameday GROUP=${{ matrix.group }}"),
    ],
)
def test_bad_workflow_is_reported(fixture: str, command: str) -> None:
    violations = list(check_workflow(FIXTURES / fixture))
    assert [v.command for v in violations] == [command]


def test_violation_message_names_the_file_job_and_step() -> None:
    (violation,) = check_workflow(FIXTURES / "bad-shell.yml")
    message = str(violation)
    assert "bad-shell.yml" in message
    assert "job 'checks'" in message
    assert "step 2 ('Lint')" in message


def test_cli_exit_codes(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["workflows", MAKEFILE, str(FIXTURES / "good.yml")]) == 0
    assert main(["workflows", MAKEFILE, str(FIXTURES / "bad-shell.yml")]) == 1
    assert "a run step must be a single make target" in capsys.readouterr().err


def test_cli_rejects_a_missing_path() -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["workflows", MAKEFILE, "does-not-exist"])
    assert excinfo.value.code == 2


LAB = (FIXTURES / "lab.yml").read_text()
TWIN = """\
rehearse-it: | require-tools ## Do the same here
\t@ON_BROKEN=warn platform/rehearse.sh up smoke baseline
"""


def compared(tmp_path: Path, workflow: str, makefile: str, name: str = "it.yml") -> list[str]:
    (tmp_path / name).write_text(workflow)
    (tmp_path / "Makefile").write_text(makefile)
    return list(check_rehearsals([tmp_path / name], tmp_path / "Makefile"))


def test_a_lab_and_its_rehearsal_do_the_same(tmp_path: Path) -> None:
    assert compared(tmp_path, LAB, TWIN) == []
    # The one of the smoke workflow has no name of its own.
    assert compared(tmp_path, LAB, TWIN.replace("rehearse-it", "rehearse"), "smoke.yml") == []


@pytest.mark.parametrize(
    ("in_workflow", "instead"),
    [
        ("      - run: make smoke\n", ""),
        ("      - run: make smoke\n", "      - run: make smoke\n      - run: make budget\n"),
        ("make up\n      - run: make smoke\n", "make smoke\n      - run: make up\n"),
        # Then it makes no lab, but the rehearsal still does.
        ("      - run: make up\n", ""),
        ("          ON_BROKEN: warn\n", ""),
        ("ON_BROKEN: warn", "ON_BROKEN: fail"),
        ("make snapshot", "make alert-test"),
        ("      - run: make down\n        if: always()\n", ""),
    ],
)
def test_a_workflow_that_changed_alone_is_reported(
    in_workflow: str, instead: str, tmp_path: Path
) -> None:
    assert in_workflow in LAB
    [problem] = compared(tmp_path, LAB.replace(in_workflow, instead), TWIN)
    assert problem.startswith("make rehearse-it runs: make tools, make up, make smoke, make base")
    assert ". But its workflow runs: make tools, " in problem


@pytest.mark.parametrize(
    ("in_makefile", "instead"),
    [
        (" smoke", ""),
        ("up smoke baseline", "up baseline smoke"),
        ("baseline\n", "baseline budget\n"),
        ("ON_BROKEN=warn ", ""),
    ],
)
def test_a_rehearsal_that_changed_alone_is_reported(
    in_makefile: str, instead: str, tmp_path: Path
) -> None:
    assert in_makefile in TWIN
    [problem] = compared(tmp_path, LAB, TWIN.replace(in_makefile, instead))
    assert problem.endswith("make smoke, make baseline, make snapshot, make down, ON_BROKEN=warn")


def test_a_lab_that_only_one_of_the_two_knows_is_reported(tmp_path: Path) -> None:
    [in_makefile, in_workflow] = compared(tmp_path, LAB, TWIN, "other.yml")
    assert "make rehearse-it runs: make tools, make up," in in_makefile
    assert in_makefile.endswith("But its workflow runs: nothing")
    assert "make rehearse-other runs: nothing. But its workflow runs: make tools" in in_workflow


def test_a_workflow_without_a_lab_needs_no_rehearsal(tmp_path: Path) -> None:
    assert compared(tmp_path, LAB.replace("make up", "make pr"), "") == []


def test_the_cli_reports_it_too(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "it.yml").write_text(LAB)
    (tmp_path / "Makefile").write_text("")
    makefile = f"--makefile={tmp_path / 'Makefile'}"
    assert main(["workflows", makefile, str(tmp_path / "it.yml")]) == 1
    assert "make rehearse-it runs: nothing" in capsys.readouterr().err
    # An empty folder isn't in order either.
    (tmp_path / "empty").mkdir()
    assert main(["workflows", makefile, str(tmp_path / "empty")]) == 1
    assert capsys.readouterr().err == "there is no workflow to check\n"
