#!/usr/bin/env python3
# ruff: noqa: T201 allow print statements
"""Hold the findings of one semgrep rule to a checked-in, per-file baseline.

The baseline lists each file that still has findings, with its finding count. The check fails
when a file has more findings than its baseline count (new debt), and also when it has fewer
(the baseline is stale). So the baseline only goes down, and each migration lowers it.

A file that semgrep reports an error for (a timeout, a parse error) can have missing findings, so
the check does not call its line stale, and `--update` does not lower its line. The check fails
on a file with an error, with or without a baseline line, because the scan could not show how many
findings it has. `--mentions` narrows that to the files whose text matches a pattern for what the
rule looks for, so a file the pinned semgrep cannot parse does not fail when it cannot contain a
finding.

The rule is intrafile and the counts are per file, so a file the diff does not touch cannot move
its own count. A pull request can therefore scan only the files it changes and judge only those:
`--scanned` names the paths the scan covered, and a baseline line outside that set is left alone
instead of reading as a migration. A path in the list that no longer exists (a deleted file) is
still judged at zero findings, so its baseline line has to go with the file.

    semgrep --config <rule>.yaml --json --output findings.json <paths>
    bin/semgrep_ratchet.py --findings findings.json --baseline <baseline>.txt
    bin/semgrep_ratchet.py --findings findings.json --baseline <baseline>.txt --update
    bin/semgrep_ratchet.py --findings findings.json --baseline <baseline>.txt --scanned scanned.txt
"""

import re
import sys
import json
import argparse
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path


@dataclass(frozen=True)
class RatchetResult:
    over: dict[str, tuple[int, int]] = field(default_factory=dict)
    stale: dict[str, tuple[int, int]] = field(default_factory=dict)
    # Fewer findings than the baseline in a file with a semgrep error. Not a stale line.
    unchecked: dict[str, tuple[int, int]] = field(default_factory=dict)
    # Files with a semgrep error, whose findings are unknown.
    unscanned: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.over and not self.stale and not self.unscanned


def count_findings(semgrep_output: dict) -> Counter[str]:
    return Counter(result["path"] for result in semgrep_output.get("results", []))


def error_paths(semgrep_output: dict) -> frozenset[str]:
    paths: set[str] = set()
    for error in semgrep_output.get("errors", []):
        if error.get("path"):
            paths.add(error["path"])
        paths.update(span["file"] for span in error.get("spans") or [] if span.get("file"))
    return frozenset(paths)


def error_messages(semgrep_output: dict, path: str) -> list[str]:
    messages = []
    for error in semgrep_output.get("errors", []):
        span_files = {span.get("file") for span in error.get("spans") or []}
        if error.get("path") == path or path in span_files:
            messages.append(as_log_text(str(error.get("message") or error.get("type") or "unknown error")))
    return messages


def as_log_text(text: str) -> str:
    # Semgrep quotes source text in parse errors, and the Actions runner reads `::name::` on any
    # output line as a workflow command, so the text is flattened to one line with `::` broken up.
    return " ".join(text.split()).replace("::", ": :")


def mentioning(paths: tuple[str, ...], pattern: re.Pattern[str]) -> tuple[str, ...]:
    return tuple(
        path for path in paths if Path(path).exists() and pattern.search(Path(path).read_text(errors="replace"))
    )


def parse_baseline(text: str) -> dict[str, int]:
    baseline: dict[str, int] = {}
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        path, _, count = line.rpartition(" ")
        if not path or not count.isdigit() or int(count) < 1:
            raise ValueError(f"Baseline line {line_number} is not '<path> <count>': {raw_line!r}")
        if path in baseline:
            raise ValueError(f"Baseline line {line_number} repeats {path}")
        baseline[path] = int(count)
    return baseline


