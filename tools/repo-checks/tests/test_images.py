from pathlib import Path

import pytest

from repo_checks.cli import main
from repo_checks.images import images, is_pinned

MANIFESTS = Path(__file__).parent / "fixtures" / "images.yaml"
DIGEST = "@sha256:" + "0f1e2d3c" * 8


@pytest.mark.parametrize(
    "reference",
    [
        f"example.com/api:1.0{DIGEST}",
        f"example.com/api{DIGEST}",
        "ko://reliability-lab/app/cmd/api",
        "localhost:5001/alert-sink",
    ],
)
def test_pinned(reference: str) -> None:
    assert is_pinned(reference)


@pytest.mark.parametrize(
    "reference",
    [
        "example.com/api",
        "example.com/api:1.0",
        "example.com/api:1.0@sha256:0f1e2d3c",
        # Only the alert sink gets its digest later, not whatever is in the
        # lab's registry.
        "localhost:5001/other",
        "localhost:5001/alert-sink:latest",
    ],
)
def test_not_pinned(reference: str) -> None:
    assert not is_pinned(reference)


def test_finds_every_image_in_manifests_and_who_uses_it() -> None:
    found = [(i.where, i.reference) for i in images(MANIFESTS) if not is_pinned(i.reference)]
    assert found == [
        ("Deployment/operator", "example.com/bad-init:1.0"),
        ("Deployment/operator", "example.com/bad-reloader:1.0"),
        ("Prometheus/lab", "example.com/bad-prometheus:1.0"),
        ("Cluster/orders-db", "example.com/bad-postgres:18"),
    ]


def test_dockerfile_stages_are_not_images(tmp_path: Path) -> None:
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        "# FROM a comment\n"
        "FROM --platform=linux/amd64 example.com/python:3 AS build\n"
        "COPY --from=example.com/uv:1 /uv /bin/uv\n"
        "FROM build AS test\n"
        "from example.com/python:3\n"
        "COPY --from=build /app /app\n"
        "COPY --chown=1 --from=0 /app /app\n"
        "COPY . .\n"
    )
    assert [(i.where, i.reference) for i in images(dockerfile)] == [
        ("line 2", "example.com/python:3"),
        ("line 3", "example.com/uv:1"),
        ("line 5", "example.com/python:3"),
    ]


def test_images_outside_manifests(tmp_path: Path) -> None:
    ko = tmp_path / ".ko.yaml"
    ko.write_text("defaultBaseImage: example.com/static:nonroot\ndefaultPlatforms: [linux/arm64]\n")
    versions = tmp_path / "versions.yaml"
    versions.write_text("node_image: example.com/node:v1\nplugin_version: 3.15.13\n")
    assert [i.reference for i in images(ko)] == ["example.com/static:nonroot"]
    assert [(i.where, i.reference) for i in images(versions)] == [
        ("node_image", "example.com/node:v1")
    ]


def test_cli_names_the_file_the_object_and_the_image(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["images", str(MANIFESTS)]) == 1
    message = capsys.readouterr().err
    assert (
        "images.yaml: Prometheus/lab: the image 'example.com/bad-prometheus:1.0' has no digest"
        in message
    )
    assert "docker buildx imagetools inspect" in message

    pinned = tmp_path / "versions.yaml"
    pinned.write_text(f"node_image: example.com/node:v1{DIGEST}\n")
    assert main(["images", str(pinned)]) == 0
    assert "1 reference(s) in 1 file(s)" in capsys.readouterr().out
