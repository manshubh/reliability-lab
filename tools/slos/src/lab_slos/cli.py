"""Command line entry point: ``slos check DIR --routes FILE --gateway FILE``."""

import argparse
import sys
from pathlib import Path

from lab_slos import gateway
from lab_slos.files import SloError, load


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="slos", description="What the lab promises its users.")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser(
        "check", help="check that every SLO file is complete and that the gateway can measure it"
    )
    check.add_argument("directory", metavar="DIR", type=Path, help="the folder of the SLO files")
    check.add_argument(
        "--routes",
        metavar="FILE",
        type=Path,
        required=True,
        help="the journeys' HTTPRoutes, whose names an SLO's journey must match",
    )
    check.add_argument(
        "--gateway",
        metavar="FILE",
        type=Path,
        required=True,
        help="the Traefik chart's values, with the histogram buckets a threshold must be in",
    )
    args = parser.parse_args(argv)
    if not args.directory.is_dir():
        parser.error(f"no such folder: {args.directory}")
    for file in (args.routes, args.gateway):
        if not file.is_file():
            parser.error(f"no such file: {file}")

    try:
        slos = load(args.directory)
        problems = list(gateway.check(args.directory, slos, args.routes, args.gateway))
    except SloError as error:
        problems = error.problems
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        return 1
    print(f"slos: {len(slos)} files, and the gateway can measure every one")
    return 0


if __name__ == "__main__":
    sys.exit(main())
