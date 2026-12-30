"""Command line entry point: ``report RUN``."""

import argparse
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from lab_gameday.evidence import look_for_private
from lab_gameday.seams import LabError
from lab_load.recording import whole
from lab_report import page
from lab_report.run import ReportError, load


def main(argv: list[str] | None = None) -> int:
    """Write the page, and return the exit code.

    0: the report tells everything, whatever that is. A failed experiment isn't a failed
    report. 1: something is missing, which the page says as well, or there is no page.
    """
    parser = argparse.ArgumentParser(
        prog="report", description="Tell what a game day showed, in a page."
    )
    parser.add_argument("run", metavar="RUN", type=Path, help="the game day's folder")
    parser.add_argument(
        "--slos", metavar="DIR", type=Path, required=True, help="the folder of the SLO files"
    )
    parser.add_argument(
        "--experiments", metavar="DIR", type=Path, required=True, help="that of the experiments"
    )
    args = parser.parse_args(argv)

    try:
        run = load(args.run, args.slos, args.experiments)
        made = page.make(run)
        file = args.run / page.FILE
        with whole(file) as unfinished:
            unfinished.write_text(made.html, encoding="utf-8")
        problems = [*made.missing, *_private(file)]
    # An OSError says which file it is about.
    except (ReportError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(f"Written to {file}")
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)
    return 1 if problems else 0


def _private(file: Path) -> list[str]:
    """Why this mustn't be published, if it says whose machine it was.

    It stays where it is, as whoever made it may read it. The evidence itself was looked at
    when it was kept.
    """
    with TemporaryDirectory(prefix="report-") as name:
        shutil.copy(file, name)
        try:
            look_for_private(Path(name))
        except LabError as error:
            return [str(error)]
    return []


if __name__ == "__main__":
    sys.exit(main())
