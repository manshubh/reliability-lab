"""What is read of a run, and what is said about the parts that are missing."""

import json
import math
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from lab_gameday.fakes import Fakes, hang, refuse
from lab_gameday.translate import Json
from lab_report.fakes import FAST, SLOW, Bundle, nothing, rang, too_many_calls
from lab_report.run import ReportError, Run, cut_short, lasting, load

ROOT = Path(__file__).parents[3]
SLOS, EXPERIMENTS = ROOT / "reliability/slos", ROOT / "experiments"
OUTAGE, GATEWAY = "e03-dependency-outage", "e13-gateway-outage"


@pytest.fixture(scope="module")
def kept(tmp_path_factory: pytest.TempPathFactory) -> Path:
    bundle = Bundle(tmp_path_factory.mktemp("runs") / "a-run", ROOT)
    # Not in the order of their names.
    bundle.add("e13")
    bundle.add("e03", too_many_calls)
    return bundle.finish()


@pytest.fixture
def folder(kept: Path, tmp_path: Path) -> Path:
    """A copy of the run, to damage."""
    return Path(shutil.copytree(kept, tmp_path / "a-run"))


def read(folder: Path, experiments: Path = EXPERIMENTS) -> Run:
    return load(folder, SLOS, experiments)


def cut_off(file: Path) -> None:
    file.write_bytes(file.read_bytes()[:200])


def of_another_kind(file: Path) -> None:
    file.write_text("[1, null]")


def not_even_text(file: Path) -> None:
    file.write_bytes(b"\xff\x00")


DAMAGES = [Path.unlink, cut_off, of_another_kind, not_even_text]


def test_a_whole_run(folder: Path) -> None:
    run = read(folder)
    gateway, outage = run.shown
    assert (outage.result.verdict, gateway.result.verdict) == ("fail", "pass")
    assert outage.folder == folder / OUTAGE
    assert outage.name == "Dependency outage"
    assert str(outage.hypothesis).startswith("Payments can't be reached for 3 minutes.")
    assert outage.broke == "Drop every packet between worker and payments-sim"
    assert outage.without is None
    assert outage.looked_at["backlog-drains"] == "the number of orders placed and not completed yet"
    assert outage.asked["backlog-drains"]["back_within"] == "3m"
    assert outage.missing == gateway.missing == run.missing == []


def test_what_was_expected_is_what_the_run_kept(folder: Path, tmp_path: Path) -> None:
    """The file may say something else by now, or be gone."""
    [_, outage] = read(folder, tmp_path / "nowhere").shown
    assert outage.name == "Dependency outage"
    assert outage.missing == []


@pytest.mark.parametrize("damage", DAMAGES)
def test_without_its_journal(folder: Path, tmp_path: Path, damage: Callable[[Path], None]) -> None:
    damage(folder / OUTAGE / "journal.json")
    [_, outage] = read(folder).shown
    assert outage.name == "Dependency outage"
    assert str(outage.hypothesis).startswith("Payments can't be reached for 3 minutes.")
    assert (outage.broke, outage.asked, outage.looked_at) == (None, {}, {})
    [said] = outage.missing
    assert said.startswith("journal.json is missing or damaged.")
    assert "the experiment's file as it is now" in said

    [_, outage] = read(folder, tmp_path / "nowhere").shown
    assert (outage.name, outage.hypothesis) == (OUTAGE, None)
    assert "nobody knows what was expected" in outage.missing[0]


@pytest.mark.parametrize("damage", DAMAGES)
def test_without_the_record_of_its_fault(folder: Path, damage: Callable[[Path], None]) -> None:
    damage(folder / OUTAGE / "fault.json")
    [_, outage] = read(folder).shown
    assert outage.fault is None
    assert outage.missing[0].startswith("fault.json is ")


def changed(folder: Path, name: str, change: Callable[[Json], object], *, both: bool) -> Path:
    """Change what is said about an experiment in results.json, and in its result.json or not."""
    everything = json.loads((folder / "results.json").read_text())
    [result] = [each for each in everything["experiments"] if each["experiment"] == name]
    change(result)
    (folder / "results.json").write_text(json.dumps(everything))
    if both:
        (folder / name / "result.json").write_text(json.dumps(result))
    return folder


def a_verdict(word: str, **more: object) -> Callable[[Json], None]:
    return lambda result: result.update({"verdict": word, **more})


def no_answer(result: Json) -> None:
    result["checks"][0]["holds"] = None


def a_moment(name: str, at: str | None) -> Callable[[Json], None]:
    def change(result: Json) -> None:
        result["timeline"][name] = at

    return change


