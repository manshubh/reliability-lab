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
    """Whether one check held."""

    id: str
    # None: it couldn't be read. That is never a pass, and never a failure of the lab.
    holds: bool | None
    # The limit and what was measured, as a person would say them.
    limit: str
    measured: str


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

    def as_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, fields: Any) -> Self:
        """Raise ValueError if these aren't the fields of an outcome."""
        try:
            check = fields["check"]
            return cls(
                kind=fields["kind"],
                ok=fields["ok"],
                said=fields["said"],
                check=CheckResult(**check) if check else None,
            )
        except (KeyError, TypeError) as error:
            raise ValueError(f"not what a step says: {fields!r} ({error!r})") from None
