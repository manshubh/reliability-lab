"""Every slip in an experiment file is refused, with a message that helps to correct it."""

from pathlib import Path

import pytest

from lab_gameday.cli import main
from lab_gameday.files import ExperimentError, load, read_names
from lab_gameday.model import MeasureCheck, Names, Service

GOOD = (Path(__file__).parent / "fixtures" / "e03-outage.yaml").read_text()
NAMES = Names(
    slos={"browse": 99.5, "orders": 99.9},
    alerts=["OrdersLate", "BrowseFails"],
    services={
        "api": Service({"DATABASE_URL": None}, {"orders-db"}),
        "worker": Service({"BREAKER": "on"}, {"orders-db", "payments"}),
        "payments": Service({"LATENCY": "50ms"}),
    },
)
# Parts of the file that the tables below replace.
FAULT = "  type: partition\n  between: [worker, payments]\n  duration: 3m"
ALERTS = "alerts:\n  - {alert: OrdersLate, within: 2m}\n"
CALLS = "payments-calls, below: 10%, of: before, from: 30s"
LOST = "orders-lost, equals: 0"


def problems(folder: Path) -> list[str]:
    with pytest.raises(ExperimentError) as error:
        load(folder, NAMES)
    return str(error.value).splitlines()


def refused(folder: Path, old: str, new: str) -> list[str]:
    """What is said about the good file once it has new for old, without the file's name."""
    assert old in GOOD
    file = folder / "e03-outage.yaml"
    file.write_text(GOOD.replace(old, new, 1))
    found = problems(folder)
    assert all(problem.startswith(f"{file}: ") for problem in found)
    return [problem.removeprefix(f"{file}: ") for problem in found]


def test_a_good_file_loads(tmp_path: Path) -> None:
    file = tmp_path / "e03-outage.yaml"
    file.write_text(GOOD)
    [experiment] = load(tmp_path, NAMES)
    assert load(file, NAMES) == [experiment]

    assert [check.id for check in experiment.checks] == [
        "browse-burn",
        "few-calls",
        "all-done",
        "recovery",
    ]
    calls = experiment.during[1]
    assert isinstance(calls, MeasureCheck)
    assert calls.start == 30
    assert calls.limit is not None
    assert (calls.limit.value, str(calls.limit)) == (0.1, "10%")
    assert experiment.fault.duration == 180
    assert experiment.abort_if[0].lasting == 30


def known_weakness(fields: str) -> str:
    return f"group: app-faults\nknown_weakness: {{{fields}}}"


