"""What is written down about a run: by when each thing happened, and what nobody knows."""

import json
import math
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from lab_budget import machine
from lab_gameday import results
from lab_gameday.fakes import Fakes, hang, refuse
from lab_gameday.files import load, read_names
from lab_gameday.model import STANDARD_CHECKS, Experiment, Variant
from lab_gameday.translate import Json, translate
from lab_gameday.verdict import Verdict, decide

ROOT = Path(__file__).parents[3]
NAMES = read_names(ROOT / "reliability/slos", ROOT / "reliability/alerts", ROOT / "app/deploy/base")
CRASH, DELAY, PARTITION, OUTAGE = load(ROOT / "experiments", NAMES)
FAST, SLOW = "ProcessOrderFreshnessFastBurn", "ProcessOrderFreshnessSlowBurn"

# The fake lab's clock begins at 08:00:00, and the first break is 12 minutes later.
BROKE = "08:12:00"


def notice(alert: str, reached: str, began: str, over: str | None = None) -> Json:
    """A record of the alert sink, as far as anybody here reads it."""

    def at(clock: str) -> str:
        return f"2027-01-15T{clock}.500Z"

    return {
        "received_at": at(reached),
        "status": "resolved" if over else "firing",
        "starts_at": at(began),
        "ends_at": at(over) if over else None,
        "fingerprint": alert,
        "labels": {"alertname": alert},
        "annotations": {},
    }


RANG = [
    # The end of one that was over before the fault.
    notice("BrowseLatencyFastBurn", "08:12:03", "08:01:00", "08:11:58"),
    # It was on when the fault began, so it isn't the fault's.
    notice("BrowseLatencySlowBurn", "08:12:05", "08:11:59"),
    notice(FAST, "08:13:15", "08:13:10"),
    notice(FAST, "08:16:40", "08:13:10", "08:16:35"),
    # And again: only the first time counts.
    notice(FAST, "08:17:15", "08:17:10"),
]


def written(
    folder: Path,
    experiment: Experiment,
    happens: Callable[[Fakes], object] = lambda fakes: None,
    alerts: list[Json] | None = RANG,
    damage: Callable[[Json], object] = lambda journal: None,
) -> tuple[Json, Json]:
    """Play it, and return what is in result.json and in fault.json."""
    fakes = Fakes()
    happens(fakes)
    journal = fakes.play(translate(experiment))
    damage(journal)
    folder.mkdir(exist_ok=True)
    if alerts is not None:
        (folder / "alerts.json").write_text(json.dumps(alerts))
    results.write(folder, experiment, None, journal, decide(experiment, None, journal))
    result, fault = (
        json.loads((folder / f"{name}.json").read_text()) for name in ("result", "fault")
    )
    return result, fault


def clock(time: str | None) -> str | None:
    return time and time.removeprefix("2027-01-15T").removesuffix(".000Z")


def times(result: Json) -> list[str | None]:
    """From the start of the clean minutes to the recovery."""
    return [clock(time) for name, time in result["timeline"].items() if name != "alerts"]


def nothing(_: Fakes) -> None:
    """The lab does all that the experiment hopes for."""


def a_slow_recovery(fakes: Fakes) -> None:
    fakes.burns["browse-availability"] = 5


def no_recovery(fakes: Fakes) -> None:
    fakes.burns["browse-availability"] = 5
    # The fault is gone, and what it did to the users goes on.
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


CLEAN = ["08:00:00", BROKE]


@pytest.mark.parametrize(
    ("happens", "verdict", "happened", "to_recovery", "browse"),
    [
        (nothing, "pass", [*CLEAN, BROKE, BROKE, *["08:15:00"] * 3], 0, 0),
        # The last bad reading is that of the repair's own moment.
        (a_slow_recovery, "fail", [*CLEAN, BROKE, BROKE, *["08:15:00"] * 2, "08:15:05"], 5, 5),
        (no_recovery, "fail", [*CLEAN, BROKE, BROKE, *["08:15:00"] * 2, None], None, 5),
        # Nobody had it on for 2 minutes, so there is no peak.
        (no_effect, "error", [*CLEAN, BROKE, None, BROKE, BROKE, None], None, None),
        (no_repair, "error", [*CLEAN, BROKE, BROKE, None, None, None], None, None),
        # The way back ran, but there was nothing to repair.
        (no_clean_minutes, "skipped", [None] * 7, None, None),
    ],
)
def test_when_it_happened(
    tmp_path: Path,
    happens: Callable[[Fakes], None],
    verdict: str,
    happened: list[str | None],
    to_recovery: float | None,
    browse: float | None,
) -> None:
    result, _ = written(tmp_path, PARTITION, happens)
    assert (result["verdict"], times(result)) == (verdict, happened), result["reason"]
    assert result["quiet_minutes"] == 12
    assert result["numbers"]["seconds_to_recovery"] == to_recovery
    assert result["numbers"]["peak_burn"]["browse-availability"] == browse


