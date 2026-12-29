"""A whole game day in a lab that isn't there, from the first signal to the exit code."""

import json
import os
import signal
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lab_gameday import engine, real, run
from lab_gameday.cli import main
from lab_gameday.fakes import Fakes, refuse
from lab_gameday.files import load, read_names
from lab_gameday.seams import Evidence, LabError, Seams
from lab_gameday.translate import Quiet, translate
from lab_load.lab import LoadError

ROOT = Path(__file__).parents[3]
NAMES = read_names(ROOT / "reliability/slos", ROOT / "reliability/alerts", ROOT / "app/deploy/base")
EXPERIMENTS = {e.id[:3]: e for e in load(ROOT / "experiments", NAMES)}
OUTAGE, GATEWAY = "e03-dependency-outage", "e13-gateway-outage"
SIGNALS = (signal.SIGINT, signal.SIGQUIT, signal.SIGTERM, signal.SIGHUP)


@pytest.fixture(autouse=True)
def a_machine_of_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Whether or not a real game day is going on, or these tests run in the background."""
    monkeypatch.setattr(run, "_LOCK", tmp_path / "lock")
    monkeypatch.setattr("lab_budget.machine.machine", lambda: None)
    before = {number: signal.signal(number, signal.default_int_handler) for number in SIGNALS}
    yield
    for number, handler in before.items():
        signal.signal(number, handler)


class Day:
    """A game day, its lab, and what had been asked of the lab when it was closed."""

    def __init__(self, folder: Path) -> None:
        self.fakes = Fakes()
        self.folder = folder / "a-run"
        self.closed_after: list[str] = []

    @contextmanager
    def lab(self, minutes: int) -> Iterator[tuple[Seams, Evidence]]:
        try:
            yield self.fakes.seams(), self.fakes
        finally:
            self.closed_after = [name for name, _ in self.fakes.calls]

    def play(self, *names: str, quiet: Quiet = None) -> int:
        runs = [(EXPERIMENTS[name], translate(EXPERIMENTS[name], quiet=quiet)) for name in names]
        return run.game_day(runs, self.folder, NAMES.alerts, self.lab)

    def read(self, file: str) -> Any:
        return json.loads((self.folder / file).read_text())

    def verdicts(self) -> dict[str, str]:
        results = self.read("results.json")["experiments"]
        return {result["experiment"]: result["verdict"] for result in results}


@pytest.fixture
def day(tmp_path: Path) -> Day:
    return Day(tmp_path)


def send(*numbers: signal.Signals) -> None:
    for number in numbers:
        os.kill(os.getpid(), number)


def test_two_good_experiments(day: Day, capfd: pytest.CaptureFixture[str]) -> None:
    assert day.play("e03", "e13") == 0
    assert day.verdicts() == {OUTAGE: "pass", GATEWAY: "pass"}
    assert {file.name for file in (day.folder / OUTAGE).iterdir()} == {
        *("alerts.json", "engine.log", "fault.json", "journal.json", "result.json")
    }
    assert day.read(f"{OUTAGE}/journal.json")["status"] == "completed"
    out, err = capfd.readouterr()
    # Not even the engine's warning about its rollbacks.
    assert err == ""
    assert f"PASS     {OUTAGE}: all 11 checks held\n" in out
    # The time since the experiment began, and what a step said.
    assert "\n  12:00    no SLO burned over the last 720 s, and no alert is on\n" in out
    assert "\n  12:00  Drop every packet between worker and payments-sim\n" in out
    assert "\n15 of the 15 alerts never rang: the list is in results.json\n" in out
    assert day.read("results.json")["failures"] == []


def test_each_experiment_breaks_the_lab_and_repairs_it(day: Day) -> None:
    day.play("e03", "e13")
    for name in (OUTAGE, GATEWAY):
        times = day.read(f"{name}/result.json")["timeline"]
        assert times["clean_to"] <= times["broke"] < times["repaired"] <= times["recovered"]
        assert day.read(f"{name}/fault.json")["repaired"][0]["said"].startswith("removed the ")


def test_the_evidence_is_kept_before_the_traffic_ends(day: Day) -> None:
    day.play("e03", "e13")
    kept = [name for name in day.closed_after if name in ("begin", "keep")]
    assert sorted(kept) == ["begin", "begin", "keep", "keep"]
    # With the alerts, which only `keep` can write.
    assert day.read(f"{GATEWAY}/result.json")["timeline"]["alerts"] == []


@pytest.mark.parametrize(
    ("method", "what", "verdict"),
    [
        ("was_clean", "an alert is on", "skipped"),
        ("apply", "no pod matched", "error"),
        ("still_on", "the pod was replaced", "error"),
        ("remove", "the API server doesn't answer", "error"),
    ],
)
def test_the_next_one_starts_whatever_the_last_one_was(
    day: Day, method: str, what: str, verdict: str
) -> None:
    def only_in_the_first() -> None:
        if len(day.fakes.called("begin")) == 1:
            refuse(what)()

    day.fakes.trouble[method] = only_in_the_first
    assert day.play("e03", "e13") == 1
    assert day.verdicts() == {OUTAGE: verdict, GATEWAY: "pass"}


def test_a_failed_check_fails_the_command(day: Day) -> None:
    day.fakes.counts["orders-lost"] = 3
    assert day.play("e03") == 1
    assert day.verdicts() == {OUTAGE: "fail"}


@pytest.mark.parametrize("method", ["begin", "keep"])
def test_missing_evidence_fails_the_command_and_no_verdict(
    day: Day, method: str, capsys: pytest.CaptureFixture[str]
) -> None:
    day.fakes.trouble[method] = refuse("Loki doesn't answer")
    assert day.play("e13") == 1
    assert day.verdicts() == {GATEWAY: "pass"}
    assert capsys.readouterr().err == f"error: {GATEWAY}: Loki doesn't answer\n"
    # Whoever only has the file reads "pass" there, so it has to say that, too.
    assert day.read("results.json")["failures"] == [f"{GATEWAY}: Loki doesn't answer"]


def test_no_failure_in_the_results_says_whose_machine_it_was(
    day: Day, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full() -> None:
        raise OSError(28, "No space left on device", str(day.folder / GATEWAY / "alerts.json"))

    day.fakes.trouble |= {"begin": refuse(f"no {Path.home()}/.kube/config"), "keep": full}
    monkeypatch.setattr(run, "look_for_private", lambda _: refuse("a file names this machine")())
    assert day.play("e13") == 1
    assert day.read("results.json")["failures"] == [
        f"{GATEWAY}: no ~/.kube/config",
        f"{GATEWAY}: [Errno 28] No space left on device: '{GATEWAY}/alerts.json'",
        # Found only once results.json was there.
        "evidence: a file names this machine",
    ]


def test_a_container_that_died_by_itself_is_in_the_last_words(
    day: Day, capsys: pytest.CaptureFixture[str]
) -> None:
    def state(restarts: int) -> object:
        ended = {"terminated": {"reason": "OOMKilled"}} if restarts else {}
        worker = {"restartCount": restarts, "lastState": ended}
        about = {"namespace": "app", "name": "worker-0", "created": "2027-01-15T07:00:00Z"}
        return {"Pod": [about | {"containers": {"worker": worker}}]}

    def keep() -> None:
        text = json.dumps({"start": state(0), "end": state(1)})
        (day.folder / OUTAGE / "cluster-state.json").write_text(text)

    day.fakes.trouble["keep"] = keep
    assert day.play("e03") == 0
    [result] = day.read("results.json")["experiments"]
    flag = "not the experiment's doing: the container worker of worker-0 restarted (OOMKilled)"
    assert (result["verdict"], result["flags"]) == ("pass", [flag])
    # Nobody knew yet when the experiment was over.
    assert capsys.readouterr().out.count(f"Look: {flag}\n") == 1


def test_alerts_that_were_not_kept_are_a_hole_and_not_silence(
    day: Day, capsys: pytest.CaptureFixture[str]
) -> None:
    day.fakes.trouble["keep"] = refuse("the sink doesn't answer")
    day.play("e13")
    assert day.read(f"{GATEWAY}/result.json")["timeline"]["alerts"] is None
    assert "Nobody knows which alerts never rang" in capsys.readouterr().out


def test_a_quick_try_never_looks_like_a_plain_pass(
    day: Day, capsys: pytest.CaptureFixture[str]
) -> None:
    assert day.play("e13", quiet=2) == 0
    flag = "only 2 min of clean traffic before the fault, not 12: a try, and no evidence"
    assert day.read(f"{GATEWAY}/result.json")["flags"] == [flag]
    assert capsys.readouterr().out.count(f"Look: {flag}\n") == 2


@pytest.mark.parametrize("number", SIGNALS)
# Before the engine runs, in the middle of a fault, and in the last step of all.
@pytest.mark.parametrize("during", ["begin", "still_on", "runbook-resolves"])
def test_a_signal_ends_the_day_and_the_lab_is_put_back(
    day: Day, number: signal.Signals, during: str
) -> None:
    day.fakes.trouble[during] = lambda: send(number)
    assert day.play("e03", "e13") == 130
    journal = day.read(f"{OUTAGE}/journal.json")
    assert (journal["status"], journal["stopped_by"]) == ("interrupted", number.name)
    assert [step["output"]["ok"] for step in journal["rollbacks"]] == [True, True]
    assert day.verdicts() == {OUTAGE: "error"}
    # Nobody started another, and what there is was kept.
    assert day.read("results.json")["without_result"] == [GATEWAY]
    assert len(day.fakes.called("keep")) == 1
    assert signal.getsignal(number) == signal.default_int_handler


def test_a_signal_before_the_first_step_breaks_nothing(day: Day) -> None:
    day.fakes.trouble["begin"] = lambda: send(signal.SIGINT)
    day.play("e03")
    assert day.read(f"{OUTAGE}/journal.json")["run"] == []
    assert not day.fakes.called("sweep_and_look")
    assert not day.fakes.called("apply")


def test_a_signal_on_the_way_back_lets_it_end_and_nothing_more_begin(day: Day) -> None:
    def in_the_second_repair() -> None:
        if len(day.fakes.called("remove")) == 2:
            send(*SIGNALS)

    day.fakes.trouble["remove"] = in_the_second_repair
    assert day.play("e03", "e13") == 130
    # The experiment had got to its end, so its verdict counts.
    assert day.verdicts() == {OUTAGE: "pass"}
    assert day.read("results.json")["without_result"] == [GATEWAY]


def test_a_second_ctrl_c_changes_nothing(day: Day) -> None:
    for method in ("still_on", "remove", "is_gone"):
        day.fakes.trouble[method] = lambda: send(signal.SIGINT)
    assert day.play("e03", "e13") == 130
    journal = day.read(f"{OUTAGE}/journal.json")
    assert [step["output"]["ok"] for step in journal["rollbacks"]] == [True, True]
    assert len(day.fakes.called("keep")) == 1


def test_a_closed_terminal_stops_no_repair(day: Day, monkeypatch: pytest.MonkeyPatch) -> None:
    def closed(*_: object, **__: object) -> None:
        raise BrokenPipeError

    monkeypatch.setattr("builtins.print", closed)
    assert day.play("e13") == 0
    assert day.fakes.mended_at is not None


def test_a_paused_terminal_stops_no_repair(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ctrl-S. To whoever prints, it is like a pipe that is full and that nobody reads."""
    monkeypatch.setattr(run, "_SAID_WITHIN", 0.05)
    reads, writes = os.pipe()
    with open(writes, "w") as screen, open(reads, "rb") as person:
        os.set_blocking(writes, False)
        full = os.write(writes, b"." * 1_000_000)
        os.set_blocking(writes, True)
        # Or this test would wait as long as a repair.
        late = threading.Timer(5, os.read, (reads, full))
        late.start()
        run.say("the repair begins", screen)
        run.say("the repair is done", screen)
        assert late.is_alive()
        late.cancel()
        # It goes on, and nothing is lost.
        assert person.read(full) == b"." * full
        run.say("the end", screen)
        assert person.read1() == b"the repair begins\nthe repair is done\nthe end\n"