@pytest.mark.parametrize(
    ("old", "new", "fragments"),
    [
        # Fields
        ("name: Outage\n", "", ["name is missing: a title of a few words"]),
        ("name: Outage", "name:", ["name: Input should be a valid string. It is None"]),
        (
            "burn_below: 1}",
            "burn_bellow: 1}",
            [
                "during[browse-burn].burn_below is missing: the limit for its highest burn rate",
                "field during[browse-burn].burn_bellow. Known are id, slo, burn_below",
            ],
        ),
        (
            "within: 90s",
            "withn: 90s",
            ["after[recovery].recovered.within is missing", "recovered.withn. Known are within"],
        ),
        ("burn_below: 1}", "burn_below: 0}", ["burn_below: Input should be greater than 0. It is"]),
        ("burn_below: 1}", "burn_below: .inf}", ["Input should be a finite number. It is inf"]),
        ("burn_above: 10", "burn_above: .nan", ["Input should be a finite number. It is nan"]),
        (ALERTS, "", ["alerts is missing: the alerts that must ring, or [] if none may"]),
        ("group: app-faults", "group: app", ["'app-faults' or 'platform'. It is 'app'"]),
        # Names of their own
        ("id: few-calls", "id: Few calls", ["during[Few calls].id: String should match pattern"]),
        ("{id: few-calls, ", "{", ["during[no. 2].id is missing"]),
        ("id: e03-outage", "id: E3", ["id: String should match pattern"]),
        ("id: e03-outage", "id: e04-outage", ["The file and the experiment must have one name"]),
        # Names of what is elsewhere
        (
            "slo: browse, burn_below",
            "slo: brwose, burn_below",
            ["during[browse-burn].slo must be an SLO, one of browse, orders, not 'brwose'"],
        ),
        ("slo: browse, burn_above", "slo: brwose, burn_above", ["abort_if[brwose].slo must be an"]),
        ("OrdersLate", "OrderLate", ["an alert, one of BrowseFails, OrdersLate, not 'OrderLate'"]),
        ("payments-calls", "payment-calls", ["seconds-until-ready, not 'payment-calls'"]),
        (
            "[worker, payments]",
            "[worker, payment]",
            ["fault.between[no. 2] must be a service, one"],
        ),
        # Times and limits
        ("within: 90s", "within: 90", ["must be a time above 0, such as 150ms, 30s or 3m, not 90"]),
        ("below: 10%", "below: ten", ["a percentage or a time, such as 4, 10% or 30s, not 'ten'"]),
        ("below: 10%", "below: .inf", ["during[few-calls].below must be a number, a percentage"]),
        ("below: 10%", "below: .nan", ["during[few-calls].below must be a number, a percentage"]),
        ("below: 10%", f"below: {'9' * 400}%", ["during[few-calls].below must be a number, a per"]),
        ("within: 90s", f"within: {'9' * 400}s", ["must be a time above 0"]),
        # Kinds of faults and of checks
        ("partition", "cut", ["fault.type must be crash, delay, partition or outage, not cut"]),
        ("  type: partition\n", "", ["delay, partition or outage, not missing"]),
        (FAULT, "  crash", ["fault: Input should be a valid dictionary"]),
        (
            FAULT,
            "  {type: crash, service: api, evry: 30s, duration: 3m}",
            ["fault.every is missing", "fault.evry. Known are type, service, every, duration"],
        ),
        ("slo: browse, burn_below: 1", "burn_below: 1", ["It needs slo or measure"]),
        ("measure: orders-lost, ", "", ["It needs measure or recovered"]),
        ("- {id: all-done, measure: orders-lost, equals: 0}", "- lost", ["after[no. 1] doesn't"]),
        (
            "slo: browse, burn_below: 1",
            "recovered: {within: 90s}",
            ["during[browse-burn] is a recovery check, which can't be under during"],
        ),
        ("below: 10%", "below: 10%, at_most: 3", ["and back_within, and has below and at_most"]),
        ("below: 10%, of: before, ", "", ["needs one of below, at_most, equals and back_within"]),
        # Variants and known weaknesses
        ('"off"', "off", ["set.worker.BREAKER must be text, not False. Put it in quotes"]),
        ("worker: {", "wroker: {", ["variants[breaker-off].set.wroker must be a service"]),
        ("[few-calls]", "[]", ["variants[breaker-off].expect_failing: List should have at least"]),
        (
            "group: app-faults",
            known_weakness("issue: https://example.com/1"),
            ["known_weakness.expect_failing is missing"],
        ),
        (
            "group: app-faults",
            known_weakness("expect_failing: [few-calls]"),
            ["known_weakness.issue is missing"],
        ),
        # YAML
        ("name: Outage", "name: Outage\nname: Cut", ["name is there twice, in line 2 and line 3"]),
        ("name: Outage", "name: Outage\non: 3", ["a field can't be called True"]),
        (GOOD, "", ["has no fields. It needs id, name, summary, group, fault, alerts"]),
    ],
)
def test_a_slip_is_refused(tmp_path: Path, old: str, new: str, fragments: list[str]) -> None:
    for problem, fragment in zip(refused(tmp_path, old, new), fragments, strict=True):
        assert fragment in problem


