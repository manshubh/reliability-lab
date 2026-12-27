"""Whether an experiment can prove anything.

Each field of a file can be right, and the experiment still be worth nothing: a
limit that no failure reaches, a fault that nobody notices, a variant that
changes nothing. It would pass every time, and look like proof.
"""

from collections.abc import Iterable, Iterator

from lab_gameday.checks import PEAK_WINDOW_SECONDS, SETTLED_SECONDS
from lab_gameday.measures import MEASURES, Unit
from lab_gameday.model import (
    STANDARD_CHECKS,
    Abort,
    Crash,
    Delay,
    Experiment,
    Fault,
    MeasureCheck,
    Names,
    Outage,
    Partition,
    RecoveredCheck,
    SloCheck,
    Variant,
    one_of,
    spelled,
)
from lab_gameday.translate import RECOVERY_SECONDS

# The times over which Prometheus records burn rates, but for the 12 minutes.
_WINDOWS = (SETTLED_SECONDS, PEAK_WINDOW_SECONDS)

# How a limit is written, for a measure in each unit.
_WRITTEN: dict[Unit, tuple[str, str]] = {
    "count": ("a number", "4"),
    "per second": ("a number", "0.5"),
    "share": ("a percentage", "90%"),
    "seconds": ("a time", "30s"),
}


def problems(experiment: Experiment, names: Names) -> Iterator[str]:
    """Yield everything that keeps the experiment from proving something."""
    lasts, weakness = experiment.fault.duration, experiment.known_weakness
    for where, found in [
        ("", _of_names(experiment)),
        ("fault: ", _of_fault(experiment.fault, experiment.touches_platform, names)),
        *((f"during[{c.id}]: ", _of_check(c, "during", lasts, names)) for c in experiment.during),
        *((f"after[{c.id}]: ", _of_check(c, "after", lasts, names)) for c in experiment.after),
        *((f"abort_if[{a.slo}]: ", _of_abort(a, lasts, names)) for a in experiment.abort_if),
        *((f"variants[{v.id}]: ", _of_variant(v, experiment, names)) for v in experiment.variants),
        ("known_weakness: ", _of_failing(weakness.expect_failing if weakness else [], experiment)),
    ]:
        for problem in found:
            yield where + problem


def _of_names(experiment: Experiment) -> Iterator[str]:
    if not experiment.checks:
        yield "nothing is checked. Say what must hold, under during or after"
    for what, ids in {
        "checks of this file and those of every experiment": _checks(experiment),
        "alerts": [expected.alert for expected in experiment.alerts],
        "variants": [variant.id for variant in experiment.variants],
    }.items():
        for name in dict.fromkeys(name for name in ids if ids.count(name) > 1):
            yield f"{name} is there more than once among the {what}. Rename or delete one"


def _checks(experiment: Experiment) -> list[str]:
    return [*(check.id for check in experiment.checks), *STANDARD_CHECKS]


def _of_fault(fault: Fault, touches_platform: bool, names: Names) -> Iterator[str]:
    if isinstance(fault, Outage) != touches_platform:
        yield "an outage hits more than the app, so it needs touches_platform: true. No other does"
    match fault:
        case Crash() if fault.every > fault.duration:
            yield (
                f"every is {spelled(fault.every)}, but the kills go on for only "
                f"{spelled(fault.duration)}. For a single kill, write the same time twice"
            )
        case Delay():
            for service in fault.to:
                if fault.source not in names.services[service].calls:
                    yield f"{service} never asks {fault.source}, so it would notice no delay"
        case Partition(between=[one, other]):
            if other not in names.services[one].calls and one not in names.services[other].calls:
                yield f"{one} and {other} never talk, so neither would notice a cut"


def _of_check(
    check: SloCheck | MeasureCheck | RecoveredCheck, when: str, lasts: float, names: Names
) -> Iterator[str]:
    match check:
        case SloCheck():
            yield from _of_burn("burn_below", check.burn_below, check.slo, names)
            if lasts < PEAK_WINDOW_SECONDS:
                window = spelled(PEAK_WINDOW_SECONDS)
                yield (
                    f"burn_below is for a burn rate over {window}, which doesn't fit into a fault "
                    f"of {spelled(lasts)}. Make the fault last {window} or longer"
                )
        case RecoveredCheck():
            yield from _of_wait("within", check.recovered.within)
        case MeasureCheck():
            yield from _of_measure(check, when, lasts)