def a_figure(name: str, value: object) -> Callable[[Json], None]:
    def change(result: Json) -> None:
        result["numbers"][name] = value

    return change


def an_alert_over_before_it_came(result: Json) -> None:
    at = {"began": "08:12:10", "reached": "08:12:12", "ended": "08:12:05"}
    alert = {name: f"2026-09-21T{clock}Z" for name, clock in at.items()}
    result["timeline"]["alerts"] = [{"alert": FAST, **alert}]
    result["numbers"]["seconds_to_alert"] = {FAST: 12.0}


def fewer_than_no_clean_minutes(result: Json) -> None:
    result["timeline"] |= {"clean_from": None, "clean_to": None}
    result["quiet_minutes"] = -5


@pytest.mark.parametrize(
    ("name", "change", "said"),
    [
        (OUTAGE, a_verdict("pass"), "is pass, and it has checks that didn't hold: breaker-limits"),
        (GATEWAY, no_answer, "is pass, and it has checks without an answer: recovery"),
        (GATEWAY, a_verdict("pass", checks=[]), "is pass, and it has no checks"),
        (GATEWAY, a_verdict("xfail"), "is xfail, and it has no check that didn't hold"),
        (GATEWAY, a_verdict("skipped"), "is skipped, and something was broken, or checked"),
        (GATEWAY, a_moment("repaired", None), "the repair or the recovery was never seen"),
        (GATEWAY, a_moment("recovered", "2026-09-21T08:12:30Z"), "as before before the repair"),
        (GATEWAY, a_moment("repaired", "2026-09-21T08:11:00Z"), "repaired before it was broken"),
        (GATEWAY, a_moment("seen_gone", "2026-09-22T08:00:00Z"), "happened outside of the run"),
        (GATEWAY, a_moment("clean_to", "2026-09-21T07:00:00Z"), "minutes were over before they"),
        (GATEWAY, a_figure("seconds_to_recovery", 5), "Its key figures don't fit its times"),
        (GATEWAY, a_figure("seconds_to_alert", {FAST: 5}), "Its key figures don't fit its times"),
        (GATEWAY, a_figure("seconds_to_alert", None), "Its key figures don't fit its times"),
        (GATEWAY, a_verdict("pass", quiet_minutes=2), "Its key figures don't fit its times"),
        (GATEWAY, fewer_than_no_clean_minutes, "Its key figures don't fit its times"),
        (GATEWAY, an_alert_over_before_it_came, f"{FAST} was heard of, or was over, before it"),
    ],
)
def test_what_cannot_all_be_true(
    folder: Path, name: str, change: Callable[[Json], object], said: str
) -> None:
    run = read(changed(folder, name, change, both=True))
    [shown] = [shown for shown in run.shown if shown.folder.name == name]
    assert said in " ".join(shown.contradictions)
    [other] = [shown for shown in run.shown if shown.folder.name != name]
    assert other.contradictions == []


def test_a_length_out_of_times_that_cannot_be_true_is_not_told(folder: Path) -> None:
    change = a_moment("repaired", "2026-09-22T08:00:00Z")
    [gateway, outage] = read(changed(folder, GATEWAY, change, both=True)).shown
    assert (lasting(gateway), cut_short(gateway)) == (None, None)
    assert lasting(outage) == 180


def test_two_files_that_tell_two_stories(folder: Path) -> None:
    change = a_verdict("error", reason="nobody knows")
    run = read(changed(folder, OUTAGE, change, both=False))
    [_, outage] = run.shown
    assert outage.contradictions == ["results.json and result.json don't say the same about it."]
    assert run.missing == ["results.json counts other verdicts than those of its experiments."]


def test_the_fault_of_another_experiment(folder: Path) -> None:
    shutil.copy(folder / GATEWAY / "fault.json", folder / OUTAGE)
    assert f"Its fault.json is that of {GATEWAY}." in read(folder).shown[1].contradictions


def test_a_run_whose_end_is_not_its_end(folder: Path) -> None:
    everything = json.loads((folder / "results.json").read_text())
    everything["started"] = "2026-09-25T08:00:00Z"
    (folder / "results.json").write_text(json.dumps(everything))
    [said] = read(folder).missing
    assert said == "In results.json, the run's start and its end can't both be right."


def test_a_run_that_names_nothing(folder: Path) -> None:
    everything = json.loads((folder / "results.json").read_text())
    everything |= {"experiments": [], "verdicts": {}}
    (folder / "results.json").write_text(json.dumps(everything))
    assert read(folder).missing == ["results.json names no experiment."]
    everything["without_result"] = [OUTAGE]
    (folder / "results.json").write_text(json.dumps(everything))
    assert read(folder).missing == []