@pytest.mark.parametrize(
    ("old", "new", "fragment"),
    [
        # Limits that nothing reaches, or everything
        ("burn_below: 1}", "burn_below: 200}", "browse can't burn faster than 200"),
        ("burn_above: 10", "burn_above: 500", "browse can't burn faster than 200"),
        ("slo: browse, burn_below: 1", "slo: orders, burn_below: 1000", "burn faster than 1000"),
        (CALLS, "db-connections-in-use, at_most: 8", "db-connections-in-use is never more"),
        (CALLS, "db-pool-in-use, below: 900%", "db-pool-in-use is never more"),
        ("below: 10%", "below: 0%", "nothing is ever less than 0"),
        (CALLS, "orders-pending, below: 0", "nothing is ever less than 0"),
        # Times that don't fit
        (FAULT, FAULT.replace("3m", "119s"), "Make the fault last 2m or longer"),
        ("for: 30s", "for: 45s", "Prometheus records no burn rate over that time. Take 30s or 2m"),
        ("within: 90s", "within: 301s", "no run waits for longer than 5m after the repair"),
        (LOST, "orders-pending, back_within: 6m", "no run waits for longer than 5m"),
        # The rate of the calls looks 30 s back.
        ("from: 30s", "from: 150s", "the first reading would come 3m after the fault's start"),
        # Limits of the wrong kind
        ("below: 10%, of: before", "below: 10%", "a number, such as 0.5, or add of: before"),
        ("below: 10%, of: before", "below: 3, of: before", "it must be a percentage, such as 10%"),
        (CALLS, "db-pool-in-use, below: 0.9", "it must be a percentage, such as 90%"),
        (CALLS, "seconds-until-ready, below: 30", "it must be a time, such as 30s"),
        ("equals: 0", "equals: 1%", "it must be a number, such as 4"),
        ("equals: 0", "back_within: 3m", "orders-lost, which is counted only once"),
        (LOST, "orders-pending, equals: 0", "equals is for what is counted once"),
        ("equals: 0", "below: 1", "below, at_most and from belong under during"),
        # Faults that nobody notices
        ("[worker, payments]", "[worker, api]", "worker and api never talk"),
        (
            FAULT,
            "  {type: delay, from: orders-db, to: [api, payments], latency: 1s, jitter: 30ms, "
            "duration: 3m}",
            "payments never asks orders-db",
        ),
        (
            FAULT,
            "  {type: crash, service: api, every: 4m, duration: 3m}",
            "the kills go on for only 3m",
        ),
        # Beyond the app
        (FAULT, "  {type: outage, of: gateway, duration: 3m}", "needs touches_platform: true"),
        ("group: app-faults", "group: app-faults\ntouches_platform: true", "No other does"),
        # Names
        ("id: recovery", "id: browse-burn", "browse-burn is there more than once"),
        (ALERTS, ALERTS + "  - {alert: OrdersLate, within: 3m}\n", "more than once among the al"),
        ("id: recovery", "id: alerts-fired", "alerts-fired is there more than once"),
        # What is to fail, and can't
        ("BREAKER", "BRAEKER", "worker has no variable BRAEKER"),
        ('"off"', '"on"', "BREAKER of worker is 'on' already"),
        ("[few-calls]", "[few-call]", "variants[breaker-off]: expect_failing must be a check"),
        (
            "group: app-faults",
            known_weakness("issue: https://example.com/1, expect_failing: [few-call]"),
            "known_weakness: expect_failing must be a check, one of alerts-complete",
        ),
    ],
)
def test_an_experiment_that_proves_nothing_is_refused(
    tmp_path: Path, old: str, new: str, fragment: str
) -> None:
    [problem] = refused(tmp_path, old, new)
    assert fragment in problem


def test_an_abort_must_come_while_the_fault_is_on(tmp_path: Path) -> None:
    short = GOOD.replace("for: 30s", "for: 2m").replace("duration: 3m", "duration: 2m")
    (tmp_path / "e03-outage.yaml").write_text(short)
    [problem] = problems(tmp_path)
    assert "The fault lasts 2m, so nothing would be stopped" in problem


def test_an_experiment_without_a_check_is_refused(tmp_path: Path) -> None:
    unchecked = GOOD[: GOOD.index("during:")] + "alerts: []\n"
    (tmp_path / "e03-outage.yaml").write_text(unchecked)
    [problem] = problems(tmp_path)
    assert problem.endswith("nothing is checked. Say what must hold, under during or after")


