"""Keep what Prometheus measured during a run, and open it again.

Prometheus's data goes with its pod, and next month somebody will have a
question that nobody has today. So every sample is kept, not only the ones that
the page was made of. The file has a line of JSON for each series, just as
Prometheus gave it, and is compressed with gzip: any language can read it.
"""

import gzip
import json
import re
import subprocess
import time
import zlib
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, TextIO

from lab_load.lab import LoadError
from lab_load.prometheus import PATIENCE_SECONDS, Prometheus

FILE = "metrics.jsonl.gz"

# Not a list of the metrics that seem useful: one that is missing can't be
# added later.
SOURCES = {
    "the app and the gateway": 'namespace=~"app|gateway"',
    "k6": 'job="k6"',
    "the SLOs' rules": '__name__=~"slo:.+|ALERTS|ALERTS_FOR_STATE"',
    # Was the lab slow, or the machine under it?
    "the nodes": '__name__=~"node_cpu_seconds_total|node_memory_MemAvailable_bytes|'
    'node_memory_MemTotal_bytes|kube_node_status_condition"',
    # And who used it? Kubernetes and the monitoring run on the same machine. A
    # pod is in there more than once: add up only what has container!="".
    "the pods": '__name__=~"container_cpu_usage_seconds_total|container_memory_working_set_bytes"',
}

# When a series ends, such as an alert's, Prometheus stores a mark in it, and
# doesn't give that away. Without the mark, it goes on showing the last value,
# usually for 5 minutes. Everything in the lab is read every 5 s, so it needn't
# look back further than over two readings that failed.
AFTERLIFE_SECONDS = 15


def save(prometheus: Prometheus, file: Path, since: float) -> str:
    """Write every sample since then into file, or no file at all. Return how much it was."""
    unfinished = file.with_name(f"{file.name}.unfinished")
    try:
        with gzip.open(unfinished, "wt", encoding="utf-8") as lines:
            size = _write(prometheus, lines, since)
        unfinished.rename(file)
    except OSError as error:
        raise LoadError(f"The recording can't be written: {error}.") from None
    finally:
        unfinished.unlink(missing_ok=True)
    return f"{size}, {file.stat().st_size / 1e6:.1f} MB"


def _write(prometheus: Prometheus, lines: TextIO, since: float) -> str:
    written: set[str] = set()
    samples = 0
    for source, matcher in SOURCES.items():
        before = len(written)
        # One name at a time: a run of 30 minutes has some two million samples.
        for name in prometheus.names(f"{{{matcher}}}", since):
            for series in prometheus.series(f"{{__name__={json.dumps(name)},{matcher}}}", since):
                # An alert about the app, say, belongs to two of the sources.
                labels = json.dumps(series["metric"], sort_keys=True)
                if labels not in written:
                    written.add(labels)
                    samples += len(series["values"])
                    lines.write(json.dumps(series) + "\n")
        # The names don't tell: Prometheus also has those of earlier runs.
        if len(written) == before:
            raise LoadError(f"Prometheus has nothing about {source}.")
    return f"{len(written):,} series, {samples:,} samples"


class Recorded(Prometheus):
    """The Prometheus of a recording. Its time stands still, but for whoever waits."""

    _now = 0.0

    def latest(self, query: str) -> list[float]:
        return [float(series["value"][1]) for series in self.at(query, self._now)]

    def wait_until(self, read: Callable[[], bool], problem: str, due: float) -> None:
        """Go through the seconds in which the run itself would have asked."""
        for after in range(PATIENCE_SECONDS + 1):
            self._now = due + after
            if read():
                return
        raise LoadError(problem)


@contextmanager
def opened(file: Path) -> Iterator[Prometheus]:
    """Run a Prometheus that has this recording, and nothing else, on a free port."""
    with TemporaryDirectory(prefix="recording-") as name:
        folder = Path(name)
        _to_blocks(file, folder / "data", folder / "promtool.log")
        # It scrapes nothing and has no rules, but it wants the file.
        (folder / "prometheus.yml").touch()
        command = [
            "prometheus",
            f"--config.file={folder / 'prometheus.yml'}",
            f"--storage.tsdb.path={folder / 'data'}",
            # Nobody but this machine's users, and whichever port is free.
            "--web.listen-address=127.0.0.1:0",
            f"--query.lookback-delta={AFTERLIFE_SECONDS}s",
        ]
        log = folder / "prometheus.log"
        with log.open("w") as output:
            process = subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT)
        try:
            yield Recorded(_address(process, log))
        finally:
            process.kill()
            process.wait()


def _to_blocks(file: Path, data: Path, log: Path) -> None:
    """Have promtool make Prometheus's own files of a recording."""
    command = ["promtool", "tsdb", "create-blocks-from", "openmetrics", "/dev/stdin", str(data)]
    try:
        with (
            log.open("w") as output,
            gzip.open(file, "rt", encoding="utf-8") as lines,
            subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=output,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
            ) as promtool,
        ):
            assert promtool.stdin is not None
            # If promtool gives up early, its exit code and its log say so.
            with suppress(BrokenPipeError):
                for line in lines:
                    promtool.stdin.writelines(_openmetrics(json.loads(line)))
                # Without this line, promtool takes nothing: half a file is refused.
                promtool.stdin.write("# EOF\n")
                promtool.stdin.close()
    except (OSError, EOFError, zlib.error, ValueError, KeyError) as error:
        raise LoadError(f"{file} isn't a whole recording: {error}") from None
    if promtool.returncode != 0 or not any(data.iterdir()):
        said = log.read_text().strip()
        raise LoadError(f"promtool can't use {file}: {said or 'it has no samples'}")


def _openmetrics(series: Mapping[str, Any]) -> Iterator[str]:
    """Write a series in the text format that promtool reads, a line for each sample."""
    labels = dict(series["metric"])
    name = labels.pop("__name__")
    listed = ",".join(f'{label}="{_escaped(value)}"' for label, value in labels.items())
    for at, value in series["values"]:
        yield f"{name}{{{listed}}} {value} {at}\n"


def _escaped(value: str) -> str:
    return value.replace("\\", r"\\").replace("\n", r"\n").replace('"', r"\"")


def _address(process: subprocess.Popen[bytes], log: Path) -> str:
    """Where it listens, which only its log says, once it is ready to answer."""
    deadline = time.monotonic() + PATIENCE_SECONDS
    while process.poll() is None and time.monotonic() < deadline:
        said = log.read_text()
        address = re.search(r'msg="Listening on".* address=(\S+)', said)
        if address and "Server is ready" in said:
            return address[1]
        time.sleep(0.1)
    raise LoadError(f"Prometheus doesn't start: {log.read_text()[-500:]}")