def test_an_engine_that_crashes_is_an_error(day: Day, monkeypatch: pytest.MonkeyPatch) -> None:
    def crash(*_: object, **__: object) -> None:
        raise RuntimeError("a mistake in the library")

    monkeypatch.setattr(engine, "run_experiment", crash)
    assert day.play("e03", "e13") == 1
    assert day.verdicts() == {OUTAGE: "error", GATEWAY: "error"}


def test_a_lab_that_is_not_as_before_fails_the_command(
    day: Day, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    @contextmanager
    def dirty(minutes: int) -> Iterator[tuple[Seams, Evidence]]:
        yield day.fakes.seams(), day.fakes
        raise LabError("a fault is left. Run 'make sweep'")

    monkeypatch.setattr(day, "lab", dirty)
    assert day.play("e13") == 1
    assert day.verdicts() == {GATEWAY: "pass"}
    assert capsys.readouterr().err == "error: a fault is left. Run 'make sweep'\n"
    assert day.read("results.json")["failures"] == ["a fault is left. Run 'make sweep'"]


def test_only_one_game_day_at_a_time(day: Day) -> None:
    with run._only_one(), pytest.raises(LabError, match="a game day is going on already"):
        day.play("e13")
    assert not day.folder.exists()
    # The lock is gone with whoever held it.
    assert day.play("e13") == 0


def test_no_game_day_writes_over_another(day: Day) -> None:
    day.play("e13")
    with pytest.raises(LabError, match="another LAB_RUN_ID"):
        day.play("e03")
    assert day.verdicts() == {GATEWAY: "pass"}


FOLDERS = {
    "--slos": "reliability/slos",
    "--alerts": "reliability/alerts",
    "--manifests": "app/deploy/base",
    "--repository": ".",
}


def command(day: Day, *arguments: str) -> int:
    """What `make gameday` runs: what wasn't given is there, and empty."""
    folders = [part for flag, path in FOLDERS.items() for part in (flag, str(ROOT / path))]
    evidence = ["--evidence", str(day.folder)]
    return main(["run", str(ROOT / "experiments"), *arguments, *folders, *evidence])


def test_the_command_runs_all_of_them_in_order(day: Day, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(real, "running_lab", lambda *given: day.lab(given[-1]))
    assert command(day, "", "--variant", "", "--quiet", "") == 0
    assert [*day.verdicts()] == [experiment.id for experiment in EXPERIMENTS.values()]


@pytest.mark.parametrize(
    ("arguments", "why"),
    [
        (["e04"], "there is no experiment 'e04'"),
        (["", "--variant", "breaker-off"], "a VARIANT belongs to an experiment"),
        (["e03", "--variant", "braker-off"], "has no variant 'braker-off'"),
        (["e03", "--quiet", "12"], "QUIET must be a whole number from 1 to 11, "),
        (["e03", "--quiet", "2m"], "got '2m'"),
    ],
)
def test_nothing_starts_when_the_question_is_wrong(
    day: Day, arguments: list[str], why: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert command(day, *arguments) == 1
    assert why in capsys.readouterr().err
    assert not day.folder.exists()


def no_lock(day: Day, patch: pytest.MonkeyPatch) -> None:
    patch.setattr(run, "_LOCK", day.folder / "not-there/lock")


def no_folder(day: Day, patch: pytest.MonkeyPatch) -> None:
    day.folder.write_text("a file")


def no_space(day: Day, patch: pytest.MonkeyPatch) -> None:
    def full(*_: object) -> None:
        raise OSError(28, "No space left on device", "run.json")

    patch.setattr("lab_load.ran_on.write", full)


@pytest.mark.parametrize(
    ("happens", "why"),
    [
        (no_lock, "No such file or directory: "),
        (no_folder, "File exists: "),
        (no_space, "No space left on device: 'run.json'"),
    ],
)
def test_a_game_day_that_cannot_write_says_so_and_breaks_nothing(
    day: Day,
    happens: Callable[[Day, pytest.MonkeyPatch], None],
    why: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(real, "running_lab", lambda *given: day.lab(given[-1]))
    happens(day, monkeypatch)
    assert command(day, "e13") == 1
    error = capsys.readouterr().err
    assert error.startswith("error: [Errno ")
    assert why in error
    assert not day.fakes.calls


@pytest.fixture
def swept(day: Day, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """The way that the real lab is put together, around one that isn't there.

    For each sweep: whether anything was still broken when it came.
    """
    sweeps: list[bool] = []

    @contextmanager
    def flowing(*_: object) -> Iterator[Any]:
        yield SimpleNamespace(problems=list)

    monkeypatch.setattr("lab_load.lab.gateway", str)
    monkeypatch.setattr("lab_load.lab.prometheus", str)
    monkeypatch.setattr("lab_load.prometheus.Prometheus.check", lambda _: None)
    monkeypatch.setattr(real, "flowing", flowing)
    monkeypatch.setattr(real, "Seams", lambda **_: day.fakes.seams())
    monkeypatch.setattr(real, "LabEvidence", lambda _: day.fakes)
    monkeypatch.setattr(real, "sweep", lambda within: sweeps.append(day.fakes.is_broken()))
    return sweeps


def test_a_repair_that_fails_and_a_ctrl_c_still_end_with_a_sweep(
    day: Day, swept: list[bool]
) -> None:
    day.fakes.trouble |= {
        "remove": refuse("Chaos Mesh doesn't answer"),
        "still_on": lambda: send(signal.SIGINT),
        # And again, on the way back.
        "is_gone": lambda: send(signal.SIGINT),
    }
    assert command(day, "e03") == 130
    assert day.verdicts() == {OUTAGE: "error"}
    # One before anything was broken, and one with the fault still there.
    assert swept == [False, True]


def test_a_ctrl_c_says_what_is_still_to_be_done(
    day: Day, swept: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both can take minutes, and who sees nothing presses it again, or closes the terminal."""
    lines: list[str] = []
    monkeypatch.setattr("builtins.print", lambda text, **_: lines.append(text))
    monkeypatch.setattr(real, "sweep", lambda within: lines.append("(swept)"))
    waits = f"Keeping the evidence of {GATEWAY}, 5 minutes at most"

    def slow() -> None:
        give_up = time.monotonic() + 5
        while waits not in lines and time.monotonic() < give_up:
            time.sleep(0.01)
        lines.append("(kept)")

    day.fakes.trouble |= {"still_on": lambda: send(signal.SIGINT), "keep": slow}
    assert command(day, "e13") == 130
    sweeps = "Sweeping the lab: whatever is still broken there gets repaired"
    assert lines[lines.index(waits) :][:4] == [waits, "(kept)", sweeps, "(swept)"]


@pytest.mark.parametrize(
    ("failing", "sweeps", "verdicts"),
    [
        # The first one: nothing begins, and it is tried once more.
        ({1}, 2, {}),
        ({1, 2}, 2, {}),
        ({2}, 2, {GATEWAY: "pass"}),
    ],
)
def test_a_sweep_that_fails_says_what_to_do(
    day: Day,
    swept: list[bool],
    failing: set[int],
    sweeps: int,
    verdicts: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fails(within: float) -> None:
        swept.append(True)
        if len(swept) in failing:
            raise LabError(f"the sweep wasn't done within {within} s")

    monkeypatch.setattr(real, "sweep", fails)
    assert command(day, "e13") == 1
    assert (len(swept), day.verdicts()) == (sweeps, verdicts)
    way_out = "the sweep wasn't done within 200 s. The lab may still be broken: run 'make sweep'"
    assert capsys.readouterr().err == f"error: {way_out}\n"
    assert day.read("results.json")["failures"] == [way_out]


def test_the_lab_is_swept_before_it_is_asked_anything_and_whatever_happens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    done: list[str] = []

    def no_gateway() -> str:
        done.append("gateway")
        raise LoadError("the lab doesn't answer")

    monkeypatch.setattr(real, "sweep", lambda within: done.append("sweep"))
    monkeypatch.setattr("lab_load.lab.gateway", no_gateway)
    with (
        pytest.raises(LoadError, match="doesn't answer"),
        real.running_lab(ROOT, ROOT / "reliability/slos", tmp_path, 1),
    ):
        pass
    assert done == ["sweep", "gateway", "sweep"]