def compare(
    findings: Counter[str],
    baseline: dict[str, int],
    incomplete: frozenset[str] = frozenset(),
    scanned: frozenset[str] | None = None,
) -> RatchetResult:
    """Judge findings against the baseline.

    `scanned` restricts the judgment to the paths the scan covered. A finding outside that set is
    still judged, so a scan that reaches further than it declared fails loudly instead of being
    dropped.
    """
    over: dict[str, tuple[int, int]] = {}
    stale: dict[str, tuple[int, int]] = {}
    unchecked: dict[str, tuple[int, int]] = {}
    paths = set(findings) | set(baseline)
    if scanned is not None:
        paths &= scanned | set(findings)
    for path in sorted(paths):
        found, allowed = findings.get(path, 0), baseline.get(path, 0)
        if found > allowed:
            over[path] = (found, allowed)
        elif found < allowed:
            (unchecked if path in incomplete else stale)[path] = (found, allowed)
    unscanned = tuple(sorted(incomplete))
    return RatchetResult(over=over, stale=stale, unchecked=unchecked, unscanned=unscanned)


def updated_findings(findings: Counter[str], baseline: dict[str, int], incomplete: frozenset[str]) -> Counter[str]:
    result = Counter(findings)
    for path in incomplete:
        if baseline.get(path, 0) > result.get(path, 0):
            result[path] = baseline[path]
    return result


def render_baseline(header: str, findings: Counter[str]) -> str:
    lines = [line for line in header.splitlines() if line.startswith("#")]
    lines += [f"{path} {count}" for path, count in sorted(findings.items())]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--findings", type=Path, required=True, help="semgrep --json output")
    parser.add_argument("--baseline", type=Path, required=True, help="the checked-in baseline file")
    parser.add_argument(
        "--scanned",
        type=Path,
        help="one path per line: judge only these, because the scan covered nothing else",
    )
    parser.add_argument(
        "--mentions",
        type=re.compile,
        help="fail a file semgrep could not scan only when its text matches this pattern",
    )
    parser.add_argument("--update", action="store_true", help="rewrite the baseline from the findings")
    args = parser.parse_args(argv)
    # A partial scan cannot write the whole baseline: the files it did not cover would vanish.
    if args.update and args.scanned:
        parser.error("--update cannot be combined with --scanned; rewrite the baseline from a full scan")

    semgrep_output = json.loads(args.findings.read_text())
    incomplete = error_paths(semgrep_output)
    if semgrep_output.get("errors"):
        print(f"semgrep reported {len(semgrep_output['errors'])} errors. The counts can be incomplete.")
    findings = count_findings(semgrep_output)
    baseline_text = args.baseline.read_text() if args.baseline.exists() else ""
    baseline = parse_baseline(baseline_text)

    if args.update:
        findings = updated_findings(findings, baseline, incomplete)
        args.baseline.write_text(render_baseline(baseline_text, findings))
        print(f"Wrote {sum(findings.values())} findings in {len(findings)} files to {args.baseline}")
        return 0

    scanned = frozenset(line for line in args.scanned.read_text().splitlines() if line) if args.scanned else None
    if scanned is not None:
        skipped = len(set(baseline) - (scanned | set(findings)))
        print(f"Scan covered {len(scanned)} path(s). {skipped} baseline file(s) outside it are not judged.")
    result = compare(findings, baseline, incomplete, scanned)
    if args.mentions is not None:
        result = replace(result, unscanned=mentioning(result.unscanned, args.mentions))
    if result.ok:
        compared = "the paths scanned" if scanned is not None else args.baseline
        print(f"{sum(findings.values())} findings in {len(findings)} files. They match {compared}.")
        return 0

    if result.over:
        print(f"New findings. Fix them, or add `# nosemgrep: <rule-id>` with a reason. Do not raise {args.baseline}.")
        new_paths = set(result.over)
        for item in semgrep_output.get("results", []):
            if item["path"] in new_paths:
                print(f"  {item['path']}:{item['start']['line']}: {item.get('check_id', '')}")
        for path, (found, allowed) in result.over.items():
            print(f"  {path}: {found} findings, baseline allows {allowed}")
    if result.unscanned:
        print("semgrep could not scan these files, so their findings are unknown. Fix the error or the file:")
        for path in result.unscanned:
            print(f"  {as_log_text(path)}")
            for message in error_messages(semgrep_output, path):
                print(f"    {message}")
    if result.stale:
        print(f"Fewer findings than {args.baseline} allows. Lower these lines (remove a line at 0):")
        for path, (found, allowed) in result.stale.items():
            print(f"  {path} {found}  (baseline: {allowed})")
    return 1


if __name__ == "__main__":
    sys.exit(main())
