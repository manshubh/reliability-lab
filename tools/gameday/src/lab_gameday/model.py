"""What an experiment file may say: its fields, and what each of them can hold.

The descriptions are for people: whoever leaves a field out is shown what it is
for. Whether the fields make sense together is another question (see rules.py).
"""

import math
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Discriminator,
    Field,
    PlainSerializer,
    PlainValidator,
    Tag,
    ValidationInfo,
    WithJsonSchema,
    model_validator,
)

from lab_gameday.measures import MEASURES

# Checks of every experiment, so no file may call one of its own like that.
STANDARD_CHECKS = (
    "alerts-fired",
    "no-unexpected-alerts",
    "alerts-complete",
    "runbook-resolves",
    "alerts-resolved",
)


@dataclass(frozen=True)
class Service:
    """What a service's Deployment says about it."""

    # Its variables. None: the value is somewhere else, in a Secret for example.
    variables: Mapping[str, str | None] = field(default_factory=dict)
    # The services that it calls, and the database.
    calls: Collection[str] = ()


@dataclass(frozen=True)
class Names:
    """Everything that a file can name, except the measures, which are in code.

    Passed to pydantic as its context, so that a name is checked where it stands.
    Without it, any name will do.
    """

    # The percentage of answers that must be good, for each SLO.
    slos: Mapping[str, float]
    alerts: Collection[str]
    services: Mapping[str, Service]


def one_of(what: str, names: Collection[str], given: object) -> str:
    return f"must be {what}, one of {', '.join(sorted(names))}, not {given!r}"


def _named(what: str, names: Callable[[Names], Collection[str]]) -> AfterValidator:
    def check(name: str, info: ValidationInfo) -> str:
        if info.context and name not in names(info.context):
            raise ValueError(one_of(what, names(info.context), name))
        return name

    return AfterValidator(check)


type SloName = Annotated[str, _named("an SLO", lambda names: names.slos)]
type AlertName = Annotated[str, _named("an alert", lambda names: names.alerts)]
type ServiceName = Annotated[str, _named("a service", lambda names: names.services)]
type MeasureName = Annotated[str, _named("a measure", lambda _: MEASURES)]

