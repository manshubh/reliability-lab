"""The JSON Schemas in schemas/, made from the models in the code.

The experiment files' is for editors: they complete the fields and mark mistakes.
It has the names of the SLOs, the alerts and the services in it, as they are now. It
knows less than `gameday validate`: that a limit can never be broken, for example, no
schema can say.

The other two are for whoever reads a run's plan.json or its results.json, and say what each
number means.
"""

import json
from typing import Any

from lab_gameday.measures import MEASURES
from lab_gameday.model import Experiment, Names
from lab_gameday.plan import Plan
from lab_gameday.results import Results


def files(names: Names) -> dict[str, str]:
    """What is in each of them, by the name of the file."""
    return {
        "experiment.schema.json": _written(_experiment(names)),
        "plan.schema.json": _written(Plan.model_json_schema()),
        "results.schema.json": _written(Results.model_json_schema()),
    }


def _experiment(names: Names) -> dict[str, Any]:
    schema = Experiment.model_json_schema()
    known = schema["$defs"]
    known["SloName"]["enum"] = sorted(names.slos)
    known["AlertName"]["enum"] = sorted(names.alerts)
    known["ServiceName"]["enum"] = sorted(names.services)
    # Not an enum, which has no place for what each one means.
    known["MeasureName"]["oneOf"] = [
        {"const": name, "description": measure.description} for name, measure in MEASURES.items()
    ]
    return schema


def _written(schema: dict[str, Any]) -> str:
    header = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$comment": "Written by `make schemas` from the code in tools/gameday. Never edit it.",
    }
    return json.dumps(header | schema, indent=2) + "\n"
