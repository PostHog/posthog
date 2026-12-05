#!/usr/bin/env python3
# ruff: noqa: T201 allow print statements
"""Sort Hoglint's new rows by the lines a change touches, for the hook and the CI step.

A row belongs to a change only when its place is a line the change adds or edits, so the script
reads the change's diff at zero context. It reads Hoglint's full view (`--all`) from stdout alone,
because the default view can cut the list short and stderr can hold lines that are not part of
the report.

An advisory row comes from a rule with `report = "advisory"` in the policy. It never blocks, in
the hook or in CI, and the ledger does not record it, so Hoglint prints every one of them in the
full view, master's included. The script shows only the ones on changed lines.

CI mode reads `hoglint compare --all` or `hoglint check --all`. It prints a warning annotation
for each row on a line the pull request changes, and a notice annotation for each advisory row on
such a line. The step summary opens with the problems that block and have no row, such as a stale
ledger line, each with its fix. It then splits what the pull request adds into what blocks, what
only reports and what a person reviews, and lists the rows on other lines, which block as well.
Only compare's code growth, exposed unknowns and base scan, and the check's rows and problems, set
Hoglint's exit code, so a new finding that a new ledger line accepts shows as that ledger line,
for a person's review. The summary ends with
the count of advisory rows. It always exits 0: Hoglint's own exit decides the step.

Hook mode (`--hook`) reads `hoglint check --index --all` and the staged diff, and prints what the
developer reads instead of Hoglint's output. It exits 1 to block the commit, and 0 otherwise.
A row on a staged line blocks. New ledger debt or a new exception blocks when the commit also
stages other files. Hoglint judges ledger growth, except when a policy file is staged, because
Hoglint then skips that check; the script then reads the staged ledger diff itself. An advisory
row on a staged line gets one line that says what to do, and never blocks. `--hoglint` names the
command the hook ran, so that a `hoglint explain` hint is a command the developer can run.

After the verdict, hook mode sends one `hoglint_run` event through hogli's telemetry client: the
outcome, the rules and owners of what blocks, hashes of the blocking findings, and what the commit
adds to the ledger and the exceptions. The event holds no path, message or branch name, and its
hashes are keyed with a secret that stays in the clone's git directory, so a reader of the
telemetry cannot match them against known paths or branch names. A detached child process sends
the event, so the commit never waits on the network, and the child sends nothing when hogli's
telemetry is not active (`hogli telemetry:status`). `--started-ns` is the time the hook started
Hoglint, for the event's duration. `--telemetry-opt-out` is the developer's own
POSTHOG_TELEMETRY_OPT_OUT, read before the hook sets its own for the formatters.

    hoglint_shadow.py <stdout file> --stderr <file> --status <exit> [--base HEAD^1]
    hoglint_shadow.py <stdout file> --stderr <file> --status <exit> --hook [--hoglint <command>]
        [--started-ns <ns>] [--telemetry-opt-out <value>]
"""

from __future__ import annotations

import os
import re
import sys
import hmac
import json
import time
import hashlib
import secrets
import argparse
import platform
import functools
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

try:
    import tomllib
except ImportError:
    # The hook's last-resort `python3` can predate 3.11. The exceptions check then compares text.
    tomllib = None  # type: ignore[assignment]

# A finding is a headline, `<rule>: <message>`, then more indented lines. The first of them is its
# place, `at <site>` with optional owners, `  [team, ...]`, after it. The site is
# `<path>:<line>` or `(no line)`, and a path can hold spaces and any letters.
HEADLINE = re.compile(r"^(?P<rule>[a-z][a-z0-9-]*): (?P<message>.+)$")
PLACE = re.compile(r"^\s*at (?P<site>.+?)(?:  \[(?P<owners>[^\]]*)\])?$")
SITE = re.compile(r"^(?P<path>.+):(?P<line>\d+)$")
# An unknown is one row, `<rule> [<cause>, <kind>] <place>: <reason>`, and the place is optional.
UNKNOWN = re.compile(r"^(?P<rule>\S+) \[(?P<cause>[a-z-]+), (?P<kind>[a-z-]+)\] (?P<rest>.*)$")
UNKNOWN_AT_LINE = re.compile(r"^(?P<path>.+?):(?P<line>\d+): (?P<reason>.*)$")
UNKNOWN_AT_FILE = re.compile(r"^(?P<path>[^:]*(?:/|\.py)[^:]*): (?P<reason>.*)$")
# The title of the problem that carries the ways out for unknowns of one rule and kind.
UNKNOWN_PROBLEM = re.compile(r"^\S+: (this place|each of these \d+ places) ")
LEDGER_GROWTH = re.compile(r"^This change adds (?P<count>\d+) lines? to .+, with no policy change\.$")
# A finding with no place line, such as a placement rule's, names its module first.
MODULE = re.compile(r"^(?P<module>[A-Za-z_][\w.]*) ")
# A section title ends with its row count, `advisory rows (898)`.
COUNT = re.compile(r"\((?P<count>\d+)\)$")
HUNK = re.compile(r"^@@ -\d+(?:,(?P<old>\d+))? \+(?P<start>\d+)(?:,(?P<new>\d+))? @@")
OCTAL = re.compile(r"[0-7]{3}")
# A line number in a message would give the same finding a new fingerprint each time code above it moves.
LINE_NUMBER = re.compile(r":\d+\b|\bline \d+")

