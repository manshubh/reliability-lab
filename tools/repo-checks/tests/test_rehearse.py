"""What a rehearsal does and says, with a stand-in for make, far away from any lab."""

import shutil
import subprocess
from pathlib import Path

import pytest

PLATFORM = Path(__file__).parents[3] / "platform"


@pytest.mark.parametrize(
    ("failing", "code", "called", "said"),
    [
        ("nothing", 0, "down up baseline snapshot down", "\nThe lab broke its promises: a\n"),
        ("up", 1, "down up snapshot down", "make up failed. What it left is in evidence/try.\n"),
    ],
)
def test_it_saves_and_cleans_up_and_never_says_that_all_passed(
    failing: str, code: int, called: str, said: str, tmp_path: Path
) -> None:
    # A copy, as it works where it lies. There is no Makefile there, so not even
    # the real make could do anything.
    (tmp_path / "platform" / "cluster").mkdir(parents=True)
    for script in ("rehearse.sh", "cluster/common.sh"):
        shutil.copy(PLATFORM / script, tmp_path / "platform" / script)
    page = tmp_path / "evidence" / "try" / "baseline" / "summary.md"
    page.parent.mkdir(parents=True)
    page.write_text("# The lab broke its promises: a\n\nCommit\n")
    make = tmp_path / "bin" / "make"
    make.parent.mkdir()
    make.write_text(f'#!/bin/sh\necho "$1" >>"{tmp_path}/called"\n[ "$1" != {failing} ]\n')
    make.chmod(0o755)
    done = subprocess.run(
        [tmp_path / "platform" / "rehearse.sh", "up", "baseline"],
        env={"PATH": f"{make.parent}:/usr/bin:/bin", "LAB_RUN_ID": "try"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert (tmp_path / "called").read_text().split() == called.split()
    assert done.returncode == code
    assert done.stdout.endswith(said)
    assert "passed" not in done.stdout
