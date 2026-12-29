"""What each step of a run says about itself.

Chaos Toolkit writes down what a step returned, and nothing about what it means.
So every step returns an `Outcome`, and the verdict is made from the journal
alone: whoever has a run's journal can check its verdict.
"""

from dataclasses import asdict, dataclass
from typing import Any, Literal, Self

type Kind = Literal[
    "look",
    "variant",
    "clean",
    "break",
    "took-effect",
    "watch",
    "repair",
    "is-gone",
    "recover",
    "check",
    "undo-variant",
]


@dataclass(frozen=True)
class CheckResult:
    """Whether one check held.

    `holds` is empty if nobody could say: that is never a pass, and never a failure
    of the lab. `limit` and `measured` are what a person would say. `value` is the
    number in `measured`, to compare with other runs, and in the same unit: a share
    is 87 and not 0.87, a time is in seconds. It is empty if there is no answer, or
    none that is a number: "not in the 210 s that were looked at" isn't 210.
    """

    id: str
    holds: bool | None
    limit: str
    measured: str
    value: float | None = None


@dataclass(frozen=True)
class Outcome:
    """How one step went."""

    kind: Kind
    # None: it wasn't run, because an earlier step had already ended the experiment.
    ok: bool | None
    # One sentence: what was done or seen, or what went wrong.
    said: str
    # Only for a step of the kind "check". Such a step is ok when it has an answer,
    # whichever it is.
    check: CheckResult | None = None
    # When it happened, in seconds since 1970: for the clean minutes, when they were over;
    # for a break, just before it was applied; for a repair, when it was done; for the
    # recovery, when the users were served again, which is before anybody knew. None: the
    # step has no such moment, or never got to it.
    at: float | None = None

    def as_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, fields: Any) -> Self:
        """Raise ValueError if these aren't the fields of an outcome."""
        try:
            check = fields["check"]
            # It has a default for whoever makes a result. In a journal, it can't be left out.
            if check and "value" not in check:
                raise KeyError("value")
            if not isinstance(fields["said"], str):
                raise TypeError(f"{fields['said']!r} is no sentence")
            for number in (fields["at"], check and check["value"]):
                if number is not None and not is_number(number):
                    raise TypeError(f"{number!r} is no number")
            return cls(
                kind=fields["kind"],
                ok=fields["ok"],
                said=fields["said"],
                check=CheckResult(**check) if check else None,
                at=fields["at"],
            )
        except (KeyError, TypeError) as error:
            raise ValueError(f"not what a step says: {fields!r} ({error!r})") from None


def is_number(it: Any) -> bool:
    """Whether it can be a time or a count: no NaN, nothing endless, and no True, which is 1."""
    return type(it) in (int, float) and abs(it) < 1e10
