"""What a run's journal means, and that a damaged one never means `pass`.

The journals come from the real engine and a lab that isn't there (fakes.py).
Then something is changed in them.
"""

import copy
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from lab_gameday.fakes import Fakes
from lab_gameday.files import load, read_names
from lab_gameday.model import STANDARD_CHECKS, Experiment
from lab_gameday.translate import Json, translate
from lab_gameday.verdict import decide

ROOT = Path(__file__).parents[3]
NAMES = read_names(ROOT / "reliability/slos", ROOT / "reliability/alerts", ROOT / "app/deploy/base")
CRASH, _, OUTAGE, GATEWAY = load(ROOT / "experiments", NAMES)

ISSUE = "https://github.com/example/lab/issues/1"


def outage(**more: Any) -> Experiment:
    """The outage, with a variant or a known weakness."""
    return Experiment.model_validate(
        OUTAGE.model_dump(mode="json", by_alias=True, exclude_unset=True) | more
    )


def with_variant(*named: str, **more: Any) -> Experiment:
    """The outage, with a variant that should fail these checks."""
    off = {"id": "breaker-off", "set": {"worker": {"BREAKER": "off"}}, "expect_failing": [*named]}
    return outage(variants=[off], **more)


def weak(*named: str) -> Json:
    return {"known_weakness": {"issue": ISSUE, "expect_failing": [*named]}}


NO_BREAKER = with_variant("breaker-limits-calls")


def play(experiment: Experiment, variant: str | None = None) -> Json:
    return Fakes().play(translate(experiment, variant))


# Each takes the engine a tenth of a second.
PLAYED = {
    None: play(OUTAGE),
    "breaker-off": play(NO_BREAKER, "breaker-off"),
}

type Change = Callable[[Json], None]


def after(change: Change, variant: str | None = None) -> Json:
    """The journal of a run in which everything held, but for one change."""
    journal = copy.deepcopy(PLAYED[variant])
    change(journal)
    return journal


def step(journal: Json, kind: str, part: str = "run") -> Json:
    found: Json = next(entry for entry in journal[part] if entry["activity"]["kind"] == kind)
    return found


def not_ok(kind: str, part: str = "run", then: bool | None = True) -> Change:
    """This step said no. What the later ones of the run say is `then`."""

    def change(journal: Json) -> None:
        entry = step(journal, kind, part)
        entry["output"] |= {"ok": False, "said": "it didn't work"}
        if part == "run" and then is None:
            for later in journal["run"][journal["run"].index(entry) + 1 :]:
                later["output"] |= {"ok": None, "said": "not run", "check": None}

    return change


def answers(holds: bool | None, *checks: str) -> Change:
    def change(journal: Json) -> None:
        for entry in journal["run"]:
            if (check := entry["output"]["check"]) and check["id"] in checks:
                check |= {"holds": holds, "limit": "below 1", "measured": "3.4"}
                entry["output"]["ok"] = holds is not None

    return change


def stopped(by: str, during: str, answer: Json | None = None) -> Change:
    """The engine's journal of a run that ended in the middle of a step."""

    def change(journal: Json) -> None:
        cut = step(journal, during)
        del journal["run"][journal["run"].index(cut) + 1 :], cut["status"]
        cut["output"] = None
        journal.update({"status": "interrupted", "stopped_by": by})
        if answer:
            journal["safeguards"] = {"triggered_by": "browse burns", "run": {"output": answer}}

    return change


def seen_too_late(answer: Json) -> Change:
    def change(journal: Json) -> None:
        journal["safeguards"] = {"triggered_by": "browse burns", "run": {"output": answer}}

    return change


def all_of(*changes: Change) -> Change:
    def change(journal: Json) -> None:
        for each in changes:
            each(journal)

    return change


TOO_MUCH = {"reading": 60.0, "said": "browse burned at 60"}
NO_ANSWER = {"reading": None, "said": "no answer 3 times in a row"}
NOT_KNOWN = answers(None, "db-connections")


