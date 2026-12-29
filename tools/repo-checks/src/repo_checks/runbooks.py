"""Check that every alert leads to a complete runbook.

Whoever gets an alert may not know the part that broke, and has only what the
alert says. So each one must say how urgent it is and what is wrong, and link
to a dashboard and to its runbook: a page in docs/runbooks, with every section
that somebody needs during an incident. This can tell that a section is there,
not that it helps.

Nothing here uses the network: the runbook is looked for in this repository,
not on GitHub. `make alert-test` opens a published page.
"""

import re
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

RUNBOOKS = "docs/runbooks"
# Where the alerts' links must lead. Always branch main: a page on any other
# branch is gone once that branch is.
_PUBLISHED = f"https://github.com/manshubh/reliability-lab/blob/main/{RUNBOOKS}/"

_SEVERITIES = ("page", "ticket")
_SECTIONS = (
    "What it means",
    "Who is affected",
    "First checks",
    "Mitigation",
    "Escalation",
    "Related experiments",
)

# The folders whose manifests the lab applies.
_MANIFESTS = ("app", "platform", "reliability")

_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_HEADING = re.compile(r"(#+) (.*)")


@dataclass
class _Section:
    level: int
    title: str
    # Whether anything is under the heading, its subsections included.
    filled: bool = False


def runbooks(repository: Path) -> list[Path]:
    """Return every runbook in the repository."""
    return sorted((repository / RUNBOOKS).glob("*.md"))


def alerts(path: Path) -> list[dict[str, Any]]:
    """Return the alerts of a PrometheusRule file. Raise ValueError if it has none."""
    try:
        documents = [d for d in yaml.safe_load_all(path.read_text()) if d]
    except yaml.YAMLError as error:
        raise ValueError(f"isn't valid YAML: {error}") from error
    if any(not isinstance(d, dict) or d.get("kind") != "PrometheusRule" for d in documents):
        raise ValueError("isn't a PrometheusRule, so it loads no alert. Correct its kind")
    found = list(_alerts_in(documents))
    if not found:
        raise ValueError("there is no alert in it. Put its alerts back, or name another file")
    return found


def _alerts_in(node: Any) -> Iterator[dict[str, Any]]:
    # In a PrometheusRule, and among a chart's values too, an alert is a rule in
    # a list called rules. Anywhere else, `alert:` only mentions one.
    if isinstance(node, list):
        for item in node:
            yield from _alerts_in(item)
    elif isinstance(node, dict):
        for key, value in node.items():
            if key == "rules" and isinstance(value, list):
                yield from (r for r in value if isinstance(r, dict) and "alert" in r)
            else:
                yield from _alerts_in(value)


def check(repository: Path, files: list[Path]) -> Iterator[str]:
    """Yield everything wrong with the alerts in files and with the repository's runbooks."""
    pages = runbooks(repository)
    if not pages:
        yield f"{repository / RUNBOOKS}: there is no runbook here. Every alert needs one"
    # Compared with the names as they are listed. macOS also finds a file by
    # its name in the wrong case, and GitHub doesn't.
    urls = {published(page) for page in pages}

    for path in files:
        try:
            rules = alerts(path)
        except ValueError as error:
            yield f"{path}: {error}"
            continue
        for rule in rules:
            for problem in (*incomplete(rule), *wrong_runbook(rule, urls)):
                yield f"{path}: alert {rule['alert']}: {problem}"
    yield from _forgotten(repository, files)

    for page in pages:
        for problem in runbook_problems(page.read_text()):
            yield f"{page}: {problem}"


def published(page: Path) -> str:
    """The address at which a runbook of this repository can be read."""
    return _PUBLISHED + page.name


def incomplete(alert: Mapping[str, Any]) -> Iterator[str]:
    """Yield what an alert doesn't say, although whoever gets it needs it.

    A rule and a delivered alert both have what this reads: labels and annotations.
    """
    severity = (alert.get("labels") or {}).get("severity")
    if severity not in _SEVERITIES:
        yield (
            f"the label severity must be {' or '.join(_SEVERITIES)}, not {severity}. "
            "docs/policies/severity.md says which"
        )
    annotations = alert.get("annotations") or {}
    for name in ("summary", "runbook_url", "dashboard_url"):
        text = str(annotations.get(name) or "").strip()
        if not text:
            yield f"the annotation {name} is missing. Whoever gets the alert needs it"
        elif name == "dashboard_url" and not text.startswith(("http://", "https://")):
            yield f"dashboard_url is {text}. It must be a link, with http:// or https://"


def wrong_runbook(rule: Mapping[str, Any], urls: Collection[str]) -> Iterator[str]:
    """Yield it if a rule's link leads to none of these runbooks, or to another alert's."""
    url = (rule.get("annotations") or {}).get("runbook_url")
    if url and url not in urls:
        yield (
            f"runbook_url is {url}, which leads to no runbook. "
            f"It must be {_PUBLISHED}<name>.md, with <name>.md a file in {RUNBOOKS}"
        )
    # The likeliest slip among alerts that differ in little but their names.
    elif url and not str(rule["alert"]).startswith(Path(url).stem):
        yield (
            f"{Path(url).name} is another alert's runbook. "
            "The name of an alert begins with the name of its runbook"
        )


def _forgotten(repository: Path, files: list[Path]) -> Iterator[str]:
    checked = {path.resolve() for path in files}
    for folder in _MANIFESTS:
        for path in sorted((repository / folder).rglob("*.y*ml")):
            if path.resolve() in checked:
                continue
            if any(_alerts_in(list(yaml.safe_load_all(path.read_text())))):
                yield (
                    f"{path}: has an alert that nobody checks. An alert belongs in a "
                    "PrometheusRule, in a file that test-runbooks in the Makefile names"
                )


def runbook_problems(text: str) -> Iterator[str]:
    """Yield every section that a runbook lacks, or has wrong."""
    sections = _sections(text)
    for title in _SECTIONS:
        found = [section for section in sections if section.title == title]
        if not found:
            yield f"the heading '## {title}' is missing. Add it, with what belongs there"
        elif len(found) > 1:
            yield f"the heading '{title}' is there {len(found)} times. Make them one"
        elif found[0].level != 2:
            yield f"the heading '{title}' has {found[0].level} #. Write it as '## {title}'"
        elif not found[0].filled:
            yield f"nothing is under '## {title}'. If there is nothing to do, say so there"


def _sections(text: str) -> list[_Section]:
    sections: list[_Section] = []
    code = False
    # What is in a comment, the reader of the page doesn't see.
    for line in _COMMENT.sub("", text).splitlines():
        if line.startswith("```"):
            code = not code
        elif not code and (heading := _HEADING.fullmatch(line)):
            sections.append(_Section(len(heading[1]), heading[2]))
        elif line.strip():
            # It is under the last heading, and under each one that that is in.
            level = 7
            for section in reversed(sections):
                if section.level < level:
                    section.filled = True
                    level = section.level
    return sections
