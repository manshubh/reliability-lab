"""An experiment as a run: all that will happen, in its order, and valid for the engine."""

import json
from pathlib import Path
from typing import Any

import pytest

from lab_gameday import engine
from lab_gameday.files import load, read_names
from lab_gameday.model import Experiment, Variant
from lab_gameday.translate import Json, translate

ROOT = Path(__file__).parents[3]
NAMES = read_names(ROOT / "reliability/slos", ROOT / "reliability/alerts", ROOT / "app/deploy/base")
EXPERIMENTS = {e.id[:3]: e for e in load(ROOT / "experiments", NAMES)}
BREAKER_OFF = Variant.model_validate(
    {
        "id": "breaker-off",
        "set": {"worker": {"BREAKER": "off"}},
        "expect_failing": ["breaker-limits-calls"],
    }
)
WITH_VARIANT = EXPERIMENTS["e03"].model_copy(update={"variants": [BREAKER_OFF]})

AFTER_THE_FAULT = ["watch", "repair", "is-gone", "recover"]


def kinds(run: Json, part: str = "method") -> list[str]:
    return [step["kind"] for step in run[part]]


def arguments(run: Json, kind: str) -> list[Json]:
    return [step["provider"]["arguments"] for step in run["method"] if step["kind"] == kind]


@pytest.mark.parametrize("experiment", EXPERIMENTS.values(), ids=EXPERIMENTS)
def test_each_experiment_is_a_valid_run(experiment: Experiment) -> None:
    run = translate(experiment)
    assert engine.problem(run) is None
    # It is JSON and nothing else, and the same every time.
    text = json.dumps(run)
    assert json.loads(text) == run
    assert json.dumps(translate(experiment)) == text


def test_the_order_of_an_outage() -> None:
    run = translate(EXPERIMENTS["e03"])
    assert kinds(run) == [
        *("look", "clean", "break", "took-effect"),
        *AFTER_THE_FAULT,
        # The file's six, and the five that every experiment has.
        *["check"] * 11,
    ]
    assert kinds(run, "rollbacks") == ["repair", "is-gone"]


def test_a_crash_is_six_kills_and_each_is_verified() -> None:
    run = translate(EXPERIMENTS["e01"])
    assert kinds(run)[:18] == ["look", "clean", *["break", "took-effect"] * 6, *AFTER_THE_FAULT]
    kills = arguments(run, "break")
    assert [(kill["turn"], kill["at"]) for kill in kills] == [(n, n * 30) for n in range(6)]
    # Each waits for its moment first, and still has a minute then.
    assert {kill["time_limit"] for kill in kills} == {90}


def test_a_variant_adds_its_steps_and_the_way_back() -> None:
    run = translate(WITH_VARIANT, "breaker-off")
    assert engine.problem(run) is None
    assert kinds(run)[:3] == ["look", "variant", "clean"]
    assert kinds(run, "rollbacks") == ["repair", "is-gone", "undo-variant"]
    assert arguments(run, "variant")[0]["variables"] == {"worker": {"BREAKER": "off"}}
    assert "variant" not in kinds(translate(WITH_VARIANT))


def test_a_variant_that_is_not_there() -> None:
    with pytest.raises(ValueError, match=r"braker-off.*breaker-off"):
        translate(WITH_VARIANT, "braker-off")


@pytest.mark.parametrize("experiment", EXPERIMENTS.values(), ids=EXPERIMENTS)
def test_the_way_back_always_runs(experiment: Experiment) -> None:
    run = translate(experiment)
    assert run["runtime"]["rollbacks"]["strategy"] == "always"
    assert all(step["provider"]["arguments"]["always"] for step in run["rollbacks"])
    assert not any("always" in step["provider"]["arguments"] for step in run["method"])


def test_the_aborts_are_asked_every_5_seconds() -> None:
    [control] = translate(EXPERIMENTS["e03"])["controls"]
    [abort] = control["provider"]["arguments"]["probes"]
    assert (abort["frequency"], abort["tolerance"]) == (5, True)
    assert abort["provider"]["arguments"] == {
        "name": "browse-availability burns above 10 for 30s",
        "slo": "browse-availability",
        "burn_above": 10,
        "lasting": 30,
    }
    # The addon doesn't accept an empty list.
    assert translate(EXPERIMENTS["e13"])["controls"] == []


@pytest.mark.parametrize("experiment", EXPERIMENTS.values(), ids=EXPERIMENTS)
def test_each_step_has_the_time_that_it_waits_and_more(experiment: Experiment) -> None:
    waits = {}
    for step in translate(experiment)["method"]:
        given = step["provider"]["arguments"]
        minutes = given.get("minutes", 0) + given.get("more", 0)
        waited = minutes * 60 + given.get("until", 0) + given.get("wait_up_to", 0)
        name = step["name"].partition(":")[0] if step["kind"] == "check" else step["kind"]
        waits[name] = waited
        # Alerts have 3 minutes to end.
        assert given["time_limit"] >= max(waited, 180 if name == "alerts-resolved" else 0) + 30
    # Back within 3 minutes, and then 30 seconds more, to see that it stays so.
    assert waits.get("backlog-drains", 300) >= 180 + 30
    # For as long as the recovery may take: an order that still waits isn't lost.
    assert waits.get("no-orders-lost", 300) == waits["recover"] == 300


def test_a_quick_try_waits_less_and_says_so() -> None:
    whole, quick = translate(EXPERIMENTS["e03"]), translate(EXPERIMENTS["e03"], quiet=2)
    assert engine.problem(quick) is None
    [clean] = arguments(quick, "clean")
    # 5 minutes more at most, as ever, and half a minute to look.
    assert (clean["minutes"], clean["time_limit"]) == (2, (2 + 5) * 60 + 30)
    assert [run["extensions"][0]["quiet"] for run in (whole, quick)] == [None, 2]
    # Everything else is the same.
    assert [step for step in quick["method"] if step["kind"] != "clean"] == [
        step for step in whole["method"] if step["kind"] != "clean"
    ]


@pytest.mark.parametrize("quiet", [0, -1, 12, 13, 2.0, True, "2", ""])
def test_a_quick_try_of_no_such_length(quiet: Any) -> None:
    with pytest.raises(ValueError, match="QUIET must be a whole number from 1 to 11, "):
        translate(EXPERIMENTS["e03"], quiet=quiet)


def test_nothing_is_left_to_the_engine_that_it_does_badly() -> None:
    text = json.dumps(translate(EXPERIMENTS["e01"]))
    for field in ("timeout", "pauses", "background", "steady-state-hypothesis"):
        assert f'"{field}"' not in text