def test_an_aborted_run_was_repaired_on_the_way_back(tmp_path: Path) -> None:
    result, fault = written(tmp_path, PARTITION, an_abort)
    assert result["verdict"] == "fail"
    assert (
        result["timeline"]["repaired"] == fault["repaired"][0]["at"] > result["timeline"]["broke"]
    )
    assert result["timeline"]["recovered"] is None
    # Nobody got to the checks.
    assert result["checks"] == []
    assert set(result["numbers"]["peak_burn"].values()) == {None}


def test_every_kill_is_written_down(tmp_path: Path) -> None:
    _, fault = written(tmp_path, CRASH)
    assert fault["fault"] == {"type": "crash", "service": "api", "every": "30s", "duration": "3m"}
    assert [clock(kill["at"]) for kill in fault["broke"]] == [
        *("08:12:00", "08:12:30", "08:13:00", "08:13:30", "08:14:00", "08:14:30")
    ]
    assert [seen["said"] for seen in fault["took_effect"]] == ["the crash is on"] * 6
    # Once when its time was over, and once at the end, whatever happened.
    assert [step["said"] for step in fault["repaired"]] == [
        "removed the crash",
        "there was nothing to remove",
    ]


def test_a_fault_is_as_its_file_has_it(tmp_path: Path) -> None:
    _, fault = written(tmp_path, DELAY)
    assert fault["fault"]["from"] == "orders-db"
    assert fault["fault"]["latency"] == "150ms"


def test_a_step_that_was_not_run_says_why(tmp_path: Path) -> None:
    _, fault = written(tmp_path, PARTITION, no_clean_minutes)
    [broke] = fault["broke"]
    assert (broke["at"], broke["ok"]) == (None, None)
    assert "not run: " in broke["said"]


def test_when_each_alert_reached_the_sink(tmp_path: Path) -> None:
    result, _ = written(tmp_path, PARTITION)
    rang = [(it["alert"], it["reached"], it["ended"]) for it in result["timeline"]["alerts"]]
    assert rang == [
        ("BrowseLatencySlowBurn", "2027-01-15T08:12:05.500Z", None),
        (FAST, "2027-01-15T08:13:15.500Z", "2027-01-15T08:16:40.500Z"),
        (FAST, "2027-01-15T08:17:15.500Z", None),
    ]
    assert result["numbers"]["seconds_to_alert"] == {FAST: 75.5, SLOW: None}


def test_what_is_not_known_about_the_alerts(tmp_path: Path) -> None:
    result, _ = written(tmp_path, PARTITION, alerts=None)
    assert result["timeline"]["alerts"] is None
    assert result["numbers"]["seconds_to_alert"] is None
    # None rang, and that is known.
    result, _ = written(tmp_path, CRASH, alerts=[])
    assert result["timeline"]["alerts"] == []
    assert result["numbers"]["seconds_to_alert"] == {}
    # Whoever wrote it was stopped.
    (tmp_path / "alerts.json").write_text('[{"received_at"')
    result, _ = written(tmp_path, CRASH, alerts=None)
    assert result["timeline"]["alerts"] is None


def cut_in_the_watch(journal: Json) -> None:
    """What the engine leaves of a Ctrl-C."""
    kinds = [entry["activity"]["kind"] for entry in journal["run"]]
    del journal["run"][kinds.index("watch") + 1 :], journal["run"][-1]["status"]
    journal["run"][-1]["output"] = None
    journal |= {"status": "interrupted", "stopped_by": "SIGINT"}


def cut_in_the_break(journal: Json) -> None:
    cut_in_the_watch(journal)
    del journal["run"][-2:]
    del journal["run"][-1]["status"]
    journal["run"][-1]["output"] = None


