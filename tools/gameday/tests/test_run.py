"""Whole runs through the real engine, in a lab that isn't there.

What a run means is for the verdict to say. These look at what happened: which
steps ran, what they said, and that the lab was put back.
"""

import contextlib
import logging
import math
import os
import signal
from collections.abc import Callable, Collection, Iterator
from pathlib import Path

import pytest

from lab_gameday import steps
from lab_gameday.fakes import Fakes, hang, refuse
from lab_gameday.files import load, read_names
from lab_gameday.model import SloCheck, Variant
from lab_gameday.outcome import CheckResult
from lab_gameday.seams import Samples
from lab_gameday.translate import Json, translate
from lab_gameday.verdict import decide

ROOT = Path(__file__).parents[3]
NAMES = read_names(ROOT / "reliability/slos", ROOT / "reliability/alerts", ROOT / "app/deploy/base")
EXPERIMENTS = {e.id[:3]: e for e in load(ROOT / "experiments", NAMES)}
OUTAGE = EXPERIMENTS["e03"]
SIGNALS = (signal.SIGINT, signal.SIGQUIT, signal.SIGTERM, signal.SIGHUP)


@pytest.fixture
def fakes() -> Fakes:
    return Fakes()


@pytest.fixture(autouse=True)
def nothing_is_ignored() -> Iterator[None]:
    """A shell starts what runs in its background with Ctrl-C ignored, these tests included."""
    before = {number: signal.signal(number, signal.default_int_handler) for number in SIGNALS}
    yield
    for number, handler in before.items():
        signal.signal(number, handler)


def said(journal: Json, part: str = "run") -> list[tuple[str, bool | None]]:
    """Each step's kind, and whether it was ok."""
    return [(step["output"]["kind"], step["output"]["ok"]) for step in journal[part]]


def words(journal: Json, kind: str) -> str:
    """What the first step of a kind said."""
    return next(
        str(step["output"]["said"]) for step in journal["run"] if step["output"]["kind"] == kind
    )


def answers(journal: Json) -> dict[str, bool | None]:
    """Whether each check held."""
    checks = [step["output"]["check"] for step in journal["run"]]
    return {check["id"]: check["holds"] for check in checks if check}


def happens(fakes: Fakes, method: str, calls: Collection[int], what: Callable[[], object]) -> None:
    """Something goes wrong, but only at these calls of a method. 1 is the first."""
    fakes.trouble[method] = lambda: what() if len(fakes.called(method)) in calls else None


PUT_BACK = [("repair", True), ("is-gone", True)]


def test_the_pods_take_turns_every_30_seconds(fakes: Fakes) -> None:
    fakes.play(translate(EXPERIMENTS["e01"]))
    first, *_ = kills = fakes.called("apply")
    assert [at - first for at in kills] == [0, 30, 60, 90, 120, 150]
    # The last one isn't the end: the fault is on for all of its 3 minutes.
    assert fakes.called("remove")[0] - first == 180


def test_the_first_step_says_all_that_it_saw_in_one_sentence(fakes: Fakes) -> None:
    said = "nothing was left over. Everything answers; ready to look"
    assert words(fakes.play(translate(OUTAGE)), "look") == said


def test_a_variant_is_set_first_and_undone_last(fakes: Fakes) -> None:
    off = Variant.model_validate(
        {"id": "breaker-off", "set": {"worker": {"BREAKER": "off"}}, "expect_failing": ["x"]}
    )
    journal = fakes.play(translate(OUTAGE.model_copy(update={"variants": [off]}), "breaker-off"))
    assert said(journal)[:3] == [("look", True), ("variant", True), ("clean", True)]
    assert said(journal, "rollbacks") == [*PUT_BACK, ("undo-variant", True)]
    assert fakes.changed == {}


def test_what_does_not_hold_does_not_stop_the_other_checks(fakes: Fakes) -> None:
    fakes.burns["browse-availability"] = 4
    fakes.counts["orders-lost"] = 3
    fakes.alerts_wrong = {"alerts-fired"}
    journal = fakes.play(translate(OUTAGE))
    assert {ok for _, ok in said(journal)} == {True}
    broken = [name for name, holds in answers(journal).items() if not holds]
    assert broken == ["browse-unaffected", "no-orders-lost", "alerts-fired"]


def test_an_order_that_still_waits_is_not_lost_yet(fakes: Fakes) -> None:
    fakes.counts["orders-lost"] = 3
    happens(fakes, "count", [10], lambda: fakes.counts.update({"orders-lost": 0}))
    assert answers(fakes.play(translate(OUTAGE)))["no-orders-lost"] is True


