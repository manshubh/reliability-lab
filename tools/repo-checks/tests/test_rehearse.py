"""What a rehearsal does and says, with a stand-in for make, far away from any lab."""

import shutil
import subprocess
from pathlib import Path

import pytest

PLATFORM = Path(__file__).parents[3] / "platform"

BASELINE, GAME_DAY = "up baseline", "up gameday report"
REPORTED = "down up gameday report snapshot down"


@pytest.mark.parametrize(
    ("stages", "failing", "called", "last"),
    [
        (BASELINE, "", "down up baseline snapshot down", "The lab broke its promises: a"),
        (BASELINE, "up", "down up snapshot down", "error: make up failed. What it left is in "),
        (GAME_DAY, "", REPORTED, "Every stage ran to its end. What they found is in evidence/try."),
        # The report explains a failure. It neither hides it nor takes its place.
        (GAME_DAY, "gameday", REPORTED, "error: make gameday failed. What it left is in "),
        (GAME_DAY, "gameday report", REPORTED, "error: make gameday failed. What it left is in "),
        (GAME_DAY, "report", REPORTED, "error: make report failed. What it left is in "),
        # Nothing was broken yet, so there is nothing to report.
        (GAME_DAY, "up", "down up snapshot down", "error: make up failed. What it left is in "),
    ],
)
def test_it_saves_and_cleans_up_and_never_says_that_all_passed(
    stages: str, failing: str, called: str, last: str, tmp_path: Path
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
    make.write_text(
        f'#!/bin/sh\necho "$1" >>"{tmp_path}/called"\n'
        f'case " {failing} " in *" $1 "*) exit 1 ;; esac\n'
    )
    make.chmod(0o755)
    done = subprocess.run(
        [tmp_path / "platform" / "rehearse.sh", *stages.split()],
        env={"PATH": f"{make.parent}:/usr/bin:/bin", "LAB_RUN_ID": "try"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert (tmp_path / "called").read_text().split() == called.split()
    assert done.returncode == (1 if failing else 0)
    assert done.stdout.splitlines()[-1].startswith(last)
    assert "passed" not in done.stdout
