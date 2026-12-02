#!/usr/bin/env python3
# ruff: noqa: T201 allow print statements
"""
Print the exact scope of a /designing-ui critique, audit or polish.

The scope decides which files a task may report on and change. Working it out here, not in the
agent, keeps it the same in every tool and every session.

Usage:
    python ui_scope.py changes [--base <ref>]           # UI files this branch changed
    python ui_scope.py screen <story-or-scene-file>     # one rendered page
    python ui_scope.py component <file-or-directory>    # one component or a set of them
    add --json for machine-readable output, --no-lint to skip the semgrep pass
"""

from __future__ import annotations

import os
import re
import sys
import json
import shutil
import argparse
import tempfile
import subprocess
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

UI_ROOTS = (
    re.compile(r"^frontend/src/"),
    re.compile(r"^products/[^/]+/frontend/"),
    re.compile(r"^packages/quill/packages/[^/]+/src/"),
)
UI_SUFFIXES = (".tsx", ".ts", ".scss", ".css")
SOURCE_SUFFIXES = (".tsx", ".ts")
SKIPPED_PARTS = ("/generated/", "/__mocks__/", "/test/", "/tests/")
SKIPPED_SUFFIXES = (".test.ts", ".test.tsx", ".d.ts")

# tsconfig.json "paths" that point into UI code. Package aliases resolve outside the scope on purpose.
ALIASES = {
    "~/": "frontend/src/",
    "lib/": "frontend/src/lib/",
    "scenes/": "frontend/src/scenes/",
    "products/": "products/",
}
IMPORT_RE = re.compile(r"""(?:from|import)\s*\(?\s*['"]([^'"]+)['"]""")
RESOLVE_SUFFIXES = (".tsx", ".ts", "/index.tsx", "/index.ts", ".scss", ".css", "")

UI_RULES = (
    "ui-color-must-use-a-token",
    "ui-click-handler-needs-a-button",
    "ui-icon-button-needs-a-name",
)
SEMGREP_WORKFLOW = ".github/workflows/ci-security.yaml"
APP_ROUTER = "frontend/src/scenes/App.tsx"
LARGE_CHANGESET = 200
SEMGREP_TIMEOUT_SECONDS = 120
# The scene skeleton, from frontend/src/layout/scenes/components/. See references/page-structure.md.
SKELETON_PARTS = ("SceneContent", "SceneTitleSection", "SceneSection", "SceneDivider")
STYLE_SUFFIXES = (".scss", ".css")


@dataclass(frozen=True)
class ScopedFile:
    path: str
    # Changed line ranges as [start, end]. None means the whole file is in scope.
    changed_lines: list[list[int]] | None = None


@dataclass(frozen=True)
class LintFinding:
    path: str
    line: int
    rule: str


@dataclass
class Scope:
    mode: str
    target: str
    base: str | None = None
    note: str = ""
    files: list[ScopedFile] = field(default_factory=list)
    stories: list[str] = field(default_factory=list)
    used_outside_scope: list[str] = field(default_factory=list)
    lint: list[LintFinding] = field(default_factory=list)
    lint_note: str = "skipped (--no-lint)"
    story_note: str = ""
    # Skeleton part -> files in scope that render it. Filled for a screen scope only.
    skeleton: dict[str, list[str]] | None = None


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout


def repo_root() -> Path:
    return Path(git(Path.cwd(), "rev-parse", "--show-toplevel").strip())


def is_ui_file(path: str) -> bool:
    if not path.endswith(UI_SUFFIXES) or path.endswith(SKIPPED_SUFFIXES):
        return False
    if any(part in f"/{path}" for part in SKIPPED_PARTS):
        return False
    return any(root.match(path) for root in UI_ROOTS)


def is_story(path: str) -> bool:
    return path.endswith((".stories.tsx", ".stories.ts"))


def relative(root: Path, path: Path) -> str:
    return path.resolve().relative_to(root).as_posix()


def target_path(root: Path, target: str) -> str:
    try:
        return relative(root, Path(target))
    except ValueError:
        sys.exit(f"{target} is not inside the repository at {root}")


def resolve_base(root: Path, base: str | None) -> str:
    """The merge-base of HEAD with base, so a stale local branch does not pull in other people's changes."""
    for ref in [base] if base else ["origin/master", "master"]:
        try:
            return git(root, "merge-base", "HEAD", ref).strip()
        except subprocess.CalledProcessError:
            continue
    sys.exit(f"could not find a merge-base with {base or 'origin/master or master'}; pass --base <ref>")


