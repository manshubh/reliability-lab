"""Only a k6 that got to the end has a result, and none is left behind."""

import os
from collections.abc import Callable
from pathlib import Path

import pytest

from lab_load import k6
from lab_load.lab import LoadError

SCRIPT = Path("baseline.js")
StandIn = Callable[[str, str], None]


def run(directory: Path) -> Path:
    return k6.run(SCRIPT, "127.0.0.1:8080", "127.0.0.1:9090", {"browse": 250}, 2, directory)


def test_a_finished_run_leaves_its_summary(stand_in: StandIn, tmp_path: Path) -> None:
    stand_in("k6", f'echo "$@" >"{tmp_path}/arguments"; echo "{{}}" >"{tmp_path}/k6.json"')
    summary = run(tmp_path)
    arguments = (tmp_path / "arguments").read_text()
    assert (
        "--env=GATEWAY=127.0.0.1:8080 --env=MINUTES=2 "
        f'--env=LIMITS_MS={{"browse": 250}} --env=SUMMARY={summary}'
    ) in arguments


def test_the_measurements_go_to_prometheus(stand_in: StandIn, tmp_path: Path) -> None:
    show = 'echo "$@" "$K6_OTEL_HTTP_EXPORTER_ENDPOINT$K6_OTEL_HTTP_EXPORTER_URL_PATH"'
    stand_in("k6", f'{show} >"{tmp_path}/output"; echo "{{}}" >"{tmp_path}/k6.json"')
    run(tmp_path)
    output = (tmp_path / "output").read_text()
    assert "--out=opentelemetry" in output
    assert "127.0.0.1:9090/api/v1/otlp/v1/metrics" in output


def test_a_mac_stays_awake_for_as_long_as_the_tool_runs(stand_in: StandIn, tmp_path: Path) -> None:
    arguments = tmp_path / "caffeinate"
    stand_in("caffeinate", f'echo "$@" >"{arguments}"')
    # Nobody waits for caffeinate, so k6 does here, for 10 s at most.
    wait = f'n=0; until [ -s "{arguments}" ] || [ $n = 1000 ]; do n=$((n+1)); /bin/sleep 0.01; done'
    stand_in("k6", f'{wait}; echo "{{}}" >"{tmp_path}/k6.json"')
    run(tmp_path)
    assert arguments.read_text() == f"-d -i -s -w {os.getpid()}\n"


def test_a_run_that_aborts_is_an_error_that_says_why(stand_in: StandIn, tmp_path: Path) -> None:
    aborted = r'time="16:18" level=error msg="test aborted: status 503, {\"error\":\"no\"}"'
    # A k6 that aborts writes a summary all the same.
    summary = f'echo "{{}}" >"{tmp_path}/k6.json"'
    log = f"printf '%s\\n' '{aborted}' >'{tmp_path}/k6.log'"
    stand_in("k6", f"{summary}\n{log}\nexit 108")
    with pytest.raises(LoadError, match=r'test aborted: status 503, \{"error":"no"\}'):
        run(tmp_path)


def test_a_k6_that_is_killed_is_an_error(stand_in: StandIn, tmp_path: Path) -> None:
    stand_in("k6", "kill -9 $$")
    with pytest.raises(LoadError, match="no result: exit code -9"):
        run(tmp_path)


def test_an_earlier_summary_is_not_a_result(stand_in: StandIn, tmp_path: Path) -> None:
    (tmp_path / "k6.json").write_text("{}")
    stand_in("k6", "exit 0")
    with pytest.raises(LoadError, match="no result: exit code 0"):
        run(tmp_path)


def test_ctrl_c_leaves_no_k6_behind(stand_in: StandIn, tmp_path: Path) -> None:
    # Once it runs, the stand-in sends its parent what Ctrl-C would. Not at once:
    # Popen may not have returned yet, and there would be no process to stop.
    stand_in(
        "k6", f'echo $$ >"{tmp_path}/pid"\n/bin/sleep 0.2\nkill -INT $PPID\nexec /bin/sleep 60'
    )
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path)
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)


def test_no_k6(stand_in: StandIn, tmp_path: Path) -> None:
    with pytest.raises(LoadError, match="make baseline"):
        run(tmp_path)
