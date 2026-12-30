"""Command line entry point: ``report RUN``."""

import argparse
import shutil
import sys
import traceback
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory

from lab_gameday.evidence import look_for_private
from lab_gameday.seams import LabError
from lab_load.recording import whole
from lab_report import page, postmortem
from lab_report.run import ReportError, Run, load


def main(argv: list[str] | None = None) -> int:
    """Write the page and the drafts, and return the exit code.

    0: the report tells everything, whatever that is. A failed experiment isn't a failed
    report. 1: something is missing, which the page says as well, or there is no page.
    """
    parser = argparse.ArgumentParser(
        prog="report", description="Tell what a game day showed, in a page and in drafts."
    )
    parser.add_argument("run", metavar="RUN", type=Path, help="the game day's folder")
    parser.add_argument(
        "--slos", metavar="DIR", type=Path, required=True, help="the folder of the SLO files"
    )
    parser.add_argument(
        "--experiments", metavar="DIR", type=Path, required=True, help="that of the experiments"
    )
    parser.add_argument(
        "--template", metavar="FILE", type=Path, required=True, help="that of a postmortem"
    )
    args = parser.parse_args(argv)

    try:
        run = load(args.run, args.slos, args.experiments)
        drafts, problems = _drafts(run, args.template)
        made = page.make(run, {file.parent.name: file.name for file in drafts})
        file = args.run / page.FILE
        with whole(file) as unfinished:
            unfinished.write_text(made.html, encoding="utf-8")
        problems += made.missing
        problems += _private(args.run, [file, *drafts])
    # An OSError says which file it is about.
    except (ReportError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(f"Written to {file}")
    for draft in drafts:
        changed = postmortem.by_a_person(draft)
        what = "A postmortem that somebody has worked on, left as it was" if changed else "A draft"
        print(f"{what}: {draft}")
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)
    return 1 if problems else 0


def _drafts(run: Run, template: Path) -> tuple[list[Path], list[str]]:
    """The postmortems that there are now, and why another one couldn't be written.

    Each is written by itself, and the page doesn't need any of them.
    """
    there, problems = [], []
    for shown in run.shown:
        file: Path | None = shown.folder / postmortem.FILE
        try:
            file = postmortem.save(run, shown, template.read_text(encoding="utf-8"))
        except (postmortem.TemplateError, OSError, ValueError) as error:
            problems.append(f"{shown.name}: its postmortem can't be drafted: {error}")
        except Exception as error:
            # Something that nobody thought of.
            traceback.print_exception(error, file=sys.stderr)
            said = type(error).__name__
            problems.append(f"{shown.name}: its postmortem can't be drafted: {said}")
        # An older one may be there all the same.
        if file and file.is_file():
            there.append(file)
    return there, problems


def _private(run: Path, written: Sequence[Path]) -> list[str]:
    """Why these mustn't be published, if they say whose machine it was.

    They stay where they are, as whoever made them may read them. The evidence itself was
    looked at when it was kept.
    """
    with TemporaryDirectory(prefix="report-") as name:
        for file in written:
            copy = Path(name) / file.relative_to(run)
            copy.parent.mkdir(exist_ok=True)
            shutil.copy(file, copy)
        try:
            look_for_private(Path(name))
        except LabError as error:
            return [str(error)]
    return []


if __name__ == "__main__":
    sys.exit(main())
