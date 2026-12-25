"""A run's page: printed here, kept in a file, and in a workflow shown by GitHub as well.

GitHub shows it on the page of the workflow's run. So nobody has to download ten
artifacts to read ten verdicts.
"""

import os
from pathlib import Path


class Page:
    def __init__(self, file: Path) -> None:
        # An earlier run's must not pass for this one's.
        file.unlink(missing_ok=True)
        github = _on_github()
        self._files = [file, Path(github)] if github else [file]
        # Of a run that is stopped, or that its step's limit cuts off, this is
        # all that says so.
        self._title = "not finished: it is still running, was stopped, or crashed"
        self._parts: list[str] = []

    def tell(self, part: str) -> None:
        """Print a part of the result, and add it to the page: a run that dies has what it knew."""
        print(f"\n{part}", flush=True)
        self._parts.append(part)
        self._write()

    def end(self, outcome: str) -> None:
        """How the run ended, as the page's title. The terminal has it as its last line."""
        self._title = outcome
        self._write()

    def _write(self) -> None:
        # All of it, every time. GitHub's file belongs to this step alone, so
        # nothing of anybody else's is lost.
        title = f"# {self._title[:1].upper()}{self._title[1:]}"
        for file in self._files:
            file.write_text("\n\n".join([title, *self._parts]) + "\n")


def annotate(kind: str, sentence: str) -> None:
    """In a workflow, show an "error" or a "warning" on the run's page, not only in its log."""
    if _on_github():
        # GitHub reads a single line, and takes % for the start of a code.
        line = sentence.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::{kind}::{line}", flush=True)


def _on_github() -> str | None:
    """The file that GitHub makes a page of. Elsewhere there is none, or its name is empty."""
    return os.environ.get("GITHUB_STEP_SUMMARY")