@pytest.mark.parametrize(("burn", "recovered_after"), [(0, 0), (60, 5)])
def test_the_orders_that_count_were_accepted_before_the_end_of_the_recovery(
    fakes: Fakes, burn: float, recovered_after: int
) -> None:
    """One from just after the repair can still get lost, also if users never noticed the fault."""
    fakes.burns["place-order-availability"] = burn
    fakes.play(translate(OUTAGE))
    [cleaned] = fakes.called("was_clean")
    [repaired, _] = fakes.called("remove")
    end = repaired + recovered_after + 30
    assert fakes.counted == [("orders-lost", cleaned - 12 * 60, end)]


def test_a_lab_that_is_not_clean_is_not_broken(fakes: Fakes) -> None:
    fakes.trouble["was_clean"] = refuse("browse-latency burned at 1.4")
    journal = fakes.play(translate(OUTAGE))
    assert said(journal)[:3] == [("look", True), ("clean", False), ("break", None)]
    assert {ok for _, ok in said(journal)[2:]} == {None}
    assert words(journal, "clean") == (
        "still not clean after 5 minutes more: browse-latency burned at 1.4"
    )
    assert words(journal, "check").startswith("not run: the step 'clean' wasn't ok (still not")
    assert not fakes.called("apply")
    # 12 minutes, and 5 more.
    assert fakes.called("was_clean")[-1] - fakes.called("sweep_and_look")[0] == 17 * 60
    assert said(journal, "rollbacks") == PUT_BACK


def test_a_lab_that_is_clean_a_little_later_is_broken_then(fakes: Fakes) -> None:
    happens(fakes, "was_clean", [1, 2], refuse("the alert BrowseLatencySlowBurn is on"))
    fakes.play(translate(OUTAGE))
    assert fakes.called("apply")[0] - fakes.called("sweep_and_look")[0] == 12 * 60 + 10


@pytest.mark.parametrize(
    ("method", "kind"),
    [("sweep_and_look", "look"), ("apply", "break"), ("took_effect", "took-effect")],
)
def test_nothing_more_is_broken_after_a_step_that_was_not_ok(
    fakes: Fakes, method: str, kind: str
) -> None:
    fakes.trouble[method] = refuse("no")
    journal = fakes.play(translate(EXPERIMENTS["e01"]))
    *_, last = [step for step in said(journal) if step[1] is not None]
    assert last == (kind, False)
    assert len(fakes.called("apply")) == (0 if kind == "look" else 1)
    assert said(journal, "rollbacks") == PUT_BACK


@pytest.mark.parametrize(("method", "times"), [("still_on", [10, 11]), ("still_measuring", [10])])
def test_a_fault_or_a_measurement_that_ends_early_is_noticed(
    fakes: Fakes, method: str, times: list[int]
) -> None:
    happens(fakes, method, times, refuse("the worker's pod was replaced"))
    journal = fakes.play(translate(OUTAGE))
    assert words(journal, "watch") == "the worker's pod was replaced"
    assert fakes.called("remove")[0] - fakes.called("apply")[0] == 50
    assert said(journal, "rollbacks") == PUT_BACK


def test_one_lost_answer_about_the_fault_ends_nothing(fakes: Fakes) -> None:
    happens(fakes, "still_on", [10], refuse("the API server didn't answer"))
    journal = fakes.play(translate(OUTAGE))
    assert ("watch", True) in said(journal)
    assert fakes.called("remove")[0] - fakes.called("apply")[0] == 180


def test_an_abort_stops_the_run_and_the_lab_is_put_back(fakes: Fakes) -> None:
    fakes.burns["browse-availability"] = 60
    fakes.trouble["still_on"] = hang
    journal = fakes.play(translate(OUTAGE))
    assert (journal["status"], journal["stopped_by"]) == ("interrupted", "abort")
    guard = journal["safeguards"]
    assert guard["triggered_by"] == "browse-availability burns above 10 for 30s"
    assert guard["run"]["output"] == {
        "reading": 60,
        "said": "browse-availability burned at 60.0 over the last 30s, above 10",
    }
    # The engine has no status for a step that was cut off, and none of the later steps.
    assert journal["run"][-1]["activity"]["kind"] == "watch"
    assert journal["run"][-1]["output"] is None
    assert "status" not in journal["run"][-1]
    assert said(journal, "rollbacks") == PUT_BACK