def resolve_import(root: Path, importer: str, spec: str) -> str | None:
    """The repo path an import points at, or None for a package or an unresolved path."""
    if spec.startswith("."):
        base = (root / importer).parent / spec
    else:
        prefix = next((alias for alias in ALIASES if spec.startswith(alias)), None)
        if prefix is None:
            return None
        base = root / ALIASES[prefix] / spec[len(prefix) :]
    for suffix in RESOLVE_SUFFIXES:
        candidate = Path(f"{base}{suffix}")
        if candidate.is_file():
            return relative(root, candidate)
    return None


def imports_of(root: Path, path: str) -> list[str]:
    if not path.endswith(SOURCE_SUFFIXES):
        return []
    text = (root / path).read_text(errors="ignore")
    resolved = (resolve_import(root, path, spec) for spec in IMPORT_RE.findall(text))
    return sorted({p for p in resolved if p})


def local_closure(root: Path, entries: list[str], in_bounds: Callable[[str], bool]) -> tuple[list[str], list[str]]:
    """Files reachable from entries through imports that stay in bounds, and the ones just outside them."""
    inside: set[str] = set()
    outside: set[str] = set()
    queue = list(entries)
    while queue:
        path = queue.pop()
        if path in inside:
            continue
        inside.add(path)
        for target in imports_of(root, path):
            if in_bounds(target):
                queue.append(target)
            elif is_ui_file(target):
                outside.add(target)
    return sorted(inside), sorted(outside - inside)


def stories_importing(root: Path, paths: list[str]) -> list[str]:
    """Story files anywhere in the UI roots that import one of paths."""
    wanted = set(paths)
    stems = {Path(p).stem for p in paths}
    stems |= {Path(p).parent.name for p in paths if Path(p).stem == "index"}
    if not stems:
        return []
    pattern = "|".join(re.escape(stem) for stem in sorted(stems))
    try:
        hits = git(root, "grep", "-l", "-E", f"['\"/]({pattern})['\"]", "--", "*.stories.tsx", "*.stories.ts")
    except subprocess.CalledProcessError:
        return []
    stories = set()
    for story in hits.split():
        if not is_ui_file(story):
            continue
        if wanted & set(imports_of(root, story)):
            stories.add(story)
    return sorted(stories)


def changed_ranges(root: Path, base: str) -> dict[str, list[list[int]]]:
    """Changed line ranges of every file in the diff, from one git call."""
    ranges: dict[str, list[list[int]]] = {}
    current = None
    for line in git(root, "diff", "-U0", base).splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
            if current:
                ranges.setdefault(current, [])
        elif current and line.startswith("@@"):
            match = re.match(r"^@@ [^+]*\+(\d+)(?:,(\d+))? @@", line)
            if match:
                start, length = int(match.group(1)), int(match.group(2) or 1)
                if length:
                    ranges[current].append([start, start + length - 1])
    return ranges


def scope_changes(root: Path, base: str | None) -> Scope:
    base = resolve_base(root, base)
    changed = git(root, "diff", "--name-only", "--diff-filter=d", base).split()
    untracked = git(root, "ls-files", "--others", "--exclude-standard").split()
    scope = Scope(mode="changes", target=f"diff against merge-base {base[:12]}", base=base)
    ranges = changed_ranges(root, base)
    for path in sorted(p for p in set(changed) | set(untracked) if is_ui_file(p)):
        lines = None if path in untracked else ranges.get(path, [])
        scope.files.append(ScopedFile(path, lines))
    if len(scope.files) > LARGE_CHANGESET:
        scope.note = (
            f"{len(scope.files)} files changed since {base[:12]}. If that is more than this branch changed, "
            "the base is stale: pass --base origin/master after a fetch."
        )
    paths = [f.path for f in scope.files]
    scope.stories = sorted({*filter(is_story, paths), *stories_importing(root, paths)})
    return scope


def scope_screen(root: Path, target: str) -> Scope:
    entry = target_path(root, target)
    if not (root / entry).is_file():
        sys.exit(f"screen takes a story or scene file, got: {target}")
    folder = Path(entry).parent
    if folder.name in ("stories", "__stories__"):
        folder = folder.parent
    boundary = folder.as_posix() + "/"
    entries = [entry]
    if is_story(entry) and APP_ROUTER in imports_of(root, entry):
        # A story that renders the whole app reaches its scene through the router, not an import,
        # so the components in the scene's folder are the screen.
        entries += [
            relative(root, p)
            for p in sorted((root / folder).glob("*"))
            if p.is_file() and is_ui_file(relative(root, p)) and not is_story(relative(root, p))
        ]
    files, outside = local_closure(root, entries, lambda p: p.startswith(boundary))
    scope = Scope(mode="screen", target=entry)
    scope.files = [ScopedFile(p) for p in files if is_ui_file(p)]
    scope.used_outside_scope = outside
    if is_story(entry):
        scope.stories = [entry]
    else:
        scope.stories = stories_importing(root, [entry]) or page_stories(root, Path(entry))
    scope.skeleton = skeleton_use(root, [f.path for f in scope.files])
    return scope