@pytest.mark.parametrize(
    ("change", "verdict", "reason"),
    [
        (all_of(), "pass", "all 11 checks held"),
        (answers(False, "db-connections"), "fail", "failed: db-connections (below 1; 3.4)"),
        (
            answers(False, "db-connections", "alerts-fired"),
            "fail",
            "failed: db-connections (below 1; 3.4), alerts-fired (below 1; 3.4)",
        ),
        # Of two things that are wrong, the one that says more about the lab as it is now.
        (
            all_of(answers(False, "db-connections"), not_ok("is-gone", "rollbacks")),
            "error",
            "not put back: is-gone: it didn't work",
        ),
        (
            all_of(stopped("abort", "watch", TOO_MUCH), not_ok("repair", "rollbacks")),
            "error",
            "not put back: repair: it didn't work",
        ),
        (
            all_of(not_ok("clean", then=None), not_ok("repair", "rollbacks")),
            "error",
            "not put back: repair: it didn't work",
        ),
        *(
            (not_ok(kind, then=None), "error", f"{kind}: it didn't work")
            for kind in ("look", "break", "took-effect")
        ),
        *(
            (not_ok(kind), "error", f"{kind}: it didn't work")
            for kind in ("watch", "repair", "is-gone")
        ),
        (
            all_of(answers(False, "db-connections"), not_ok("repair")),
            "error",
            "repair: it didn't work",
        ),
        (not_ok("clean", then=None), "skipped", "nothing was broken: it didn't work"),
        # And then it was broken all the same, or nobody knows.
        (not_ok("clean"), "error", "clean: it didn't work"),
        (
            all_of(not_ok("clean", then=None), stopped("SIGINT", "break")),
            "error",
            "clean: it didn't work",
        ),
        # This experiment has no check for the recovery, so nobody else would say it.
        (
            not_ok("recover"),
            "fail",
            "failed: the recovery (users are served as before; it didn't work)",
        ),
        (stopped("abort", "watch", TOO_MUCH), "fail", "stopped: browse burned at 60"),
        (stopped("abort", "recover", TOO_MUCH), "fail", "stopped: browse burned at 60"),
        (
            seen_too_late(TOO_MUCH),
            "fail",
            "too much, just before the end: browse burned at 60",
        ),
        (
            stopped("abort", "watch", NO_ANSWER),
            "error",
            "nobody could see how bad it was: no answer 3 times in a row",
        ),
        (
            stopped("abort", "watch", NO_ANSWER | {"reading": float("nan")}),
            "error",
            "nobody could see how bad it was: no answer 3 times in a row",
        ),
        (
            seen_too_late(NO_ANSWER),
            "error",
            "nobody could see how bad it was: no answer 3 times in a row",
        ),
        # Something else was wrong with browse.
        (
            stopped("abort", "took-effect", TOO_MUCH),
            "error",
            "stopped before it was seen that the fault took effect: browse burned at 60",
        ),
        (stopped("abort", "watch"), "error", "stopped by abort"),
        (stopped("SIGINT", "watch"), "error", "stopped by SIGINT"),
        (stopped("SIGTERM", "clean"), "error", "stopped by SIGTERM"),
        (NOT_KNOWN, "error", "db-connections has no answer (3.4)"),
        # It doesn't matter then that another one failed.
        (
            all_of(NOT_KNOWN, answers(False, "alerts-fired")),
            "error",
            "db-connections has no answer (3.4)",
        ),
    ],
)
def test_what_a_run_means(change: Change, verdict: str, reason: str) -> None:
    said = decide(OUTAGE, None, after(change))
    assert (said.verdict, said.reason, said.flags) == (verdict, reason, ())


@pytest.mark.parametrize(
    ("change", "verdict", "reason", "flags"),
    [
        (
            answers(False, "db-connections", "backlog-drains"),
            "xfail",
            "failed, as expected: db-connections (below 1; 3.4), backlog-drains (below 1; 3.4)",
            [],
        ),
        # Mended in part.
        (
            answers(False, "db-connections"),
            "xfail",
            "failed, as expected: db-connections (below 1; 3.4)",
            ["backlog-drains should have failed, and held"],
        ),
        (
            all_of(),
            "xpass",
            "db-connections, backlog-drains should have failed, and all 11 checks held",
            ["The weakness may be gone. Look at its issue"],
        ),
        # Worse than what is known.
        (
            answers(False, "db-connections", "no-orders-lost"),
            "fail",
            "no-orders-lost should have held, and failed. What failed: db-connections (below 1; "
            "3.4), no-orders-lost (below 1; 3.4)",
            [],
        ),
        (
            not_ok("recover"),
            "fail",
            "the recovery should have held, and failed. "
            "What failed: the recovery (users are served as before; it didn't work)",
            [],
        ),
    ],
)
def test_a_known_weakness_excuses_only_what_it_names(
    change: Change, verdict: str, reason: str, flags: list[str]
) -> None:
    said = decide(outage(**weak("db-connections", "backlog-drains")), None, after(change))
    assert (said.verdict, list(said.flags)) == (verdict, flags)
    assert said.reason == f"known weakness ({ISSUE}): {reason}"


