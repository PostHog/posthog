#!/usr/bin/env python3
# ruff: noqa: T201 allow print statements
"""Report Hoglint's CI verdict as annotations, a step summary and a readable log.

The CI step runs `hoglint compare --base HEAD^1 --json` on a pull request, else `hoglint check --json`,
and hands this script the JSON object from stdout, stderr and the exit code. `hoglint help json`
describes the object. Hoglint's own exit decides the step, so this script always exits 0.

A row belongs to the pull request only when its place is a line the pull request adds or edits, so
the script reads the pull request's diff at zero context. Each new finding or new unknown on such a
line becomes a warning annotation with the rule's why and fixes, and each advisory row on such a
line becomes a notice, because an advisory rule never blocks. Hoglint lists every advisory row of
the repo, master's included, so the script shows only the ones on changed lines.

The step summary opens with the problems that block and have no row, such as a stale ledger line or
a failed base scan, each with its fix. It then splits what the pull request adds into what blocks,
what only reports and what a person reviews, and lists the rows on other lines, which block as
well. The summary ends with the count of advisory rows. When Hoglint prints no JSON (it could not
run, or the step's timeout killed it), the summary shows the first line Hoglint wrote.

    hoglint_ci_report.py <stdout file> --stderr <file> --status <exit> [--base HEAD^1]
"""

from __future__ import annotations

import os
import re
import json
import secrets
import argparse
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HUNK = re.compile(r"^@@ -\d+(?:,(?P<old>\d+))? \+(?P<start>\d+)(?:,(?P<new>\d+))? @@")
OCTAL = re.compile(r"[0-7]{3}")

# The causes of an unknown that the change under check added. An extractor unknown never blocks,
# because the fault is in Hoglint, but it is shown so that no miss is silent. An inherited unknown
# came before the change.
CHANGE_CAUSES = ("introduced", "ambiguous")
EXTRACTOR_CAUSE = "extractor"

# compare's sections whose rows the check also lists as unknowns, so the summary shows them once,
# as rows on or off the changed lines.
SECTIONS_SHOWN_AS_ROWS = ("incomplete_introduced", "incomplete_ambiguous")
# compare's sections that never block and still ask for a person's eyes, next to the ones Hoglint
# marks for review: new ledger lines, new group edges (the visible record of a new coupling) and
# files that stop being watched.
REVIEW_SECTIONS = ("ledger_lines_added", "new_group_edges", "unwatched_files")

SAFETY_PREFIX = {"safe": "fix (safe): ", "care": "fix (needs care): ", "person": "needs a person: ", "note": "note: "}

# The CI step summary holds at most 1 MiB, so a long section shows its first rows and a count.
SUMMARY_ROWS = 50
PROBLEMS_HEADING = "**Problems that block**"
BLOCKS_HEADING = "**From this PR: blocks**"
OTHERS_HEADING = "**Not on lines this PR changes**"

# The rule that reports a coupling across products and does not block (`report = "advisory"` in
# tools/hoglint/presets/posthog.toml). Its rows name the target after a verb: `<source> names
# <target>, ...`. Every target of the rule is in a product.
CROSSING_RULES = ("public-surface",)
TARGET_PRODUCT = re.compile(r" (?:names|uses|loads the model) (?P<product>products\.[A-Za-z_]\w*)\.")
CROSSING_ADVICE = (
    "If the facade of {product} exports this object, import it from the facade. "
    "If not, continue: CI records the coupling for the owners of {product}."
)
OTHER_ADVICE = "CI records it. `hoglint explain {rule}` says what it reports."


@dataclass(frozen=True)
class Row:
    """A new finding, an advisory row or an unknown. `cause` is empty for a finding. A row without
    a path or without a line has no place on a changed line."""

    rule: str
    message: str
    path: str | None
    line: int | None
    module: str | None = None
    owners: tuple[str, ...] = ()
    cause: str = ""
    kind: str = ""
    key: str = ""

    @staticmethod
    def of_finding(finding: dict[str, Any]) -> Row:
        return Row(
            rule=finding["rule"],
            message=finding["message"],
            path=finding.get("path"),
            line=finding.get("line"),
            module=finding.get("module"),
            owners=tuple(finding.get("owners") or ()),
        )

    @staticmethod
    def of_unknown(unknown: dict[str, Any]) -> Row:
        return Row(
            rule=unknown["rule"],
            message=unknown["reason"],
            path=unknown.get("path"),
            line=unknown.get("line"),
            cause=unknown["cause"],
            kind=unknown.get("kind", ""),
            key=unknown.get("key", ""),
        )

    def place(self) -> str:
        if self.path is None:
            return self.module or "(no line)"
        return f"{self.path}:{self.line}" if self.line else self.path

    def lines(self) -> list[str]:
        """The row as Hoglint's text view prints it."""
        if self.cause:
            return [f"{self.rule} [{self.cause}, {self.kind}] {self.place()}: {self.message}"]
        owners = f"  [{', '.join(self.owners)}]" if self.owners else ""
        return [f"{self.rule}: {self.message}", f"  at {self.place()}{owners}"]


