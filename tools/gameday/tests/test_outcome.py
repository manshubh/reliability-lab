import pytest

from lab_gameday.outcome import CheckResult, Outcome

HELD = CheckResult("browse-burn", True, "below 6", "4.1 at its worst, 130 s into the fault", 4.1)


@pytest.mark.parametrize(
    "outcome",
    [
        Outcome(kind="break", ok=True, said="killed api-0", at=1_800_000_000.25),
        Outcome(kind="watch", ok=None, said="not run: the lab wasn't clean"),
        Outcome(kind="check", ok=True, said="browse-burn held", check=HELD),
    ],
)
def test_an_outcome_survives_the_journal(outcome: Outcome) -> None:
    assert Outcome.from_json(outcome.as_json()) == outcome


@pytest.mark.parametrize("fields", [None, "killed api-0", {}, {"kind": "break", "ok": True}])
def test_something_else_is_no_outcome(fields: object) -> None:
    with pytest.raises(ValueError, match="not what a step says"):
        Outcome.from_json(fields)


@pytest.mark.parametrize(
    "wrong",
    [
        *({"at": at} for at in ("noon", True, float("nan"), float("inf"), 10**400)),
        {"said": None},
        {"check": HELD.__dict__ | {"value": "4.1"}},
        # Left out, it could be a number that somebody forgot.
        {"check": {k: v for k, v in HELD.__dict__.items() if k != "value"}},
    ],
)
def test_what_is_damaged_is_no_outcome(wrong: dict[str, object]) -> None:
    fields = Outcome(kind="check", ok=True, said="browse-burn held", check=HELD).as_json()
    with pytest.raises(ValueError, match="not what a step says"):
        Outcome.from_json(fields | wrong)
