"""The experiment files' JSON Schema, for editors: they complete the fields and mark mistakes.

It comes from the same models that check the files, and has the names of the SLOs,
the alerts and the services in it, as they are now. It knows less than `gameday
validate`: that a limit can never be broken, for example, no schema can say.
"""

import json

from lab_gameday.measures import MEASURES
from lab_gameday.model import Experiment, Names


def render(names: Names) -> str:
    schema = Experiment.model_json_schema()
    known = schema["$defs"]
    known["SloName"]["enum"] = sorted(names.slos)
    known["AlertName"]["enum"] = sorted(names.alerts)
    known["ServiceName"]["enum"] = sorted(names.services)
    # Not an enum, which has no place for what each one means.
    known["MeasureName"]["oneOf"] = [
        {"const": name, "description": measure.description} for name, measure in MEASURES.items()
    ]
    header = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$comment": "Written by `make schemas` from the code in tools/gameday. Never edit it.",
    }
    return json.dumps(header | schema, indent=2) + "\n"
