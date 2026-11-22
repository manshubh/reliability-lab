"""Command line entry point: ``dashboards write DIR | check DIR | queries``."""

import argparse
import sys
from pathlib import Path

from lab_dashboards import generate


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
    commands.add_parser(
        "queries",
        help="print every panel's queries, one per line: dashboard, panel and PromQL, "
        "separated by tabs",
    )
    args = parser.parse_args(argv)

    if args.command == "queries":
        for q in generate.queries():
            print(q.dashboard, q.panel, q.expr, sep="\t")
        return 0

    if not args.directory.is_dir():
        parser.error(f"no such folder: {args.directory}")
    if args.command == "write":
        for path in generate.write(args.directory):
            print(f"wrote {path}")
        return 0

    problems = list(generate.check(args.directory))
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print(
            "The dashboards' code and their JSON disagree. Change the code in "
            "tools/dashboards, never the JSON, then run 'make dashboards'.",
            file=sys.stderr,
        )
        return 1
    print(f"dashboards: {len(generate.DASHBOARDS)} files match the code")
    return 0


if __name__ == "__main__":
    sys.exit(main())
