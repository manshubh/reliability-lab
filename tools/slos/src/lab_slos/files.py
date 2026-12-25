"""Read the SLO files: one promise per file, its fields typed.

`load` refuses everything that is wrong with the files themselves, so code
that gets its SLOs from it never meets a half-written one. Whether the lab can
measure them is another question (see gateway.py and database.py).
"""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class Availability:
    """Good: any answer but a 5xx, out of all of them.

    A 4xx is good: the request was wrong, not the system.
    """


@dataclass(frozen=True)
class Latency:
    """Good: an answer in under `threshold_ms`, out of those that aren't a 5xx.

    A failure is often the fastest answer there is. Counted here, an outage
    would look like a very fast system; the availability SLO counts it.
    """

    threshold_ms: int

    @property
    def bucket(self) -> str:
        """The `le` label of the histogram bucket that ends at the threshold.

        It is in seconds, and Prometheus 3 writes a whole one as "1.0". With
        "1", a query matches nothing, without an error.
        """
        return str(self.threshold_ms / 1000)


@dataclass(frozen=True)
class Freshness:
    """Good: an order completed within `threshold_seconds`, out of those that are due.

    An order is due once it was placed `judged_after_seconds` ago. Judged any
    sooner, one that was completed in time could count as late, as a completion
    shows only when its transaction has committed.
    """

    threshold_seconds: int
    judged_after_seconds: int


@dataclass(frozen=True)
class Slo:
    """One promise, and how it is checked."""

    name: str
    # The name of its HTTPRoute (app/deploy/base/routes.yaml), which Prometheus
    # turns into the `journey` label. No request is made for process-order, so
    # that one has no route.
    journey: str
    promise: str
    indicator: Availability | Latency | Freshness
    # The share of answers, or of orders, that must be good.
    target_percent: float


class SloError(Exception):
    """The files can't be used. Every problem found is in it, one message each."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("\n".join(problems))


# What each field holds, in the words of the message when it doesn't.
_FIELDS = {
    "name": "text",
    "journey": "text",
    "promise": "text",
    "indicator": "a group of fields",
    "target_percent": "a number",
}
# The same for each type of indicator.
_INDICATORS = {
    "availability": {"type": "text"},
    "latency": {"type": "text", "threshold_ms": "a whole number"},
    "freshness": {
        "type": "text",
        "threshold_seconds": "a whole number",
        "judged_after_seconds": "a whole number",
    },
}
# Compared with type(), not isinstance(), to which True is a number too.
_TYPES: dict[str, set[type]] = {
    "text": {str},
    "a number": {int, float},
    "a whole number": {int},
    "a group of fields": {dict},
}


def load(directory: Path) -> list[Slo]:
    """Return every SLO in directory, sorted by name. Raise SloError if any is wrong."""
    slos: list[Slo] = []
    problems: list[str] = []
    for path in sorted(directory.iterdir()):
        # Such as macOS's .DS_Store, or an editor's copy of an open file.
        if path.name.startswith("."):
            continue
        # A file that was skipped without a word would be a promise nobody checks.
        if path.suffix != ".yaml":
            problems.append(f"{path}: only .yaml files belong here. Rename it, or move it away")
            continue
        try:
            fields = yaml.safe_load(path.read_bytes())
        except yaml.YAMLError as error:
            problems.append(f"{path}: isn't valid YAML: {error}")
            continue
        found = [f"{path}: {problem}" for problem in _problems(path.stem, fields)]
        problems += found
        if not found:
            slos.append(_slo(fields))
    problems += _repeated(directory, slos)
    if not slos and not problems:
        problems.append(f"{directory}: there is no SLO file here")
    if problems:
        raise SloError(problems)
    return slos


def _problems(file_name: str, fields: Any) -> Iterator[str]:
    if not isinstance(fields, dict):
        yield f"has no fields. It needs {', '.join(_FIELDS)}"
        return
    # The checks after this one read the fields, so they need all of them.
    if wrong := list(_wrong_fields(fields, _FIELDS)):
        yield from wrong
        return

    if fields["name"] != file_name:
        yield f"the name in it is {fields['name']!r}. The file and the SLO must have the same name"

    # The fast alert (see alerts.py) sets both ends. Over 99.7, it would fire
    # for a handful of failures: its 2 minutes hold 240 requests of the quietest
    # journey, and 14.4 times the failures allowed would be fewer than ten of
    # them. Under about 93, it could never fire, as 14.4 times the failures
    # allowed would be more than all there is. A small number is a slip: a share
    # (0.995), or the failures allowed (0.5), where the good answers go.
    target = fields["target_percent"]
    if not 95 <= target <= 99.7:
        yield (
            f"target_percent is {target}. It must be from 95 to 99.7: "
            "the percentage of answers that must be good, such as 99.5"
        )

    indicator = fields["indicator"]
    if str(indicator.get("type")) not in _INDICATORS:
        yield f"indicator.type must be one of {', '.join(_INDICATORS)}, not {indicator.get('type')}"
        return
    if wrong := list(_wrong_fields(indicator, _INDICATORS[indicator["type"]], "indicator.")):
        yield from wrong
        return
    if indicator["type"] == "freshness":
        threshold, judged_after = indicator["threshold_seconds"], indicator["judged_after_seconds"]
        if judged_after <= threshold:
            yield (
                f"indicator.judged_after_seconds is {judged_after}. It must be more than "
                f"threshold_seconds, {threshold}: before that, no order can be late"
            )


def _wrong_fields(
    fields: Mapping[Any, Any], expected: Mapping[str, str], prefix: str = ""
) -> Iterator[str]:
    for name in fields:
        if name not in expected:
            yield f"unknown field {prefix}{name}. The fields are {', '.join(expected)}"
    for name, kind in expected.items():
        if name not in fields:
            yield f"{prefix}{name} is missing. It must be {kind}"
        elif type(fields[name]) not in _TYPES[kind]:
            yield f"{prefix}{name} must be {kind}, not {fields[name]!r}"


def _slo(fields: Mapping[str, Any]) -> Slo:
    return Slo(
        name=fields["name"],
        journey=fields["journey"],
        promise=fields["promise"],
        indicator=_indicator(fields["indicator"]),
        target_percent=fields["target_percent"],
    )


def _indicator(fields: Mapping[str, Any]) -> Availability | Latency | Freshness:
    match fields["type"]:
        case "availability":
            return Availability()
        case "latency":
            return Latency(fields["threshold_ms"])
        case "freshness":
            return Freshness(fields["threshold_seconds"], fields["judged_after_seconds"])
        case other:
            # A type that is in _INDICATORS and not here. Taken for another one,
            # it would get rules that watch the wrong thing, without an error.
            raise NotImplementedError(f"no class for an indicator of type {other}")


def _repeated(directory: Path, slos: list[Slo]) -> Iterator[str]:
    first: dict[tuple[str, type], Slo] = {}
    for slo in slos:
        other = first.setdefault((slo.journey, type(slo.indicator)), slo)
        if other is not slo:
            yield (
                f"{directory / slo.name}.yaml: {other.name}.yaml has the same journey and the "
                "same type of indicator. Correct one of them, or delete it"
            )
