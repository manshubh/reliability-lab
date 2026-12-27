"""Command line entry point: ``gameday validate``."""

import argparse
import sys
from pathlib import Path

from lab_gameday.files import ExperimentError, load, read_names


def main(argv: list[str] | None = None) -> int:
    # The folders that define what an experiment can name. Every command needs them.
    folders = argparse.ArgumentParser(add_help=False)
    for flag, holds in {
        "--slos": "the SLO files",
        "--alerts": "the alerts' rules",
        "--manifests": "the services' Deployments",
    }.items():
        folders.add_argument(
            flag, metavar="DIR", type=_folder, required=True, help=f"the folder of {holds}"
        )

    parser = argparse.ArgumentParser(prog="gameday", description="The lab's experiments.")
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser(
        "validate",
        parents=[folders],
        help="check that every experiment file is complete and can prove something",
    )
    for command in (validate,):
        command.add_argument(
            "experiments", metavar="DIR", type=_folder, help="the folder of the experiment files"
        )
    args = parser.parse_args(argv)

    try:
        names = read_names(args.slos, args.alerts, args.manifests)
        match args.command:
            case "validate":
                experiments = load(args.experiments, names)
                print(f"experiments: {len(experiments)} complete files, and every check can fail")
    except ExperimentError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


def _folder(path: str) -> Path:
    if not Path(path).is_dir():
        raise argparse.ArgumentTypeError(f"no such folder: {path}")
    return Path(path)


if __name__ == "__main__":
    sys.exit(main())