def module_files(module: str) -> list[str]:
    path = module.replace(".", "/")
    return [f"{path}.py", f"{path}/__init__.py"]


def unquote(quoted: str) -> str:
    """A path as git quotes it in a diff header: in double quotes, with C escapes and octal bytes."""
    body = quoted[1:-1]
    out = bytearray()
    escapes = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, '"': 34, "\\": 92}
    index = 0
    while index < len(body):
        char = body[index]
        if char != "\\":
            out.extend(char.encode())
            index += 1
            continue
        octal = OCTAL.match(body, index + 1)
        if octal:
            out.append(int(octal.group(), 8))
            index += 4
            continue
        out.append(escapes.get(body[index + 1], ord(body[index + 1])))
        index += 2
    return out.decode(errors="replace")


def diff_path(header: str, prefix: str = "b/") -> str | None:
    """The path of a `---` or `+++` header line, without its prefix. None for `/dev/null`. git ends
    the line with a tab when the path holds a space."""
    header = header.removesuffix("\t")
    if header == "/dev/null":
        return None
    if header.startswith('"') and header.endswith('"'):
        header = unquote(header)
    return header.removeprefix(prefix)


@dataclass
class ChangedLines:
    """The lines a diff at zero context adds or edits, per file. A new file counts whole. `added`
    names the new files, because an empty new file has no `+++` line in the diff."""

    lines: dict[str, set[int]] = field(default_factory=dict)
    new_files: set[str] = field(default_factory=set)

    @staticmethod
    def of(diff: str, added: list[str] | None = None) -> ChangedLines:
        changed = ChangedLines(new_files=set(added or []))
        path: str | None = None
        is_new = False
        old_left = new_left = 0
        # git ends each diff line with `\n` alone. `splitlines` also splits on separators such as
        # U+2028 inside a line, which would throw off the hunk counts.
        for line in diff.split("\n"):
            # Inside a hunk every line is content, even one that looks like a header.
            if old_left or new_left:
                if line.startswith("-"):
                    old_left -= 1
                elif line.startswith("+"):
                    new_left -= 1
                continue
            hunk = HUNK.match(line)
            if line.startswith("diff --git "):
                path, is_new = None, False
            elif line.startswith("new file mode"):
                is_new = True
            elif line.startswith("+++ "):
                path = diff_path(line[4:])
                if path is not None and is_new:
                    changed.new_files.add(path)
            elif hunk and path is not None:
                start = int(hunk["start"])
                count = int(hunk["new"]) if hunk["new"] is not None else 1
                changed.lines.setdefault(path, set()).update(range(start, start + count))
                old_left = int(hunk["old"]) if hunk["old"] is not None else 1
                new_left = count
        return changed

    def covers(self, row: Row) -> bool:
        """A whole-module finding sits on a changed line only when its module's file is new."""
        if row.path is None:
            return row.module is not None and any(path in self.new_files for path in module_files(row.module))
        if row.path in self.new_files:
            return True
        return row.line is not None and row.line in self.lines.get(row.path, set())