def test_an_abort_without_an_answer_stops_the_run_too(fakes: Fakes) -> None:
    fakes.trouble["burn"] = refuse("Prometheus doesn't answer")
    fakes.trouble["still_on"] = hang
    journal = fakes.play(translate(OUTAGE))
    assert journal["stopped_by"] == "abort"
    assert journal["safeguards"]["run"]["output"] == {
        "reading": None,
        "said": "no answer 3 times in a row to whether browse-availability burns above 10 for 30s: "
        "Prometheus doesn't answer",
    }
    assert len(fakes.called("burn")) == 3
    assert said(journal, "rollbacks") == PUT_BACK


def too_much(fakes: Fakes, slo: str = "browse-availability") -> bool:
    """What the addon would ask 5 seconds later."""
    fakes.sleep(5)
    return steps.bearable("it hurts", slo, burn_above=10, lasting=30) is not True


FAULT = OUTAGE.fault.model_dump(mode="json", by_alias=True)


def test_an_abort_asks_only_while_the_lab_is_broken(fakes: Fakes) -> None:
    fakes.burns["browse-availability"] = 60
    with steps.at_work(fakes.seams()):
        assert not too_much(fakes)
        steps.break_it(fault=FAULT, turn=0, at=0, aborts=[], time_limit=1)
        # Until then, the 30 seconds also show what was before the fault.
        assert not any(too_much(fakes) for _ in range(6))
        # And for 40 seconds more, if that is when an SLO is counted.
        assert not any(too_much(fakes, "process-order-freshness") for _ in range(8))
        steps.repair(fault=FAULT, time_limit=1)
        assert not too_much(fakes)
    assert not fakes.called("burn")


def test_an_abort_forgives_two_questions_without_an_answer(fakes: Fakes) -> None:
    with steps.at_work(fakes.seams()):
        steps.break_it(fault=FAULT, turn=0, at=0, aborts=[], time_limit=1)
        fakes.sleep(30)
        fakes.trouble["burn"] = refuse("no")
        assert not too_much(fakes)
        fakes.trouble = {}
        # The share of nothing, when nobody asked for anything: no answer either.
        fakes.burns["browse-availability"] = math.nan
        assert not too_much(fakes)
        fakes.burns["browse-availability"] = 60
        assert too_much(fakes)
        # Once is enough. The journal would have the last answer, not the one that ended the run.
        assert not too_much(fakes)


def test_an_abort_that_reads_nothing_says_so(fakes: Fakes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fakes, "burn", lambda *_: [])
    with steps.at_work(fakes.seams()):
        steps.break_it(fault=FAULT, turn=0, at=0, aborts=[], time_limit=1)
        fakes.sleep(30 + steps.LOOK_EVERY)
        *_, last = [steps.bearable("it hurts", "browse-availability", 10, 30) for _ in range(3)]
    assert last == {
        "reading": None,
        "said": "no answer 3 times in a row to whether it hurts: "
        "nothing was read of browse-availability",
    }


