"""Tool for cleaning issues based on PR scope."""

import logging
from typing import Literal

from products.review_hog.backend.reviewer.models.github_meta import PRFile
from products.review_hog.backend.reviewer.models.issues_review import Issue, LineRange

logger = logging.getLogger(__name__)


def clean_issues(issues: list[Issue], pr_files: list[PRFile]) -> list[Issue]:
    """Return only the issues whose file and lines overlap the PR's changed ranges.

    Filters out findings that don't relate to files/lines modified in the PR, so the review stays
    scoped to the diff. An issue that overlaps an added line stays on the head side. An issue that
    overlaps only a removed line is about code the PR deleted, so its ranges move to the base side
    and publish anchors it there.
    """
    added_lines = _changed_ranges(pr_files, "addition")
    removed_lines = _changed_ranges(pr_files, "deletion")
    logger.info(f"Found {len(added_lines.keys() | removed_lines.keys())} modified files in PR")

    in_scope_issues = []
    for issue in issues:
        side = _issue_side(issue, added_lines, removed_lines)
        if side is None:
            continue
        issue.lines = [LineRange(start=lr.start, end=lr.end, side=side) for lr in issue.lines]
        in_scope_issues.append(issue)
    logger.info(
        f"Issue cleaning completed: {len(issues)} total issues -> "
        f"{len(in_scope_issues)} in scope, {len(issues) - len(in_scope_issues)} out of scope"
    )
    return in_scope_issues


def _changed_ranges(
    pr_files: list[PRFile], change_type: Literal["addition", "deletion"]
) -> dict[str, list[tuple[int, int]]]:
    """Map each file to its changed line ranges: head lines for additions, base lines for deletions."""
    changed: dict[str, list[tuple[int, int]]] = {}
    for pr_file in pr_files:
        # Status is deliberately ignored: renamed/copied files still carry real diffs, and files
        # without changes of this type yield no line ranges and are skipped below.
        line_ranges = []
        for change in pr_file.changes:
            if change.type != change_type:
                continue
            if change_type == "addition":
                start, end = change.new_start_line, change.new_end_line
            else:
                start, end = change.old_start_line, change.old_end_line
            if start is not None and end is not None:
                line_ranges.append((start, end))
        if line_ranges:
            changed[pr_file.filename] = line_ranges
    return changed


def _parse_issue_lines(issue: Issue) -> list[tuple[int, int]]:
    """Parse issue line ranges. Returns list of (start, end) tuples."""
    return [(lr.start, lr.end if lr.end is not None else lr.start) for lr in issue.lines]


def _overlaps(issue_ranges: list[tuple[int, int]], changed_ranges: list[tuple[int, int]]) -> bool:
    return any(
        issue_start <= changed_end and changed_start <= issue_end
        for issue_start, issue_end in issue_ranges
        for changed_start, changed_end in changed_ranges
    )


def _issue_side(
    issue: Issue,
    added_lines: dict[str, list[tuple[int, int]]],
    removed_lines: dict[str, list[tuple[int, int]]],
) -> Literal["LEFT", "RIGHT"] | None:
    """The diff side an in-scope issue anchors to, or None when it is out of scope.

    An added-line overlap wins, so a finding that also touches a removed line keeps its head-side
    position. A finding's lines are head-side numbers unless they overlap only removed lines.
    """
    if issue.file not in added_lines and issue.file not in removed_lines:
        logger.debug(f"Issue {issue.id} is out of scope: file {issue.file} not in PR")
        return None

    issue_ranges = _parse_issue_lines(issue)
    if not issue_ranges:
        # If no line ranges, consider it in scope since the file matches
        return "RIGHT"
    if _overlaps(issue_ranges, added_lines.get(issue.file, [])):
        return "RIGHT"
    if _overlaps(issue_ranges, removed_lines.get(issue.file, [])):
        logger.debug(f"Issue {issue.id} is in scope on removed lines")
        return "LEFT"

    logger.debug(f"Issue {issue.id} is out of scope: no line ranges overlap with changes")
    return None
