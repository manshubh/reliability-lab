"""The numbers of an experiment, out of its recording.

They are counted by the same code as in the experiment itself (lab_gameday.metrics),
with the recording in Prometheus's place. So a chart can't contradict the check that
it stands next to. No Prometheus has to be started, as a report may be made where
there is none.
"""

import gzip
import json
import math
import re
import time
import zlib
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from functools import lru_cache
from itertools import pairwise, takewhile
from pathlib import Path

from lab_gameday.checks import READ_EVERY_SECONDS
from lab_gameday.measures import FRESH_SECONDS, MEASURES, Measure
from lab_gameday.metrics import LabMetrics
from lab_gameday.seams import LabError, Samples
from lab_load.prometheus import Prometheus
from lab_report.run import ReportError
from lab_slos.files import Slo

# No run is longer.
_DAY_SECONDS = 86_400

type Labels = Mapping[str, str]
# How many were bad, and how many there were.
type Side = tuple[float, float]
# What a function made of each series, by the series's labels.
type _Values = Mapping[frozenset[tuple[str, str]], float]
# A function of PromQL, the series that it is about, and how many seconds it looks back.
type _Part = tuple[str, str, float]


class Recording(Prometheus):
    """Answers for Prometheus, as far as lab_gameday.metrics asks for samples and not for sums.

    Raise ReportError if the file can't be read. What it says of a series is only looked at
    when somebody asks for that one, so that can raise it, too.
    """

    def __init__(self, file: Path) -> None:
        super().__init__(file.name)
        # When the first and the last sample were taken.
        self.first, self.last = math.inf, -math.inf
        # Most of it is never asked for, so it stays text until it is.
        self._lines: defaultdict[str, list[str]] = defaultdict(list)
        self._read: dict[str, list[tuple[Labels, Samples]]] = {}
        try:
            with gzip.open(file, "rt", encoding="utf-8") as lines:
                for line in lines:
                    series = json.loads(line)
                    self._lines[series["metric"]["__name__"]].append(line)
                    self.first = min(self.first, _time(series["values"][0][0]))
                    self.last = max(self.last, _time(series["values"][-1][0]))
        except FileNotFoundError:
            raise ReportError(f"{file.name} is missing.") from None
        except OSError, EOFError, zlib.error, ValueError, LookupError, TypeError:
            raise ReportError(f"{file.name} is damaged, or was cut off.") from None
        if not self._lines:
            raise ReportError(f"{file.name} is empty.")
        if self.last - self.first > _DAY_SECONDS or self.last > time.time():
            # Whoever goes through it in steps of 5 s would never come to an end, and
            # lab_gameday.metrics would wait for what is still to come.
            raise ReportError(
                f"{file.name} is damaged: its times are more than a day apart, or still to come."
            )

    def samples(self, selector: str, since: float) -> list[Samples]:
        return [
            found
            for _, samples in self.matching(selector)
            if (found := [sample for sample in samples if sample[0] > since])
        ]

    def matching(self, selector: str) -> Iterator[tuple[Labels, Samples]]:
        """Every series that a selector matches, with its labels."""
        name, _, wanted = selector.partition("{")
        if name not in self._read:
            self._read[name] = self._series(name)
        matchers = re.findall(r'(\w+)(=~|!~|!=|=)"([^"]*)"', wanted)
        for labels, samples in self._read[name]:
            if all(_fits(labels.get(label, ""), how, to) for label, how, to in matchers):
                yield labels, samples

    def _series(self, name: str) -> list[tuple[Labels, Samples]]:
        """Every series of that name. Prometheus writes each one once, and in the order of time."""
        found: dict[frozenset[tuple[str, str]], tuple[Labels, Samples]] = {}
        try:
            for series in map(json.loads, self._lines.get(name, [])):
                labels = {label: _text(value) for label, value in series["metric"].items()}
                samples = [(_time(at), _number(value)) for at, value in series["values"]]
                key = frozenset(labels.items())
                if key in found or any(at >= then for (at, _), (then, _) in pairwise(samples)):
                    raise ValueError
                found[key] = labels, samples
        except AttributeError, TypeError, ValueError:
            raise ReportError(
                f"{self.address} is damaged: what it has of {name} isn't what Prometheus writes."
            ) from None
        return [*found.values()]


def recorded(file: Path) -> Recording:
    """The recording in a file. A page asks for each one some eight times, and to read it is slow.

    So it is kept, for as long as nobody has written to the file.
    """
    try:
        now = file.stat()
    except OSError:
        raise ReportError(f"{file.name} is missing.") from None
    return _recorded(file, now.st_mtime_ns, now.st_size)


@lru_cache(maxsize=4)
def _recorded(file: Path, written: int, size: int) -> Recording:
    return Recording(file)


def _time(at: object) -> float:
    if isinstance(at, bool) or not isinstance(at, int | float) or not 0 < at < math.inf:
        raise ValueError
    return at


def _text(label: object) -> str:
    if not isinstance(label, str):
        raise TypeError
    return label


def _number(value: object) -> float:
    """It comes as text. NaN is a number here: a share of no answers at all is 0/0."""
    number = float(_text(value))
    # Nothing that anybody asks for can be below 0. And from 2**53 on, a float can't count
    # by one any more.
    if not math.isnan(number) and not 0 <= number < 2**53:
        raise ValueError
    return number


def _fits(value: str, how: str, wanted: str) -> bool:
    same = bool(re.fullmatch(wanted, value)) if how.endswith("~") else value == wanted
    return same != how.startswith("!")