# A check's id or a variant's. It becomes part of commands and of file names.
type Id = Annotated[str, Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")]

_UNITS = {"ms": 1, "s": 1000, "m": 60_000}


def _seconds(written: Any) -> float:
    # Nine digits are more than enough. Hundreds of them would be infinite.
    found = re.fullmatch(r"(\d{1,9})(ms|s|m)", str(written))
    if not found or not int(found[1]):
        raise ValueError(f"must be a time above 0, such as 150ms, 30s or 3m, not {written!r}")
    return int(found[1]) * _UNITS[found[2]] / 1000


def spelled(seconds: float) -> str:
    """Write a time as a file does: 0.15 is 150ms, 90 is 90s, 180 is 3m."""
    milliseconds = round(seconds * 1000)
    unit = next(u for u in ("m", "s", "ms") if milliseconds % _UNITS[u] == 0)
    return f"{milliseconds // _UNITS[unit]}{unit}"


# In Python, a number of seconds. Written out as in a file again, so that what a
# run keeps of an experiment can be read back.
type Duration = Annotated[
    float,
    BeforeValidator(_seconds),
    PlainSerializer(spelled, when_used="json"),
    WithJsonSchema({"type": "string", "pattern": r"^\d+(ms|s|m)$"}),
]


@dataclass(frozen=True)
class Limit:
    """What a measure is held against: `4`, `10%` or `30s`."""

    # 4, 0.1 or 30.
    value: float
    kind: Literal["a number", "a percentage", "a time"]
    # As it stands in the file.
    written: str

    def __str__(self) -> str:
        return self.written


def _limit(written: Any) -> Limit:
    # type(), not isinstance(), to which True is a number too. YAML's .inf is one as well.
    if type(written) in (int, float) and 0 <= written < math.inf:
        return Limit(written, "a number", str(written))
    if share := re.fullmatch(r"(\d{1,9}(?:\.\d+)?)%", str(written)):
        return Limit(float(share[1]) / 100, "a percentage", str(written))
    try:
        return Limit(_seconds(written), "a time", str(written))
    except ValueError:
        raise ValueError(
            f"must be a number, a percentage or a time, such as 4, 10% or 30s, not {written!r}"
        ) from None


type AnyLimit = Annotated[
    Limit,
    PlainValidator(_limit),
    PlainSerializer(lambda limit: limit.value if limit.kind == "a number" else limit.written),
    WithJsonSchema(
        {"type": ["number", "string"], "minimum": 0, "pattern": r"^\d+((\.\d+)?%|ms|s|m)$"}
    ),
]


class Fields(BaseModel):
    """A group of fields. Each is known and has the right type, and none ever changes."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)


class Crash(Fields):
    """Kill a container of the service, again and again. Its pods take turns."""

    type: Literal["crash"]
    service: ServiceName = Field(description="the service whose containers are killed")
    every: Duration = Field(description="the time from one kill to the next, such as 30s")
    duration: Duration = Field(description="how long the kills go on, such as 3m")


class Delay(Fields):
    """Make the database's answers to some services slower."""

    type: Literal["delay"]
    source: Literal["orders-db"] = Field(alias="from", description="whose answers come late")
    to: list[ServiceName] = Field(min_length=1, description="the services that wait for them")
    latency: Duration = Field(description="how much later an answer comes, such as 150ms")
    jitter: Duration = Field(description="how far that is off, up or down, such as 30ms")
    duration: Duration = Field(description="how long the fault lasts, such as 3m")


class Partition(Fields):
    """Drop every packet between two services, on open connections too."""

    type: Literal["partition"]
    between: list[ServiceName] = Field(
        min_length=2, max_length=2, description="the two services that lose each other"
    )
    duration: Duration = Field(description="how long the fault lasts, such as 3m")


class Outage(Fields):
    """Take away every pod of a part of the platform."""

    type: Literal["outage"]
    of: Literal["gateway"] = Field(description="the part that is gone")
    duration: Duration = Field(description="how long it is gone, such as 60s")


type Fault = Annotated[Crash | Delay | Partition | Outage, Field(discriminator="type")]


class SloCheck(Fields):
    """How fast an SLO may burn while the fault is on."""

    id: Id = Field(description="a name for the check, such as browse-burn")
    slo: SloName = Field(description="the SLO, by its name in reliability/slos")
    burn_below: float = Field(
        gt=0,
        description="the limit for its highest burn rate over 2 minutes. 1 is as many bad answers "
        "as the SLO allows, and above 6 an alert rings",
    )


class MeasureCheck(Fields):
    """What something that the lab measures may come to."""

    id: Id = Field(description="a name for the check, such as no-orders-lost")
    measure: MeasureName = Field(description="what is measured")
    below: AnyLimit | None = Field(None, description="it stays under this")
    at_most: AnyLimit | None = Field(None, description="it is never more than this")
    equals: AnyLimit | None = Field(None, description="in the end, it is exactly this")
    back_within: Duration | None = Field(
        None, description="how soon after the repair it is back to what it was before the fault"
    )
    of: Literal["before"] | None = Field(
        None, description="before: the limit is a percentage of the mean before the fault"
    )
    start: Duration | None = Field(
        None, alias="from", description="look only at what comes this long after the fault's start"
    )

    @property
    def judged_by(self) -> list[str]:
        """The fields it has of below, at_most, equals and back_within. In a file: one."""
        kinds = ("below", "at_most", "equals", "back_within")
        return [kind for kind in kinds if getattr(self, kind) is not None]

    @property
    def limit(self) -> Limit | None:
        """What below, at_most or equals says. None: it has back_within."""
        return self.below or self.at_most or self.equals

    @model_validator(mode="after")
    def _has_one_limit(self) -> Self:
        if len(self.judged_by) != 1:
            raise ValueError(
                "needs one of below, at_most, equals and back_within, and has "
                + (" and ".join(self.judged_by) or "none")
            )
        return self


class Recovery(Fields):
    within: Duration = Field(description="how soon after the repair, such as 90s")


class RecoveredCheck(Fields):
    """How soon users are served as before: from then on, no SLO burns."""

    id: Id = Field(description="a name for the check, such as recovery")
    recovered: Recovery = Field(description="how soon, such as {within: 90s}")


# What tells the kinds of checks apart, and what a message calls them.
_CHECKS = {"slo": "SLO check", "measure": "measure check", "recovered": "recovery check"}


def _kind(check: Any) -> str | None:
    fields = check if isinstance(check, dict) else getattr(type(check), "model_fields", ())
    return next((kind for field, kind in _CHECKS.items() if field in fields), None)


_Slo = Annotated[SloCheck, Tag("SLO check")]
_Measure = Annotated[MeasureCheck, Tag("measure check")]
_Recovered = Annotated[RecoveredCheck, Tag("recovery check")]
type Check = Annotated[_Slo | _Measure | _Recovered, Discriminator(_kind)]


class ExpectedAlert(Fields):
    """An alert that must ring."""

    alert: AlertName = Field(description="the alert, by its name in reliability/alerts")
    within: Duration = Field(description="how soon after the fault's start it is delivered")
    optional: bool = Field(False, description="true: it may ring, and doesn't have to")


class Abort(Fields):
    """When to stop at once, because it hurts more than it teaches."""

    slo: SloName = Field(description="the SLO to watch")
    burn_above: float = Field(gt=0, description="the burn rate that is too much")
    lasting: Duration = Field(
        alias="for",
        description="the time that the burn rate is taken over, all of it with the fault on",
    )


class KnownWeakness(Fields):
    """What the lab is known to do badly. These checks fail until that is mended."""

    issue: str = Field(pattern=r"^https://", description="the link to the known weakness")
    expect_failing: list[str] = Field(
        min_length=1, description="the checks that fail because of it"
    )


class Variant(Fields):
    """The same experiment with a protection switched off. A check has to notice."""

    id: Id = Field(description="a name for the variant, such as breaker-off")
    set: dict[ServiceName, dict[str, str]] = Field(
        min_length=1, description='the variables to change, such as {worker: {BREAKER: "off"}}'
    )
    expect_failing: list[str] = Field(
        min_length=1, description="the checks that must fail without the protection"
    )


class Experiment(Fields):
    """What to break, and what should happen. Written down before it is tried."""

    id: str = Field(
        pattern=r"^e\d\d(-[a-z0-9]+)+$",
        description="the file's name without .yaml, such as e01-instance-crash",
    )
    name: str = Field(description="a title of a few words")
    summary: str = Field(description="what happens and what should hold, in one or two sentences")
    group: Literal["app-faults", "platform"] = Field(description="what it is run together with")
    touches_platform: bool = Field(
        False, description="true: it breaks something that isn't the app's, on purpose"
    )
    fault: Fault = Field(description="what to break")
    during: list[Annotated[_Slo | _Measure, Discriminator(_kind)]] = Field(
        [], description="what must hold while the fault is on"
    )
    after: list[Annotated[_Measure | _Recovered, Discriminator(_kind)]] = Field(
        [], description="what must hold after the repair"
    )
    alerts: list[ExpectedAlert] = Field(
        description="the alerts that must ring, or [] if none may. Any other is a failure"
    )
    abort_if: list[Abort] = Field([], description="when to stop at once and repair")
    known_weakness: KnownWeakness | None = Field(
        None, description="why some of the checks fail for now, and which"
    )
    variants: list[Variant] = Field([], description="what to switch off, to see a check fail")

    @property
    def checks(self) -> list[SloCheck | MeasureCheck | RecoveredCheck]:
        return [*self.during, *self.after]

    def variant(self, name: str) -> Variant:
        """Raise ValueError if there is none of that name."""
        for variant in self.variants:
            if variant.id == name:
                return variant
        there = ", ".join(variant.id for variant in self.variants) or "none"
        raise ValueError(f"{self.id} has no variant {name!r}. Its variants: {there}")