def a_slow_recovery(fakes: Fakes) -> None:
    fakes.burns["browse-availability"] = 5


def no_recovery(fakes: Fakes) -> None:
    fakes.burns["browse-availability"] = 5
    fakes.trouble["is_gone"] = lambda: setattr(fakes, "mended_at", math.inf)


def an_abort(fakes: Fakes) -> None:
    fakes.burns["browse-availability"] = 60
    fakes.trouble["still_on"] = hang


def no_clean_minutes(fakes: Fakes) -> None:
    fakes.trouble["was_clean"] = refuse("an alert is on")


def no_effect(fakes: Fakes) -> None:
    fakes.trouble["took_effect"] = refuse("the connection still gets answers")


def no_repair(fakes: Fakes) -> None:
    fakes.trouble["remove"] = refuse("the API server doesn't answer")


def no_answers(fakes: Fakes) -> None:
    fakes.trouble["count"] = refuse("the database doesn't answer")


@pytest.mark.parametrize("number", ["e01", "e02", "e03", "e13"])
@pytest.mark.parametrize(
    "happens",
    [
        *(nothing, too_many_calls, a_slow_recovery, no_recovery, an_abort),
        *(no_clean_minutes, no_effect, no_repair, no_answers),
    ],
)
def test_whatever_happens_the_runner_never_contradicts_itself(
    tmp_path: Path, number: str, happens: Callable[[Fakes], None]
) -> None:
    """Or a report would doubt a run in which only the lab went wrong."""
    bundle = Bundle(tmp_path / "a-run", ROOT)
    # One that was on before the fault, one that came with it, and one that never ended.
    alerts = [*rang(SLOW, 700, 730), *rang(FAST, 725, 740), *rang(FAST, 760, None)]
    bundle.add(number, happens, alerts=alerts, quiet=5 if number == "e13" else None)
    bundle.add("e03" if number != "e03" else "e01", alerts=None)
    run = read(bundle.finish())
    assert [shown.contradictions for shown in run.shown] == [[], []]
    assert run.missing == []


HOSTILE = ["../victim", "/victim", ".", "..", "", "e01-a/../../victim", "e01-a\x00", "e" * 5000]
HOSTILE += ["javascript:alert(1)", 'e01-"><b>', "e01-a b", "e01-a\n", "E01-a", "e\u0661\u0661-a"]


@pytest.mark.parametrize("name", HOSTILE)
def test_a_name_that_is_none_is_no_folder_either(folder: Path, name: str) -> None:
    run = read(changed(folder, OUTAGE, lambda result: result.update(experiment=name), both=False))
    assert [shown.folder.name for shown in run.shown] == [GATEWAY]
    [refused] = run.refused
    assert refused.name == name
    assert refused.why == "No experiment can be called that. So nothing was read for it."


def test_nor_is_such_a_variant(folder: Path) -> None:
    change = a_verdict("fail", variant="/../../victim")
    assert read(changed(folder, OUTAGE, change, both=False)).refused[0].why.startswith("No exper")


def test_every_name_that_the_files_can_have_is_fit(folder: Path) -> None:
    longest = a_verdict("fail", experiment="e99-a-2nd-one", variant="breaker-off")
    run = read(changed(folder, OUTAGE, longest, both=False))
    assert run.refused == []
    assert run.shown[1].folder == folder / "e99-a-2nd-one--breaker-off"
    assert run.shown[1].missing[0] == "Its folder is gone, and all of its evidence with it."


def test_the_same_experiment_twice(folder: Path) -> None:
    everything = json.loads((folder / "results.json").read_text())
    everything["experiments"] *= 2
    (folder / "results.json").write_text(json.dumps(everything))
    run = read(folder)
    assert [shown.folder.name for shown in run.shown] == [GATEWAY, OUTAGE]
    assert [refused.name for refused in run.refused] == [GATEWAY, OUTAGE]
    assert run.refused[0].why == "It is there twice. Only the first one is shown."


