"""Command line entry point: ``gameday validate | show | write-schemas | check-schemas``."""

import argparse
import sys
from pathlib import Path

from lab_gameday import schema
from lab_gameday.files import ExperimentError, load, read_names
from lab_gameday.model import Experiment
from lab_gameday.show import show
from lab_gameday.translate import translate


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
    show_run = commands.add_parser(
        "show",
        parents=[folders],
        help="print everything that an experiment would do, second by second, and do none of it",
    )
    for command in (validate, show_run):
        command.add_argument(
            "experiments", metavar="DIR", type=_folder, help="the folder of the experiment files"
        )
    show_run.add_argument("experiment", metavar="EXPERIMENT", help="its name, or e03 for short")
    show_run.add_argument("--variant", metavar="VARIANT", help="one of its variants")
    write_schemas = commands.add_parser(
        "write-schemas", parents=[folders], help="write the JSON Schemas into the folder DIR"
    )
    check_schemas = commands.add_parser(
        "check-schemas",
        parents=[folders],
        help="fail unless DIR holds exactly what write-schemas would put there",
    )
    for command in (write_schemas, check_schemas):
        command.add_argument("schemas", metavar="DIR", type=_folder, help="the schemas' folder")
    args = parser.parse_args(argv)

    try:
        names = read_names(args.slos, args.alerts, args.manifests)
        match args.command:
            case "validate":
                experiments = load(args.experiments, names)
                print(f"experiments: {len(experiments)} complete files, and every check can fail")
            case "show":
                experiment = _find(load(args.experiments, names), args.experiment)
                try:
                    run = translate(experiment, args.variant or None)
                except ValueError as error:
                    raise ExperimentError([str(error)]) from None
                print(show(run))
            case "write-schemas":
                for name, text in schema.files(names).items():
                    (args.schemas / name).write_text(text, encoding="utf-8")
                    print(f"wrote {args.schemas / name}")
            case "check-schemas":
                # Every one, so that a person sees all that is different at once.
                return max(
                    _check_schema(args.schemas / name, text)
                    for name, text in schema.files(names).items()
                )
    except ExperimentError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


def _folder(path: str) -> Path:
    if not Path(path).is_dir():
        raise argparse.ArgumentTypeError(f"no such folder: {path}")
    return Path(path)


def _find(experiments: list[Experiment], name: str) -> Experiment:
    """The experiment of that name, or of that number."""
    for experiment in experiments:
        if name in (experiment.id, experiment.id.partition("-")[0]):
            return experiment
    there = ", ".join(experiment.id for experiment in experiments)
    raise ExperimentError([f"there is no experiment {name!r}. There are {there}"])


def _check_schema(file: Path, generated: str) -> int:
    if not file.is_file() or file.read_text(encoding="utf-8") != generated:
        print(
            f"{file} isn't what the code makes. Never change it by hand: run 'make schemas', "
            "also after a new SLO, alert or service, and see what is different",
            file=sys.stderr,
        )
        return 1
    print(f"schema: {file} is what the code makes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
