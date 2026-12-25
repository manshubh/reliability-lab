"""Kept runs side by side: each row is right, and a run that can't be judged hides no other.

The recordings are made up, and the Prometheus that opens them is a real one.
"""

import gzip
import json
import re
import shutil
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from lab_load.cli import main

SLOS = Path(__file__).parents[3] / "reliability" / "slos"
# Runs of three minutes. Seconds below are counted from their start.
START = 1798120715
CPU = {"user": 0.4, "system": 0.05, "idle": 0.3, "iowait": 0, "steal": 0.25}
PLANNED = {"browse": 5_760, "place-order": 1_080, "view-order": 360}
FACTS = {
    "minutes": 3,
    "machine": {"cpu_model": "AMD EPYC 9V45 96-Core Processor", "cloud": "Azure"},
}

# What was read of a counter, and when.
type Readings = Mapping[float, float]


def line(name: str, readings: Readings, **labels: str) -> str:
    samples = [[START + at, str(value)] for at, value in readings.items()]
    return json.dumps({"metric": {"__name__": name, **labels}, "values": samples}) + "\n"


def recording(failed: int = 0, orders_until: int = 226, gateway_up: int = 1) -> str:
    """The first minute, and two more in which so many visitors who browse get a 503."""
    text = ""
    for journey, sent in PLANNED.items():
        of = {"namespace": "gateway", "pod": "a", "journey": journey}
        bad = failed if journey == "browse" else 0
        for code, first, last in (("200", sent // 3, sent - bad), ("503", 0, bad)):
            answers: Readings = {-3: 0, 62: first, 182: last}
            text += line("traefik_router_requests_total", answers, code=code, **of)
            duration = "traefik_router_request_duration_seconds"
            text += line(f"{duration}_count", answers, code=code, **of)
            for le in ("0.25", "0.5"):
                text += line(f"{duration}_bucket", answers, code=code, le=le, **of)
        served: Readings = {1: 0, 62: sent // 3, 180: sent - bad}
        text += line("served_total", served, job="k6", journey=journey, condition="nonzero")
        text += line("served_total", {1: 0, 180: bad}, job="k6", journey=journey, condition="zero")
    pod = {"namespace": "gateway", "job": "gateway/traefik", "pod": "a"}
    up: Readings = {177: 1, **dict.fromkeys(range(182, 215, 5), gateway_up)}
    text += line("up", up, **pod)
    text += line("slo:bad_ratio:rate2m", dict.fromkeys(range(-13, 225, 5), 0), slo="a")
    due: Readings = {at: 9_000 + 6 * at for at in (-4, 106, 221, orders_until)}
    text += line("cnpg_orders_due_total", due, namespace="app", pod="1")
    text += line("cnpg_orders_late_total", dict.fromkeys(due, 7), namespace="app", pod="1")
    for mode, share in CPU.items():
        spent: Readings = {at: at * share for at in range(0, 181, 5)}
        text += line("node_cpu_seconds_total", spent, instance="a", cpu="0", mode=mode)
    text += line("node_memory_MemAvailable_bytes", dict.fromkeys(spent, 2**33), instance="a")
    if failed:
        text += line(
            "ALERTS", {90: 1, 100: 1}, alertname="BrowseLatencySlowBurn", alertstate="pending"
        )
        text += line("ALERTS", {90: 1}, alertname="BrowseAvailabilitySlowBurn", alertstate="firing")
        text += line("ALERTS", {80: 1}, alertname="BrowseAvailabilityFastBurn", alertstate="firing")
    return text


def keep(folder: Path, text: str) -> Path:
    """What `make baseline` leaves in a run's folder."""
    baseline = folder / "baseline"
    baseline.mkdir(parents=True)
    metrics: dict[str, object] = {}
    for name, sent in PLANNED.items():
        of = f"scenario:{name}"
        metrics |= {
            f"http_reqs{{{of}}}": {"values": {"count": sent}},
            f"http_reqs{{{of},status:0}}": {"values": {"count": 0}},
            f"http_req_failed{{{of}}}": {"values": {"passes": 0}},
            f"http_req_duration{{{of},expected_response:true}}": {
                "values": {"med": 1, "p(99)": 2, "max": 3}
            },
            f"served{{{of}}}": {"values": {"fails": 0}},
            f"in_time{{{of}}}": {"values": {"passes": sent}},
            f"dropped_iterations{{{of}}}": {"values": {"count": 0}},
        }
    times = {"preparedAt": START - 15, "startedAt": START, "endedAt": START + 180}
    (baseline / "k6.json").write_text(json.dumps({"planned": PLANNED, **times, "metrics": metrics}))
    (baseline / "run.json").write_text(json.dumps(FACTS))
    (baseline / "metrics.jsonl.gz").write_bytes(gzip.compress(text.encode()))
    return baseline


def judge(*runs: Path, slos: Path = SLOS) -> int:
    return main(["judge", *(str(run.parent) for run in runs), f"--slos={slos}"])


def row(run: str, *cells: str) -> str:
    return f"| {run} | AMD EPYC 9V45 96-Core Processor (Azure) | 3.0 | {' | '.join(cells)} |"


# Worked out by hand. After the first minute, 3,840 requests to browse are
# enough for a verdict. The 720 orders and the 240 to view aren't.
SHORT = "0.000 (too short to say)"
REST = [SHORT, SHORT, SHORT, SHORT, SHORT]
MACHINE = ["0.45 of 1", "0.25"]


def test_each_run_has_its_row_and_a_broken_promise_is_no_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good, bad = keep(tmp_path / "1", recording()), keep(tmp_path / "2", recording(failed=48))
    # From before there was such a file.
    (good / "run.json").unlink()
    files = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    assert judge(good, bad) == 0
    header, _, first, second, *rest = capsys.readouterr().out.splitlines()
    assert header == (
        "| Run | Processor | Minutes | browse-availability | browse-latency "
        "| place-order-availability | place-order-latency | process-order-freshness "
        "| view-order-availability | view-order-latency | Busy | Stolen | Alerts that rang |"
    )
    assert first == row("1", "0.000", "0.000", *REST, *MACHINE, "none").replace(
        "AMD EPYC 9V45 96-Core Processor (Azure)", "no `run.json`"
    )
    # 48 of 3,840 are 1.25%, and 0.5% may fail. The pending alert never rang.
    rang = "BrowseAvailabilityFastBurn, BrowseAvailabilitySlowBurn"
    assert second == row("2", "**2.5**", "0.000", *REST, *MACHINE, rang)
    assert not [text for text in rest if text.startswith("- **1") or text.startswith("- **2")]
    assert files == {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}


def test_with_another_target_the_same_run_keeps_its_promise(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = keep(tmp_path / "a", recording(failed=16))
    slos = tmp_path / "slos"
    shutil.copytree(SLOS, slos)
    promise = slos / "browse-availability.yaml"
    # 16 of 3,840, when 0.5% may fail, and when 5% may.
    for target, rate in ("99.5", "**0.833**"), ("95", "0.083"):
        promise.write_text(
            re.sub("target_percent: .*", f"target_percent: {target}", promise.read_text())
        )
        assert judge(run, slos=slos) == 0
        assert row("a", rate, "0.000", SHORT).removesuffix(" |") in capsys.readouterr().out


def without_recording(run: Path) -> None:
    (run / "metrics.jsonl.gz").unlink()


def damaged(run: Path) -> None:
    (run / "k6.json").write_text('{"planned": ')


def asleep(run: Path) -> None:
    (run / "run.json").write_text(json.dumps({**FACTS, "minutes": 2}))


def dropped(run: Path) -> None:
    summary = (run / "k6.json").read_text()
    none = '"dropped_iterations{scenario:browse}": {"values": {"count": 0}}'
    assert none in summary
    (run / "k6.json").write_text(summary.replace(none, none.replace("0}", "9}")))


def as_it_is(_: Path) -> None: ...


# Each run's name, what differs in its recording and in its files, what the row
# says of the seven promises, and the reason for the gap.
UNKNOWN = ["-"] * 7
GAPS: list[tuple[str, dict[str, int], Callable[[Path], None], list[str] | None, str]] = [
    ("unkept", {}, without_recording, None, "has no recording (metrics.jsonl.gz)"),
    ("damaged", {}, damaged, None, "k6.json can't be used: JSONDecodeError"),
    ("asleep", {}, asleep, UNKNOWN, "it took 180 s instead of 120"),
    ("dropped", {}, dropped, UNKNOWN, "browse: 9 due but never sent"),
    # It was there, and didn't answer. So it may have more to say.
    (
        "frozen",
        {"gateway_up": 0},
        as_it_is,
        UNKNOWN,
        "couldn't read every pod of the gateway after",
    ),
    # The last orders were never judged. Without them, none was late.
    (
        "no-orders",
        {"orders_until": 224},
        as_it_is,
        ["0.000", "0.000", SHORT, SHORT, "**missing**", SHORT, SHORT],
        "process-order-freshness is missing: Prometheus couldn't read the database's counts",
    ),
]


def test_runs_with_a_gap_are_named_and_hide_no_other(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = []
    for name, made, change, _, _ in GAPS:
        runs.append(keep(tmp_path / name, recording(**made)))
        change(runs[-1])
    assert judge(*runs, keep(tmp_path / "good", recording())) == 1
    said = capsys.readouterr()
    rows, reasons = said.out.splitlines()[2:9], said.out.splitlines()[-len(GAPS) :]
    for (name, _, _, cells, why), shown, reason in zip(GAPS, rows, reasons, strict=False):
        nothing = row(name, *["-"] * 10).replace("3.0", "-")
        assert shown == (row(name, *cells, *MACHINE, "none") if cells else nothing)
        assert reason.startswith(f"- **{name}:** ")
        assert why in reason
    assert rows[-1] == row("good", "0.000", "0.000", *REST, *MACHINE, "none")
    # The table is made to be passed on.
    assert str(tmp_path) not in said.out
    names = ", ".join(name for name, *_ in GAPS)
    assert said.err.endswith(f"error: these runs couldn't be judged, or not in full: {names}\n")


def test_what_else_is_missing_costs_no_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lines = recording().splitlines(keepends=True)
    # The gateway had a pod that went away just before the end. For 15 s more, it
    # looks as if it were there, and hadn't been read.
    gone = {"namespace": "gateway", "job": "gateway/traefik", "pod": "b"}
    runs = {
        "gone-pod": recording() + line("up", {174: 1, 179: 1}, **gone),
        "no-machine": "".join(text for text in lines if '"node_' not in text),
        "half": recording(),
        "a-list": recording(),
    }
    folders = {name: keep(tmp_path / name, text) for name, text in runs.items()}
    (folders["half"] / "run.json").write_text('{"minutes": 3, "mach')
    (folders["a-list"] / "run.json").write_text("[]")
    assert judge(*folders.values()) == 0
    [gone_pod, no_machine, *unreadable] = capsys.readouterr().out.splitlines()[2:6]
    promises = ["0.000", "0.000", *REST]
    assert gone_pod == row("gone-pod", *promises, *MACHINE, "none")
    assert no_machine == row("no-machine", *promises, "-", "-", "none")
    for name, shown in zip(("half", "a-list"), unreadable, strict=True):
        assert shown == row(name, *promises, *MACHINE, "none").replace(
            "AMD EPYC 9V45 96-Core Processor (Azure)", "`run.json` can't be read"
        )


def test_which_alerts_are_this_run_s(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def firing(alert: str, *times: int) -> str:
        return line("ALERTS", dict.fromkeys(times, 1), alertname=alert, alertstate="firing")

    before = firing("A", *range(-13, 60, 5)) + firing("B", -13, -8, -3)
    # It was read just before the traffic began, and not twice in the middle.
    before += firing("C", -8, -3, 2, 17, 22)
    lines = recording().splitlines(keepends=True)
    # Prometheus was replaced: for all that its rules know, nothing rang.
    late = line("slo:bad_ratio:rate2m", dict.fromkeys(range(87, 225, 5), 0), slo="a")
    runs = {
        "old": recording() + before,
        "both": recording() + before + firing("D", 90, 95),
        "anew": recording() + before + firing("A", 90, 95),
        "unseen": "".join(text for text in lines if '"slo:' not in text) + late + firing("E", 90),
    }
    assert judge(*(keep(tmp_path / name, text) for name, text in runs.items())) == 0
    shown = [text.rsplit(" | ", 1)[1] for text in capsys.readouterr().out.splitlines()[2:6]]
    assert shown == [
        "none (from before: A, B, C) |",
        "D (from before: A, B, C) |",
        "A (from before: B, C) |",
        "- |",
    ]


def test_a_limit_that_the_gateway_did_not_count_by_costs_its_own_promise(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    slos = tmp_path / "slos"
    shutil.copytree(SLOS, slos)
    promise = slos / "browse-latency.yaml"
    promise.write_text(promise.read_text().replace("threshold_ms: 250", "threshold_ms: 123"))
    assert judge(keep(tmp_path / "a", recording()), slos=slos) == 1
    said = capsys.readouterr().out
    assert row("a", "0.000", "**missing**", *REST, *MACHINE, "none") in said
    assert said.endswith(
        "\n- **a:** browse-latency is missing: the gateway didn't count browse's answers within "
        "123 ms, the limit in the SLO file.\n"
    )


def test_a_run_of_one_minute_has_no_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = keep(tmp_path / "a", recording())
    summary = json.loads((run / "k6.json").read_text())
    (run / "k6.json").write_text(json.dumps({**summary, "startedAt": START + 120}))
    (run / "run.json").write_text(json.dumps({**FACTS, "minutes": 1}))
    assert judge(run) == 1
    said = capsys.readouterr().out
    assert row("a", *UNKNOWN, *MACHINE, "none").replace("3.0", "1.0") in said
    assert "- **a:** no verdict: the first minute isn't judged, and there was no other" in said


def test_a_folder_that_is_no_run_at_all(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert judge(tmp_path / "typo" / "baseline") == 1
    said = capsys.readouterr().out
    assert f"| typo | no `run.json` | {' | '.join(['-'] * 11)} |" in said
    assert "- **typo:** no verdict: there is no run: it has no k6.json\n" in said