def skeleton_use(root: Path, paths: list[str]) -> dict[str, list[str]]:
    """Which files render each part of the scene skeleton."""
    use: dict[str, list[str]] = {part: [] for part in SKELETON_PARTS}
    for path in paths:
        if not path.endswith(".tsx") or is_story(path):
            continue
        text = (root / path).read_text(errors="ignore")
        for part in SKELETON_PARTS:
            if re.search(rf"<{part}[\s/>]", text):
                use[part].append(path)
    return use


def scope_component(root: Path, target: str) -> Scope:
    path = root / target_path(root, target)
    if path.is_dir():
        boundary = relative(root, path) + "/"
        entries = sorted(relative(root, p) for p in path.rglob("*") if p.is_file() and is_ui_file(relative(root, p)))
        files, outside = local_closure(root, entries, lambda p: p.startswith(boundary))
    elif path.is_file():
        entry = relative(root, path)
        folder, stem = Path(entry).parent, Path(entry).stem.lower()

        def own_file(p: str) -> bool:
            # The component's own stylesheet and logic, such as LemonBanner.scss and lemonBannerLogic.ts.
            candidate = Path(p)
            return candidate.parent == folder and (
                candidate.name.lower().startswith(stem) or candidate.suffix in STYLE_SUFFIXES
            )

        files, outside = local_closure(root, [entry], own_file)
    else:
        sys.exit(f"component takes a file or a directory, got: {target}")
    scope = Scope(mode="component", target=relative(root, path))
    scope.files = [ScopedFile(p) for p in files if is_ui_file(p) and not is_story(p)]
    scope.used_outside_scope = outside
    in_scope = [f.path for f in scope.files]
    scope.stories = sorted({*(p for p in files if is_story(p)), *stories_importing(root, in_scope)})
    if not scope.stories:
        scope.stories = page_stories(root, Path(scope.target))
        scope.story_note = "no story renders it alone; look at it inside these page stories"
    return scope


def page_stories(root: Path, target: Path) -> list[str]:
    """Stories next to a component that none imports. A scene story renders its parts through the app router."""
    folder = target if (root / target).is_dir() else target.parent
    folders = [folder, folder.parent] if folder.name in ("components", "stories") else [folder]
    stories = sorted(
        relative(root, p) for f in folders for p in (root / f).glob("*.stories.ts*") if is_ui_file(relative(root, p))
    )
    # Cohorts.tsx is shown by Cohorts.stories.tsx, not by the modal stories next to it.
    same_name = [story for story in stories if Path(story).name.split(".")[0] == target.name.split(".")[0]]
    return same_name or stories


def semgrep_command(root: Path) -> list[str] | None:
    """The semgrep version CI pins, run from uv's cache. None when it cannot be built.

    `--offline` means this script never downloads anything. The pre-push preflight uses the same
    command and the same tool directory, so `hogli ci:preflight --prepare-semgrep` fills the cache for both.
    """
    workflow = root / SEMGREP_WORKFLOW
    if not shutil.which("uv") or not workflow.is_file():
        return None
    pin = re.search(r"^\s*SEMGREP_IMAGE:\s*semgrep/semgrep:(\d+\.\d+\.\d+)@", workflow.read_text(), re.MULTILINE)
    return ["uv", "tool", "run", "--offline", "--from", f"semgrep=={pin.group(1)}", "semgrep"] if pin else None


def rules_dir(root: Path) -> Path:
    """The rules of the repo being scanned, or of the checkout this script lives in when that one lacks them."""
    for candidate in (root, Path(__file__).resolve().parents[4]):
        if (candidate / ".semgrep/rules/devex" / f"{UI_RULES[0]}.yaml").is_file():
            return candidate / ".semgrep/rules/devex"
    return root / ".semgrep/rules/devex"


