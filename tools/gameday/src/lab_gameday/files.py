"""Read the experiment files, and say everything that is wrong with them at once.

pydantic finds the mistakes, but says "Extra inputs are not permitted" without
naming the fields there are, and calls a list of checks by its position. So each
of its findings is said again here: the file, the field, and what would be right.
"""

import re
from collections.abc import Hashable, Iterator, Sequence
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from lab_gameday import model, rules
from lab_gameday.model import Experiment, Fields, Names, Service
from lab_slos.files import SloError
from lab_slos.files import load as load_slos
from repo_checks.runbooks import alerts as alerts_in


class ExperimentError(Exception):
    """The files can't be used. Every problem found is in it, one message each."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("\n".join(problems))


def load(path: Path, names: Names) -> list[Experiment]:
    """Return the experiment in a file, or every one in a folder, in the order of their names.

    Raise ExperimentError if anything is wrong with any of them.
    """
    experiments: list[Experiment] = []
    problems: list[str] = []
    for file in sorted(path.iterdir()) if path.is_dir() else [path]:
        # Such as macOS's .DS_Store, or an editor's copy of an open file.
        if file.name.startswith("."):
            continue
        # Skipped without a word, it would be an experiment that never runs.
        if file.suffix != ".yaml":
            problems.append(f"{file}: only .yaml files belong here. Rename it, or move it away")
            continue
        found = _load(file, names, experiments)
        problems += [f"{file}: {problem}" for problem in found]
    if not experiments and not problems:
        problems.append(f"{path}: there is no experiment here")
    if problems:
        raise ExperimentError(problems)
    return experiments


def _load(file: Path, names: Names, experiments: list[Experiment]) -> Iterator[str]:
    """Add the file's experiment to the others, and yield what is wrong with it."""
    loader = _Loader(file.read_bytes())
    try:
        fields = loader.get_single_data()
    except yaml.YAMLError as error:
        yield f"isn't valid YAML: {error}"
        return
    yield from loader.twice
    try:
        experiment = Experiment.model_validate(fields, context=names)
    except ValidationError as error:
        yield from _in_our_words(error, fields)
        return
    if experiment.id != file.stem:
        yield f"the id in it is {experiment.id!r}. The file and the experiment must have one name"
    for other in experiments:
        if other.id[:3] == experiment.id[:3]:
            yield f"{other.id} has the number {other.id[:3]} already. Take another one"
    experiments.append(experiment)
    yield from rules.problems(experiment, names)


class _Loader(yaml.SafeLoader):
    """Notices a key that is there twice. YAML keeps the last one without a word."""

    def __init__(self, text: bytes) -> None:
        super().__init__(text)
        self.twice: list[str] = []

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Hashable, Any]:
        lines: dict[str, int] = {}
        for key, _ in node.value:
            name, line = str(key.value), key.start_mark.line + 1
            if name in lines:
                where = f"line {lines[name]} and line {line}"
                self.twice.append(f"{name} is there twice, in {where}. Keep one")
            lines[name] = line
        return super().construct_mapping(node, deep)


# The groups of fields, by the part of pydantic's path that leads to them. For a kind
# of fault or of check, that part is the kind, which pydantic puts after its place.
_GROUPS: dict[str | int, type[Fields]] = {
    "crash": model.Crash,
    "delay": model.Delay,
    "partition": model.Partition,
    "outage": model.Outage,
    "SLO check": model.SloCheck,
    "measure check": model.MeasureCheck,
    "recovery check": model.RecoveredCheck,
    "recovered": model.Recovery,
    "alerts": model.ExpectedAlert,
    "abort_if": model.Abort,
    "known_weakness": model.KnownWeakness,
    "variants": model.Variant,
}


