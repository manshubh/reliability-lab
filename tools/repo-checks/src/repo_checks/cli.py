"""Command line entry point: ``repo-checks workflows | images | runbooks``, each with its files."""

import argparse
import sys
from pathlib import Path

from repo_checks import runbooks
from repo_checks.images import images, is_pinned
from repo_checks.workflows import check_rehearsals, check_workflow, workflow_files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="repo-checks", description="Checks that keep the repository's own rules."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    workflows = commands.add_parser(
        "workflows",
        help="check that every workflow run step is a single make target, and that a workflow "
        "which makes a lab does the same as its rehearsal",
    )
    workflows.add_argument(
        "paths",
        nargs="*",
        type=Path,
        default=[Path(".github/workflows")],
        help="workflow files or folders (default: .github/workflows)",
    )
    workflows.add_argument(
        "--makefile",
        metavar="FILE",
        type=Path,
        required=True,
        help="where the rehearsals are",
    )

    images_command = commands.add_parser(
        "images", help="check that every image a file names is pinned by digest"
    )
    images_command.add_argument(
        "paths",
        metavar="FILE",
        nargs="+",
        type=Path,
        help="rendered Kubernetes manifests, a Dockerfile, .ko.yaml or versions.yaml",
    )

    runbooks_command = commands.add_parser(
        "runbooks", help="check that every alert leads to a complete runbook"
    )
    runbooks_command.add_argument(
        "paths", metavar="FILE", nargs="+", type=Path, help="PrometheusRule files with alerts"
    )
    runbooks_command.add_argument(
        "--repository",
        metavar="DIR",
        type=Path,
        required=True,
        help="the repository, with the runbooks, and where an alert may be in a file not named",
    )

    args = parser.parse_args(argv)
    missing = [p for p in args.paths if not p.exists()]
    if missing:
        parser.error(f"no such file or folder: {', '.join(map(str, missing))}")

    if args.command == "images":
        return _images(args.paths)
    if args.command == "runbooks":
        return _runbooks(args.repository, args.paths)
    return _workflows(args.paths, args.makefile)


def _workflows(paths: list[Path], makefile: Path) -> int:
    files = workflow_files(paths)
    violations = [str(v) for f in files for v in check_workflow(f)]
    violations += check_rehearsals(files, makefile)
    if not files:
        violations.append("there is no workflow to check")
    for violation in violations:
        print(violation, file=sys.stderr)
    if violations:
        return 1
    print(
        f"workflows: {len(files)} file(s) checked, every run step is a single make target, and "
        "every lab has its rehearsal"
    )
    return 0


def _images(paths: list[Path]) -> int:
    found = [image for path in paths for image in images(path)]
    unpinned = [image for image in found if not is_pinned(image.reference)]
    for image in unpinned:
        print(image, file=sys.stderr)
    if unpinned:
        print(
            "Pin each by the digest of its multi-arch index, which "
            "'docker buildx imagetools inspect <image>' prints.",
            file=sys.stderr,
        )
        return 1
    print(f"images: {len(found)} reference(s) in {len(paths)} file(s), every one has a digest")
    return 0


def _runbooks(repository: Path, files: list[Path]) -> int:
    problems = list(runbooks.check(repository, files))
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        return 1
    alerts = sum(len(runbooks.alerts(file)) for file in files)
    pages = len(runbooks.runbooks(repository))
    print(f"runbooks: {alerts} alert(s) in {len(files)} file(s), {pages} runbook(s), all complete")
    return 0


if __name__ == "__main__":
    sys.exit(main())