class Counted(LabMetrics):
    """What the checks were judged by, and both sides of it: a check only tells the worse one."""

    def __init__(self, kept: Recording, slos: Iterable[Slo]) -> None:
        # It is never asked how long a container took to be ready again.
        super().__init__(kept, [*slos], lambda: math.nan)
        self._kept = kept

    def sides(
        self, slo: str, window: float, start: float, end: float
    ) -> list[tuple[float, list[Side]]]:
        """The `window` seconds before each moment, by the users' count and then the gateway's.

        For orders, there is only the database's, and a moment is the one at which they
        were placed, not the later one at which they were judged. A moment that nobody
        can say anything about has no sides. One that the recording doesn't have isn't there.
        """
        late = self.slos()[slo]
        start, end = max(start + late, self._kept.first), min(end + late, self._kept.last)
        try:
            known = dict(self._counted(slo, window, start, end))
        except LabError:
            known = {}
        # Once a counter was no number, nobody can say what it has come to since.
        return [
            (at - late, [*takewhile(_is_known, known.get(at, []))]) for at in moments(start, end)
        ]

    def measure(self, name: str, start: float, end: float) -> Samples:
        """The answers to the query in MEASURES, from somebody who doesn't know all of PromQL."""
        shape, parts = _taken_apart(MEASURES[name])
        start, end = max(start, self._kept.first), min(end, self._kept.last)
        return [
            (at, value)
            for at in moments(start, end)
            if self._was_read(MEASURES[name], at)
            and (value := _SHAPES[shape](*(self._values(part, at) for part in parts))) is not None
        ]

    def _values(self, part: _Part, at: float) -> _Values:
        """What a function makes of each series that it is about, by the series's labels."""
        function, selector, back = part
        return {
            frozenset(label for label in labels.items() if label[0] != "__name__"): value
            for labels, samples in self._kept.matching(selector)
            if (value := _FUNCTIONS[function](samples, at, back)) is not None
        }

    def _was_read(self, what: Measure, at: float) -> bool:
        """Whether nothing was missing then: see `_guarded` in lab_gameday.metrics."""
        if not what.pods:
            return True
        ups = [samples for _, samples in self._kept.matching(f"up{{{what.pods}}}")]
        latest = [_last(samples, at, FRESH_SECONDS) for samples in ups]
        # A pod that is gone has no `up` any more, and isn't missed.
        if {value for value in latest if value is not None} != {1}:
            return False
        if not (back := what.looks_back):
            return True
        failed = [sum(value != 1 for _, value in _before(samples, at, back)) for samples in ups]
        read = [len(_before(samples, at, back)) for _, samples in self._kept.matching("up")]
        return max(failed) <= 1 and max(read) >= back // READ_EVERY_SECONDS - 1


def _is_known(side: Side) -> bool:
    return all(map(math.isfinite, side))


def moments(start: float, end: float) -> range:
    """Every full 5 s of the clock, which is when everything is read (lab_gameday.metrics)."""
    every = READ_EVERY_SECONDS
    return range(math.ceil(start / every) * every, math.floor(end / every) * every + 1, every)


def _before(samples: Samples, at: float, back: float) -> Samples:
    """What was read in the `back` seconds before a moment."""
    first, last = (bisect_right(samples, end, key=lambda s: s[0]) for end in (at - back, at))
    return samples[first:last]


def _last(samples: Samples, at: float, back: float) -> float | None:
    read = _before(samples, at, back)
    return read[-1][1] if read else None


def _rate(samples: Samples, at: float, back: float) -> float | None:
    """What rate() makes of a counter. It guesses what came before the first reading and after
    the last, and here the guess must be the same: the check was judged by it.
    """
    read = _before(samples, at, back)
    if len(read) < 2:
        return None
    (first, value), (last, _) = read[0], read[-1]
    # After a restart, it counts from 0 again.
    grown = sum(new - old if new >= old else new for (_, old), (_, new) in pairwise(read))
    apart = (last - first) / (len(read) - 1)
    before, after = (
        gap if gap < 1.1 * apart else apart / 2 for gap in (first - (at - back), at - last)
    )
    if grown > 0:
        # Further back than this, it would have been below 0.
        before = min(before, (last - first) * value / grown)
    return grown * (last - first + before + after) / (last - first) / back


def _share(used: _Values, most: _Values) -> float | None:
    """The highest share of the most that there can be, whatever the `state` in the labels."""

    def stateless(values: _Values) -> _Values:
        return {frozenset(x for x in labels if x[0] != "state"): v for labels, v in values.items()}

    used, most = stateless(used), stateless(most)
    return max((used[pod] / most[pod] for pod in used if most.get(pod)), default=None)


_FUNCTIONS = {"rate": _rate, "last_over_time": _last}

# What the queries of MEASURES look like, with an X for a function of some series. So what
# a query asks for is still written down only once, and whoever changes it is done there.
_SHAPES: Mapping[str, Callable[..., float | None]] = {
    "sum(X)": lambda values: sum(values.values()) if values else None,
    "max(X)": lambda values: max(values.values(), default=None),
    "max(X / ignoring(state) X)": _share,
}


def can_be_read(measure: Measure | None) -> bool:
    """Whether a recording is enough to tell its values over time. None: it is no more."""
    return measure is not None and _taken_apart(measure)[0] in _SHAPES


def _taken_apart(measure: Measure) -> tuple[str, list[_Part]]:
    """The shape of its query, and each function in it with its selector and its seconds."""
    call = r"(rate|last_over_time)\((\w+(?:\{[^}]*\})?)\[(\d+)s\]\)"
    query = measure.query or ""
    parts = [(function, of, float(back)) for function, of, back in re.findall(call, query)]
    return re.sub(call, "X", query), parts
