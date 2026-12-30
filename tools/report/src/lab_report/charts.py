"""Draw a chart: lines over time, the limit that they are held against, and what happened when.

It is SVG, written here by hand: no library, no script, and the same chart gives
the same bytes. Nothing in here knows the lab. What is worth drawing is decided in
series.py, and what it looks like in charts.css.
"""

import math
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from markupsafe import Markup

from lab_report.words import number, since

# In pixels. A drawing keeps its size, and on a narrow screen it is scrolled: shrunk to
# fit a phone, its text would be 5 pixels high.
_LEFT, _WIDTH, _HEIGHT, _FOOT, _ROW = 64, 640, 150, 26, 17
# A letter of 12 pixels is about 6 wide. Only a browser knows better, so there is some to spare.
_LETTER = 6.8
# How far apart the times of the axis may be, in seconds.
_TIMES = (15, 30, 60, 120, 300, 600, 1200, 3600)


@dataclass(frozen=True)
class Line:
    name: str
    # Seconds after the break, and the value then. None, or not a number: nobody knows it,
    # and the pen is lifted.
    points: Sequence[tuple[float, float | None]]


@dataclass(frozen=True)
class Mark:
    """Something that happened, so many seconds after the break."""

    label: str
    at: float


@dataclass(frozen=True)
class Chart:
    """All times are in seconds after the break. What lies outside of `span` isn't drawn."""

    # The figure's, so it has to be the only one of that name on its page.
    id: str
    title: str
    unit: str
    # Two at most: there are two ways of drawing one.
    lines: Sequence[Line]
    # A value, and what to call it. It is always inside of the scale: a chart in which
    # nothing comes near its limit has to show just that.
    limit: tuple[float, str] | None
    fault: tuple[float, float] | None
    marks: Sequence[Mark]
    span: tuple[float, float]
    # The stretch that was held against the limit. None: all of it.
    judged: tuple[float, float] | None = None
    # What somebody has to know before they believe the drawing.
    note: str = ""


def svg(chart: Chart) -> Markup:
    """The whole figure: its caption, and the drawing in a box that scrolls sideways."""
    start, end = chart.span
    lines = [
        [(at, _known(value)) for at, value in line.points if start <= at <= end]
        for line in chart.lines
    ]
    step, top = _scale([v for line in lines for _, v in line if v is not None], chart.limit)
    marks = _happened(chart)

    def x(at: float) -> float:
        return _LEFT + _WIDTH * (min(max(at, start), end) - start) / (end - start)

    labels = [(x(mark.at) + 4, len(mark.label) * _LETTER) for mark in marks]
    rows = in_rows(labels)
    # The lowest row is the fault's own: in a short fault, no word fits beside the marks.
    above = _ROW * (max(rows, default=-1) + 2) + 4
    foot, right = above + _HEIGHT, _LEFT + _WIDTH + 8

    def y(value: float) -> float:
        return foot - _HEIGHT * value / top

    drawn, words = [], [_text(right + 26, foot + 18, "min:s from the break")]
    if chart.fault and chart.fault[0] < chart.fault[1]:
        begins, ends = map(x, chart.fault)
        drawn.append(_tag("rect", "fault", x=begins, y=above, width=ends - begins, height=_HEIGHT))
        words.append(_text((begins + ends) / 2, above - 5, "fault", "middle"))
    for value in (n * step for n in range(round(top / step) + 1)):
        drawn.append(_path("grid", (_LEFT, y(value)), (_LEFT + _WIDTH, y(value))))
        words.append(_text(_LEFT - 8, y(value) + 4, number(value), "end"))
    every = next((t for t in _TIMES if (end - start) / t <= 9), _TIMES[-1])
    for at in range(math.ceil(start / every) * every, math.floor(end) + 1, every):
        words.append(_text(x(at), foot + 18, since(at), "middle"))
    for mark, row, (begins, _) in zip(marks, rows, labels, strict=True):
        base = above - _ROW * (row + 1) - 5
        drawn.append(_path("mark", (x(mark.at), base - 9), (x(mark.at), foot)))
        words.append(_text(begins, base, mark.label))
    if chart.limit:
        value, label = chart.limit
        drawn.append(_path("limit", (_LEFT, y(value)), (_LEFT + _WIDTH, y(value))))
        if chart.judged:
            drawn.append(_path("judged", *((x(at), y(value)) for at in chart.judged)))
        words.append(_text(right, y(value) + 4, label))
    for n, line in enumerate(lines, 1):
        for stretch in _stretches(line):
            drawn.append(_path(f"line line-{n}", *((x(at), y(value)) for at, value in stretch)))
    if peak := highest(chart):
        across, down = x(peak[0]), y(peak[1])
        drawn.append(_tag("circle", "peak", cx=across, cy=down, r=4))
        # On its left near the end, as the limit's name begins there.
        side, anchor = (-6, "end") if across > right - 80 else (6, "start")
        words.append(_text(across + side, down - 7, number(peak[1]), anchor))
    else:
        middle = sum(chart.judged or chart.span) / 2
        words.append(_text(x(middle), foot - _HEIGHT / 2, "nobody knows", "middle"))
    longest = max(len(chart.limit[1]) if chart.limit else 0, 25)
    keys = [
        Markup('<span class="key line-{}">{}</span>').format(n, line.name)
        for n, line in enumerate(chart.lines, 1)
    ]
    return Markup(
        '<figure class="chart" id="{id}"><figcaption><strong>{title}</strong> '
        '<span class="unit">{unit}</span>{keys}<span class="note">{note}</span></figcaption>'
        '<div class="scroll" tabindex="0" role="region" aria-label="{title}">'
        '<svg width="{width}" height="{height}" role="img" aria-labelledby="{id}-is {id}-shows">'
        '<title id="{id}-is">{title}</title><desc id="{id}-shows">{shows}</desc>'
        "{drawn}{words}</svg></div></figure>"
    ).format(
        id=chart.id,
        title=chart.title,
        unit=chart.unit,
        note=chart.note,
        keys=Markup("").join(keys if len(keys) > 1 else []),
        width=_px(max(right + longest * _LETTER, *(sum(label) for label in labels), 0)),
        height=foot + _FOOT,
        shows=in_words(chart),
        drawn=Markup("").join(drawn),
        # Last, so that no line runs through them.
        words=Markup("").join(words),
    )


