"""Compare the rules that Prometheus runs with the files they come from.

A changed file can take a minute to reach Prometheus. The names of its rules
don't tell when it has: after a new target, they are the same as before, and
only the limits differ. So everything a rule says is compared.
"""

import json
import re
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml


def problems(files: Sequence[Path], answer: str, *, no_other_alerts: bool) -> Iterator[str]:
    """Yield one message for each rule in files that Prometheus doesn't run as it is written.

    files are PrometheusRules, and answer is what Prometheus's rules API
    (/api/v1/rules) said. With no_other_alerts, an alert that is in none of the
    files is a problem too, and so is any rule at all that fails.
    """
    try:
        groups = json.loads(answer)["data"]["groups"]
    except ValueError, KeyError:
        yield f"this isn't an answer from Prometheus's rules API: {answer[:200]!r}"
        return
    running = [(group["name"], rule) for group in groups for rule in group["rules"]]
    copies = defaultdict(list)
    for group, rule in running:
        copies[group, rule["name"]].append(rule)
    written = {
        (group["name"], rule.get("alert") or rule["record"]): rule
        for file in files
        for group in yaml.safe_load(file.read_text(encoding="utf-8"))["spec"]["groups"]
        for rule in group["rules"]
    }
    for (group, name), rule in written.items():
        match copies[group, name]:
            case []:
                yield f"{name}, in group {group}: Prometheus hasn't loaded it"
            case [only]:
                for problem in _differences(rule, only):
                    yield f"{name}, in group {group}: {problem}"
            case several:
                # Such as after a PrometheusRule got a new name: kubectl apply
                # makes the new one, and leaves the old one where it is.
                yield (
                    f"{name}, in group {group}: Prometheus runs it {len(several)} times. "
                    "Is an old copy of its PrometheusRule still in the cluster?"
                )
    if no_other_alerts:
        for group, rule in running:
            if (group, rule["name"]) in written:
                continue
            if rule["type"] == "alerting":
                yield f"{rule['name']}, in group {group}: Prometheus runs it, but no file has it"
            if rule["health"] == "err":
                yield f"{rule['name']}, in group {group}: health: err {rule['lastError']}"


def _differences(written: Mapping[str, Any], running: Mapping[str, Any]) -> Iterator[str]:
    # What each part is called in the file and in the answer, and what it is
    # when it isn't there.
    pairs = {
        "expr": (_uniform(written["expr"]), _uniform(running["query"])),
        "labels": (written.get("labels", {}), running.get("labels", {})),
        "annotations": (written.get("annotations", {}), running.get("annotations", {})),
        "keep_firing_for": (
            written.get("keep_firing_for", "0s"),
            f"{running.get('keepFiringFor', 0)}s",
        ),
    }
    for part, (in_file, in_prometheus) in pairs.items():
        if in_file != in_prometheus:
            yield f"{part} in Prometheus: {in_prometheus}, in the file: {in_file}"
    # Unknown until it has been evaluated once.
    if running["health"] != "ok":
        yield f"health: {running['health']} {running.get('lastError', '')}"


def _uniform(query: str) -> str:
    """Write a query without spaces, and with the labels in each {} sorted, as Prometheus does."""
    return re.sub(
        r"\{(.*?)\}",
        lambda labels: "{" + ",".join(sorted(labels[1].split(","))) + "}",
        "".join(query.split()),
    )
