"""Tool for cleaning issues based on PR scope."""

import logging
from typing import Literal

from products.review_hog.backend.reviewer.models.github_meta import PRFile
from products.review_hog.backend.reviewer.models.issues_review import Issue

logger = logging.getLogger(__name__)

Side = Literal["LEFT", "RIGHT"]


def clean_issues(issues: list[Issue], pr_files: list[PRFile]) -> list[Issue]:
    """Return only the issues whose file and lines overlap the PR's changed ranges.

    Filters out findings that don't relate to files/lines modified in the PR, so the review stays
    scoped to the diff. Each range is checked against the changes of its own side: a RIGHT range
    against the added head lines, a LEFT range against the removed base lines. Only the model can
    mark a range LEFT. The same number can name a removed base line and an unrelated head line, so
    the side is never guessed from where the numbers happen to land.
    """
    changed: dict[Side, dict[str, list[tuple[int, int]]]] = {
        "RIGHT": _changed_ranges(pr_files, "addition"),
        "LEFT": _changed_ranges(pr_files, "deletion"),
    }
    logger.info(f"Found {len(changed['RIGHT'].keys() | changed['LEFT'].keys())} modified files in PR")

    in_scope_issues = [issue for issue in issues if _is_issue_in_scope(issue, changed)]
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


def _overlaps(start: int, end: int, changed_ranges: list[tuple[int, int]]) -> bool:
    return any(start <= changed_end and changed_start <= end for changed_start, changed_end in changed_ranges)


def _is_issue_in_scope(issue: Issue, changed: dict[Side, dict[str, list[tuple[int, int]]]]) -> bool:
    if issue.file not in changed["RIGHT"] and issue.file not in changed["LEFT"]:
        logger.debug(f"Issue {issue.id} is out of scope: file {issue.file} not in PR")
        return False
    if not issue.lines:
        # If no line ranges, consider it in scope since the file matches
        return True
    for lr in issue.lines:
        if _overlaps(lr.start, lr.end if lr.end is not None else lr.start, changed[lr.side].get(issue.file, [])):
            return True
    logger.debug(f"Issue {issue.id} is out of scope: no line ranges overlap with changes on their side")
    return False
