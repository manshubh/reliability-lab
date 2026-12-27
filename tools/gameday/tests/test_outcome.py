import pytest

from lab_gameday.outcome import CheckResult, Outcome

HELD = CheckResult(id="browse-burn", holds=True, limit="below 6", measured="4.1 at its peak")


@pytest.mark.parametrize(
    "outcome",
    [
        Outcome(kind="break", ok=True, said="killed api-0"),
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
