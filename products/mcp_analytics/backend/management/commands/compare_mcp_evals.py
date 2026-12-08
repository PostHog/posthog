"""Compare two graded eval reports, one from a baseline MCP server and one from a candidate.

Run ``run_mcp_evals`` and ``grade_mcp_evals`` once per server, then compare the two graded
reports. For each grader, the output says whether the candidate is better, worse, or not
detectably different from the baseline. It then says the same for what a trial cost: turns, tool
calls, failed tool calls and tokens. A lower cost is not a better answer, so read it next
to the graders. Both reports must cover the same scenarios.

If the scenarios were chosen because the baseline failed them, compare against fresh baseline
trials. Reusing the runs that did the choosing makes any candidate look better, because the
baseline already lost the trials that were kept.
"""

import json
import dataclasses
from pathlib import Path
from typing import cast

from django.core.management.base import BaseCommand, CommandError, CommandParser

from pydantic import TypeAdapter, ValidationError

from products.mcp_analytics.backend.agent_evals.comparison import (
    MismatchedScenarios,
    compare_reports,
    format_comparison,
)
from products.mcp_analytics.backend.agent_evals.grading import GradedReport


class Command(BaseCommand):
    help = "Compare a baseline and a candidate graded eval report, grader by grader."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--baseline", type=Path, required=True, help="Graded JSON report of the baseline.")
        parser.add_argument("--candidate", type=Path, required=True, help="Graded JSON report of the candidate.")
        parser.add_argument("--out", type=Path, help="Where to write the comparison as JSON.")

    def handle(self, *args: object, **options: object) -> None:
        baseline_path, candidate_path = cast(Path, options["baseline"]), cast(Path, options["candidate"])
        out = cast(Path | None, options["out"])
        baseline, candidate = _load(baseline_path), _load(candidate_path)
        # samefile, because a hard link to a report has a different path.
        if out and out.exists() and (out.samefile(baseline_path) or out.samefile(candidate_path)):
            raise CommandError("--out would overwrite a report being compared")

        try:
            comparison = compare_reports(baseline, candidate)
        except MismatchedScenarios as mismatch:
            raise CommandError(str(mismatch)) from None

        self.stdout.write(format_comparison(comparison))
        if out:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(dataclasses.asdict(comparison), indent=2))
            self.stdout.write(f"wrote {out}")


def _load(path: Path) -> GradedReport:
    try:
        return TypeAdapter(GradedReport).validate_json(path.read_bytes())
    except OSError as unreadable:
        raise CommandError(f"cannot read {path}: {unreadable.strerror}") from None
    except ValidationError as invalid:
        raise CommandError(f"{path} is not a grade_mcp_evals report: {invalid}") from invalid