def _in_our_words(error: ValidationError, fields: Any) -> Iterator[str]:
    """Say what a person can't guess, such as the fields there are. The rest pydantic says well."""
    for finding in error.errors(include_url=False):
        path, given = finding["loc"], finding["input"]
        where = _where(path, fields)
        group = next((_GROUPS[part] for part in reversed(path[:-1]) if part in _GROUPS), Experiment)
        known = {info.alias or name: info.description for name, info in group.model_fields.items()}
        match finding["type"]:
            case "model_type" if not path:
                needed = [name for name, info in group.model_fields.items() if info.is_required()]
                yield f"has no fields. It needs {', '.join(needed)}"
            case "extra_forbidden":
                yield f"unknown field {where}. Known are {', '.join(known)}"
            case "missing":
                yield f"{where} is missing: {known[str(path[-1])]}"
            case "union_tag_not_found" | "union_tag_invalid" if path == ("fault",):
                kind = given.get("type", "missing")
                yield f"fault.type must be crash, delay, partition or outage, not {kind}"
            case "union_tag_not_found":
                either = "slo or measure" if path[0] == "during" else "measure or recovered"
                yield f"{where} doesn't say what to check. It needs {either}"
            case "union_tag_invalid":
                yield f"{where} is a {finding['ctx']['tag']}, which can't be under {path[0]}"
            # Raised in model.py.
            case "value_error":
                yield f"{where} {finding['ctx']['error']}"
            case "invalid_key":
                yield f"a field can't be called {given!r}. YAML makes that of on, off, yes and no"
            case "string_type" if isinstance(given, bool):
                yield (
                    f"{where} must be text, not {given}. Put it in quotes: without them, YAML "
                    "takes on, off, yes and no for true and false"
                )
            case _:
                yield f"{where}: {finding['msg']}. It is {given!r}"


def _where(path: Sequence[str | int], fields: Any) -> str:
    """Write pydantic's path as a person would: during[browse-burn].burn_below."""
    where = ""
    for depth, part in enumerate(path):
        # The kind of a fault or of a check, which pydantic puts after its place.
        if part == "[key]" or (depth == (1 if path[0] == "fault" else 2) and part in _GROUPS):
            continue
        try:
            fields = fields[part]
        except KeyError, TypeError:
            fields = None
        if isinstance(part, int):
            entry = fields if isinstance(fields, dict) else {}
            names = [entry[name] for name in ("id", "alert", "slo") if name in entry]
            where += f"[{names[0] if names else f'no. {part + 1}'}]"
        else:
            where += f".{part}" if where else part
    return where


def read_names(slos: Path, alerts: Path, manifests: Path) -> Names:
    """Collect the names that experiments can use from the folders that define them."""
    try:
        targets = {slo.name: slo.target_percent for slo in load_slos(slos)}
    except SloError as error:
        raise ExperimentError([str(error)]) from None
    rung = []
    for file in sorted(alerts.glob("*.yaml")):
        try:
            rung += [str(rule["alert"]) for rule in alerts_in(file)]
        except ValueError as error:
            raise ExperimentError([f"{file}: {error}"]) from None
    return Names(targets, rung, dict(_services(manifests)))


def _services(manifests: Path) -> Iterator[tuple[str, Service]]:
    for file in sorted(manifests.glob("*.yaml")):
        for manifest in yaml.safe_load_all(file.read_bytes()):
            if manifest and manifest["kind"] == "Deployment":
                [container] = manifest["spec"]["template"]["spec"]["containers"]
                yield manifest["metadata"]["name"], _service(container.get("env", []))


def _service(env: list[dict[str, Any]]) -> Service:
    calls = set()
    for variable in env:
        # http://orders:8080 is a call to orders.
        calls |= set(re.findall(r"//([a-z-]+):", variable.get("value", "")))
        # The operator puts a database's address into the Secret <database>-app.
        secret = variable.get("valueFrom", {}).get("secretKeyRef", {}).get("name", "")
        calls |= {secret.removesuffix("-app")} if secret else set()
    return Service({variable["name"]: variable.get("value") for variable in env}, calls)