@pytest.mark.parametrize(
    ("named", "change", "verdict", "reason", "flags"),
    [
        (
            ["breaker-limits-calls"],
            answers(False, "breaker-limits-calls"),
            "xfail",
            "failed, as expected: breaker-limits-calls (below 1; 3.4)",
            [],
        ),
        (
            ["breaker-limits-calls"],
            answers(False, "breaker-limits-calls", "backlog-drains"),
            "xfail",
            "failed, as expected: breaker-limits-calls (below 1; 3.4), "
            "backlog-drains (below 1; 3.4)",
            ["backlog-drains should have held, and failed"],
        ),
        (
            ["breaker-limits-calls"],
            all_of(),
            "xpass",
            "breaker-limits-calls should have failed, and all 11 checks held",
            ["The protection may not matter, or the experiment is too weak to show that it does"],
        ),
        # Something broke, but not what the breaker is for: that proves nothing.
        (
            ["breaker-limits-calls"],
            not_ok("recover"),
            "fail",
            "breaker-limits-calls should have failed, and held. "
            "What failed: the recovery (users are served as before; it didn't work)",
            [],
        ),
        (
            ["breaker-limits-calls", "backlog-drains"],
            answers(False, "backlog-drains"),
            "fail",
            "breaker-limits-calls should have failed, and held. "
            "What failed: backlog-drains (below 1; 3.4)",
            [],
        ),
    ],
)
def test_a_variant_has_to_fail_what_it_names(
    named: list[str], change: Change, verdict: str, reason: str, flags: list[str]
) -> None:
    said = decide(with_variant(*named), "breaker-off", after(change, "breaker-off"))
    assert (said.verdict, list(said.flags)) == (verdict, flags)
    assert said.reason == f"breaker-off: {reason}"


@pytest.mark.parametrize(
    ("change", "verdict", "reason"),
    [
        # The named check was never judged.
        (stopped("abort", "watch", TOO_MUCH), "fail", "stopped: browse burned at 60"),
        (not_ok("variant", then=None), "error", "variant: it didn't work"),
        (
            not_ok("undo-variant", "rollbacks"),
            "error",
            "not put back: undo-variant: it didn't work",
        ),
    ],
)
def test_a_variant_that_was_never_judged(change: Change, verdict: str, reason: str) -> None:
    said = decide(NO_BREAKER, "breaker-off", after(change, "breaker-off"))
    assert (said.verdict, said.reason, said.flags) == (verdict, reason, ())


def test_a_known_weakness_is_no_news_in_a_variant() -> None:
    both = with_variant("breaker-limits-calls", **weak("db-connections"))
    journal = after(answers(False, "breaker-limits-calls", "db-connections"), "breaker-off")
    said = decide(both, "breaker-off", journal)
    assert (said.verdict, list(said.flags)) == ("xfail", [])


def test_a_journal_that_is_not_whole_says_what_is_missing() -> None:
    def without(part: str, kind: str) -> str:
        journal = after(lambda journal: journal[part].remove(step(journal, kind, part)))
        return decide(OUTAGE, None, journal).reason

    assert without("rollbacks", "is-gone") == (
        "not put back, as far as anybody knows: "
        "the way back should be repair, is-gone, and was repair"
    )
    assert without("run", "took-effect") == (
        "the journal isn't whole: step 4 should be took-effect, and is watch"
    )
    assert without("run", "check") == (
        "the journal isn't whole: step 19 should be check, and is nothing"
    )


def test_every_result_is_kept_whatever_the_verdict() -> None:
    said = decide(OUTAGE, None, after(not_ok("is-gone", "rollbacks")))
    own = [check.id for check in OUTAGE.checks]
    assert sorted(check.id for check in said.checks) == sorted([*own, *STANDARD_CHECKS])


def test_a_recovery_that_two_steps_disagree_about() -> None:
    journal = play(GATEWAY)
    assert decide(GATEWAY, None, journal).verdict == "pass"
    not_ok("recover")(journal)
    assert decide(GATEWAY, None, journal).reason == (
        "one step says that the lab recovered, and another: it didn't work"
    )
    answers(False, "recovery")(journal)
    assert decide(GATEWAY, None, journal).reason == "failed: recovery (below 1; 3.4)"


