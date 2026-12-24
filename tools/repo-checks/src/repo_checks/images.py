"""Check that every container image is named by its digest.

A tag can be moved to other content and a digest can't, so only a digest says
what will run, tomorrow and on another machine. The images a chart brings are
settled by its templates as much as by our values: a new chart version can add
a container, or ignore a value it used to read. So this reads the rendered
manifests, not the values files.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

# Keys whose value, when it is text, is an image: a container's, a custom
# resource's (Prometheus, Alertmanager), and CloudNativePG's name for it.
_IMAGE_KEYS = {"image", "imageName"}

# Arguments that name the image of a container an operator adds to the pods it
# starts. No rendered manifest shows those pods.
_IMAGE_ARGUMENTS = ("--prometheus-config-reloader=",)

_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")

# The two instructions of a Dockerfile that can name an image. COPY --from
# takes files out of one that no FROM mentions.
_FROM = re.compile(
    r"^\s*FROM\s+(?:--\S+\s+)*(?P<image>\S+)(?:\s+AS\s+(?P<stage>\S+))?", re.IGNORECASE
)
_COPY_FROM = re.compile(r"^\s*COPY\s.*?--from=(?P<image>\S+)", re.IGNORECASE)

# The lab's own images have no digest until they are built, and `make up`
# writes it in as it deploys them: ko for the Go services, and
# platform/observability/up.sh for the alert sink.
_KO_SCHEME = "ko://"
_ALERT_SINK = "localhost:5001/alert-sink"

# Every scalar stays the text it was written as, which is all this needs. The
# safe loader would also stop at a bare `=`, an old YAML type that the
# Prometheus Operator's CRDs list as a plain value. The C version, when the
# library has it, reads the 100,000 lines the charts render to ten times faster.
_LOADER = getattr(yaml, "CBaseLoader", yaml.BaseLoader)


@dataclass(frozen=True)
class Image:
    """One image reference, and where it was found."""

    path: Path
    where: str
    reference: str

    def __str__(self) -> str:
        return f"{self.path}: {self.where}: the image {self.reference!r} has no digest"


def is_pinned(reference: str) -> bool:
    """Return True if reference has a digest, or gets one when it is deployed."""
    return (
        _DIGEST.search(reference) is not None
        or reference.startswith(_KO_SCHEME)
        or reference == _ALERT_SINK
    )


def images(path: Path) -> Iterator[Image]:
    """Yield every image that a file names, by the kind of file it is."""
    if path.name == "Dockerfile":
        found = _in_dockerfile(path.read_text())
    elif path.name == ".ko.yaml":
        found = _in_settings(path, "defaultBaseImage")
    elif path.name == "versions.yaml":
        found = _in_settings(path, "_image")
    else:
        found = _in_manifests(path)
    for where, reference in found:
        yield Image(path, where, reference)


def _in_manifests(path: Path) -> Iterator[tuple[str, str]]:
    with path.open() as file:
        for document in yaml.load_all(file, Loader=_LOADER):
            # A CRD's schema describes fields called image; it runs nothing.
            if not document or document["kind"] == "CustomResourceDefinition":
                continue
            where = f"{document['kind']}/{document['metadata']['name']}"
            for reference in _in_object(document):
                yield where, reference


def _in_object(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _IMAGE_KEYS and isinstance(value, str):
                yield value
            else:
                yield from _in_object(value)
    elif isinstance(node, list):
        for item in node:
            yield from _in_object(item)
    elif isinstance(node, str):
        for argument in _IMAGE_ARGUMENTS:
            if node.startswith(argument):
                yield node.removeprefix(argument)


def _in_dockerfile(text: str) -> Iterator[tuple[str, str]]:
    stages: set[str] = set()
    for number, line in enumerate(text.splitlines(), start=1):
        found = _FROM.match(line) or _COPY_FROM.match(line)
        if not found:
            continue
        # An earlier stage can stand, by its name or its number, where an
        # image can.
        if found["image"] not in stages and not found["image"].isdigit():
            yield f"line {number}", found["image"]
        if found.re is _FROM and found["stage"]:
            stages.add(found["stage"])


def _in_settings(path: Path, suffix: str) -> Iterator[tuple[str, str]]:
    for key, value in yaml.load(path.read_text(), Loader=_LOADER).items():
        if key.endswith(suffix):
            yield key, value