# The causes of an unknown that the change under check added. An extractor unknown never blocks,
# because the fault is in Hoglint. Inherited unknowns came before the change, and no row shows them.
CHANGE_CAUSES = ("introduced", "ambiguous")
EXTRACTOR_CAUSE = "extractor"

FINDINGS_TITLE = "new findings ("
ADVISORY_TITLE = "advisory rows ("
UNKNOWNS_TITLE = "unknowns ("
GUARD_START = "Fix each finding"
# The lines of a finding that say why it matters and how to fix it.
ADVICE_STARTS = ("why: ", "fix (", "needs a person: ")
# What the full view prints before its problems: the verdict, other `hoglint:` lines and the
# count per rule.
SKIPPED_TITLES = ("hoglint: ", "New findings by rule:", GUARD_START)
# The titles the full view prints after the findings. Any other line at the line start in that
# part is not a section, so it does not end one.
LATER_TITLES = (
    ADVISORY_TITLE,
    "existing debt in touched files (advisory) (",
    UNKNOWNS_TITLE,
    "unknowns attributed against ",
    "level ",
    "note: ",
    "What the hook checks",
)
ACCEPTED_TITLE = re.compile(r"^\d+ findings? accepted by the ledger$")
# compare's sections. Of them, code growth and unknowns exposed in code the base already had set
# compare's exit code. A new finding that the ledger does not accept fails through the check that
# compare prints after its sections, which lists the finding as a row. A new finding of an
# advisory rule never blocks.
BLOCKING_SECTIONS = ("code growth (fails) (", "incomplete, exposed by ")
# compare prints this line, and exits 2, when it cannot scan the base.
BASE_FAILED = "base scan failed (blocks): "
NEW_FINDINGS_SECTIONS = ("findings new (",)
LEDGER_SECTIONS = ("ledger lines added (",)
# compare's sections that never block and ask for a person's eyes (hoglint/compare.py): new group
# edges, which replace tach's `depends_on` declarations as the visible record of a new coupling,
# new limit sites, and files that stop being watched.
REVIEW_SECTIONS = ("new group edges (", "new or changed limit sites", "files that stop being watched (")
# Growth compare passes only for a person to look at: a new exception allows it, or the change's own
# policy change takes it out (Hoglint 0.3.3, D153).
REVIEW_MARKER = "(needs a person's review)"

LEDGER_FILE = "hoglint.ledger"
# A change to one of these makes Hoglint skip its own ledger growth check.
POLICY_FILES = ("hoglint.toml", "hoglint.exceptions.toml")
POLICY_DIRS = ("tools/hoglint/",)
EXCEPTIONS_FILE = "hoglint.exceptions.toml"
# The CI step summary holds at most 1 MiB, so a long section shows its first rows and a count.
SUMMARY_ROWS = 50
PROBLEMS_HEADING = "**Problems that block**"
BLOCKS_HEADING = "**From this PR: blocks**"
OTHERS_HEADING = "**Not on lines this PR changes**"

BLOCK_LINE = "hoglint blocks findings on the lines this commit changes. Fix them, or run `hoglint explain {rule}`."
REST_LINE = "{count} not on lines this commit changes; CI judges them."
LEDGER_LINE = (
    f"hoglint blocks new lines in {LEDGER_FILE} when the commit also changes other files. "
    "Commit the ledger lines alone, so that a person reviews them."
)
EXCEPTION_LINE = (
    f"hoglint blocks a change to {EXCEPTIONS_FILE} when the commit also changes other files. "
    "Commit it alone, so that a person reviews it."
)
CONTINUES_LINE = "hoglint did not finish this check, so the commit continues. CI runs the full check."

REPO_ROOT = Path(__file__).resolve().parents[2]
TELEMETRY_EVENT = "hoglint_run"
SEND_TELEMETRY_FLAG = "--send-telemetry"
MAX_FINGERPRINTS = 100
# The hook writes the event to the child's stdin before the child reads it. A payload under the
# pipe buffer (64 KiB on Linux and macOS) never makes the hook wait, so a larger one is dropped.
MAX_PAYLOAD_BYTES = 32 * 1024
TELEMETRY_KEY_FILE = "hoglint-telemetry-key"
# The hex text of 32 random bytes.
TELEMETRY_KEY_LENGTH = 64

# The rule that reports a coupling across products and does not block (`report = "advisory"` in
# tools/hoglint/presets/posthog.toml). Its rows name the target after a verb: `<source> names
# <target>, ...`. Every target of the rule is in a product.
CROSSING_RULES = ("public-surface",)
TARGET_PRODUCT = re.compile(r" (?:names|uses|loads the model) (?P<product>products\.[A-Za-z_]\w*)\.")
ADVISORY_LINE = "hoglint (advisory, does not block) {rule} at {place}: {message}. {advice}"
CROSSING_ADVICE = (
    "If the facade of {product} exports this object, import it from the facade. "
    "If not, continue: CI records the coupling for the owners of {product}."
)
OTHER_ADVICE = "CI records it. `hoglint explain {rule}` says what it reports."


@dataclass(frozen=True)
class Block:
    """A line at the line start and the indented lines under it."""

    title: str
    lines: tuple[str, ...]