@pytest.mark.parametrize(
    ("journal", "reason"),
    [
        (None, "there is no journal"),
        ({}, "there is no journal"),
        ("pass", "the journal can't be read: TypeError: "),
        ({"status": "completed"}, "the journal can't be read: KeyError: 'run'"),
    ],
)
def test_no_journal(journal: Any, reason: str) -> None:
    said = decide(OUTAGE, None, journal)
    assert said.verdict == "error"
    assert said.reason.startswith(reason)


def test_a_journal_of_another_run() -> None:
    said = decide(CRASH, None, PLAYED[None])
    assert (said.verdict, said.reason) == (
        "error",
        "the journal is of another run: e03-dependency-outage, variant None",
    )
    assert decide(NO_BREAKER, None, PLAYED["breaker-off"]).verdict == "error"
    assert decide(NO_BREAKER, "breaker-off", PLAYED[None]).verdict == "error"
    assert decide(outage(variants=[]), "breaker-off", PLAYED["breaker-off"]).reason == (
        "e03-dependency-outage has no variant 'breaker-off'. Its variants: none"
    )


def test_a_quick_try_has_its_flag_whatever_came_out() -> None:
    flag = "only 2 min of clean traffic before the fault, not 12: a try, and no evidence"
    quick = Fakes().play(translate(OUTAGE, quiet=2))
    said = decide(OUTAGE, None, quick)
    assert (said.verdict, list(said.flags)) == ("pass", [flag])
    # Beside the flag that a verdict has anyway.
    [_, last] = decide(outage(**weak("db-connections")), None, quick).flags
    assert last == flag
    not_ok("is-gone", "rollbacks")(quick)
    assert (decide(OUTAGE, None, quick).verdict, *decide(OUTAGE, None, quick).flags) == (
        "error",
        flag,
    )


def test_a_quick_try_cannot_pass_for_a_whole_run() -> None:
    quick = Fakes().play(translate(OUTAGE, quiet=2))
    quick["experiment"]["extensions"][0]["quiet"] = None
    assert decide(OUTAGE, None, quick).reason.startswith("the run isn't the one that the file")


@pytest.mark.parametrize(
    "other",
    [
        {"during": [OUTAGE.during[0].model_copy(update={"burn_below": 9}), *OUTAGE.during[1:]]},
        {"abort_if": [OUTAGE.abort_if[0].model_copy(update={"burn_above": 9})]},
        {"alerts": []},
    ],
    ids=lambda other: next(iter(other)),
)
def test_a_run_with_other_limits_is_not_judged_by_these(other: Json) -> None:
    said = decide(OUTAGE, None, play(OUTAGE.model_copy(update=other)))
    assert (said.verdict, said.reason) == (
        "error",
        "the run isn't the one that the file makes now: a limit was another, say",
    )


# What isn't a yes. 1 and "true" would count as one in an `if`.
NOT_A_YES: tuple[Any, ...] = (False, None, 0, 1, "true", "True", [], {})


