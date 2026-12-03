"""R4: checks that the policy's Django variants name exactly the rows the workflow's Django matrix builds."""

import re
from collections.abc import Iterable
from dataclasses import dataclass

from postmono_posthog.workflow import DiscoveryError, WorkflowText

SEGMENT = re.compile(r'^\s*segment: "([A-Za-z]+)",?\s*$')
FLAG = re.compile(r'^\s*"?([a-z-]+)"?: (true|false),?\s*$')


@dataclass(frozen=True)
class DjangoRow:
    segment: str
    person_on_events: bool
    compat: bool


# Each variant is one combination of a segment and the flags that pick a leg.
VARIANT_ROWS = {
    DjangoRow(segment="Core", person_on_events=False, compat=False): "core",
    DjangoRow(segment="Core", person_on_events=True, compat=False): "poe",
    DjangoRow(segment="Core", person_on_events=False, compat=True): "compat",
    DjangoRow(segment="Temporal", person_on_events=False, compat=False): "temporal",
}
VARIANT_FLAGS = ("person-on-events", "compat")
# Flags that double rows of every variant or add the events_json leg. They pick no variant.
ORTHOGONAL_FLAGS = ("new-events-schema", "json-targets")


class DjangoMatrixCheck:
    """Reads every row object in the job's jq programs: the lines around a `segment:` line, back to the line that opens
    the object and on to the line that closes it."""

    def __init__(self, workflow: WorkflowText, job: str) -> None:
        self.workflow = workflow
        self.job = job

    def check(self, variants: list[str]) -> None:
        built = {VARIANT_ROWS.get(row) or self._unknown(row) for row in self._rows()}
        missing = sorted(set(variants) - built)
        extra = sorted(built - set(variants))
        if missing or extra:
            raise DiscoveryError(
                f"the Django variants {variants} do not match the {self.job} rows: "
                f"no row for {missing or 'none'}, no variant for {extra or 'none'}"
            )

    def _unknown(self, row: DjangoRow) -> str:
        raise DiscoveryError(f"the {self.job} job builds a row no variant names: {row}")

    def _rows(self) -> list[DjangoRow]:
        lines = self.workflow.job(self.job)
        rows: list[DjangoRow] = []
        for index, line in enumerate(lines):
            match = SEGMENT.match(line)
            if match is None:
                continue
            opening = self._flags(reversed(lines[:index]), opens=True)
            flags = {**opening, **self._flags(lines[index + 1 :], opens=False)}
            rows.append(
                DjangoRow(
                    segment=match.group(1),
                    person_on_events=flags.get("person-on-events", False),
                    compat=flags.get("compat", False),
                )
            )
        if not rows:
            raise DiscoveryError(f"the {self.job} job builds no Django row")
        return rows

    def _flags(self, lines: Iterable[str], opens: bool) -> dict[str, bool]:
        flags: dict[str, bool] = {}
        for line in lines:
            if opens and line.rstrip().endswith("{"):
                return flags
            if not opens and line.strip().startswith("}"):
                return flags
            match = FLAG.match(line)
            if match is None:
                continue
            name = match.group(1)
            if name not in VARIANT_FLAGS and name not in ORTHOGONAL_FLAGS:
                raise DiscoveryError(f"the {self.job} job's rows set the flag {name!r}, which no variant reads")
            flags[name] = match.group(2) == "true"
        raise DiscoveryError(f"a {self.job} row object never {'opens' if opens else 'closes'}")