def run_lint(root: Path, scope: Scope) -> None:
    """Run the ui-* rules on the files in scope. The scan only reads the working tree.

    CI compares against the base commit with `--baseline-commit`, which checks other commits out.
    A changes scope keeps the findings on changed lines instead, which needs no checkout.
    """
    configs = [rules_dir(root) / f"{rule}.yaml" for rule in UI_RULES]
    targets = [f.path for f in scope.files if f.path.endswith(SOURCE_SUFFIXES)]
    command = semgrep_command(root)
    if not targets:
        scope.lint_note = "no source files in scope"
        return
    if command is None or not all(c.is_file() for c in configs):
        scope.lint_note = "skipped: uv, the pinned semgrep version or the ui-* rules are not available here"
        return
    args = [*command, "--json", "--quiet", "--metrics=off"]
    for config in configs:
        args += ["--config", str(config)]
    with tempfile.TemporaryDirectory() as state:
        try:
            result = subprocess.run(
                [*args, *targets],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=SEMGREP_TIMEOUT_SECONDS,
                env={
                    **os.environ,
                    "UV_TOOL_DIR": str(root / ".flox/cache/uv-tools"),
                    "SEMGREP_LOG_FILE": str(Path(state) / "semgrep.log"),
                    "SEMGREP_SETTINGS_FILE": str(Path(state) / "settings.yml"),
                    "SEMGREP_ENABLE_VERSION_CHECK": "false",
                },
            )
        except (subprocess.TimeoutExpired, OSError) as error:
            scope.lint_note = f"skipped: semgrep did not run ({type(error).__name__})"
            return
    try:
        results = json.loads(result.stdout)["results"]
    except (json.JSONDecodeError, KeyError):
        # A tool that is missing from the offline cache exits non-zero with no JSON.
        scope.lint_note = (
            "skipped: semgrep is not cached. Run `hogli ci:preflight --prepare-semgrep` once, then run this again"
        )
        return
    changed = {f.path: f.changed_lines for f in scope.files}
    findings = set()
    for r in results:
        ranges = changed.get(r["path"])
        on_changed_line = ranges is None or any(a <= r["end"]["line"] and r["start"]["line"] <= b for a, b in ranges)
        if scope.mode != "changes" or on_changed_line:
            findings.add(LintFinding(r["path"], r["start"]["line"], r["check_id"].rsplit(".", 1)[-1]))
    scope.lint = sorted(findings, key=lambda f: (f.path, f.line, f.rule))
    scope.lint_note = "findings on changed lines" if scope.mode == "changes" else "all findings"


def format_ranges(ranges: list[list[int]] | None) -> str:
    if ranges is None:
        return "all (new file)"
    return ", ".join(f"{a}" if a == b else f"{a}-{b}" for a, b in ranges) or "deleted lines only"


def print_text(scope: Scope) -> None:
    print(f"Scope: {scope.mode} ({scope.target})")
    if scope.note:
        print(f"Note: {scope.note}")
    print(f"\nFiles in scope ({len(scope.files)}):")
    for f in scope.files:
        print(f"  {f.path}" + (f"  lines {format_ranges(f.changed_lines)}" if scope.mode == "changes" else ""))
    print(f"\nStories that render them ({len(scope.stories)}){': ' + scope.story_note if scope.story_note else ''}:")
    for story in scope.stories or ["none: render the running app instead, or list this under Not checked"]:
        print(f"  {story}")
    if scope.used_outside_scope:
        print(f"\nUsed by the files above, outside the scope ({len(scope.used_outside_scope)}):")
        for path in scope.used_outside_scope:
            print(f"  {path}")
    if scope.skeleton is not None:
        print("\nPage skeleton (references/page-structure.md):")
        for part, paths in scope.skeleton.items():
            names = ", ".join(Path(p).name for p in paths)
            print(f"  {part}: {names or 'not used'}")
    print(f"\nLint, ui-* rules ({scope.lint_note}): {len(scope.lint)}")
    for finding in scope.lint:
        print(f"  {finding.path}:{finding.line}  {finding.rule}")
    print("\nReport and change only the files in scope.")
    if scope.mode == "changes":
        print('A fail whose file:line is outside the changed lines goes under "Already there", not under Fails.')
    else:
        print("Files outside the scope are not reviewed. Name one only when a fail in scope comes from it.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=("changes", "screen", "component"))
    parser.add_argument("target", nargs="?", help="story or scene file for screen; file or directory for component")
    parser.add_argument("--base", help="ref to diff against for changes; default: merge-base with origin/master")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--no-lint", action="store_true")
    args = parser.parse_args()

    root = repo_root()
    if args.mode == "changes":
        scope = scope_changes(root, args.base)
    elif args.target is None:
        parser.error(f"{args.mode} needs a target")
    elif args.mode == "screen":
        scope = scope_screen(root, args.target)
    else:
        scope = scope_component(root, args.target)

    if not args.no_lint:
        run_lint(root, scope)
    if args.json:
        print(json.dumps(asdict(scope), indent=2))
    else:
        print_text(scope)


if __name__ == "__main__":
    main()
