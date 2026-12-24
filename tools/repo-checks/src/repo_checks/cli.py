"""Command line entry point: ``repo-checks workflows [PATH ...] | images FILE ...``."""

import argparse
import sys
from pathlib import Path

from repo_checks.images import images, is_pinned
from repo_checks.workflows import check_workflow, workflow_files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="repo-checks", description="Checks that keep the repository's own rules."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    workflows = commands.add_parser(
        "workflows", help="check that every workflow run step is a single make target"
    )
    workflows.add_argument(
        "paths",
        nargs="*",
        type=Path,
        default=[Path(".github/workflows")],
        help="workflow files or folders (default: .github/workflows)",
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

    args = parser.parse_args(argv)
    missing = [p for p in args.paths if not p.exists()]
    if missing:
        parser.error(f"no such file or folder: {', '.join(map(str, missing))}")

    if args.command == "images":
        return _images(args.paths)
    return _workflows(args.paths)


def _workflows(paths: list[Path]) -> int:
    files = workflow_files(paths)
    violations = [v for f in files for v in check_workflow(f)]
    for violation in violations:
        print(violation, file=sys.stderr)
    if violations:
        return 1
    print(f"workflows: {len(files)} file(s) checked, every run step is a single make target")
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


if __name__ == "__main__":
    sys.exit(main())
