"""A recording has every sample as Prometheus had it, or there is none.

Prometheus and promtool are the real ones: whether they read the file is what
matters. The Makefile puts them on PATH.
"""

import gzip
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from lab_load.lab import LoadError
from lab_load.prometheus import Prometheus
from lab_load.recording import opened, save

SINCE = 1798120780.5
# Prometheus keeps its data in blocks of two hours, and one begins in the middle
# of these, at 1798120800.
TIMES = [1798120781.007, 1798120791.123, 1798120796.124, 1798120801.123, 1798120806.999]
AWKWARD = r"""a "quote", a \, a \n, a comma, {é}""" + "\nand a new line"


def series(name: str, values: list[str], **labels: str) -> dict[str, Any]:
    metric = {"__name__": name, **labels}
    return {"metric": metric, "values": [list(s) for s in zip(TIMES, values, strict=False)]}


KEPT = [
    series("traefik_router_requests_total", ["0", "7", "7", "19", "20"], namespace="gateway"),
    series("cnpg_orders_due_total", ["9000", "9006", "9006"], namespace="app"),
    series("container_label", ["1", "NaN", "+Inf", "-Inf", "0.00001"], namespace="app", l=AWKWARD),
    series("served_total", ["0", "0.1", "0.30000000000000004"], job="k6", condition="zero"),
    series("slo:bad_ratio:rate2m", ["NaN", "0.0005"], slo="browse-latency"),
    # It has the namespace and the name, so it could be saved twice.
    series("ALERTS", ["1", "1"], alertname="Late", namespace="app"),
    series("ALERTS_FOR_STATE", ["1798120791"], alertname="Late"),
    series("node_memory_MemTotal_bytes", ["10229198848"], instance="a:9100"),
    series("node_memory_MemAvailable_bytes", ["7229198848"], instance="a:9100"),
    series("node_cpu_seconds_total", ["12.5"], instance="a:9100", mode="idle"),
    series("kube_node_status_condition", ["1"], node="a", condition="Ready", status="true"),
    # The first is one of the app's too, the others only one of the pods'.
    series("container_cpu_usage_seconds_total", ["1.5", "1.75"], namespace="app", pod="api"),
    series("container_cpu_usage_seconds_total", ["9.5"], namespace="monitoring", pod="loki"),
    series("container_memory_working_set_bytes", ["4096"], namespace="kube-system", pod="etcd"),
]
OTHERS = [
    series("prometheus_build_info", ["1", "1"], namespace="monitoring"),
    series("node_load1", ["1", "1"], instance="a:9100"),
    series("container_threads", ["8"], namespace="monitoring", pod="loki"),
]


def write(file: Path, lines: list[dict[str, Any]]) -> Path:
    with gzip.open(file, "wt", encoding="utf-8") as text:
        text.writelines(f"{json.dumps(line)}\n" for line in lines)
    return file


def read(file: Path) -> dict[str, list[list[object]]]:
    """The samples of each series, and an error if one is there twice."""
    with gzip.open(file, "rt", encoding="utf-8") as text:
        lines = [json.loads(line) for line in text]
    found = {json.dumps(line["metric"], sort_keys=True): line["values"] for line in lines}
    assert len(found) == len(lines)
    return found


@pytest.fixture(scope="module")
def prometheus(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Prometheus]:
    early = {"metric": KEPT[0]["metric"], "values": [[SINCE - 5, "3"], *KEPT[0]["values"]]}
    file = write(tmp_path_factory.mktemp("run") / "a.gz", [early, *KEPT[1:], *OTHERS])
    with opened(file) as running:
        yield running


def test_every_sample_since_then_is_kept_as_it_was(prometheus: Prometheus, tmp_path: Path) -> None:
    file = tmp_path / "metrics.jsonl.gz"
    size = save(prometheus, file, SINCE)
    kept = {json.dumps(line["metric"], sort_keys=True): line["values"] for line in KEPT}
    assert read(file) == kept
    assert size.startswith("14 series, 29 samples, ")
    assert [path.name for path in tmp_path.iterdir()] == [file.name]


def test_only_the_samples_up_to_an_end_are_kept(prometheus: Prometheus, tmp_path: Path) -> None:
    file = tmp_path / "metrics.jsonl.gz"
    save(prometheus, file, SINCE, until=TIMES[2])
    # The one at the end is in, and the two after it are not.
    assert read(file)[json.dumps(KEPT[0]["metric"], sort_keys=True)] == KEPT[0]["values"][:3]
    with opened(file) as again:
        assert (again.first, again.last) == (TIMES[0], TIMES[2])


