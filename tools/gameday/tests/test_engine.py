"""The one module that knows Chaos Toolkit. What it does with a run is in test_run.py."""

import json
import logging
import platform
import re
from pathlib import Path

import pytest

from lab_gameday import engine, steps
from lab_gameday.fakes import Fakes
from lab_gameday.model import Experiment
from lab_gameday.translate import Json, translate

TOOLS = Path(__file__).parents[2]
EXPERIMENT = Experiment.model_validate(
    {
        "id": "e99-example",
        "name": "Example",
        "summary": "The gateway is gone for a minute.",
        "group": "platform",
        "fault": {"type": "outage", "of": "gateway", "duration": "60s"},
        "after": [{"id": "recovery", "recovered": {"within": "90s"}}],
        "alerts": [],
        "abort_if": [{"slo": "browse-availability", "burn_above": 50, "for": "30s"}],
    }
)


def test_no_other_module_imports_chaos_toolkit() -> None:
    imports = re.compile(r"^\s*(from|import) chaos(lib|addons)", re.MULTILINE)
    files = [file for file in TOOLS.glob("*/*/**/*.py") if ".venv" not in file.parts]
    assert [file.name for file in files if imports.search(file.read_text())] == ["engine.py"]


def step(run: Json, kind: str) -> Json:
    provider: Json = next(step for step in run["method"] if step["kind"] == kind)["provider"]
    return provider


def test_a_wrong_run_is_refused_before_it_starts() -> None:
    assert engine.problem(translate(EXPERIMENT)) is None

    misspelled = translate(EXPERIMENT)
    step(misspelled, "watch")["arguments"]["untill"] = 60
    assert "'untill'" in str(engine.problem(misspelled))

    incomplete = translate(EXPERIMENT)
    del step(incomplete, "watch")["arguments"]["time_limit"]
    assert "'time_limit' is missing" in str(engine.problem(incomplete))

    elsewhere = translate(EXPERIMENT)
    step(elsewhere, "watch")["func"] = "wach"
    assert "'wach'" in str(engine.problem(elsewhere))
    with pytest.raises(ValueError, match=r"this is no run for Chaos Toolkit: .*'wach'"):
        engine.run(elsewhere, engine.Stops())


def test_the_journal_does_not_name_this_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    # Not its real name: a Mac can be called "Mac", and that is in "Mach-O", too.
    monkeypatch.setattr(platform, "node", lambda: "somebodys-laptop")
    journal = Fakes().play(translate(EXPERIMENT))
    assert "node" not in journal
    assert "somebodys-laptop" not in json.dumps(journal)


def test_a_run_is_left_as_it_was() -> None:
    """The library writes into what it is given."""
    run = translate(EXPERIMENT)
    Fakes().play(run)
    assert run == translate(EXPERIMENT)


def test_steps_outside_a_run_say_so() -> None:
    with pytest.raises(RuntimeError, match="only work inside at_work"):
        steps.look(fault={}, time_limit=1)


def test_the_engines_log_is_a_file_and_names_no_home_folder(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    logger, file = logging.getLogger("chaostoolkit"), tmp_path / "engine.log"
    with engine.logged(file):
        logger.debug("a control in %s failed", Path.home() / "lab")
    assert file.read_text().endswith(" DEBUG a control in ~/lab failed\n")
    assert capfd.readouterr() == ("", "")
    # The next experiment has a file of its own.
    logger.debug("later")
    assert "later" not in file.read_text()