def test_one_that_cannot_be_read_costs_only_itself(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def breaks(planned: object) -> Json:
        raise RuntimeError("nobody thought of that")

    monkeypatch.setattr("lab_report.run._asked", breaks)
    run = read(folder)
    assert run.shown == []
    assert [refused.why for refused in run.refused] == ["It can't be told: RuntimeError."] * 2
    assert "nobody thought of that" in capsys.readouterr().err


@pytest.mark.parametrize(
    "file",
    [
        *("alerts.json", "cluster-state.json", "k8s-events.json", "engine.log", "result.json"),
        *("logs/api.jsonl.gz", "logs/orders.jsonl.gz", "logs/worker.jsonl.gz"),
        "logs/payments-sim.jsonl.gz",
    ],
)
def test_every_file_that_is_missing_is_named(folder: Path, file: str) -> None:
    (folder / OUTAGE / file).unlink()
    gateway, outage = read(folder).shown
    assert outage.missing == [f"Of its files, there is no {file}."]
    assert gateway.missing == []


def test_an_alert_sink_that_was_not_kept(tmp_path: Path) -> None:
    bundle = Bundle(tmp_path / "a-run", ROOT)
    bundle.add("e13", alerts=None)
    [gateway] = read(bundle.finish()).shown
    assert gateway.missing == [
        "Of its files, there is no alerts.json.",
        "What reached the alert sink wasn't kept. So nobody knows which alerts rang.",
    ]


@pytest.mark.parametrize("title", ["\ud800", 5, None])
def test_a_text_that_is_none_is_damage(folder: Path, title: object) -> None:
    file = folder / OUTAGE / "journal.json"
    journal = json.loads(file.read_text())
    journal["experiment"]["title"] = title
    file.write_text(json.dumps(journal))
    [_, outage] = read(folder).shown
    assert outage.name == "Dependency outage"
    assert outage.missing[0].startswith("journal.json is missing or damaged.")


@pytest.mark.parametrize("damage", DAMAGES)
def test_a_run_that_was_killed(folder: Path, damage: Callable[[Path], None]) -> None:
    """results.json comes last, and each experiment has a result.json of its own."""
    whole = read(folder)
    damage(folder / "results.json")
    (folder / OUTAGE / "result.json").unlink()
    (folder / "snapshot").mkdir()
    run = read(folder)
    assert run.shown == whole.shown[:1]
    assert run.results.run == whole.results.run
    assert run.results.without_result == [OUTAGE]
    assert run.results.verdicts["pass"] == 1
    assert run.results.alerts_never_rung is None
    assert run.missing[0].startswith("results.json is ")
    assert len(run.missing) == 1


@pytest.mark.parametrize("run", [None, [], "x", {"commit": {"sha": "a"}}, {"commit": 1.5}])
def test_a_killed_run_with_facts_that_are_none(folder: Path, run: object) -> None:
    (folder / "results.json").unlink()
    facts = json.loads((folder / "run.json").read_text())
    (folder / "run.json").write_text(json.dumps(facts | {"run": run}))
    read_again = read(folder)
    assert read_again.results.run is None
    assert read_again.results.machine == facts["machine"]
    assert "nobody knows which commit ran" in read_again.missing[1]


def test_a_run_that_was_killed_in_its_first_experiment(folder: Path) -> None:
    for file in ("results.json", f"{GATEWAY}/result.json"):
        (folder / file).unlink()
    shutil.rmtree(folder / OUTAGE)
    run = read(folder)
    assert (run.shown, run.results.without_result) == ([], [GATEWAY])


def test_a_killed_run_in_which_nothing_was_broken(tmp_path: Path) -> None:
    bundle = Bundle(tmp_path / "a-run", ROOT)
    bundle.add("e03", no_clean_minutes)
    run = read(bundle.folder)
    assert [shown.result.verdict for shown in run.shown] == ["skipped"]
    assert (run.whole, run.began, run.ended) == (False, None, None)


def test_without_results_the_order_is_still_that_of_the_run(folder: Path) -> None:
    whole = read(folder)
    (folder / "results.json").unlink()
    (folder / "run.json").unlink()
    run = read(folder)
    assert [shown.folder.name for shown in run.shown] == [GATEWAY, OUTAGE]
    assert run.results.verdicts == {"pass": 1, "fail": 1}
    assert (run.whole, whole.whole) == (False, True)
    assert (run.results.run, run.results.machine) == (None, None)


def test_a_folder_that_has_no_game_day(tmp_path: Path) -> None:
    with pytest.raises(ReportError, match="there is no folder"):
        read(tmp_path / "nowhere")
    (tmp_path / "baseline").mkdir()
    with pytest.raises(ReportError, match=r"results\.json is missing\. Nothing else in"):
        read(tmp_path)


def test_slo_files_that_cannot_be_used(folder: Path, tmp_path: Path) -> None:
    (tmp_path / "slos").mkdir()
    with pytest.raises(ReportError, match="there is no SLO file here"):
        load(folder, tmp_path / "slos", EXPERIMENTS)


def test_results_of_another_version_are_not_guessed_at(folder: Path) -> None:
    results = json.loads((folder / "results.json").read_text())
    (folder / "results.json").write_text(json.dumps(results | {"schema_version": 2}))
    assert "another version of the lab wrote it" in read(folder).missing[0]
