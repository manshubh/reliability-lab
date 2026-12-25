"""Command line entry point: ``slos check | write-alerts | check-alerts | check-loaded``."""

import argparse
import difflib
import sys
from pathlib import Path

from lab_slos import alert_tests, alerts, database, gateway, loaded
from lab_slos.files import Slo, SloError, load


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="slos", description="What the lab promises its users.")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser(
        "check", help="check that every SLO file is complete and that the lab can measure it"
    )
    write_alerts = commands.add_parser(
        "write-alerts", help="write the Prometheus rules that the SLO files ask for into FILE"
    )
    check_alerts = commands.add_parser(
        "check-alerts",
        help="fail unless FILE holds exactly what write-alerts would put there, and its alerts "
        "pass their tests",
    )
    for command in (check, write_alerts, check_alerts):
        command.add_argument(
            "directory", metavar="DIR", type=Path, help="the folder of the SLO files"
        )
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
    check.add_argument(
        "--queries",
        metavar="FILE",
        type=Path,
        required=True,
        help="the database exporter's queries, one of which counts the late orders",
    )
    for command in (write_alerts, check_alerts):
        command.add_argument("file", metavar="FILE", type=Path, help="the rules' file")
    check_alerts.add_argument(
        "--promtool-files",
        metavar="DIR",
        type=Path,
        required=True,
        help="where to put what promtool reads: each SLO's rules, and their tests",
    )
    check_loaded = commands.add_parser(
        "check-loaded",
        help="fail unless Prometheus runs the rules in every FILE as they are written there; "
        "its answer to /api/v1/rules comes on stdin",
    )
    check_loaded.add_argument("files", metavar="FILE", type=Path, nargs="+")
    check_loaded.add_argument(
        "--no-other-alerts",
        action="store_true",
        help="also fail on an alert that is in no FILE, and on any rule that can't be evaluated",
    )
    args = parser.parse_args(argv)
    if args.command == "check-loaded":
        return _check_loaded(args.files, sys.stdin.read(), args.no_other_alerts)
    if not args.directory.is_dir():
        parser.error(f"no such folder: {args.directory}")
    if args.command == "check":
        for file in (args.routes, args.gateway, args.queries):
            if not file.is_file():
                parser.error(f"no such file: {file}")

    try:
        slos = load(args.directory)
    except SloError as error:
        print(error, file=sys.stderr)
        return 1
    match args.command:
        case "check":
            return _check(args.directory, slos, args.routes, args.gateway, args.queries)
        case "write-alerts":
            args.file.write_text(alerts.render(slos), encoding="utf-8")
            print(f"wrote {args.file}")
            return 0
        case _:
            return _check_alerts(args.file, slos, args.promtool_files)


def _check(directory: Path, slos: list[Slo], routes: Path, values: Path, queries: Path) -> int:
    problems = [
        *gateway.check(directory, slos, routes, values),
        *database.check(directory, slos, queries),
    ]
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        return 1
    print(f"slos: {len(slos)} files, and the lab can measure every one")
    return 0


def _check_alerts(file: Path, slos: list[Slo], promtool_files: Path) -> int:
    committed = file.read_text(encoding="utf-8") if file.is_file() else ""
    generated = alerts.render(slos)
    if committed != generated:
        changes = difflib.unified_diff(
            committed.splitlines(),
            generated.splitlines(),
            "committed",
            "generated",
            n=0,
            lineterm="",
        )
        print(
            f"{file} isn't what the SLO files ask for:",
            *list(changes)[:20],
            "Change an SLO file or the code in tools/slos, never this one, then run 'make alerts'.",
            sep="\n",
            file=sys.stderr,
        )
        return 1
    if failures := alert_tests.run(slos, file, promtool_files):
        print(failures, f"{file}: its alerts fail their tests", sep="\n", file=sys.stderr)
        return 1
    print(f"alerts: {file} is what the SLO files ask for, and every alert works")
    return 0


def _check_loaded(files: list[Path], answer: str, no_other_alerts: bool) -> int:
    problems = list(loaded.problems(files, answer, no_other_alerts=no_other_alerts))
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        return 1
    print(f"alerts: Prometheus runs the rules of {len(files)} files as they are written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