def damages(journal: Json) -> Iterator[tuple[str, Json]]:
    """The same journal again and again, each time with one thing missing or wrong."""

    def damaged(what: str, change: Change) -> tuple[str, Json]:
        broken = copy.deepcopy(journal)
        change(broken)
        return what, broken

    def without(path: list[Any]) -> Change:
        def change(broken: Json) -> None:
            *way, last = path
            for key in way:
                broken = broken[key]
            del broken[last]

        return change

    def put(path: list[Any], value: Any) -> Change:
        def change(broken: Json) -> None:
            *way, last = path
            for key in way:
                broken = broken[key]
            broken[last] = value

        return change

    def insert(part: str, index: int, entry: Json) -> Change:
        return lambda broken: broken[part].insert(index, entry)

    def swap(part: str, index: int) -> Change:
        def change(broken: Json) -> None:
            pair = broken[part][index : index + 2]
            broken[part][index : index + 2] = pair[::-1]

        return change

    for key in ("experiment", "run", "rollbacks", "status", "stopped_by", "deviated"):
        yield damaged(f"without {key}", without([key]))
        yield damaged(f"{key} is empty", put([key], ""))
    for status in ("failed", "aborted", "interrupted", "deviated", "", 0):
        yield damaged(f"status {status!r}", put(["status"], status))
    for by in ("abort", "SIGINT", "SIGTERM", "SIGHUP"):
        yield damaged(f"stopped by {by}", put(["stopped_by"], by))
        yield damaged(
            f"interrupted by {by}",
            all_of(put(["stopped_by"], by), put(["status"], "interrupted")),
        )
    yield damaged("deviated", put(["deviated"], True))
    made_from = ["experiment", "extensions", 0]
    for key in ("experiment", "variant", "quiet"):
        yield damaged(f"doesn't say of which {key}", without([*made_from, key]))
    for quiet in (0, 2, 12, 2.0, "2", True):
        yield damaged(f"quiet {quiet!r}", put([*made_from, "quiet"], quiet))
    for answer in (TOO_MUCH, NO_ANSWER, {}, None):
        yield damaged(f"safeguards {answer}", put(["safeguards"], {"run": {"output": answer}}))
    yield damaged("safeguards null", put(["safeguards"], None))

    for part in ("run", "rollbacks"):
        yield damaged(f"nothing in {part}", put([part], []))
        for index, entry in enumerate(journal[part]):
            at = [part, index]
            what = f"{part} {index} ({entry['activity']['kind']})"
            yield damaged(f"without {what}", without(at))
            yield damaged(f"{what} twice", insert(part, index, entry))
            yield damaged(f"nothing after {what}", put([part], journal[part][:index]))
            yield damaged(f"{what} is null", put(at, None))
            yield damaged(f"{what} without its kind", without([*at, "activity", "kind"]))
            yield damaged(f"{what} of another kind", put([*at, "activity", "kind"], "sweep"))
            yield damaged(f"{what} without a status", without([*at, "status"]))
            yield damaged(f"{what} failed", put([*at, "status"], "failed"))
            yield damaged(f"{what} said nothing", put([*at, "output"], None))
            yield damaged(
                f"{what} was cut", all_of(put([*at, "output"], None), without([*at, "status"]))
            )
            for key in entry["output"]:
                yield damaged(f"{what} without {key}", without([*at, "output", key]))
            for value in NOT_A_YES:
                yield damaged(f"{what} is ok: {value!r}", put([*at, "output", "ok"], value))
            if entry["output"]["at"]:
                yield damaged(f"{what} at no time", put([*at, "output", "at"], None))
            if check := entry["output"]["check"]:
                its = [*at, "output", "check"]
                yield damaged(f"{check['id']} without a result", put(its, None))
                yield damaged(f"{check['id']} by another name", put([*its, "id"], "browse"))
                for key in check:
                    yield damaged(f"{check['id']} without {key}", without([*its, key]))
                for value in NOT_A_YES:
                    yield damaged(f"{check['id']} holds: {value!r}", put([*its, "holds"], value))
        # The engine goes from one to the next. Checks may come in any order.
        for index in range(len(journal[part]) - 1):
            kinds = [entry["activity"]["kind"] for entry in journal[part][index : index + 2]]
            if kinds != ["check", "check"]:
                yield damaged(f"{part}: {' and '.join(kinds)} swapped", swap(part, index))


def unnoticed(good: str, experiment: Experiment, variant: str | None, journal: Json) -> set[str]:
    """Damage a good journal in every way, and return the damages that nobody noticed."""
    # As it is kept: what JSON does to it belongs to it.
    journal = json.loads(json.dumps(journal))
    assert decide(experiment, variant, journal).verdict == good
    tried = list(damages(journal))
    assert len(tried) > 400
    good_words = ("pass", "xpass", "xfail")
    return {
        what for what, broken in tried if decide(experiment, variant, broken).verdict in good_words
    }


@pytest.mark.parametrize("experiment", [OUTAGE, CRASH, GATEWAY], ids=lambda e: e.id)
def test_nothing_that_is_missing_or_wrong_can_pass(experiment: Experiment) -> None:
    assert unnoticed("pass", experiment, None, play(experiment)) == set()


def test_a_damaged_journal_proves_nothing_about_a_protection() -> None:
    journal = after(answers(False, "breaker-limits-calls"), "breaker-off")
    # If the lab fails at something else as well, that is no damage: the breaker is still proven.
    others = {f"{check.id} holds: False" for check in OUTAGE.checks} | {
        "run 8 (recover) is ok: False"
    }
    others |= {f"{name} holds: False" for name in STANDARD_CHECKS}
    assert unnoticed("xfail", NO_BREAKER, "breaker-off", journal) == others
