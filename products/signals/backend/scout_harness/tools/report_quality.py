"""Quality checks on the prose and suggested prompts a scout sends to `emit_report` / `edit_report`.

A scout writes its report as JSON inside a command string that is JSON too, so some models escape the
text one level too many and the inbox shows a literal `\\n` or `` \\` `` instead of a line break or
inline code. A `repair` check fixes the text before it is stored. A `hint` check leaves the text alone
and tells the scout in the tool response, so it can correct the report in the same run.

A suggested prompt past a stored bound is a repair too: the prompt is left out and the report is
stored without it, because a prompt is optional and the report is not. A brief past its bound is left
out by the same rule.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence

from django.db import models

from posthog.dataclasses import frozen

from products.signals.backend.report_brief import MAX_REPORT_BRIEF_LENGTH, normalize_report_brief
from products.signals.backend.report_prompts import (
    MAX_SUGGESTED_PROMPT_LENGTH,
    MAX_SUGGESTED_PROMPTS,
    normalize_suggested_prompts,
)


class ReportQualityHintSeverity(models.TextChoices):
    REPAIR = "repair", "repair"
    HINT = "hint", "hint"


class ReportQualityHintField(models.TextChoices):
    TITLE = "title", "title"
    SUMMARY = "summary", "summary"
    SUGGESTED_PROMPTS = "suggested_prompts", "suggested_prompts"
    BRIEF = "brief", "brief"


_LITERAL_NEWLINE = re.compile(r"\\r\\n|\\n")
_UNESCAPED_BACKTICK = re.compile(r"(?<!\\)`")
_PR_STYLE_TITLE = re.compile(
    r"^\s*(feat|fix|chore|refactor|docs|perf|test|build|ci|style|revert)(\([^)]*\))?!?:\s", re.IGNORECASE
)


@frozen
class QualityHint:
    check_id: str
    severity: ReportQualityHintSeverity
    field: ReportQualityHintField
    message: str


@frozen
class QualityCheckResult:
    title: str | None
    summary: str | None
    hints: tuple[QualityHint, ...]


@frozen
class _QualityCheck:
    hint: QualityHint
    applies: Callable[[str], bool]
    repair: Callable[[str], str] | None = None


def _has_only_literal_newlines(text: str) -> bool:
    # A real line break means the escaping was right and a literal `\n` is likely meant (a code sample).
    return "\n" not in text and _LITERAL_NEWLINE.search(text) is not None


def _has_only_escaped_backticks(text: str) -> bool:
    return "\\`" in text and _UNESCAPED_BACKTICK.search(text) is None


_CHECKS: tuple[_QualityCheck, ...] = (
    _QualityCheck(
        hint=QualityHint(
            check_id="literal_newline_escapes",
            severity=ReportQualityHintSeverity.REPAIR,
            field=ReportQualityHintField.SUMMARY,
            message=(
                "The summary had literal \\n sequences and no line breaks, so they were changed to line breaks. "
                "Send real newlines in the JSON string, escaped one time only."
            ),
        ),
        applies=_has_only_literal_newlines,
        repair=lambda text: _LITERAL_NEWLINE.sub("\n", text),
    ),
    _QualityCheck(
        hint=QualityHint(
            check_id="escaped_backticks",
            severity=ReportQualityHintSeverity.REPAIR,
            field=ReportQualityHintField.SUMMARY,
            message="The summary had only escaped backticks (\\`), so they were changed to plain backticks.",
        ),
        applies=_has_only_escaped_backticks,
        repair=lambda text: text.replace("\\`", "`"),
    ),
    _QualityCheck(
        hint=QualityHint(
            check_id="pr_style_title",
            severity=ReportQualityHintSeverity.HINT,
            field=ReportQualityHintField.TITLE,
            message=(
                "The title reads like a commit message (for example `fix(scope): ...`). An inbox title names "
                "the problem a reader has, not the change. Rewrite it with edit_report."
            ),
        ),
        applies=lambda text: _PR_STYLE_TITLE.match(text) is not None,
    ),
)


def apply_report_quality_checks(*, title: str | None, summary: str | None) -> QualityCheckResult:
    """Run every check on the fields the call sent. Returns the repaired title and summary, and one hint
    for each check that matched. A field the call omitted (None) is not checked."""
    fields: dict[ReportQualityHintField, str | None] = {
        ReportQualityHintField.TITLE: title,
        ReportQualityHintField.SUMMARY: summary,
    }
    hints: list[QualityHint] = []
    for check in _CHECKS:
        text = fields[check.hint.field]
        if text is None or not check.applies(text):
            continue
        if check.repair is not None:
            fields[check.hint.field] = check.repair(text)
        hints.append(check.hint)
    return QualityCheckResult(
        title=fields[ReportQualityHintField.TITLE],
        summary=fields[ReportQualityHintField.SUMMARY],
        hints=tuple(hints),
    )


@frozen
class SuggestedPromptsRepair:
    prompts: list[str] | None
    hints: tuple[QualityHint, ...]


_PROMPT_TOO_LONG = QualityHint(
    check_id="suggested_prompt_too_long",
    severity=ReportQualityHintSeverity.REPAIR,
    field=ReportQualityHintField.SUGGESTED_PROMPTS,
    message=(
        f"A suggested prompt was longer than {MAX_SUGGESTED_PROMPT_LENGTH} characters, so it was left out and "
        "the report was stored without it. A click sends the exact prompt text, so a long prompt is not cut. "
        f"Keep each prompt within {MAX_SUGGESTED_PROMPT_LENGTH} characters."
    ),
)
_PROMPT_DUPLICATE = QualityHint(
    check_id="duplicate_suggested_prompt",
    severity=ReportQualityHintSeverity.REPAIR,
    field=ReportQualityHintField.SUGGESTED_PROMPTS,
    message="A suggested prompt repeated an earlier one, so the repeat was left out.",
)
_TOO_MANY_PROMPTS = QualityHint(
    check_id="too_many_suggested_prompts",
    severity=ReportQualityHintSeverity.REPAIR,
    field=ReportQualityHintField.SUGGESTED_PROMPTS,
    message=(
        f"A report keeps at most {MAX_SUGGESTED_PROMPTS} suggested prompts, so the first {MAX_SUGGESTED_PROMPTS} "
        "were kept and the rest were left out. Put the prompts that matter most first."
    ),
)


def repair_suggested_prompts(prompts: list[str] | None) -> SuggestedPromptsRepair:
    """Leave out each prompt past a stored bound, keep the rest, and return one hint for each bound that
    left a prompt out.

    A prompt over the length bound is left out, not cut, because a click sends its exact text to an
    agent run. When every prompt the call sent is left out, the result is None and not an empty list,
    because an edit reads an empty list as "take the stored prompts down"."""
    if prompts is None:
        return SuggestedPromptsRepair(prompts=None, hints=())
    normalized = normalize_suggested_prompts(prompts)
    within_length = [prompt for prompt in normalized if len(prompt) <= MAX_SUGGESTED_PROMPT_LENGTH]
    unique = list(dict.fromkeys(within_length))
    kept = unique[:MAX_SUGGESTED_PROMPTS]
    hints = tuple(
        hint
        for hint, left_out in (
            (_PROMPT_TOO_LONG, len(within_length) < len(normalized)),
            (_PROMPT_DUPLICATE, len(unique) < len(within_length)),
            (_TOO_MANY_PROMPTS, len(kept) < len(unique)),
        )
        if left_out
    )
    return SuggestedPromptsRepair(prompts=None if hints and not kept else kept, hints=hints)


@frozen
class ReportBriefRepair:
    # None leaves the brief out: an emit stores no brief and an edit keeps the stored one. An empty
    # string, which only an edit sends, clears it.
    brief: str | None
    hints: tuple[QualityHint, ...]


_MISSING_BRIEF = QualityHint(
    check_id="missing_brief",
    severity=ReportQualityHintSeverity.HINT,
    field=ReportQualityHintField.BRIEF,
    message=(
        "The report has no brief. Add one or two plain sentences that say what you found and, when the "
        "report needs a person, what you need from them. Set it with edit_report."
    ),
)
_BRIEF_TOO_LONG = QualityHint(
    check_id="brief_too_long",
    severity=ReportQualityHintSeverity.REPAIR,
    field=ReportQualityHintField.BRIEF,
    message=(
        f"The brief was longer than {MAX_REPORT_BRIEF_LENGTH} characters, so it was left out and the rest of "
        f"the report was stored. Keep the brief within {MAX_REPORT_BRIEF_LENGTH} characters."
    ),
)
_BRIEF_BOILERPLATE = QualityHint(
    check_id="brief_names_scout_or_date",
    severity=ReportQualityHintSeverity.HINT,
    field=ReportQualityHintField.BRIEF,
    message=(
        "The brief names the scout, gives a date, or starts with `Summary for`. The post already shows who "
        "wrote the report and when, so leave those out and say what you found. Rewrite it with edit_report."
    ),
)
STALE_BRIEF_HINT = QualityHint(
    check_id="brief_may_be_stale",
    severity=ReportQualityHintSeverity.HINT,
    field=ReportQualityHintField.BRIEF,
    message=(
        "The edit changed the summary and sent no brief, so the report keeps its earlier brief. If the brief "
        "no longer matches the summary, send a new one with edit_report."
    ),
)

_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?"
    r"|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
)
_BRIEF_DATE = re.compile(
    r"\b\d{4}-\d{1,2}-\d{1,2}\b"
    r"|\b\d{1,2}/\d{1,2}/\d{2,4}\b"
    rf"|\b{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?\b"
    rf"|\b\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH}(?=\W|$)",
    re.IGNORECASE,
)
_SUMMARY_FOR_OPENER = re.compile(r"^\W*summary\s+for\b", re.IGNORECASE)


def _brief_names_scout(brief: str, scout_names: Sequence[str]) -> bool:
    """Whether the brief names the scout that wrote it.

    A display name is usually the product area the scout watches ("Error tracking"), which a good brief
    can name for a different reason, so it counts only next to the word "scout" or when the name
    already holds that word. A skill name is a slug no brief names by accident."""
    lowered = brief.lower()
    for name in scout_names:
        name = name.strip().lower()
        if not name:
            continue
        if "scout" in name.split() or "-" in name:
            if name in lowered:
                return True
        elif f"{name} scout" in lowered or f"scout {name}" in lowered:
            return True
    return False


def repair_report_brief(brief: str | None, *, is_edit: bool, scout_names: Sequence[str] = ()) -> ReportBriefRepair:
    """Check the brief an `emit_report` or `edit_report` call sent, and return what to store with one hint
    per check that matched.

    On an edit, an omitted brief keeps the stored one and an empty or blank one clears it, so neither is a
    missing brief. A brief past the bound is left out, not cut, because the cut would end mid-sentence on
    the line a reader sees first."""
    if brief is None:
        return ReportBriefRepair(brief=None, hints=() if is_edit else (_MISSING_BRIEF,))
    normalized = normalize_report_brief(brief)
    if not normalized:
        return (
            ReportBriefRepair(brief="", hints=()) if is_edit else ReportBriefRepair(brief=None, hints=(_MISSING_BRIEF,))
        )
    if len(normalized) > MAX_REPORT_BRIEF_LENGTH:
        return ReportBriefRepair(brief=None, hints=(_BRIEF_TOO_LONG,))
    boilerplate = (
        _SUMMARY_FOR_OPENER.match(normalized) is not None
        or _BRIEF_DATE.search(normalized) is not None
        or _brief_names_scout(normalized, scout_names)
    )
    return ReportBriefRepair(brief=normalized, hints=(_BRIEF_BOILERPLATE,) if boilerplate else ())