@dataclass(frozen=True)
class Row:
    """A new finding or a new unknown, with the lines Hoglint prints for it. `cause` is empty for
    a finding. A row without a path or without a line has no place on a changed line."""

    rule: str
    message: str
    path: str | None
    line: int | None
    lines: tuple[str, ...]
    cause: str = ""
    module: str | None = None
    owners: tuple[str, ...] = ()

    def place(self) -> str:
        if self.path is None:
            return self.module or "(no line)"
        return f"{self.path}:{self.line}" if self.line else self.path

    def is_full(self) -> bool:
        return any(line.lstrip().startswith("see: ") for line in self.lines)

    def advice(self) -> list[str]:
        return [line.strip() for line in self.lines if line.strip().startswith(ADVICE_STARTS)]

    def fingerprint(self) -> str:
        """A hash that stays the same when the finding's line moves, so that a later run can tell
        whether the finding is gone. It only goes to the local sender, which keys it again with
        the clone's secret before anything leaves the machine."""
        message = LINE_NUMBER.sub("", self.message)
        key = "\0".join([self.rule, self.path or self.module or "", message])
        return hashlib.sha256(key.encode()).hexdigest()


@dataclass(frozen=False)
class ChangedLines:
    """The lines a diff at zero context adds or edits, per file. A new file counts whole. `added`
    names the new files, because an empty new file has no `+++` line in the diff."""

    lines: dict[str, set[int]] = field(default_factory=dict)
    new_files: set[str] = field(default_factory=set)
    added_text: dict[str, list[str]] = field(default_factory=dict)
    removed_text: dict[str, list[str]] = field(default_factory=dict)

    @staticmethod
    def of(diff: str, added: list[str] | None = None) -> ChangedLines:
        changed = ChangedLines(new_files=set(added or []))
        path: str | None = None
        old_path: str | None = None
        is_new = False
        old_left = new_left = 0
        # git ends each diff line with `\n` alone. `splitlines` also splits on separators such as
        # U+2028 inside a line, which would throw off the hunk counts.
        for line in diff.split("\n"):
            # Inside a hunk every line is content, even one that looks like a header.
            if old_left or new_left:
                if line.startswith("-"):
                    old_left -= 1
                    if old_path is not None:
                        changed.removed_text.setdefault(old_path, []).append(line[1:])
                elif line.startswith("+"):
                    new_left -= 1
                    if path is not None:
                        changed.added_text.setdefault(path, []).append(line[1:])
                continue
            hunk = HUNK.match(line)
            if line.startswith("diff --git "):
                path, old_path, is_new = None, None, False
            elif line.startswith("new file mode"):
                is_new = True
            elif line.startswith("--- "):
                old_path = diff_path(line[4:], "a/")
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

    def ledger_lines_added(self) -> int:
        """The ledger rule lines the diff adds or raises the count of. A level line records a group
        that passes a level, which is no debt, and a lowered count is a fix."""
        removed = ledger_counts(self.removed_text.get(LEDGER_FILE, []))
        added = ledger_counts(self.added_text.get(LEDGER_FILE, []))
        return sum(1 for key, count in added.items() if count > removed.get(key, 0))


@dataclass(frozen=True)
class StagedChange:
    """What the hook reads from git: the staged diff, the staged names, and the exceptions file at
    HEAD and in the index."""

    lines: ChangedLines
    names: list[str]
    exceptions_before: str = ""
    exceptions_after: str = ""

    def alone(self, path: str) -> bool:
        return all(name == path for name in self.names)

    def stages_policy(self) -> bool:
        return any(name in POLICY_FILES or name.startswith(POLICY_DIRS) for name in self.names)

    def exceptions_added(self) -> int:
        """The exceptions the index holds and HEAD does not, compared as data, whatever the TOML
        spelling. A removed exception is a fix, like a lowered ledger count. When the text cannot
        be compared as data, a changed file counts as one new exception."""
        if EXCEPTIONS_FILE not in self.names:
            return 0
        if tomllib is None:
            return int(self.exceptions_before != self.exceptions_after)
        try:
            before = tomllib.loads(self.exceptions_before).get("exception", [])
            after = tomllib.loads(self.exceptions_after).get("exception", [])
        except tomllib.TOMLDecodeError:
            return 1
        return sum(1 for entry in after if entry not in before)


def module_files(module: str) -> list[str]:
    path = module.replace(".", "/")
    return [f"{path}.py", f"{path}/__init__.py"]


def ledger_counts(lines: list[str]) -> dict[str, int]:
    """Each ledger rule line's key and count. Comments and level lines are not debt."""
    out = {}
    for line in lines:
        fields = line.split("\t")
        if len(fields) < 2 or line.startswith(("#", "level:")) or not fields[-1].isdigit():
            continue
        out["\t".join(fields[:-1])] = int(fields[-1])
    return out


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