def test_all_mistakes_of_all_files_are_reported_at_once(tmp_path: Path) -> None:
    (tmp_path / "e03-outage.yaml").write_text(
        GOOD.replace("slo: browse", "slo: brwose").replace("name: Outage", "nam: Outage")
    )
    (tmp_path / "e04-crash.yaml").write_text("id: [e04\n")
    (tmp_path / "e05-notes.yml").write_text(GOOD)
    (tmp_path / ".DS_Store").write_bytes(b"\0")
    text = "\n".join(problems(tmp_path))
    for message in (
        "e03-outage.yaml: name is missing",
        "e03-outage.yaml: unknown field nam",
        "e03-outage.yaml: during[browse-burn].slo must be an SLO",
        "e03-outage.yaml: abort_if[brwose].slo must be an SLO",
        "e04-crash.yaml: isn't valid YAML",
        "e05-notes.yml: only .yaml files belong here",
    ):
        assert message in text
    assert ".DS_Store" not in text


def test_two_experiments_cannot_share_a_number(tmp_path: Path) -> None:
    (tmp_path / "e03-outage.yaml").write_text(GOOD)
    (tmp_path / "e03-again.yaml").write_text(GOOD.replace("id: e03-outage", "id: e03-again"))
    assert problems(tmp_path) == [
        f"{tmp_path}/e03-outage.yaml: e03-again has the number e03 already. Take another one"
    ]


def test_an_empty_folder_is_refused(tmp_path: Path) -> None:
    assert problems(tmp_path) == [f"{tmp_path}: there is no experiment here"]


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    """The folders that define the names, with little in them."""
    for name, text in {
        "slos/browse.yaml": "name: browse\njourney: browse\npromise: It works.\n"
        "indicator: {type: availability}\ntarget_percent: 99.5\n",
        "alerts/slos.yaml": "kind: PrometheusRule\nspec:\n  groups:\n"
        "    - {name: browse, rules: [{record: r, expr: '1'}, {alert: BrowseFails, expr: '1'}]}\n",
        "manifests/api.yaml": "kind: Service\nmetadata: {name: api}\n---\n"
        "kind: Deployment\nmetadata: {name: api}\nspec: {template: {spec: {containers: [{env: [\n"
        "  {name: ORDERS_URL, value: 'http://orders:8080'},\n"
        "  {name: DATABASE_URL, valueFrom: {secretKeyRef: {name: orders-db-app, key: uri}}},\n"
        "]}]}}}\n",
    }.items():
        (tmp_path / name).parent.mkdir()
        (tmp_path / name).write_text(text)
    return tmp_path


def test_the_names_come_from_the_folders_that_define_them(repository: Path) -> None:
    names = read_names(repository / "slos", repository / "alerts", repository / "manifests")
    assert names == Names(
        slos={"browse": 99.5},
        alerts=["BrowseFails"],
        services={
            "api": Service(
                {"ORDERS_URL": "http://orders:8080", "DATABASE_URL": None}, {"orders", "orders-db"}
            )
        },
    )


@pytest.mark.parametrize(
    ("file", "message"),
    [
        ("slos/browse.yaml", "slos/browse.yaml: has no fields"),
        ("alerts/slos.yaml", "alerts/slos.yaml: there is no alert in it"),
    ],
)
def test_names_that_cannot_be_read_are_reported(
    repository: Path, capsys: pytest.CaptureFixture[str], file: str, message: str
) -> None:
    (repository / file).write_text("")
    (repository / "experiments").mkdir()
    assert validate(repository) == 1
    assert message in capsys.readouterr().err


def validate(repository: Path) -> int:
    folders = [f"--{name}={repository / name}" for name in ("slos", "alerts", "manifests")]
    return main(["validate", str(repository / "experiments"), *folders])


def test_the_command_says_how_many_it_checked(
    repository: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repository / "experiments").mkdir()
    file = repository / "experiments" / "e01-crash.yaml"
    file.write_text(
        "id: e01-crash\nname: Crash\nsummary: One of two.\ngroup: app-faults\n"
        "fault: {type: crash, service: api, every: 30s, duration: 3m}\n"
        "during: [{id: browse-burn, slo: browse, burn_below: 6}]\nalerts: []\n"
    )
    assert validate(repository) == 0
    assert "1 complete file" in capsys.readouterr().out

    file.write_text(file.read_text().replace("browse,", "brwose,"))
    assert validate(repository) == 1
    assert "one of browse, not 'brwose'" in capsys.readouterr().err