def test_nothing_is_broken_when_an_abort_does_not_watch(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(steps, "_ON_GUARD_WITHIN", 0)
    # As when the addon can't start, of which only the engine's debug log speaks.
    journal = fakes.play(translate(OUTAGE) | {"controls": []})
    assert words(journal, "break") == (
        "nothing was broken: nobody watches whether browse-availability burns above 10 for 30s"
    )
    assert not fakes.called("apply")


def test_a_step_that_hangs_is_ended_by_its_time_limit(fakes: Fakes) -> None:
    def stubborn() -> None:
        for _ in range(2):
            # No seam can take the end of its time for some error of its own.
            with contextlib.suppress(Exception):
                hang()

    fakes.trouble["took_effect"] = stubborn
    run = translate(OUTAGE)
    [step] = [step for step in run["method"] if step["kind"] == "took-effect"]
    step["provider"]["arguments"]["time_limit"] = 0.02
    journal = fakes.play(run)
    assert words(journal, "took-effect") == "not done within 0.02 s"
    assert words(journal, "watch").startswith("not run: ")
    assert said(journal, "rollbacks") == PUT_BACK


def test_a_step_that_crashes_says_where(fakes: Fakes) -> None:
    fakes.trouble["took_effect"] = crash
    journal = fakes.play(translate(OUTAGE))
    crashed = words(journal, "took-effect")
    assert crashed.startswith("crashed at test_run.py:")
    assert crashed.endswith(": KeyError: 'status'")
    assert said(journal, "rollbacks") == PUT_BACK


def crash() -> None:
    raise KeyError("status")


def constant(value: float) -> Callable[[str, float, float, float], Samples]:
    """For `burn` and `bad_answers`: it is always the same."""
    return lambda slo, window, start, end: [
        (start + n * 5, value) for n in range(int((end - start) / 5) + 1)
    ]


def test_a_lab_that_does_not_recover_is_judged(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fakes, "burn", constant(5))
    monkeypatch.setattr(fakes, "bad_answers", constant(5))
    journal = fakes.play(translate(OUTAGE))
    assert words(journal, "recover").startswith("not within 300 s: not in the 330 s that were ")
    # Then there is no recovery to count from. The alerts get their time all the same.
    assert ("check", None) not in said(journal)
    # And no order counts that is still to come when somebody asks.
    [(_, _, end)] = fakes.counted
    assert end <= fakes.called("count")[0]


def test_a_recovery_that_nobody_could_see_is_not_judged(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    fakes.trouble["bad_answers"] = refuse("Prometheus doesn't answer")
    unread = fakes.play(translate(OUTAGE))
    assert words(unread, "recover") == "Prometheus doesn't answer"

    # Nobody asks for anything: the share of nothing, 0/0.
    monkeypatch.setattr(fakes := Fakes(), "burn", constant(math.nan))
    empty = fakes.play(translate(EXPERIMENTS["e13"]))
    assert "readings are missing for browse-availability, " in words(empty, "recover")
    for journal in unread, empty:
        assert words(journal, "check").startswith("not run: the step 'recover' wasn't ok (")


def test_a_late_order_is_late_when_it_was_placed(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is counted 40 seconds later, when a run that looks at the clock has gone on already."""
    told: list[tuple[float, float, float]] = []

    def result(check: str, _: object, broke_at: float, recovered_at: float) -> CheckResult:
        told.append((broke_at, recovered_at, fakes.time()))
        return CheckResult(check, True, "", "")

    monkeypatch.setattr(fakes, "result", result)
    fakes.burns["process-order-freshness"] = 100
    journal = fakes.play(translate(OUTAGE))
    # The last bad reading is of the repair itself.
    assert words(journal, "recover") == "served as before 5 s after the repair"
    # The alerts have to end soon after that moment, not after the one at which it was known.
    [broke_at], repaired = fakes.called("apply"), fakes.called("remove")[0]
    assert told[0][:2] == (broke_at, repaired + 5)
    assert told[0][2] >= repaired + 5 + 30 + 40


@pytest.mark.parametrize(("slo", "late"), [("browse-latency", 0), ("process-order-freshness", 40)])
def test_the_whole_fault_is_read_and_nothing_before_it(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch, slo: str, late: float
) -> None:
    asked: list[tuple[float, float]] = []

    def burn(slo: str, window: float, start: float, end: float) -> Samples:
        if window == 120:
            asked.append((start, end))
        return Fakes.burn(fakes, slo, window, start, end)

    monkeypatch.setattr(fakes, "burn", burn)
    # The fault is on until the repair is done, not until it begins.
    fakes.trouble["remove"] = lambda: fakes.sleep(45)
    check = SloCheck(id="in-time", slo=slo, burn_below=1)
    fakes.play(translate(OUTAGE.model_copy(update={"during": [check]})))
    [broke_at] = fakes.called("apply")
    # Two minutes after the break, but for one reading, until 10 seconds after the repair.
    assert asked == [(broke_at + 115 + late, broke_at + 180 + 45 + 10 + late)]


@pytest.mark.parametrize(
    ("since", "step"),
    [
        ("remove", "Wait until users are served"),
        ("count", "no-orders-lost"),
        ("alerts-resolved", "alerts-resolved"),
        ("runbook-resolves", "runbook-resolves"),
    ],
)
def test_what_is_seen_without_traffic_does_not_count(fakes: Fakes, since: str, step: str) -> None:
    """When nobody asks for anything any more, every alert ends and nothing looks wrong."""
    # It says so once, to whoever asks first.
    still_to_say = [refuse("the traffic was gone")]
    fakes.trouble["still_measuring"] = lambda: (
        still_to_say.pop()() if fakes.called(since) and still_to_say else None
    )
    journal = fakes.play(translate(OUTAGE))
    noticed = next(entry for entry in journal["run"] if not entry["output"]["ok"])
    assert noticed["activity"]["name"].startswith(step)
    assert "the traffic was gone" in noticed["output"]["said"]
    assert decide(OUTAGE, None, journal).verdict == "error"


def test_a_kill_that_comes_late_is_not_done(fakes: Fakes) -> None:
    """The next one is on time and takes the other pod. Both would be down."""

    happens(fakes, "took_effect", [2], lambda: fakes.sleep(45))
    journal = fakes.play(translate(EXPERIMENTS["e01"]))
    assert len(fakes.called("apply")) == 2
    assert "no more kills: this one is 15 s late" in str(journal["run"])
    assert said(journal, "rollbacks") == PUT_BACK


def test_a_check_that_crashes_does_not_stop_the_others(fakes: Fakes) -> None:
    fakes.trouble["alerts-fired"] = crash
    journal = fakes.play(translate(OUTAGE))
    assert said(journal).count(("check", False)) == 1
    assert said(journal).count(("check", True)) == 10


def test_a_measure_that_cannot_be_read_has_no_answer(fakes: Fakes) -> None:
    fakes.trouble["measure"] = refuse("Prometheus doesn't answer")
    journal = fakes.play(translate(OUTAGE))
    # Asked again for a while, then given up. It is neither a pass nor a failure.
    assert answers(journal)["db-connections"] is None
    assert "db-connections has no answer: not known: Prometheus doesn't" in str(journal["run"])
    assert answers(journal)["browse-unaffected"] is True


def test_a_repair_that_fails_is_tried_again_and_reported(fakes: Fakes) -> None:
    fakes.trouble["remove"] = refuse("the API server doesn't answer")
    journal = fakes.play(translate(OUTAGE))
    assert words(journal, "repair") == "the API server doesn't answer"
    assert said(journal, "rollbacks") == [("repair", False), ("is-gone", False)]
    assert len(fakes.called("remove")) == 2


def test_a_repair_that_works_the_second_time(fakes: Fakes) -> None:
    happens(fakes, "remove", [1], refuse("the API server doesn't answer"))
    journal = fakes.play(translate(OUTAGE))
    assert ("repair", False) in said(journal)
    assert said(journal, "rollbacks") == PUT_BACK


def send(*numbers: signal.Signals) -> Callable[[], None]:
    def kill() -> None:
        for number in numbers:
            os.kill(os.getpid(), number)

    return kill


@pytest.mark.parametrize("number", SIGNALS)
def test_a_signal_stops_the_run_and_the_lab_is_put_back(
    fakes: Fakes, number: signal.Signals
) -> None:
    fakes.trouble["still_on"] = send(number)
    journal = fakes.play(translate(OUTAGE))
    assert (journal["status"], journal["stopped_by"]) == ("interrupted", number.name)
    assert journal["run"][-1]["activity"]["kind"] == "watch"
    assert said(journal, "rollbacks") == PUT_BACK
    # Whoever listened before listens again.
    assert signal.getsignal(number) == signal.default_int_handler


def test_ctrl_z_does_not_suspend_a_run(fakes: Fakes) -> None:
    # Not sent: if this ever breaks, it would suspend the tests.
    before, during = signal.getsignal(signal.SIGTSTP), []
    fakes.trouble["still_on"] = lambda: during.append(signal.getsignal(signal.SIGTSTP))
    fakes.play(translate(OUTAGE))
    assert {*during} == {signal.SIG_IGN} != {before}
    assert signal.getsignal(signal.SIGTSTP) == before


def test_nohup_is_respected(fakes: Fakes) -> None:
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    fakes.trouble["still_on"] = send(signal.SIGHUP)
    assert fakes.play(translate(OUTAGE))["stopped_by"] is None


def test_no_signal_cuts_the_way_back_short(fakes: Fakes) -> None:
    # The first repair is a step of the experiment, which a signal may end.
    happens(fakes, "remove", [2], send(*SIGNALS, signal.SIGUSR1))
    journal = fakes.play(translate(OUTAGE))
    assert (journal["status"], journal["stopped_by"]) == ("completed", None)
    assert said(journal, "rollbacks") == PUT_BACK


@pytest.mark.parametrize(
    ("first", "engine_says", "stopped_by"),
    [
        # The engine has caught a first Ctrl-C.
        ([signal.SIGINT], "exit signal", "SIGINT"),
        # The last step is over.
        ([], "Rollbacks were explicitly requested", None),
    ],
)
def test_a_ctrl_c_just_before_the_way_back_begins(
    fakes: Fakes, first: list[signal.Signals], engine_says: str, stopped_by: str | None
) -> None:
    """At the worst moment: nothing would be put back."""

    class Impatient(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if engine_says in record.getMessage():
                send(signal.SIGINT)()

    engines, impatient = logging.getLogger("chaostoolkit"), Impatient()
    engines.addHandler(impatient)
    fakes.trouble["still_on"] = send(*first)
    try:
        journal = fakes.play(translate(OUTAGE))
    finally:
        engines.removeHandler(impatient)
    assert journal["stopped_by"] == stopped_by
    assert said(journal, "rollbacks") == PUT_BACK


def test_only_one_run_at_a_time(fakes: Fakes) -> None:
    with (
        steps.at_work(fakes.seams()),
        pytest.raises(RuntimeError, match="a run is going on already"),
        steps.at_work(fakes.seams()),
    ):
        pass
