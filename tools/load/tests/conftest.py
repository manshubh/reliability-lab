"""What every test needs: no trace of GitHub, and stand-ins for the commands that the tool runs."""

from collections.abc import Callable
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def not_on_github(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tests run there as well, and their pages don't belong on GitHub's."""
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)


@pytest.fixture
def stand_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str], None]:
    """Puts a shell script in the place of a command, and hides the real ones."""
    folder = tmp_path / "bin"
    folder.mkdir()
    # Nothing else, not even /usr/bin: that is where Linux has the real docker.
    monkeypatch.setenv("PATH", str(folder))

    def write(command: str, script: str) -> None:
        file = folder / command
        file.write_text(f"#!/bin/sh\n{script}\n")
        file.chmod(0o755)

    return write
