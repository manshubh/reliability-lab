"""The traffic of a game day ends when its block does, however that ends, and not before."""

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from lab_load import traffic
from lab_load.lab import LoadError
from lab_load.prometheus import Prometheus
from lab_load.traffic import Traffic, flowing

SCRIPT = Path("baseline.js")
RECORDED = Path(__file__).parent / "fixtures" / "k6.json"
# k6 catches SIGTERM, writes its summary, and ends with this code.
STOPPED = 105
StandIn = Callable[[str, str], None]
# The shell gets to its trap between two of these. It ends by itself after a while,
# so that a test that fails leaves nothing behind for good.
WORK = "n=0; while [ $n -lt 1000 ]; do n=$((n+1)); /bin/sleep 0.02; done"


class Quiet(Prometheus):
    """No other k6 has sent anything lately, or it stops after so many questions."""

    def __init__(self, others: int = 0) -> None:
        super().__init__("127.0.0.1:9090")
        self.others = others

    def latest(self, query: str) -> list[float]:
        self.others -= 1
        return [1.0] if self.others >= 0 else []


def k6(folder: Path) -> str:
    """A script in the place of k6 that says it is there, and runs until it is stopped."""
    return f"trap 'exit {STOPPED}' TERM\necho $$ >\"{folder}/pid\"\n{WORK}"


def started(folder: Path) -> int:
    """The process id of the stand-in, once it is there."""
    return int(until(lambda: (folder / "pid").exists() and (folder / "pid").read_text()))


def until[T](look: Callable[[], T]) -> T:
    deadline = time.monotonic() + 10
    while not (seen := look()):
        assert time.monotonic() < deadline, "it didn't happen within 10 s"
        time.sleep(0.01)
    return seen


def lives(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_it_runs_for_as_long_as_the_block_and_in_a_group_of_its_own(
    stand_in: StandIn, tmp_path: Path
) -> None:
    stand_in("k6", k6(tmp_path))
    with flowing(SCRIPT, "gateway", Quiet(), {}, 600, tmp_path) as flow:
        pid = started(tmp_path)
        assert flow.trouble() is None
        # A Ctrl-C goes to the whole group of the terminal.
        assert os.getpgid(pid) == pid != os.getpgid(0)
    assert not lives(pid)


def test_an_exception_ends_it(stand_in: StandIn, tmp_path: Path) -> None:
    stand_in("k6", k6(tmp_path))
    with suppress(KeyboardInterrupt), flowing(SCRIPT, "gateway", Quiet(), {}, 600, tmp_path):
        pid = started(tmp_path)
        raise KeyboardInterrupt
    assert not lives(pid)


def test_one_that_does_not_stop_is_killed(
    stand_in: StandIn, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(traffic, "_STOP_SECONDS", 0.1)
    stand_in("k6", f'trap "" TERM\necho $$ >"{tmp_path}/pid"\n{WORK}')
    with flowing(SCRIPT, "gateway", Quiet(), {}, 600, tmp_path) as flow:
        pid = started(tmp_path)
    assert not lives(pid)
    assert flow.problems() == [
        "k6 left no result. It was stopped before its traffic began, or was killed"
    ]


def test_kill_9_leaves_none_behind(stand_in: StandIn, tmp_path: Path) -> None:
    stand_in("k6", k6(tmp_path))
    program = (
        "import sys, time; from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from test_traffic import Quiet, SCRIPT, flowing\n"
        "with flowing(SCRIPT, 'gateway', Quiet(), {}, 600, Path(sys.argv[2])):\n"
        "    print('on', flush=True); time.sleep(60)\n"
    )
    arguments = [sys.executable, "-c", program, str(Path(__file__).parent), str(tmp_path)]
    with subprocess.Popen(arguments, stdout=subprocess.PIPE) as runner:
        assert runner.stdout
        assert runner.stdout.readline() == b"on\n"
        pid = started(tmp_path)
        runner.send_signal(signal.SIGKILL)
    until(lambda: not lives(pid))


def test_the_guard_kills_nobody_elses_process(tmp_path: Path) -> None:
    # The number of a k6 that is long gone can belong to another process by now.
    with subprocess.Popen(["/bin/sleep", "60"]) as other:
        guard = ["/bin/sh", "-c", traffic._GUARD, "guard", str(other.pid), str(tmp_path)]
        subprocess.run(guard, stdin=subprocess.DEVNULL, check=False, timeout=10)
        assert other.poll() is None
        other.kill()


def test_it_waits_until_another_k6_is_gone(
    stand_in: StandIn, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(time, "sleep", lambda seconds: now.append(now[-1] + seconds))
    monkeypatch.setattr(time, "monotonic", lambda: now[-1])
    traffic._wait_until_alone(Quiet(others=9))
    assert now[-1] == 1009
    with pytest.raises(LoadError, match="another k6 sends this lab its traffic"):
        traffic._wait_until_alone(Quiet(others=99))
    assert not (tmp_path / "pid").exists()


def test_one_that_ends_too_early_says_why_and_raises_nothing(
    stand_in: StandIn, tmp_path: Path
) -> None:
    aborted = 'level=error msg="test aborted: status 503"'
    stand_in("k6", f"printf '%s\\n' '{aborted}' >'{tmp_path}/k6.log'\nexit 108")
    said = "k6 has ended, and with it the traffic: test aborted: status 503"
    with flowing(SCRIPT, "gateway", Quiet(), {}, 600, tmp_path) as flow:
        assert until(flow.trouble) == said
    assert flow.problems() == [said]


def over(tmp_path: Path, recorded: dict[str, Any]) -> Traffic:
    """A run that has been stopped, with this summary."""
    (tmp_path / "k6.json").write_text(json.dumps(recorded))
    with subprocess.Popen(["/bin/sleep", "60"]) as process:
        flow = Traffic(process, 600, tmp_path)
        flow.stop()
    return flow


def test_only_what_was_due_until_the_end_had_to_be_sent(tmp_path: Path) -> None:
    recorded = json.loads(RECORDED.read_text())
    # Stopped after a minute, but k6 had planned for 10 hours.
    recorded["planned"] = {name: 600 * n for name, n in recorded["planned"].items()}
    assert over(tmp_path, recorded).problems() == []
    # Asleep for 20 s: those requests were never due for k6, but they are missing.
    recorded["endedAt"] += 20
    problems = over(tmp_path, recorded).problems()
    assert [p.split(":")[0] for p in problems] == ["browse", "place-order", "view-order"]


def test_one_that_was_stopped_before_its_traffic_began_has_no_times(tmp_path: Path) -> None:
    recorded = json.loads(RECORDED.read_text())
    del recorded["startedAt"]
    (problem,) = over(tmp_path, recorded).problems()
    assert problem.startswith("k6 left no result")