def escape_data(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(value: str) -> str:
    return escape_data(value).replace(":", "%3A").replace(",", "%2C")


def dedent(line: str) -> str:
    return line[2:] if line.startswith("  ") else line


def is_later_title(line: str) -> bool:
    return line.startswith(LATER_TITLES) or bool(ACCEPTED_TITLE.match(line))


def advice(row: Row) -> str:
    """What to do about an advisory row, which never blocks."""
    if row.rule not in CROSSING_RULES:
        return OTHER_ADVICE.format(rule=row.rule)
    target = TARGET_PRODUCT.search(row.message)
    product = target["product"] if target else "the target product"
    return CROSSING_ADVICE.format(product=product)


def runnable(text: str, hoglint: str) -> str:
    """hoglint's hints name the command `hoglint`, which is not on PATH when the hook found
    Hoglint in the flox venv, so the hints name the command the hook ran instead."""
    return text.replace("see: hoglint ", f"see: {hoglint} ").replace("`hoglint ", f"`{hoglint} ")


class FullView:
    """hoglint's full view (`--all`), read as blocks: the rows a change can own, the advisory
    count, the guard line and the problems that have no file."""

    def __init__(self, output: str) -> None:
        self.output = output
        self.blocks: list[Block] = []
        after_findings = False
        for line in output.splitlines():
            if not line.strip():
                continue
            if line.startswith(" ") and self.blocks:
                last = self.blocks[-1]
                self.blocks[-1] = Block(last.title, (*last.lines, line))
                continue
            if after_findings and not is_later_title(line):
                continue
            after_findings = after_findings or line.startswith(FINDINGS_TITLE)
            self.blocks.append(Block(line, ()))

    def block(self, title_start: str) -> Block | None:
        return next((block for block in self.blocks if block.title.startswith(title_start)), None)

    def is_report(self) -> bool:
        return self.block(FINDINGS_TITLE) is not None

    def first_line(self) -> str:
        return self.blocks[0].title if self.blocks else ""

    def findings(self) -> list[Row]:
        return self.rows_under(FINDINGS_TITLE)

    def advisory_rows(self) -> list[Row]:
        """Every row of the advisory rules, master's included, in the same format as a finding."""
        return self.rows_under(ADVISORY_TITLE)

    def advisory_rules(self) -> set[str]:
        return {row.rule for row in self.advisory_rows()}

    def rows_under(self, title_start: str) -> list[Row]:
        block = self.block(title_start)
        if block is None:
            return []
        entries: list[list[str]] = []
        for line in block.lines:
            if line.startswith("    ") and entries:
                entries[-1].append(dedent(line))
            else:
                entries.append([dedent(line)])
        rows = []
        for entry in entries:
            headline = HEADLINE.match(entry[0])
            if not headline:
                continue
            place = PLACE.match(entry[1]) if len(entry) > 1 else None
            site = SITE.match(place["site"]) if place else None
            path = site["path"] if site else None
            number = int(site["line"]) if site else None
            owners = tuple(owner.strip() for owner in place["owners"].split(",")) if place and place["owners"] else ()
            # A finding with no file, `at (no line)` or no place line at all, names its module.
            named = None if site else MODULE.match(headline["message"])
            module = named["module"] if named else None
            rows.append(
                Row(headline["rule"], headline["message"], path, number, tuple(entry), module=module, owners=owners)
            )
        return rows

    def unknowns(self) -> list[Row]:
        """The unknowns a change can own or that Hoglint caused, each with its own rule's ways out."""
        block = self.block(UNKNOWNS_TITLE)
        if block is None:
            return []
        rows = []
        for line in block.lines:
            unknown = UNKNOWN.match(dedent(line))
            if not unknown or unknown["cause"] not in (*CHANGE_CAUSES, EXTRACTOR_CAUSE):
                continue
            rest = unknown["rest"]
            at_line = UNKNOWN_AT_LINE.match(rest)
            at_file = None if at_line else UNKNOWN_AT_FILE.match(rest)
            if at_line:
                path, number, reason = at_line["path"], int(at_line["line"]), at_line["reason"]
                place = f"{path}:{number}"
            elif at_file:
                path, number, reason = at_file["path"], None, at_file["reason"]
                place = path
            else:
                path, number, reason, place = None, None, rest, ""
            guidance = self.unknown_guidance(unknown["rule"], place, reason)
            row = Row(unknown["rule"], reason, path, number, (dedent(line), *guidance), unknown["cause"])
            if row not in rows:
                rows.append(row)
        return rows

    def unknown_guidance(self, rule: str, place: str, reason: str) -> list[str]:
        """The why and the ways out of this rule's problem that lists this unknown's place."""
        row = f"  at {place}: {reason}" if place else f"  at {reason}"
        for block in self.blocks:
            if block.title.startswith(f"{rule}: ") and row in block.lines:
                return [line for line in block.lines if not line.startswith("  at ")]
        return []

    def rows(self) -> list[Row]:
        return [*self.findings(), *self.unknowns()]

    def rule_guidance(self, rule: str) -> list[str]:
        """The why, ways out and `see:` lines that the full view prints once, under the first
        finding of a rule."""
        for row in self.findings():
            if row.rule == rule and row.is_full():
                return [line for line in row.lines[1:] if not PLACE.match(line)]
        return [f"  see: hoglint explain {rule}"]

    def advisory_count(self) -> int:
        block = self.block(ADVISORY_TITLE)
        count = COUNT.search(block.title) if block is not None else None
        return int(count["count"]) if count else 0

    def guard(self) -> str | None:
        block = self.block(GUARD_START)
        return None if block is None else block.title

    def problems_without_file(self) -> list[Block]:
        """The problems the full view prints between its verdict and the findings, except the ones
        for unknowns, which come back as rows. compare prints its own sections before the verdict,
        so the list starts again at a verdict line."""
        out: list[Block] = []
        for block in self.blocks:
            if block.title.startswith(FINDINGS_TITLE):
                break
            if block.title.startswith("hoglint: "):
                out = []
                continue
            if block.title.startswith(SKIPPED_TITLES) or UNKNOWN_PROBLEM.match(block.title):
                continue
            out.append(block)
        return out

    def render(self, rows: list[Row]) -> list[str]:
        """Each row with Hoglint's lines for it; a finding rule's why and ways out once per rule."""
        out: list[str] = []
        explained: set[str] = set()
        for row in rows:
            out.extend(row.lines)
            if row.is_full():
                explained.add(row.rule)
            elif row.rule not in explained and not row.cause:
                out.extend(self.rule_guidance(row.rule))
                explained.add(row.rule)
            else:
                out.append(f"  see: hoglint explain {row.rule}")
        return out


class HookFilter:
    """Hook mode: a row on a changed line blocks the commit, and so do new ledger debt or a changed
    exception that come with other files. Everything else passes. An advisory row on a changed line
    gets one line above the verdict, so that the verdict stays the last thing the developer reads."""

    def __init__(self, output: str, stderr: str, status: int, change: StagedChange, hoglint: str = "hoglint") -> None:
        self.view = FullView(output)
        self.stderr = stderr.rstrip()
        self.status = status
        self.change = change
        self.hoglint = hoglint

    def could_not_run(self) -> bool:
        """Exit 3 says Hoglint could not run. Any other failing exit without a report means the
        same for the hook, and the commit continues."""
        return self.status == 3 or (self.status != 0 and not self.view.is_report())

    def judged_rows(self) -> list[Row]:
        """The rows Hoglint reports when it fails with a report. They are empty when it passes."""
        if self.status == 0 or self.could_not_run():
            return []
        return self.view.rows()

    def blocking_rows(self) -> list[Row]:
        return [row for row in self.judged_rows() if row.cause != EXTRACTOR_CAUSE and self.change.lines.covers(row)]

    @functools.cached_property
    def staged_advisory_rows(self) -> list[Row]:
        """Cached, because the full view lists every advisory row of master, and the verdict and
        the telemetry event both read them."""
        if self.could_not_run():
            return []
        return [row for row in self.view.advisory_rows() if self.change.lines.covers(row)]

    def verdict(self) -> tuple[int, str]:
        out = [self.stderr] if self.stderr else []
        blocking = self.blocking_rows()
        if self.status == 3:
            out.append(self.view.output.rstrip())
        elif self.could_not_run():
            out += [line for line in (self.view.first_line(), CONTINUES_LINE) if line]
        elif self.status == 0:
            out += self.advisory_lines()
            out += [block.title for block in self.view.blocks if block.title.startswith(("hoglint: ", "note: "))]
        else:
            out += self.advisory_lines()
            out += self.rows_text(blocking, [row for row in self.judged_rows() if row not in blocking])
        policy = self.policy_lines()
        out += policy
        text = "\n".join(line for line in out if line)
        return (1 if blocking or policy else 0), runnable(text, self.hoglint)

    def advisory_lines(self) -> list[str]:
        return [
            ADVISORY_LINE.format(rule=row.rule, place=row.place(), message=row.message, advice=advice(row))
            for row in self.staged_advisory_rows
        ]

    def ledger_lines_added(self) -> int:
        """hoglint judges ledger growth, and it knows a move from new debt. With a policy file
        staged it skips that check, so the staged ledger diff decides."""
        if self.change.stages_policy():
            return self.change.lines.ledger_lines_added()
        for problem in self.view.problems_without_file():
            growth = LEDGER_GROWTH.match(problem.title)
            if growth:
                return int(growth["count"])
        return 0

    def policy_lines(self) -> list[str]:
        """The lines that block new ledger debt or a new exception staged with other files."""
        out = []
        if self.ledger_lines_added() and not self.change.alone(LEDGER_FILE):
            out.append(LEDGER_LINE)
        if self.change.exceptions_added() and not self.change.alone(EXCEPTIONS_FILE):
            out.append(EXCEPTION_LINE)
        return out

    def outcome(self, code: int) -> str:
        if self.could_not_run():
            return "could_not_run"
        if code == 1:
            return "blocked"
        if self.judged_rows() or self.staged_advisory_rows:
            return "passed_with_findings"
        return "clean"

    def run_properties(self, code: int) -> dict[str, object]:
        """The `hoglint_run` event's properties that the verdict knows. Paths and messages stay
        local: a finding leaves only as its rule, its owners and its fingerprint."""
        blocking = self.blocking_rows()
        return {
            "outcome": self.outcome(code),
            "hoglint_status": self.status,
            "blocking_rules": dict(Counter(row.rule for row in blocking)),
            "advisory_rules": dict(Counter(row.rule for row in self.staged_advisory_rows)),
            "unknown_count": sum(1 for row in blocking if row.cause),
            "fingerprints": [row.fingerprint() for row in blocking][:MAX_FINGERPRINTS],
            "owners": sorted({owner for row in blocking for owner in row.owners}),
            "ledger_lines_added": self.ledger_lines_added(),
            "exceptions_added": self.change.exceptions_added(),
            "staged_file_count": len(self.change.names),
        }

    def rows_text(self, blocking: list[Row], rest: list[Row]) -> list[str]:
        out = self.view.render(blocking)
        guard = self.view.guard()
        if blocking and guard:
            out.append(guard)
        for problem in self.view.problems_without_file():
            out.extend([problem.title, *problem.lines])
        out += self.view.render([row for row in rest if row.cause == EXTRACTOR_CAUSE or row.path is None])
        if rest:
            count = "1 finding is" if len(rest) == 1 else f"{len(rest)} findings are"
            out.append(REST_LINE.format(count=count))
        if blocking:
            out.append(BLOCK_LINE.format(rule=blocking[0].rule))
        return out


def annotation(level: str, row: Row, title: str, message: str) -> str:
    properties = [f"file={escape_property(row.path or '')}"]
    if row.line:
        properties.append(f"line={row.line}")
    properties.append(f"title={escape_property(title)}")
    return f"::{level} {','.join(properties)}::{escape_data(message)}"


class ShadowReport:
    """CI mode: the rows on changed lines become annotations, and the summary lists every row. A
    row on a changed line is a warning, and an advisory row on a changed line is a notice, because
    it never blocks."""

    def __init__(self, output: str, stderr: str, status: int, changed: ChangedLines, base: str | None = None) -> None:
        self.view = FullView(output)
        self.stderr = stderr
        self.status = status
        self.changed = changed
        self.base = base

    def own_rows(self) -> list[Row]:
        return [row for row in self.view.rows() if self.changed.covers(row)]

    def other_rows(self) -> list[Row]:
        return [row for row in self.view.rows() if not self.changed.covers(row)]

    def own_advisory_rows(self) -> list[Row]:
        return [row for row in self.view.advisory_rows() if self.changed.covers(row)]

    def annotations(self) -> list[str]:
        # A blocking row carries Hoglint's why and fixes, because the diff is where the author reads it.
        out = [
            annotation("warning", row, f"hoglint {row.rule}", "\n".join([row.message, *row.advice()]))
            for row in self.own_rows()
        ]
        for row in self.own_advisory_rows():
            message = f"{row.message}. Does not block. {advice(row)}"
            out.append(annotation("notice", row, f"hoglint {row.rule} (advisory)", message))
        return out

    def compare_sections(self, titles: tuple[str, ...], advisory: bool) -> list[str]:
        """compare's sections with these titles, cut to the rows of the advisory rules or to the
        other rows. A compare row starts with its rule. compare lists an advisory rule's new rows
        with the rest, but they do not make compare fail."""
        advisory_rules = self.view.advisory_rules()
        out: list[str] = []
        for block in self.view.blocks:
            if not block.title.startswith(titles):
                continue
            rows = [line for line in block.lines if (line.split()[0] in advisory_rules) == advisory]
            if rows:
                out += [COUNT.sub(f"({len(rows)})", block.title), *first_rows(rows)]
        return out

    def review_sections(self) -> list[str]:
        out: list[str] = []
        for block in self.view.blocks:
            if (block.title.startswith(REVIEW_SECTIONS) or REVIEW_MARKER in block.title) and block.lines:
                out += [block.title, *first_rows(list(block.lines))]
        return out

    def problems(self) -> list[str]:
        """The problems that block and have no row: compare's failed base scan, then each of the
        check's problems with its why and fixes, which stay when a long list of stale lines is cut."""
        out = [block.title for block in self.view.blocks if block.title.startswith(BASE_FAILED)]
        for problem in self.view.problems_without_file():
            rows = [line for line in problem.lines if not line.strip().startswith(ADVICE_STARTS)]
            advice = [line for line in problem.lines if line.strip().startswith(ADVICE_STARTS)]
            out += [problem.title, *first_rows(rows), *advice]
        return out

    def did_not_run(self) -> str:
        """The first line Hoglint wrote, and the next one when the first only opens a list, such
        as `config error:`."""
        lines = [line.strip() for line in (self.view.output or self.stderr).splitlines() if line.strip()]
        first = " ".join(lines[:2]) if len(lines) > 1 and lines[0].endswith(":") else (lines or ["no output"])[0]
        return f"hoglint did not run (exit {self.status}): {first}"

    def intro(self, sections: list[str]) -> str:
        """What Hoglint's exit means for this check, and the sections that show why it failed."""
        command = f"hoglint compare --base {self.base}" if self.base else "hoglint check"
        exited = f"`{command}` exited {self.status}"
        if self.status == 0:
            return f"{exited}: nothing blocks."
        if not self.view.is_report():
            return f"{exited}."
        if not sections:
            return f"{exited}, and nothing in this summary explains it. The log holds hoglint's full output."
        listed = sections[0] if len(sections) == 1 else f"{', '.join(sections[:-1])} and {sections[-1]}"
        return f"{exited}. It fails this check on {listed}."

    def summary(self) -> str:
        if not self.view.is_report():
            return "\n".join([self.intro([]), "", *fenced([self.did_not_run()]), ""])
        problems = self.problems()
        growth = self.compare_sections(BLOCKING_SECTIONS, advisory=False)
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
            rendered = [*self.view.render(own[:SUMMARY_ROWS]), *more_rows(len(own))]
            parts += ["Rows on the lines this PR changes:", "", *fenced(rendered), ""]
        if not growth and not own:
            parts += ["- None.", ""]
        parts += ["**From this PR: reports only**", "", "These rows never block.", ""]
        compare_advisory = self.compare_sections(NEW_FINDINGS_SECTIONS, advisory=True)
        own_advisory = self.own_advisory_rows()
        if compare_advisory:
            parts += [*fenced(compare_advisory), ""]
        if own_advisory:
            advised = [line for row in own_advisory[:SUMMARY_ROWS] for line in (*row.lines, f"  {advice(row)}")]
            rendered = [*advised, *more_rows(len(own_advisory))]
            parts += ["Rows on the lines this PR changes:", "", *fenced(rendered), ""]
        if not compare_advisory and not own_advisory:
            parts += ["- None.", ""]
        review = [*self.compare_sections(LEDGER_SECTIONS, advisory=False), *self.review_sections()]
        parts += ["**From this PR: for a person's review**", "", "These rows do not block by themselves.", ""]
        parts += [*fenced(review), ""] if review else ["- None.", ""]
        parts += [OTHERS_HEADING, ""]
        if others:
            parts += ["These rows block as well. Each one is reached through other files, or comes from master.", ""]
        parts += fenced(first_rows(others)) if others else ["- None."]
        parts += ["", f"Advisory rows, which never block: {self.view.advisory_count()}.", ""]
        return "\n".join(line.replace("\t", " ") for line in parts)


def more_rows(total: int) -> list[str]:
    """The line that counts the rows a summary section leaves out; the log holds them all."""
    return [f"and {total - SUMMARY_ROWS} more (full list in the log)"] if total > SUMMARY_ROWS else []


def fenced(lines: list[str]) -> list[str]:
    """A text block. Hoglint echoes string literals from the code it reads, so the fence is longer
    than any backtick run in the lines, and no line can close it early."""
    longest = max((len(run) for line in lines for run in re.findall(r"`+", line)), default=0)
    fence = "`" * max(3, longest + 1)
    return [f"{fence}text", *lines, fence]


def first_rows(rows: list[str]) -> list[str]:
    return [*rows[:SUMMARY_ROWS], *more_rows(len(rows))]


def git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def git_names(*args: str) -> list[str]:
    return [name for name in git("diff", "--name-only", "-z", *args).split("\0") if name]


def git_file(revision: str) -> str:
    """A file at a revision, or empty text when it does not exist there."""
    result = subprocess.run(["git", "show", revision], capture_output=True, text=True)
    return result.stdout if result.returncode == 0 else ""


def git_diff(*args: str) -> str:
    """The diff at zero context, with fixed path prefixes whatever the user's git config says."""
    flags = ["-U0", "--inter-hunk-context=0", "-M", "--no-color", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/"]
    return git("-c", "core.quotePath=false", "diff", *flags, *args)


def read(path: Path | None) -> str:
    return path.read_text(errors="replace") if path is not None and path.exists() else ""


def duration_ms(started_ns: str | None) -> int | None:
    """Milliseconds since the hook started Hoglint. The shell passes an empty value when it could
    not read the clock."""
    if not started_ns or not started_ns.isdigit():
        return None
    return (time.time_ns() - int(started_ns)) // 1_000_000


def sender_env(telemetry_opt_out: str) -> dict[str, str]:
    """The hook sets POSTHOG_TELEMETRY_OPT_OUT=1 for every formatter it starts, which would also
    stop this event. The sender gets the developer's own value back instead."""
    env = dict(os.environ)
    env["HOGLI_GIT_HOOK"] = "pre-commit"
    env.pop("POSTHOG_TELEMETRY_OPT_OUT", None)
    if telemetry_opt_out:
        env["POSTHOG_TELEMETRY_OPT_OUT"] = telemetry_opt_out
    # The child has no terminal, so it reads the human verdict from HOGLI_ACTOR, as a nested
    # hogli command does.
    if any(os.isatty(fd) for fd in (0, 1, 2)):
        env["HOGLI_ACTOR"] = "human"
    return env


def start_sender(properties: dict[str, object], telemetry_opt_out: str) -> None:
    """Hand the event to a detached child process. The child pays for importing hogli and for the
    network, so the hook returns as soon as the child has its input. The child's output goes to
    /dev/null, because a harness that reads the commit's output waits for every process that
    holds the pipe open."""
    payload = json.dumps(properties).encode()
    if len(payload) > MAX_PAYLOAD_BYTES:
        return
    stderr = None if os.environ.get("HOGLI_DEBUG") == "1" else subprocess.DEVNULL
    child = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), SEND_TELEMETRY_FLAG],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=stderr,
        env=sender_env(telemetry_opt_out),
        cwd=REPO_ROOT,
        start_new_session=True,
    )
    assert child.stdin is not None
    child.stdin.write(payload)
    child.stdin.close()


