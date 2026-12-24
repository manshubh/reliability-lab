"""Facts about the machine: on a runner, on a laptop, and those that can't be told."""

import json
from pathlib import Path

import pytest

from lab_budget import lab, machine

DOCKER = {
    "OperatingSystem": "Ubuntu 24.04.3 LTS",
    "Architecture": "x86_64",
    "NCPU": 4,
    "MemTotal": 16766038016,
    "ServerVersion": "28.0.4",
    "KernelVersion": "6.14.0-1012-azure",
}


@pytest.fixture
def linux(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A Linux machine whose firmware says nothing. Returns the folder where it would."""
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr(machine, "_DMI", tmp_path)
    monkeypatch.setattr(lab, "output", lambda *_: json.dumps(DOCKER))
    monkeypatch.setattr(machine, "_command", lambda *_: None)
    for name in ("ImageOS", "ImageVersion"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def test_a_runner(linux: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (linux / "sys_vendor").write_text("Microsoft Corporation\n")
    (linux / "product_name").write_text("Virtual Machine\n")
    monkeypatch.setenv("ImageOS", "ubuntu24")
    monkeypatch.setenv("ImageVersion", "20261214.1.0")
    monkeypatch.setattr(
        machine,
        "_command",
        lambda *_: (
            "Architecture:         x86_64\n"
            "Model name:           AMD EPYC 7763 64-Core Processor\n"
            "BIOS Model name:      none\n"
        ),
    )
    facts = machine.machine()
    assert facts["cloud"] == "Azure"
    assert facts["product_name"] == "Virtual Machine"
    assert facts["runner_image"] == "ubuntu24 20261214.1.0"
    assert facts["cpu_model"] == "AMD EPYC 7763 64-Core Processor"
    assert facts["cpus"] == 4
    assert facts["memory_bytes"] == 16766038016


@pytest.mark.usefixtures("linux")
def test_what_the_machine_cannot_tell_is_none() -> None:
    facts = machine.machine()
    assert [facts[key] for key in ("cloud", "product_name", "runner_image", "cpu_model")] == [
        None,
        None,
        None,
        None,
    ]


@pytest.mark.usefixtures("linux")
def test_a_core_that_lscpu_does_not_know(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine, "_command", lambda *_: "Model name:           -\n")
    assert machine.machine()["cpu_model"] is None


def test_the_run_on_github(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = {"rev-parse": "c787ef0b937d777cd00c41679c6ad9b1112d55dc\n", "status": ""}
    monkeypatch.setattr(lab, "output", lambda *command: answers[command[1]])
    for name, value in {
        "GITHUB_ACTIONS": "true",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "someone/lab",
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "2",
    }.items():
        monkeypatch.setenv(name, value)
    assert machine.run() == {
        "commit": "c787ef0b937d777cd00c41679c6ad9b1112d55dc",
        "dirty": False,
        "environment": "ci",
        "url": "https://github.com/someone/lab/actions/runs/123/attempts/2",
    }
    monkeypatch.delenv("GITHUB_ACTIONS")
    assert machine.run()["environment"] == "local"
    assert machine.run()["url"] is None
