#!/usr/bin/env python3
from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

from check_comment_density import write_github_outputs

TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "pull_request_template.md"
OPTIONAL_HEADINGS = frozenset({"🤖 agent context"})
HEADING = re.compile(r"^##[ \t]+(.+?)[ \t#]*$")
FENCE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")
RELEASE_MARKER = re.compile(r"release-status:\s*([a-z]+(?:-[a-z]+)*)")


@dataclass(frozen=True)
class Report:
    missing_headings: tuple[str, ...]
    release_markers: tuple[str, ...]
    allowed_markers: tuple[str, ...]

    @property
    def release_status_ok(self) -> bool:
        return len(self.release_markers) == 1 and self.release_markers[0] in self.allowed_markers

    @property
    def status(self) -> str:
        return "ok" if not self.missing_headings and self.release_status_ok else "warn"


def without_html_comments(markdown: str) -> str:
    kept, position = [], 0
    while (start := markdown.find("<!--", position)) != -1:
        kept.append(markdown[position:start])
        end = markdown.find("-->", start + 4)
        if end == -1:
            return "".join(kept)
        position = end + 3
    kept.append(markdown[position:])
    return "".join(kept)


def visible_headings(markdown: str) -> list[str]:
    headings, fence = [], None
    for line in without_html_comments(markdown).splitlines():
        if opener := FENCE.match(line):
            marker = opener.group(1)
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence):
                fence = None
            continue
        if fence is None and (heading := HEADING.match(line)):
            headings.append(heading.group(1).strip())
    return headings


def analyze(body: str, template: str) -> Report:
    present = {heading.casefold() for heading in visible_headings(body)}
    required = [h for h in visible_headings(template) if h.casefold() not in OPTIONAL_HEADINGS]
    return Report(
        missing_headings=tuple(h for h in required if h.casefold() not in present),
        release_markers=tuple(RELEASE_MARKER.findall(body)),
        allowed_markers=tuple(dict.fromkeys(RELEASE_MARKER.findall(template))),
    )


def render_summary(report: Report) -> str:
    if report.status == "ok":
        return "keeps every template section and one release status"
    problems = []
    if report.missing_headings:
        count = len(report.missing_headings)
        problems.append(f"{count} template section{'' if count == 1 else 's'} missing")
    if not report.release_markers:
        problems.append("no release status")
    elif len(report.release_markers) > 1:
        problems.append(f"{len(report.release_markers)} release statuses kept")
    elif not report.release_status_ok:
        problems.append("unknown release status")
    return ", ".join(problems)


def render_body(report: Report) -> str:
    lines = [
        "This section checks the PR description against `.github/pull_request_template.md`.",
        "",
    ]
    if report.missing_headings:
        lines += [
            "Missing sections. Add each heading back, with `- None.` under any that does not apply:",
            "",
            *(f"- `## {heading}`" for heading in report.missing_headings),
            "",
        ]
    if not report.release_status_ok:
        lines += [
            "Keep exactly one Release status bullet from the template, with its hidden "
            "`<!-- release-status: ... -->` marker. The changelog bot reads that marker. "
            f"Allowed values: {', '.join(f'`{m}`' for m in report.allowed_markers)}.",
            "",
        ]
    lines.append(
        "This check does not block merging. It runs when a PR is opened or marked ready for review, "
        "and again whenever the description of a ready PR is edited."
    )
    return "\n".join(lines)


def main() -> int:
    report = analyze(sys.stdin.read(), TEMPLATE_PATH.read_text())
    write_github_outputs(report.status, render_summary(report), render_body(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