def report_run(properties: dict[str, object], started_ns: str | None, telemetry_opt_out: str) -> None:
    """Telemetry must never change what the hook decides, so any error here is dropped."""
    try:
        start_sender({"surface": "hook", "duration_ms": duration_ms(started_ns), **properties}, telemetry_opt_out)
    except Exception:
        pass


def run_hook(args: argparse.Namespace) -> int:
    """Exit 0 lets the commit through and 1 blocks it. On any other exit the filter failed, and
    the hook lets the commit through."""
    names = git_names("--cached")
    lines = ChangedLines.of(git_diff("--cached"), git_names("--cached", "--diff-filter=A"))
    change = StagedChange(lines, names)
    if EXCEPTIONS_FILE in names:
        change = StagedChange(lines, names, git_file(f"HEAD:{EXCEPTIONS_FILE}"), git_file(f":{EXCEPTIONS_FILE}"))
    hook_filter = HookFilter(read(args.output), read(args.stderr), args.status, change, args.hoglint)
    code, text = hook_filter.verdict()
    if text:
        print(text)
    try:
        properties = hook_filter.run_properties(code)
    except Exception:
        return code
    report_run(properties, args.started_ns, args.telemetry_opt_out)
    return code


def git_text(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True).stdout.strip()


def write_key_file(path: Path, replace: bool) -> None:
    """Writes the key to a temporary file first and then links or moves it into place, so the key
    file never exists without its full content, even when the sender is killed half way or another
    worktree's sender writes at the same time."""
    temporary = path.with_name(f"{path.name}.{os.getpid()}")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as file:
        file.write(secrets.token_hex(32).encode())
    try:
        if replace:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
    except FileExistsError:
        pass
    finally:
        temporary.unlink(missing_ok=True)


