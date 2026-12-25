"""The alert for requests without an answer rings when it should. promtool plays the stories."""

import subprocess
from pathlib import Path

import pytest
import yaml

RULES = Path(__file__).parents[3] / "reliability" / "alerts" / "requests-unanswered.yaml"

# How many times k6 reports in this phase, every 5 s, and how many requests got a
# normal answer, an error and no answer each time. The baseline load sends 200 in 5 s.
type Phase = tuple[int, int, int, int]
CALM: Phase = (60, 200, 0, 0)
# The gateway goes. Open connections are cut, and new requests wait for 20 s.
CUT: list[Phase] = [(1, 0, 0, 30), (3, 0, 0, 5)]
REFUSED: list[Phase] = [(12, 0, 0, 200), (60, 190, 0, 10)]


def away(seconds: int) -> list[Phase]:
    """The gateway is away, 5 minutes into a run. The numbers are those of two real outages.

    What was sent in its last 10 seconds waits, and is answered when the gateway is back.
    """
    return [CALM, *CUT, (seconds // 5 - 2, 0, 0, 200), CALM]


@pytest.mark.parametrize(
    ("phases", "first", "last"),
    [
        pytest.param(away(20), 330, 365, id="the gateway is away for 20 s"),
        pytest.param(away(60), 330, 405, id="the gateway is away for 60 s"),
        pytest.param(away(120), 330, 465, id="the gateway is away for 120 s"),
        pytest.param([CALM, *CUT, (4, 0, 0, 200)], 330, 375, id="k6 is stopped in an outage"),
        pytest.param([CALM, (60, 180, 0, 20)], 390, 635, id="1 in 10 gets no answer"),
        pytest.param([(1, 0, 0, 12), (60, 0, 0, 0)], 5, 40, id="a dozen, no others"),
        pytest.param([(1, 60, 0, 9), (60, 0, 0, 0)], None, None, id="nine, among 60 others"),
        # As many as view-order sends.
        pytest.param([CALM, (60, 190, 0, 10)], None, None, id="1 in 20 gets no answer"),
        pytest.param([CALM, *REFUSED], 315, 395, id="all are refused at once, then 1 in 20"),
        pytest.param([CALM, (60, 0, 200, 0), CALM], None, None, id="api is away: all get a 503"),
        pytest.param([CALM], None, None, id="a healthy run, and its end"),
    ],
)
def test_it_fires_from_the_first_to_the_last(
    tmp_path: Path, phases: list[Phase], first: int | None, last: int | None
) -> None:
    fired = '_over_time(timestamp(ALERTS{alertstate="firing"})[1h:5s])'
    labels = '{alertname="RequestsUnanswered",alertstate="firing",severity="page"}'
    story = {
        "interval": "5s",
        "input_series": series(phases),
        "promql_expr_test": [
            {
                "expr": which + fired,
                "eval_time": "1h",
                "exp_samples": [] if at is None else [{"labels": labels, "value": at}],
            }
            for which, at in (("min", first), ("max", last))
        ],
    }
    # promtool can't read a PrometheusRule, only the groups of rules inside it.
    rules = yaml.safe_load(RULES.read_text())["spec"]
    (tmp_path / "rules.yaml").write_text(yaml.safe_dump(rules))
    tests = {"rule_files": ["rules.yaml"], "evaluation_interval": "5s", "tests": [story]}
    (tmp_path / "tests.yaml").write_text(yaml.safe_dump(tests))
    promtool = subprocess.run(
        ["promtool", "test", "rules", tmp_path / "tests.yaml"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert promtool.returncode == 0, promtool.stdout + promtool.stderr


def series(phases: list[Phase]) -> list[dict[str, str]]:
    """Add the requests up, as k6 does: one count for each set of labels, from 0 on."""
    counts: dict[str, list[int]] = {
        'journey="browse",status="200"': [0],
        'journey="place-order",status="201"': [0],
        'journey="browse",status="503",error_code="1503"': [0],
        # Cut off or refused, and given up after 20 s.
        'journey="browse",status="0",error_code="1000"': [0],
        'journey="place-order",status="0",error_code="1050"': [0],
    }
    for reports, answered, errors, none in phases:
        each = (answered // 2, answered - answered // 2, errors, none // 2, none - none // 2)
        for _ in range(reports):
            for count, more in zip(counts.values(), each, strict=True):
                count.append(count[-1] + more)
    return [
        {
            "series": f'http_reqs_total{{job="k6",{labels}}}',
            # What hasn't occurred yet is reported only as the 0 at the start.
            "values": " ".join(str(n) if n or not i else "_" for i, n in enumerate(count)),
        }
        for labels, count in counts.items()
    ]
