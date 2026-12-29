"""What counts as an answer of kubectl's."""

from pathlib import Path

import pytest

from lab_gameday.kubectl import as_json, kubectl
from lab_gameday.seams import LabError


@pytest.mark.parametrize("said", ["", '{"items": [', "<html>", r"\377{}"])
def test_without_an_error_it_can_still_be_no_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, said: str
) -> None:
    fake = tmp_path / "kubectl"
    fake.write_text(f"#!/bin/sh\nprintf '{said}'\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(LabError, match="an answer that can't be read"):
        as_json(kubectl("get", "pods", "-o", "json"))