def telemetry_key() -> bytes:
    """A random secret in the clone's common git directory, shared by its worktrees and never
    sent. Without it, a reader of the telemetry could hash a guessed path or branch name and
    match the result against the event. A damaged key file is replaced, because a short key makes
    the hashes guessable again."""
    path = Path(git_text("rev-parse", "--path-format=absolute", "--git-common-dir")) / TELEMETRY_KEY_FILE
    if not path.exists():
        write_key_file(path, replace=False)
    key = path.read_bytes()
    if len(key) == TELEMETRY_KEY_LENGTH:
        return key
    write_key_file(path, replace=True)
    return path.read_bytes()


def keyed(key: bytes, text: str, length: int) -> str:
    return hmac.new(key, text.encode(), hashlib.sha256).hexdigest()[:length]


def worktree_branch_key(key: bytes) -> str:
    """Groups the runs of one worktree and branch, because one person can run several agents in
    parallel under one anonymous id."""
    return keyed(key, f"{git_text('rev-parse', '--show-toplevel')}\0{git_text('branch', '--show-current')}", 16)


def installed_version(package: str) -> str | None:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version(package)
    except PackageNotFoundError:
        return None


def send_telemetry() -> int:
    """The detached child: send the event from stdin through hogli's telemetry client, under the
    same rules as every hogli event. The hook's last-resort `python3` may not have hogli, and then
    nothing is sent."""
    try:
        properties = json.load(sys.stdin)
        sys.path.insert(0, str(REPO_ROOT / "tools" / "hogli-commands"))
        from hogli import telemetry

        if not telemetry.is_active():
            return 0
        from hogli_commands.telemetry_props import invocation_identity_properties

        key = telemetry_key()
        properties.update(
            fingerprints=[keyed(key, fingerprint, 12) for fingerprint in properties.get("fingerprints", [])],
            hoglint_version=installed_version("hoglint"),
            worktree_branch_key=worktree_branch_key(key),
            os=platform.system(),
            **invocation_identity_properties(),
        )
        telemetry.track(TELEMETRY_EVENT, properties)
        telemetry.flush(timeout=10)
    except Exception as error:
        if os.environ.get("HOGLI_DEBUG") == "1":
            print(f"hoglint_run telemetry failed: {error}", file=sys.stderr)
    return 0