def highest(chart: Chart) -> tuple[float, float] | None:
    """When the highest value was, and which: of all lines, in the stretch that was judged."""
    return max(_judged(chart), key=lambda point: point[1], default=None)


def in_words(chart: Chart) -> str:
    """What there is to see, for whoever can't."""

    def stretch(ends: tuple[float, float]) -> str:
        return f"from {since(ends[0])} to {since(ends[1])}"

    told = [f"Drawn {stretch(chart.span)}, in minutes and seconds from the break"]
    if chart.fault:
        told.append(f"The fault was on {stretch(chart.fault)}")
    told += [f"{mark.label} at {since(mark.at)}" for mark in _happened(chart)]
    looked = f"Looked at {stretch(chart.judged)}: " if chart.judged else ""
    if not (peak := highest(chart)):
        return ". ".join([*told, f"{looked}nobody knows the values"]) + "."
    at, value = peak
    always = all(other == value for _, other in _judged(chart))
    said = f"{number(value)} all the time" if always else f"{number(value)} at most, at {since(at)}"
    if chart.limit:
        limit, label = chart.limit
        side = "over" if value > limit else "under" if value < limit else "exactly at"
        said += f", which is {side} the limit ({label})"
    return ". ".join([*told, looked + said]) + "."


def in_rows(labels: Sequence[tuple[float, float]]) -> list[int]:
    """The row of each label, 0 being the lowest, so that nothing is written over another.

    They come as where they begin and how wide they are, from left to right. Each stands
    right of a line that goes down to the chart. So whichever begins earlier goes higher:
    the line of a later one would run through it otherwise.
    """
    rows: list[int] = []
    for n in reversed(range(len(labels))):
        ends = sum(labels[n]) + _LETTER
        later = zip(labels[n + 1 :], rows, strict=True)
        rows.insert(0, max((row + 1 for (begins, _), row in later if begins < ends), default=0))
    return rows


def _happened(chart: Chart) -> list[Mark]:
    start, end = chart.span
    return sorted((m for m in chart.marks if start <= m.at <= end), key=lambda mark: mark.at)


def _judged(chart: Chart) -> list[tuple[float, float]]:
    """Every known value in the stretch that was held against the limit."""
    start, end = chart.judged or chart.span
    return [
        (at, value)
        for line in chart.lines
        for at, given in line.points
        if start <= at <= end and (value := _known(given)) is not None
    ]


def _known(value: float | None) -> float | None:
    return value if value is not None and math.isfinite(value) else None


def _scale(values: Sequence[float], limit: tuple[float, str] | None) -> tuple[float, float]:
    """The steps of the axis, 1, 2 or 5 times a power of ten, and its end."""
    # A tenth more, so that there is room for the highest value's number.
    needed = 1.1 * max([*values, limit[0] if limit else 0]) or 1
    power = 10 ** math.floor(math.log10(needed / 4))
    step = next(n * power for n in (1, 2, 5, 10) if n * power * 4 >= needed)
    return step, step * math.ceil(needed / step)


def _stretches(
    line: Sequence[tuple[float, float | None]],
) -> Iterator[list[tuple[float, float]]]:
    """The parts of a line that can be drawn without lifting the pen."""
    part: list[tuple[float, float]] = []
    for at, value in [*line, (0, None)]:
        if value is not None:
            part.append((at, value))
        elif part:
            yield part
            part = []


def _path(looks: str, *points: tuple[float, float]) -> Markup:
    # A single point is a dot: a line to where it is already, with a round end.
    first, *others = [f"{_px(x)} {_px(y)}" for x, y in points]
    return _tag("path", looks, d=f"M{first}L{'L'.join(others or [first])}")


def _text(x: float, y: float, words: str, anchor: str = "start") -> Markup:
    return Markup('<text x="{}" y="{}" text-anchor="{}">{}</text>').format(
        _px(x), _px(y), anchor, words
    )


def _tag(name: str, looks: str, **attributes: str | float) -> Markup:
    listed = Markup("").join(
        Markup(' {}="{}"').format(key, value if isinstance(value, str) else _px(value))
        for key, value in attributes.items()
    )
    return Markup('<{} class="{}"{}/>').format(name, looks, listed)


def _px(value: float) -> str:
    """The only place that rounds what is drawn: to a tenth of a pixel, and never to a -0."""
    return f"{round(value, 1) + 0:g}"