def test_a_run_that_was_stopped(tmp_path: Path) -> None:
    result, _ = written(tmp_path, PARTITION, damage=cut_in_the_watch)
    assert (result["verdict"], result["reason"]) == ("error", "stopped by SIGINT")
    # The way back's own repair. This journal is of a run that had repaired it already.
    assert times(result) == [*CLEAN, BROKE, BROKE, "08:16:10", "08:16:10", None]

    result, fault = written(tmp_path, PARTITION, damage=cut_in_the_break)
    assert result["timeline"]["broke"] is None
    [broke] = fault["broke"]
    assert (broke["ok"], broke["said"][:9]) == (None, "not known")


@pytest.mark.parametrize(
    "damage",
    [
        lambda journal: journal.clear(),
        lambda journal: journal.update(run=None, rollbacks="gone"),
        lambda journal: journal.update(run=[None, 1, {}, {"activity": None}]),
        lambda journal: journal["experiment"].update(method=[{"kind": "clean"}]),
        *(
            lambda journal, wrong=wrong: [
                entry["output"].update(wrong) for entry in journal["run"] + journal["rollbacks"]
            ]
            for wrong in (
                {"at": "at noon"},
                {"at": math.nan},
                {"at": 1e300},
                {"at": True},
                {"ok": "yes"},
                {"said": None},
                {"check": {"id": "browse-unaffected"}},
            )
        ),
    ],
)
def test_a_damaged_journal_has_a_result_all_the_same(
    tmp_path: Path, damage: Callable[[Json], object]
) -> None:
    result, _ = written(tmp_path, PARTITION, damage=damage)
    assert result["verdict"] == "error"
    results.Result.model_validate_json((tmp_path / "result.json").read_text())


def test_no_journal_at_all(tmp_path: Path) -> None:
    results.write(tmp_path, PARTITION, None, None, decide(PARTITION, None, None))
    result = json.loads((tmp_path / "result.json").read_text())
    assert result["reason"] == "there is no journal"
    assert result["quiet_minutes"] is None
    assert times(result) == [None] * 7


API, WORKER, GATEWAY = "api-5d-x", "worker-7c-y", "traefik-6b-z"


def state(*more: str, **restarts: int) -> Json:
    """A cluster as evidence.py writes it down: its usual pods, and `more`."""
    pods = {
        API: ("app", "api"),
        WORKER: ("app", "worker"),
        "orders-db-1": ("app", "postgres"),
        GATEWAY: ("gateway", "traefik"),
        "prometheus-0": ("monitoring", "prometheus"),
        **{name: ("app", name.partition("-")[0]) for name in more},
    }
    return {
        "at": 1_800_000_000,
        "Pod": [
            {
                "name": name,
                "namespace": namespace,
                "created": "2027-01-15T07:00:00Z",
                "containers": {
                    container: {
                        "restartCount": restarts.get(container, 0),
                        "lastState": {"terminated": {"reason": "OOMKilled", "exitCode": 137}},
                    }
                },
            }
            for name, (namespace, container) in pods.items()
        ],
    }


def moved(state: Json, name: str) -> Json:
    """The same, with a new pod of that name, as a StatefulSet's is."""
    for pod in state["Pod"]:
        if pod["name"] == name:
            pod["created"] = "2027-01-15T08:13:00Z"
    return state


@pytest.mark.parametrize(
    ("experiment", "variant", "after", "found"),
    [
        (PARTITION, None, state(), None),
        (
            PARTITION,
            None,
            state(worker=1),
            f"the container worker of {WORKER} restarted (OOMKilled)",
        ),
        (PARTITION, None, state("orders-9f-n"), "orders-9f-n is a new pod"),
        (PARTITION, None, moved(state(), GATEWAY), f"{GATEWAY} is a new pod"),
        # The database is no service called orders.
        (CRASH, None, moved(state(), "orders-db-1"), "orders-db-1 is a new pod"),
        # What the experiment does itself, and what it looks with.
        (CRASH, None, state(api=6), None),
        (OUTAGE, None, moved(state(), GATEWAY), None),
        (PARTITION, None, state("gameday-probe"), None),
        (PARTITION, "off", moved(state(), WORKER), None),
        # And no more than that.
        (CRASH, None, state(api=6, worker=1), f"the container worker of {WORKER} restarted "),
        (OUTAGE, None, state(api=1), f"the container api of {API} restarted "),
        (PARTITION, "off", moved(state(), API), f"{API} is a new pod"),
        # Not the app's, and nothing that an experiment is about.
        (PARTITION, None, state(prometheus=1), None),
        # It isn't over yet, or it couldn't be written down.
        (PARTITION, None, None, None),
    ],
)
def test_what_died_and_not_by_the_experiment_has_a_flag(
    tmp_path: Path, experiment: Experiment, variant: str | None, after: Json | None, found: str
) -> None:
    off = {"id": "off", "set": {"worker": {"BREAKER": "off"}}, "expect_failing": ["x"]}
    experiment = experiment.model_copy(update={"variants": [Variant.model_validate(off)]})
    text = json.dumps({"start": state(), "end": after})
    (tmp_path / "cluster-state.json").write_text(text)
    flags = results.write(tmp_path, experiment, variant, None, Verdict("pass", "")).flags
    if found is None:
        assert flags == []
    else:
        [flag] = flags
        assert flag.startswith(f"not the experiment's doing: {found}")


