"""Map a finding's line range onto the PR diff for inline-comment positioning.

GitHub only accepts an inline review comment on a line present in the diff: a head-file line on the
RIGHT side, or a removed base-file line on the LEFT side. Both the publisher (which builds inline
comments) and the body renderer (which surfaces findings that can't be positioned in an "Other
findings" section) share this check, so it lives in one place — keyed by file + `LineRange`s, which
both the live `Issue` and the durable `ReviewIssueFinding` satisfy. A range's `side` says which file
its numbers belong to, so a range is only ever matched against lines of its own side.
"""

from typing import Literal

from posthog.dataclasses import frozen

from products.review_hog.backend.reviewer.models.github_meta import PRFile
from products.review_hog.backend.reviewer.models.issues_review import LineRange


@frozen
class DiffLineMap:
    """Per file, the head lines (RIGHT) and the removed base lines (LEFT) a comment can anchor to."""

    head: dict[str, set[int]]
    removed: dict[str, set[int]]

    def lines(self, file: str, side: Literal["LEFT", "RIGHT"]) -> set[int] | None:
        return (self.removed if side == "LEFT" else self.head).get(file)


@frozen
class DiffPosition:
    side: Literal["LEFT", "RIGHT"]
    start_line: int
    end_line: int | None


def build_diff_line_map(pr_files: list[PRFile]) -> DiffLineMap:
    """Map each filename to the head lines present in the diff and to the base lines the PR removed."""
    head: dict[str, set[int]] = {}
    removed: dict[str, set[int]] = {}
    for pr_file in pr_files:
        head_lines: set[int] = set()
        removed_lines: set[int] = set()
        for change in pr_file.changes:
            if change.type == "deletion":
                if change.old_start_line is not None:
                    removed_lines.update(
                        range(change.old_start_line, (change.old_end_line or change.old_start_line) + 1)
                    )
                continue
            start = change.new_start_line
            if start is not None:
                end = change.new_end_line or start
                head_lines.update(range(start, end + 1))
        head[pr_file.filename] = head_lines
        removed[pr_file.filename] = removed_lines
    return DiffLineMap(head=head, removed=removed)


def find_diff_position(file: str, line_ranges: list[LineRange], line_map: DiffLineMap) -> DiffPosition | None:
    """First valid inline-comment position for a finding, or None if no range lands on the diff.

    Tries each range in order against the diff lines of its own side and returns the first whose
    start line is there. None means the finding can't be anchored to an inline comment — the caller
    surfaces it in the body instead of dropping it.
    """
    for lr in line_ranges:
        valid_lines = line_map.lines(file, lr.side)
        if valid_lines is None or lr.start not in valid_lines:
            continue
        end = lr.end if lr.end is not None and lr.end in valid_lines else None
        return DiffPosition(side=lr.side, start_line=lr.start, end_line=end)
    return None


def format_line_ranges(line_ranges: list[LineRange]) -> str:
    """Format line ranges as a readable string (e.g. '12, 40-45')."""
    parts = []
    for lr in line_ranges:
        if lr.end is None or lr.end == lr.start:
            parts.append(str(lr.start))
        else:
            parts.append(f"{lr.start}-{lr.end}")
    return ", ".join(parts)