def test_only_this_machine_can_reach_it(prometheus: Prometheus) -> None:
    assert prometheus.address.startswith("127.0.0.1:")


def test_what_ended_does_not_live_on(prometheus: Prometheus) -> None:
    # Prometheus shows a series that just ends for 5 minutes more, by default.
    alert = 'ALERTS{alertname="Late"}'
    assert prometheus.series(alert, SINCE)
    seen = [prometheus._ask(alert, time=str(TIMES[1] + after)) for after in (0, 14, 16)]
    assert [len(found) for found in seen] == [1, 1, 0]


def test_a_source_without_a_series_is_an_error(tmp_path: Path) -> None:
    without_k6 = [line for line in KEPT if line["metric"].get("job") != "k6"]
    run = tmp_path / "run"
    run.mkdir()
    with (
        opened(write(tmp_path / "a.gz", without_k6)) as prometheus,
        pytest.raises(LoadError, match="nothing about k6"),
    ):
        save(prometheus, run / "metrics.jsonl.gz", SINCE)
    # It had written the first of the sources by then.
    assert list(run.iterdir()) == []


def test_a_name_without_a_sample_is_not_enough(tmp_path: Path) -> None:
    class AfterAnotherRun(Prometheus):
        def names(self, selector: str, since: float) -> list[str]:
            # k6's names are still there, from a run that is long over.
            return ["up"]

        def at(self, query: str, time: float) -> list[dict[str, Any]]:
            return [] if 'job="k6"' in query else [series("up", ["1"], of=query)]

    with pytest.raises(LoadError, match="nothing about k6"):
        save(AfterAnotherRun("127.0.0.1:9090"), tmp_path / "metrics.jsonl.gz", SINCE)
    assert list(tmp_path.iterdir()) == []


def test_a_run_that_is_stopped_leaves_no_half_a_file(tmp_path: Path) -> None:
    class Stopped(Prometheus):
        def names(self, selector: str, since: float) -> list[str]:
            return ["up", "down"]

        def at(self, query: str, time: float) -> list[dict[str, Any]]:
            if "down" in query:
                raise KeyboardInterrupt
            return [series("up", ["1"])]

    with pytest.raises(KeyboardInterrupt):
        save(Stopped("127.0.0.1:9090"), tmp_path / "metrics.jsonl.gz", SINCE)
    assert list(tmp_path.iterdir()) == []


def test_a_folder_that_cannot_be_written_to(prometheus: Prometheus, tmp_path: Path) -> None:
    with pytest.raises(LoadError, match="can't be written"):
        save(prometheus, tmp_path / "gone" / "metrics.jsonl.gz", SINCE)


def test_a_recording_that_was_cut_off_is_refused(tmp_path: Path) -> None:
    file = write(tmp_path / "a.gz", KEPT)
    file.write_bytes(file.read_bytes()[:-20])
    with pytest.raises(LoadError, match="isn't a whole recording"), opened(file):
        pass


@pytest.mark.parametrize("text", ["", "not JSON\n", '{"planned": 1}\n'])
def test_a_file_that_is_no_recording_is_refused(text: str, tmp_path: Path) -> None:
    file = tmp_path / "a.gz"
    file.write_bytes(gzip.compress(text.encode()))
    with pytest.raises(LoadError), opened(file):
        pass


def test_no_recording(tmp_path: Path) -> None:
    with pytest.raises(LoadError, match="No such file"), opened(tmp_path / "a.gz"):
        pass


def test_its_prometheus_is_gone_afterwards(tmp_path: Path) -> None:
    file = write(tmp_path / "a.gz", KEPT)
    ran = []

    def stopped() -> None:
        with opened(file) as prometheus:
            assert prometheus.names('{job="k6"}', SINCE) == ["served_total"]
            ran.append(prometheus)
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        stopped()
    with pytest.raises(LoadError, match="doesn't answer"):
        ran[0].check()


def test_a_promtool_that_gives_up_half_way(
    stand_in: Callable[[str, str], None], tmp_path: Path
) -> None:
    half = '/bin/cat >/dev/null; /bin/mkdir -p "$5/block"; echo "out of memory" >&2; exit 1'
    stand_in("promtool", half)
    file = write(tmp_path / "a.gz", KEPT)
    with pytest.raises(LoadError, match=r"promtool can't use .*: out of memory"), opened(file):
        pass


def test_without_promtool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    file = write(tmp_path / "a.gz", KEPT)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(LoadError, match="promtool"), opened(file):
        pass