def everything_fails(fakes: Fakes) -> None:
    fakes.burns = dict.fromkeys(fakes.slos(), 5.4321)
    fakes.counts = {"orders-lost": 12345.0, "seconds-until-ready": 123.4}
    fakes.measures = {name: (1.0, 98.7654) for name in fakes.measures}
    fakes.alerts_wrong = {*STANDARD_CHECKS}


ALL = [CRASH, DELAY, PARTITION, OUTAGE]
FACTS = {"minutes": 90, "run": machine.run(), "machine": {"cpus": 6, "cpu_model": None}}


def whole_run(folder: Path, happens: Callable[[Fakes], None], alerts: list[Json]) -> Any:
    (folder / "run.json").write_text(json.dumps(FACTS))
    for experiment in ALL:
        written(folder / experiment.id, experiment, happens, alerts)
    planned = [experiment.id for experiment in ALL]
    found = results.write_all(folder, planned, 1_800_000_000, 1_800_005_400.25, NAMES.alerts, [])
    # Whoever reads it later gets the same.
    file = (folder / "results.json").read_text()
    assert results.Results.model_validate_json(file) == found
    return json.loads(file)


def test_the_results_of_a_run(tmp_path: Path) -> None:
    run = whole_run(tmp_path, nothing, RANG)
    assert run["schema_version"] == 1
    assert (run["run"], run["machine"]) == (FACTS["run"], FACTS["machine"])
    assert (run["started"], run["ended"]) == (
        "2027-01-15T08:00:00.000Z",
        "2027-01-15T09:30:00.250Z",
    )
    assert run["verdicts"] == {
        "pass": 4,
        **dict.fromkeys(["fail", "xfail", "xpass", "skipped", "error"], 0),
    }
    assert [one["experiment"] for one in run["experiments"]] == [one.id for one in ALL]
    assert run["without_result"] == []
    # Two more rang, but had begun before the fault: no experiment has tried those.
    assert run["alerts_never_rung"] == [alert for alert in NAMES.alerts if alert != FAST]


def test_a_run_is_small_enough_to_keep_every_one(tmp_path: Path) -> None:
    # Every alert rings twice in every experiment, and every check fails.
    rings = [
        record
        for began, over in [("08:12:10", "08:16:00"), ("08:17:00", "08:18:00")]
        for alert in NAMES.alerts
        for record in (notice(alert, began, began), notice(alert, over, began, over))
    ]
    run = whole_run(tmp_path, everything_fails, rings)
    assert run["verdicts"]["fail"] == 4
    assert (tmp_path / "results.json").stat().st_size < 50_000


def test_what_a_run_does_not_have(tmp_path: Path) -> None:
    written(tmp_path / CRASH.id, CRASH)
    written(tmp_path / DELAY.id, DELAY, alerts=None)
    written(tmp_path / PARTITION.id, PARTITION)
    (tmp_path / PARTITION.id / "result.json").write_text("{")
    # The outage never began.
    planned = [experiment.id for experiment in ALL]
    found = results.write_all(tmp_path, planned, 1_800_000_000, 1_800_000_001, NAMES.alerts, [])
    assert found.without_result == [PARTITION.id, OUTAGE.id]
    assert found.verdicts["pass"] == len(found.experiments) == 2
    assert (found.run, found.machine) == (None, None)
    # An alert may have rung during the delay, and nobody would know.
    assert found.alerts_never_rung is None
    # Nor when it began, if a result is lost.
    found = results.write_all(tmp_path, [PARTITION.id], 0, 1, NAMES.alerts, [])
    assert found.alerts_never_rung is None
