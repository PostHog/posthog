"""A report's brief: one or two plain sentences that say what the report found and what it needs from a
person, short enough to lead a Slack post.

The brief sits between the title and the summary. Only scouts write it for now, so a report the pipeline
or a project member authors has none, and every reader must handle a null brief. It is plain text on one
line: markdown and links are not rendered.

Kept as dependency-light as `report_prompts.py`, because the model, the quality checks, and the scout
report service all read the bound.
"""

from __future__ import annotations

from posthog.security.llm_prompt_sanitization import strip_invisible

MAX_REPORT_BRIEF_LENGTH = 280

# The bound the scout report request serializers accept, wider than the stored bound above. A brief is
# optional and the report is not, so the report tools leave out a brief past the stored bound and store
# the rest (`report_quality.repair_report_brief`). With the stored bound on the request schema, the
# serializer and the generated MCP client would refuse the whole report first.
MAX_REPORT_BRIEF_REQUEST_LENGTH = 2000


def normalize_report_brief(brief: str) -> str:
    """The brief as it should be stored: invisible characters removed and every run of whitespace,
    line breaks included, collapsed to one space. A blank brief normalizes to an empty string."""
    return " ".join(strip_invisible(brief).split())
