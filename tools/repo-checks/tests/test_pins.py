"""Versions that are pinned in two places, and must move together."""

import tomllib
from pathlib import Path

import yaml

REPO = Path(__file__).parents[3]
STACK = REPO / "platform/observability/kube-prometheus-stack-values.yaml"


def test_promtool_is_the_version_the_lab_runs() -> None:
    # Another version may evaluate a rule differently, and then the alerts'
    # tests would say nothing about the lab.
    tools = tomllib.loads((REPO / ".mise.toml").read_text())["tools"]
    image = yaml.safe_load(STACK.read_text())["prometheus"]["prometheusSpec"]["image"]
    # The image's tag is v3.15.0-distroless where the release is 3.15.0.
    lab = image["tag"].removeprefix("v").removesuffix("-distroless")
    assert tools["aqua:prometheus/prometheus"] == lab, (
        f"set aqua:prometheus/prometheus in .mise.toml to {lab}, the version in {STACK.name}, "
        "then run 'mise lock'"
    )