def _of_burn(field: str, burn: float, slo: str, names: Names) -> Iterator[str]:
    allowed = 100 - names.slos[slo]
    # Rounded, because 100 - 99.9 is a little less than 0.1 for a computer.
    if burn >= (fastest := round(100 / allowed, 3)):
        yield (
            f"{field} is {burn:g}, but {slo} can't burn faster than {fastest:g}: "
            f"then every answer is bad, and {allowed:.2g}% may be. Write less"
        )


def _of_abort(abort: Abort, lasts: float, names: Names) -> Iterator[str]:
    yield from _of_burn("burn_above", abort.burn_above, abort.slo, names)
    if abort.lasting not in _WINDOWS:
        yield (
            f"for is {spelled(abort.lasting)}, but Prometheus records no burn rate over that time. "
            f"Take {' or '.join(map(spelled, _WINDOWS))}"
        )
    elif abort.lasting >= lasts:
        yield (
            f"for is {spelled(abort.lasting)}, and only then does the abort look. The fault lasts "
            f"{spelled(lasts)}, so nothing would be stopped. Write less"
        )


def _of_wait(field: str, seconds: float) -> Iterator[str]:
    if seconds > RECOVERY_SECONDS:
        yield (
            f"{field} is {spelled(seconds)}, but no run waits for longer than "
            f"{spelled(RECOVERY_SECONDS)} after the repair. Write less"
        )


def _of_measure(check: MeasureCheck, when: str, lasts: float) -> Iterator[str]:
    measure = MEASURES[check.measure]
    [judged_by] = check.judged_by
    belongs = "during" if judged_by in ("below", "at_most") else "after"
    if when != belongs or (check.start and when == "after"):
        yield (
            "below, at_most and from belong under during, equals and back_within under after: "
            "a limit while the fault is on, a result once it is over"
        )
        return
    yield from _of_wait("back_within", check.back_within or 0)
    if not measure.query and (check.of or check.start or check.back_within):
        yield (
            f"of, from and back_within can't be used with {check.measure}, "
            "which is counted only once"
        )
    if measure.query and check.equals:
        yield (
            f"equals is for what is counted once. {check.measure} goes up and down all the time. "
            "Use back_within"
        )
    first = (check.start or 0) + measure.looks_back
    if when == "during" and first >= lasts:
        yield (
            f"the first reading would come {spelled(first)} after the fault's start, but the fault "
            f"lasts {spelled(lasts)}. Look sooner, or make it longer"
        )
    if limit := check.limit:
        kind, example = ("a percentage", "10%") if check.of else _WRITTEN[measure.unit]
        if limit.kind != kind:
            why = "with of: before" if check.of else f"for {check.measure}"
            hint = ", or add of: before" if limit.kind == "a percentage" and measure.query else ""
            yield f"{judged_by} is {limit}, but {why} it must be {kind}, such as {example}{hint}"
        elif check.below and not limit.value:
            yield f"below is {limit}, but nothing is ever less than 0. Write at_most, or more"
        elif (most := measure.highest) and not check.of:
            if limit.value > most or (check.at_most and limit.value == most):
                yield f"{judged_by} is {limit}, but {check.measure} is never more. Write less"


def _of_variant(variant: Variant, experiment: Experiment, names: Names) -> Iterator[str]:
    for service, wanted in variant.set.items():
        now = names.services[service].variables
        for name, value in wanted.items():
            if name not in now:
                yield (
                    f"{service} has no variable {name}, so setting it changes nothing. "
                    f"Its Deployment has {', '.join(sorted(now))}"
                )
            elif now[name] == value:
                yield f"{name} of {service} is {value!r} already, so the variant changes nothing"
    yield from _of_failing(variant.expect_failing, experiment)


def _of_failing(expect_failing: Iterable[str], experiment: Experiment) -> Iterator[str]:
    known = _checks(experiment)
    for name in expect_failing:
        if name not in known:
            yield f"expect_failing {one_of('a check', known, name)}"
