"""An old version of a rule is noticed, whatever it is that changed.

The answer in fixtures/loaded was given by a real Prometheus, 3.15.0, which ran
the rules next to it, and a second file with a rule that fails and an alert.
"""

import io
import json
from collections.abc import Callable
from pathlib import Path

import pytest

from lab_slos.cli import main

FIXTURES = Path(__file__).parent / "fixtures" / "loaded"
RULES = (FIXTURES / "rules.yaml").read_text()
ANSWER = (FIXTURES / "answer.json").read_text()


type Check = Callable[..., tuple[int, str]]


@pytest.fixture
def check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Check:
    """Run check-loaded, and return its exit code and what it complained about."""

    def run(*options: str, rules: str = RULES, answer: str = ANSWER) -> tuple[int, str]:
        file = tmp_path / "rules.yaml"
        file.write_text(rules)
        monkeypatch.setattr("sys.stdin", io.StringIO(answer))
        return main(["check-loaded", str(file), *options]), capsys.readouterr().err

    return run


def test_rules_that_run_as_they_are_written_pass(check: Check) -> None:
    assert check() == (0, "")


@pytest.mark.parametrize(
    ("old", "new", "part"),
    [
        ("> 0.01", "> 0.02", "expr in Prometheus: orders:bad_ratio>0.01"),
        ("[30s]", "[1m]", "expr in Prometheus"),
        ("severity: page", "severity: ticket", "labels in Prometheus: {'severity': 'page'}"),
        ("Orders fail.", "Orders are lost.", "annotations in Prometheus"),
        ("keep_firing_for: 15s", "keep_firing_for: 30s", "keep_firing_for in Prometheus: 15s"),
        ("alert: OrdersFail", "alert: OrdersLost", "OrdersLost, in group orders: Prometheus has"),
    ],
)
def test_a_changed_rule_is_noticed(check: Check, old: str, new: str, part: str) -> None:
    assert old in RULES
    code, message = check(rules=RULES.replace(old, new))
    assert code == 1
    assert part in message
    assert len(message.splitlines()) == 1


@pytest.mark.parametrize("health", ["err", "unknown"])
def test_a_rule_that_was_not_evaluated_is_noticed(check: Check, health: str) -> None:
    code, message = check(answer=ANSWER.replace('"health": "ok"', f'"health": "{health}"', 1))
    assert code == 1
    assert f"orders:bad_ratio, in group orders: health: {health}" in message


def test_an_old_copy_beside_the_right_one_is_noticed(check: Check) -> None:
    answer = json.loads(ANSWER)
    groups = answer["data"]["groups"]
    old = json.loads(json.dumps(groups[0]).replace("> 0.01", "> 0.001"))
    for both in ([old, *groups], [*groups, old]):
        answer["data"]["groups"] = both
        code, message = check(answer=json.dumps(answer))
        assert code == 1
        assert "OrdersFail, in group orders: Prometheus runs it 2 times" in message


def test_other_rules_only_matter_when_asked(check: Check) -> None:
    code, message = check("--no-other-alerts")
    assert code == 1
    broken, other = message.splitlines()
    assert broken.startswith("others:broken, in group others: health: err found duplicate series")
    assert other == "SomethingElse, in group others: Prometheus runs it, but no file has it"


@pytest.mark.parametrize("answer", ["", "Error from server", '{"status": "error"}'])
def test_no_answer_does_not_pass(check: Check, answer: str) -> None:
    code, message = check(answer=answer)
    assert code == 1
    assert "isn't an answer from Prometheus" in message
