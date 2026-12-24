"""Command line entry point: ``dashboards write DIR | check DIR | queries``, with ``--slos DIR``."""

import argparse
import sys
from pathlib import Path

from lab_dashboards import generate
from lab_slos.files import SloError, load


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="dashboards", description="The lab's Grafana dashboards, as code."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    write = commands.add_parser("write", help="write every dashboard's JSON file into DIR")
    check = commands.add_parser(
        "check", help="fail unless DIR holds exactly what write would put there"
    )
    for command in (write, check):
        command.add_argument("directory", metavar="DIR", type=Path)
    queries = commands.add_parser(
        "queries",
        help="print every panel's queries, one per line: dashboard, panel and PromQL, "
        "separated by tabs",
    )
    for command in (write, check, queries):
        command.add_argument(
            "--slos",
            metavar="DIR",
            type=Path,
            required=True,
            help="the folder of the SLO files, which hold the dashboards' limits",
        )
    args = parser.parse_args(argv)

    if not args.slos.is_dir():
        parser.error(f"no such folder: {args.slos}")
    try:
        slos = load(args.slos)
    except SloError as error:
        print(error, file=sys.stderr)
        return 1

    if args.command == "queries":
        for q in generate.queries(slos):
            print(q.dashboard, q.panel, q.expr, sep="\t")
        return 0

    if not args.directory.is_dir():
        parser.error(f"no such folder: {args.directory}")
    if args.command == "write":
        for path in generate.write(args.directory, slos):
            print(f"wrote {path}")
        return 0

    problems = list(generate.check(args.directory, slos))
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print(
            "The JSON isn't what the code makes of the SLO files. Change the code in "
            "tools/dashboards or an SLO file, never the JSON, then run 'make dashboards'.",
            file=sys.stderr,
        )
        return 1
    print(f"dashboards: {len(generate.dashboards(slos))} files match the code")
    return 0


if __name__ == "__main__":
    sys.exit(main())