def escape_data(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(value: str) -> str:
    return escape_data(value).replace(":", "%3A").replace(",", "%2C")


def annotation(level: str, row: Row, title: str, message: str) -> str:
    properties = [f"file={escape_property(row.path or '')}"]
    if row.line:
        properties.append(f"line={row.line}")
    properties.append(f"title={escape_property(title)}")
    return f"::{level} {','.join(properties)}::{escape_data(message)}"


def advice(row: Row) -> str:
    """What to do about an advisory row, which never blocks."""
    if row.rule not in CROSSING_RULES:
        return OTHER_ADVICE.format(rule=row.rule)
    target = TARGET_PRODUCT.search(row.message)
    product = target["product"] if target else "the target product"
    return CROSSING_ADVICE.format(product=product)


def guidance(why: str, ways: list[dict[str, str]], explain: str | None) -> list[str]:
    """The why and the ways out, as Hoglint's text view prints them under a row or a problem."""
    out = [f"  why: {why}"] if why else []
    out += [f"  {SAFETY_PREFIX.get(way['safety'], 'fix: ')}{way['text']}" for way in ways]
    if explain:
        out.append(f"  see: {explain}")
    return out


def more_rows(total: int) -> list[str]:
    """The line that counts the rows a summary section leaves out; the log holds them all."""
    return [f"and {total - SUMMARY_ROWS} more (full list in the log)"] if total > SUMMARY_ROWS else []


def first_rows(rows: list[str]) -> list[str]:
    return [*rows[:SUMMARY_ROWS], *more_rows(len(rows))]


def fenced(lines: list[str]) -> list[str]:
    """A text block. Hoglint echoes string literals from the code it reads, so the fence is longer
    than any backtick run in the lines, and no line can close it early."""
    longest = max((len(run) for line in lines for run in re.findall(r"`+", line)), default=0)
    fence = "`" * max(3, longest + 1)
    return [f"{fence}text", *lines, fence]


def read_json(output: str) -> dict[str, Any] | None:
    """Hoglint's object, or None when stdout holds none: Hoglint could not run, or the timeout
    killed it half way."""
    try:
        data = json.loads(output)
    except ValueError:
        return None
    return data if isinstance(data, dict) and data.get("format") == 1 else None


class CiReport:
    """The rows on changed lines become annotations, and the summary lists every row."""

    def __init__(self, output: str, stderr: str, status: int, changed: ChangedLines, base: str | None = None) -> None:
        self.output = output
        self.stderr = stderr
        self.status = status
        self.changed = changed
        self.base = base
        self.data = read_json(output)
        self.compare = self.data if self.data is not None and self.data.get("command") == "compare" else None
        self.check: dict[str, Any] = (self.compare["check"] if self.compare else self.data) or {}

    def is_report(self) -> bool:
        return self.data is not None

    def rule_info(self, rule: str) -> dict[str, Any]:
        return self.check.get("rules", {}).get(rule, {})

    def is_advisory(self, rule: str) -> bool:
        return bool(self.rule_info(rule).get("advisory"))

    def rows(self) -> list[Row]:
        """The new findings, and the unknowns a change can own or that Hoglint caused. An advisory
        rule's rows have the status `advisory`, never `new`."""
        findings = [Row.of_finding(finding) for finding in self.check.get("findings", []) if finding["status"] == "new"]
        unknowns = [
            Row.of_unknown(unknown)
            for unknown in self.check.get("unknowns", [])
            if unknown["cause"] in (*CHANGE_CAUSES, EXTRACTOR_CAUSE)
        ]
        return [*findings, *unknowns]

    def advisory_rows(self) -> list[Row]:
        return [
            Row.of_finding(finding) for finding in self.check.get("findings", []) if finding["status"] == "advisory"
        ]

    def own_rows(self) -> list[Row]:
        return [row for row in self.rows() if self.changed.covers(row)]

    def other_rows(self) -> list[Row]:
        return [row for row in self.rows() if not self.changed.covers(row)]

    def own_advisory_rows(self) -> list[Row]:
        return [row for row in self.advisory_rows() if self.changed.covers(row)]

    def unknown_guidance(self, row: Row) -> list[str]:
        """The why and the ways out of the problem that lists this unknown."""
        for problem in self.check.get("problems", []):
            if problem["kind"] != "unknowns":
                continue
            if any(isinstance(item, dict) and item.get("key") == row.key for item in problem["items"]):
                return guidance(problem["why"], problem["ways"], problem["explain"])
        return [f"  see: hoglint explain {row.rule}"]

    def row_guidance(self, row: Row) -> list[str]:
        if row.cause:
            return self.unknown_guidance(row)
        info = self.rule_info(row.rule)
        return guidance(info.get("why", ""), info.get("ways", []), info.get("explain"))

    def render(self, rows: list[Row]) -> list[str]:
        """Each row with its lines; a finding rule's why and ways out once per rule."""
        out: list[str] = []
        explained: set[str] = set()
        for row in rows:
            out.extend(row.lines())
            if row.cause or row.rule not in explained:
                out.extend(self.row_guidance(row))
                explained.add(row.rule)
            else:
                out.append(f"  see: hoglint explain {row.rule}")
        return out

    def annotations(self) -> list[str]:
        # A blocking row carries Hoglint's why and fixes, because the diff is where the author reads it.
        out = []
        for row in self.own_rows():
            advice_lines = [line.strip() for line in self.row_guidance(row) if not line.strip().startswith("see: ")]
            out.append(annotation("warning", row, f"hoglint {row.rule}", "\n".join([row.message, *advice_lines])))
        for row in self.own_advisory_rows():
            message = f"{row.message}. Does not block. {advice(row)}"
            out.append(annotation("notice", row, f"hoglint {row.rule} (advisory)", message))
        return out

    def sections(self) -> list[tuple[str, dict[str, Any]]]:
        if self.compare is None:
            return []
        return sorted(self.compare.get("sections", {}).items())

    def section_lines(self, section: dict[str, Any], rows: list[str]) -> list[str]:
        return [f"{section['title']} ({len(rows)})", *[f"  {row}" for row in first_rows(rows)]]

    def blocking_sections(self) -> list[str]:
        out: list[str] = []
        for key, section in self.sections():
            if section["fails"] and section["rows"] and key not in SECTIONS_SHOWN_AS_ROWS:
                out += self.section_lines(section, section["rows"])
        return out

    def review_sections(self) -> list[str]:
        out: list[str] = []
        for key, section in self.sections():
            if (section["review"] or key in REVIEW_SECTIONS) and section["rows"]:
                out += self.section_lines(section, section["rows"])
        return out

    def advisory_new_findings(self) -> list[str]:
        """compare's new findings of the advisory rules. compare lists them with the rest, but
        they do not make compare fail."""
        section = (self.compare or {}).get("sections", {}).get("findings_new")
        if not section:
            return []
        rows = [
            row for row, item in zip(section["rows"], section["items"], strict=True) if self.is_advisory(item["rule"])
        ]
        return self.section_lines(section, rows) if rows else []

    def problems(self) -> list[str]:
        """The problems that block and have no row: compare's failed base scan, then each of the
        check's problems with its why and fixes, which stay when a long list of stale lines is cut.
        The unknowns' problems come back as rows."""
        failure = (self.compare or {}).get("base", {}).get("failure")
        out = [f"base scan failed (blocks): {failure}"] if failure else []
        for problem in self.check.get("problems", []):
            if not problem["blocking"] or problem["kind"] == "unknowns":
                continue
            rows = [f"  {row}" for row in problem["rows"]]
            out += [problem["title"], *first_rows(rows), *guidance(problem["why"], problem["ways"], problem["explain"])]
            out += [f"  {note}" for note in problem["notes"]]
        return out

    def did_not_run(self) -> str:
        """The first line Hoglint wrote, and the next one when the first only opens a list, such
        as `config error:`."""
        lines = [line.strip() for line in (self.stderr or self.output).splitlines() if line.strip()]
        first = " ".join(lines[:2]) if len(lines) > 1 and lines[0].endswith(":") else (lines or ["no output"])[0]
        return f"hoglint did not run (exit {self.status}): {first}"

    def intro(self, sections: list[str]) -> str:
        """What Hoglint's exit means for this check, and the sections that show why it failed."""
        command = f"hoglint compare --base {self.base}" if self.base else "hoglint check"
        exited = f"`{command}` exited {self.status}"
        if self.status == 0:
            return f"{exited}: nothing blocks."
        if not self.is_report():
            return f"{exited}."
        if not sections:
            return f"{exited}, and nothing in this summary explains it. The log holds hoglint's full output."
        listed = sections[0] if len(sections) == 1 else f"{', '.join(sections[:-1])} and {sections[-1]}"
        return f"{exited}. It fails this check on {listed}."

    def summary(self) -> str:
        if not self.is_report():
            return "\n".join([self.intro([]), "", *fenced([self.did_not_run()]), ""])
        problems = self.problems()
        growth = self.blocking_sections()
        own = self.own_rows()
        others = [f"{row.rule} at {row.place()}: {row.message}" for row in self.other_rows()]
        sections = [
            *([f"the problems under {PROBLEMS_HEADING}"] if problems else []),
            *([f"the rows under {BLOCKS_HEADING}"] if growth or own else []),
            *([f"the rows under {OTHERS_HEADING}"] if others else []),
        ]
        parts = [self.intro(sections), ""]
        if problems:
            parts += [PROBLEMS_HEADING, "", *fenced(problems), ""]
        parts += [BLOCKS_HEADING, "", "hoglint blocks the rows in this section.", ""]
        if growth:
            parts += [*fenced(growth), ""]
        if own:
            rendered = [*self.render(own[:SUMMARY_ROWS]), *more_rows(len(own))]
            parts += ["Rows on the lines this PR changes:", "", *fenced(rendered), ""]
        if not growth and not own:
            parts += ["- None.", ""]
        parts += ["**From this PR: reports only**", "", "These rows never block.", ""]
        compare_advisory = self.advisory_new_findings()
        own_advisory = self.own_advisory_rows()
        if compare_advisory:
            parts += [*fenced(compare_advisory), ""]
        if own_advisory:
            advised = [line for row in own_advisory[:SUMMARY_ROWS] for line in (*row.lines(), f"  {advice(row)}")]
            rendered = [*advised, *more_rows(len(own_advisory))]
            parts += ["Rows on the lines this PR changes:", "", *fenced(rendered), ""]
        if not compare_advisory and not own_advisory:
            parts += ["- None.", ""]
        review = self.review_sections()
        parts += ["**From this PR: for a person's review**", "", "These rows do not block by themselves.", ""]
        parts += [*fenced(review), ""] if review else ["- None.", ""]
        parts += [OTHERS_HEADING, ""]
        if others:
            parts += ["These rows block as well. Each one is reached through other files, or comes from master.", ""]
        parts += fenced(first_rows(others)) if others else ["- None."]
        advisory_count = self.check.get("counts", {}).get("advisory", 0)
        parts += ["", f"Advisory rows, which never block: {advisory_count}.", ""]
        return "\n".join(line.replace("\t", " ") for line in parts)

    def log(self) -> str:
        """Every row the summary cuts, for the step's log. Advisory rows off the changed lines
        are counted only, because the repo holds thousands of them."""
        if not self.is_report():
            return self.output.rstrip()
        out = [(self.compare or self.check).get("headline", "")]
        for key, value in sorted((self.compare or {}).get("base", {}).items()):
            if value:
                out.append(f"base {key}: {value}")
        for _key, section in self.sections():
            if section["rows"]:
                out += [f"{section['title']} ({len(section['rows'])})", *[f"  {row}" for row in section["rows"]]]
        for problem in self.check.get("problems", []):
            out += [problem["title"], *[f"  {row}" for row in problem["rows"]]]
            out += guidance(problem["why"], problem["ways"], problem["explain"])
        rows = self.rows()
        if rows:
            out += [f"new findings and unknowns ({len(rows)})", *[f"  {line}" for line in self.render(rows)]]
        own_advisory = self.own_advisory_rows()
        if own_advisory:
            lines = [line for row in own_advisory for line in row.lines()]
            out += [f"advisory rows on the changed lines ({len(own_advisory)})", *[f"  {line}" for line in lines]]
        out.append(f"advisory rows in the repo: {self.check.get('counts', {}).get('advisory', 0)}")
        return "\n".join(line.replace("\t", " ") for line in out)


def git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def git_names(*args: str) -> list[str]:
    return [name for name in git("diff", "--name-only", "-z", *args).split("\0") if name]


def git_diff(*args: str) -> str:
    """The diff at zero context, with fixed path prefixes whatever the user's git config says."""
    flags = ["-U0", "--inter-hunk-context=0", "-M", "--no-color", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/"]
    return git("-c", "core.quotePath=false", "diff", *flags, *args)


def read(path: Path | None) -> str:
    return path.read_text(errors="replace") if path is not None and path.exists() else ""


def report_findings(args: argparse.Namespace, changed: ChangedLines) -> None:
    output, stderr = read(args.output), read(args.stderr)
    report = CiReport(output, stderr, args.status, changed, args.base)
    print("::group::hoglint output")
    # Hoglint prints the PR's paths as they are, and a path may hold a line break followed by a
    # workflow command, so the runner reads no command until the echo ends.
    resume = secrets.token_hex(16)
    print(f"::stop-commands::{resume}")
    try:
        print(report.log())
        print(stderr.rstrip())
    finally:
        print(f"::{resume}::")
        print("::endgroup::")
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with Path(summary_file).open("a") as summary:
            summary.write(report.summary())
    for line in report.annotations():
        print(line)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("output", type=Path, help="file with hoglint's stdout, the JSON object (`--json`)")
    parser.add_argument("--stderr", type=Path, help="file with hoglint's stderr")
    parser.add_argument("--status", type=int, default=1, help="hoglint's exit code")
    parser.add_argument("--base", help="the pull request's base commit, to find the lines it changes")
    args = parser.parse_args()
    lines = ChangedLines()
    if args.base:
        try:
            lines = ChangedLines.of(git_diff(args.base, "HEAD"), git_names("--diff-filter=A", args.base, "HEAD"))
        except Exception as error:
            print(f"Could not read the changes of this pull request ({error}).")
    try:
        report_findings(args, lines)
    except Exception as error:
        print(f"Could not read hoglint's output ({error}). hoglint's own exit decides this check.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
