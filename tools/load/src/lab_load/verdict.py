"""Did the lab keep its promises during a run?

An alert is a smoke detector, and this is an inspection: if 2% of all orders
fail, the error budget burns four times too fast, and no alert ever fires.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from enum import IntEnum

from lab_slos.alerts import ENOUGH, allowed
from lab_slos.files import Slo

# A healthy run stays under this burn rate. At 1, a budget lasts
# just as long as it is meant to. If a normal day used up half of it, any small
# fault would use up the rest.
HEALTHY = Decimal("0.1")


@dataclass(frozen=True)
class Count:
    """What one side counted: the bad answers, or orders, out of all."""

    by: str
    bad: int
    all: int


class Answer(IntEnum):
    """From the best to the worst."""

    KEPT = 1
    TOO_SHORT = 2
    NO_DATA = 3
    BROKEN = 4


@dataclass(frozen=True)
class Verdict:
    slo: Slo
    count: Count

    @property
    def answer(self) -> Answer:
        if self.count.all == 0:
            return Answer.NO_DATA
        # This many bad answers are a burn rate of exactly 0.1. Worked out this way
        # round, because a division could come out just under it.
        too_many = HEALTHY * allowed(self.slo) * self.count.all
        # If a single bad one is too many, one unlucky request breaks the
        # promise, and none at all proves nothing. Ten are no bad luck.
        if too_many <= 1 and self.count.bad < ENOUGH:
            return Answer.TOO_SHORT
        return Answer.KEPT if self.count.bad < too_many else Answer.BROKEN

    @property
    def burn_rate(self) -> Decimal:
        if self.count.all == 0:
            return Decimal(0)
        return self.count.bad / (allowed(self.slo) * self.count.all)


@dataclass(frozen=True)
class Missing:
    """An SLO that nobody can judge, because something couldn't be read."""

    slo: Slo
    why: str


def worst(slo: Slo, counts: Sequence[Count]) -> Verdict:
    """Return the worst of what each side's count says. If they agree, it is the first one's."""
    verdicts = [Verdict(slo, count) for count in counts]
    return max(verdicts, key=lambda verdict: (verdict.answer, verdict.burn_rate))


def minutes_needed(slo: Slo, a_minute: int) -> int:
    """How long a run must be to afford a bad answer, with so many a minute after the first."""
    return int(1 / (HEALTHY * allowed(slo)) / a_minute) + 2


def page(judged: Sequence[Verdict | Missing], a_minute: Mapping[str, int], minutes: int) -> str:
    """The table, and what its words mean. a_minute is each journey's planned load."""
    rows, reasons = [], []
    for verdict in judged:
        if isinstance(verdict, Missing):
            rows.append(f"| {verdict.slo.name} | - | - | - | - | **missing** |")
            reasons.append(f"- **{verdict.slo.name} is missing:** {verdict.why}")
            continue
        count, answer = verdict.count, _WORDS[verdict.answer]
        if verdict.answer is Answer.TOO_SHORT:
            needed = minutes_needed(verdict.slo, a_minute[verdict.slo.journey])
            # Even a long run has too few answers left when most requests failed.
            if needed > minutes:
                answer += f" (try `MINUTES={needed}`)"
        rate = _rate(verdict) if count.all else "-"
        rows.append(
            f"| {verdict.slo.name} | {count.by} | {count.bad:,} | {count.all:,} | {rate} "
            f"| {answer} |"
        )
    return "\n".join(
        [
            "| SLO | Counted by | Bad | Of | Burn rate | Promise |",
            "| --- | --- | ---: | ---: | ---: | --- |",
            *rows,
            "",
            *reasons,
            NOTES,
        ]
    )


_WORDS = {
    Answer.KEPT: "kept",
    Answer.TOO_SHORT: "too short to say",
    Answer.NO_DATA: "**NO DATA**",
    Answer.BROKEN: "**BROKEN**",
}


def cell(judged: Verdict | Missing) -> str:
    """The same in a few characters, for a table with many runs. Bold is what isn't good."""
    if isinstance(judged, Missing):
        return "**missing**"
    rate = _rate(judged)
    return {
        Answer.KEPT: rate,
        Answer.TOO_SHORT: f"{rate} (too short to say)",
        Answer.NO_DATA: "**NO DATA**",
        Answer.BROKEN: f"**{rate}**",
    }[judged.answer]


NOTES = f"""\
- The first minute of the run isn't judged: nothing is warm yet then.
- The burn rate is the share of bad answers, divided by the share that the promise allows. A \
promise is kept if it stays under {HEALTHY}.
- A run is too short to say if a single bad answer would have broken the promise.
- Availability is counted by the gateway and by the users, and the worse count is shown. The \
users' has more that is bad than the SLOs' alerts, each request without an answer: nobody closes a \
tab in this run, k6 leaves only after 20 s of waiting."""


def broken(judged: Sequence[Verdict | Missing]) -> str | None:
    """Say in one line which promises the lab broke, or nothing if it broke none."""
    names = [
        f"{verdict.slo.name} (burn rate {_rate(verdict)})"
        for verdict in judged
        if isinstance(verdict, Verdict) and verdict.answer is Answer.BROKEN
    ]
    return f"the lab broke its promises: {', '.join(names)}" if names else None


def unknown(judged: Sequence[Verdict | Missing]) -> str | None:
    """Say in one line about which promises nobody knows, or nothing if each has an answer."""
    silent = [
        verdict.slo.name
        for verdict in judged
        if isinstance(verdict, Verdict) and verdict.answer is Answer.NO_DATA
    ]
    missing = [verdict.slo.name for verdict in judged if isinstance(verdict, Missing)]
    said = []
    if silent:
        said.append(f"there is nothing to judge (NO DATA): {', '.join(silent)}")
    if missing:
        said.append(f"nobody can say (missing): {', '.join(missing)}")
    return "; ".join(said) or None


def too_short(judged: Sequence[Verdict | Missing]) -> str | None:
    """Say in one line what the run was too short for, or nothing if it wasn't."""
    if not judged:
        return "no verdict: the first minute isn't judged, and there was no other"
    short = [
        verdict.slo.name
        for verdict in judged
        if isinstance(verdict, Verdict) and verdict.answer is Answer.TOO_SHORT
    ]
    if short:
        return f"no promise was broken, but the run was too short to say for {', '.join(short)}"
    return None


def _rate(verdict: Verdict) -> str:
    # Rounded down, so that one just under 0.1 doesn't read as 0.100.
    step = Decimal("0.001") if verdict.burn_rate < 1 else Decimal("0.1")
    return str(verdict.burn_rate.quantize(step, ROUND_DOWN))