def report_findings(args: argparse.Namespace, changed: ChangedLines) -> None:
    output, stderr = read(args.output), read(args.stderr)
    report = ShadowReport(output, stderr, args.status, changed, args.base)
    print("::group::hoglint output")
    # Hoglint prints the PR's paths as they are, and a path may hold a line break followed by a
    # workflow command, so the runner reads no command until the echo ends.
    resume = secrets.token_hex(16)
    print(f"::stop-commands::{resume}")
    try:
        print(output.rstrip())
        print(stderr.rstrip())
    finally:
        print(f"::{resume}::")
        print("::endgroup::")
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with Path(summary_file).open("a") as summary:
            summary.write(report.summary())
    for annotation in report.annotations():
        print(annotation)


def run_ci(args: argparse.Namespace) -> int:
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("output", type=Path, nargs="?", help="file with hoglint's stdout, the full view (`--all`)")
    parser.add_argument("--stderr", type=Path, help="file with hoglint's stderr")
    parser.add_argument("--status", type=int, default=1, help="hoglint's exit code")
    parser.add_argument("--hook", action="store_true", help="filter by the staged diff and exit 1 to block")
    parser.add_argument("--hoglint", default="hoglint", help="hook: the command that ran hoglint, for the hints")
    parser.add_argument("--base", help="CI: the pull request's base commit, to find the lines it changes")
    parser.add_argument("--started-ns", help="hook: the time the hook started hoglint, from time.time_ns()")
    parser.add_argument(
        "--telemetry-opt-out",
        default="",
        help="hook: the developer's POSTHOG_TELEMETRY_OPT_OUT, before the hook sets its own",
    )
    parser.add_argument(SEND_TELEMETRY_FLAG, action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.send_telemetry:
        return send_telemetry()
    if not args.hook:
        return run_ci(args)
    try:
        return run_hook(args)
    except Exception as error:
        # Exit 1 blocks the commit, so a failure here must not end with Python's own exit 1.
        print(f"hoglint: could not compare the findings with the staged lines ({error}).")
        report_run({"outcome": "filter_failed", "hoglint_status": args.status}, args.started_ns, args.telemetry_opt_out)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
