import os
import re
import bisect
import posixpath
import subprocess
from datetime import date
from pathlib import Path, PurePosixPath

import pytest

from posthog.test.repo_invariants.ratchet import enforce_baseline

BASELINE = Path(__file__).with_name("agent_instruction_paths_baseline.txt")
BLOCKING_FROM = date(2026, 12, 8)
REGENERATE = "PYTHONPATH=. python posthog/test/repo_invariants/test_agent_instruction_paths.py"

INSTRUCTION_FILE_NAMES = frozenset({"AGENTS.md", "CLAUDE.md"})
INSTRUCTION_DIRS = frozenset({".agents", ".claude"})
SYMLINK_MODE = "120000"

CODE_SPAN = re.compile(r"`([^`\s]+)`")
LINK_TARGET = re.compile(r"\]\(([^)\s]+)\)")
# Placeholders, globs, shell variables, URLs, absolute or home paths, and CLI flags name no repo path.
NOT_A_PATH = re.compile(r"[<>*{}$|()\[\]]|\.\.\.|^(?:[a-z]+:|/|~|@|-)")
# `api.py:emit_signal`, `views.py:120-140`, `test.py::TestClass`
SYMBOL_SUFFIX = re.compile(r"::.*$|:[\w.-]+$")


class RepoPaths:
    def __init__(self, tracked: list[str], dir_links: dict[str, str] | None = None) -> None:
        self._sorted = sorted(tracked)
        self.dirs = frozenset(str(parent) for path in tracked for parent in PurePosixPath(path).parents)
        # git lists a symlinked directory as one entry, and nothing below it.
        self._dir_links = {link: target for link, target in (dir_links or {}).items() if target in self.dirs}

    def canonical(self, path: str) -> str:
        for link, target in self._dir_links.items():
            if path.startswith(f"{link}/"):
                return f"{target}/{path.removeprefix(f'{link}/')}"
        return path

    def exists(self, path: str) -> bool:
        if path in self.dirs:
            return True
        # A path may drop its extension (`frontend/src/types`) or stop at a migration number.
        suffixes = (".", "_") if PurePosixPath(path).name.isdigit() else (".",)
        index = bisect.bisect_left(self._sorted, path)
        return index < len(self._sorted) and (
            self._sorted[index] == path or self._sorted[index].startswith(tuple(path + s for s in suffixes))
        )


def dead_reference(doc: str, token: str, is_link: bool, paths: RepoPaths) -> str | None:
    if NOT_A_PATH.search(token):
        return None
    written = posixpath.normpath(SYMBOL_SUFFIX.sub("", token.split("#")[0]).rstrip("/.,;:"))
    if "/" not in written:
        return None
    target = paths.canonical(written)
    relative = paths.canonical(posixpath.normpath(posixpath.join(posixpath.dirname(doc), written)))
    # Agents read a path as written from the repo root, so a link written that way also resolves.
    if paths.exists(relative) or paths.exists(target):
        return None
    if is_link:
        return None if relative.startswith("..") else relative
    # A code span is flagged only when its first two segments exist. Otherwise it more often names a
    # path in another repository, or one relative to a directory the prose names. This misses a
    # reference into a product or package that was renamed as a whole.
    if str(PurePosixPath(*PurePosixPath(target).parts[:2])) not in paths.dirs:
        return None
    return target


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _is_instruction_file(path: str) -> bool:
    parts = PurePosixPath(path).parts
    return parts[-1] in INSTRUCTION_FILE_NAMES or (path.endswith(".md") and bool(INSTRUCTION_DIRS & set(parts[:-1])))


def _repo_paths(repo_root: Path) -> tuple[RepoPaths, list[str]]:
    listing = subprocess.run(["git", "ls-files", "-s"], cwd=repo_root, capture_output=True, text=True, check=True)
    tracked: list[str] = []
    symlinks: set[str] = set()
    for line in listing.stdout.splitlines():
        meta, path = line.split("\t", 1)
        tracked.append(path)
        if meta.startswith(SYMLINK_MODE):
            symlinks.add(path)
    dir_links = {
        link: posixpath.normpath(posixpath.join(posixpath.dirname(link), os.readlink(repo_root / link)))
        for link in symlinks
    }
    # Each symlinked CLAUDE.md shares its text with an AGENTS.md, so only regular files are read.
    return RepoPaths(tracked, dir_links), [path for path in tracked if path not in symlinks]


def _scan() -> set[str]:
    repo_root = _repo_root()
    paths, files = _repo_paths(repo_root)
    found: set[tuple[str, str]] = set()
    for doc in files:
        # A deleted but unstaged file is still listed.
        if not _is_instruction_file(doc) or not (repo_root / doc).exists():
            continue
        text = (repo_root / doc).read_text(errors="ignore")
        for pattern, is_link in ((CODE_SPAN, False), (LINK_TARGET, True)):
            for match in pattern.finditer(text):
                dead = dead_reference(doc, match.group(1), is_link, paths)
                if dead:
                    found.add((doc, dead))
    # `git check-ignore` exits 1 when it ignores none of the paths.
    check_ignore = subprocess.run(
        ["git", "check-ignore", "--stdin"],
        cwd=repo_root,
        input="\n".join({dead for _, dead in found}),
        capture_output=True,
        text=True,
    )
    if check_ignore.returncode not in (0, 1):
        raise RuntimeError(f"git check-ignore failed: {check_ignore.stderr}")
    ignored = set(check_ignore.stdout.splitlines())
    return {f"{doc}::{dead}" for doc, dead in found if dead not in ignored}


def _read_baseline() -> set[str]:
    return {line for line in BASELINE.read_text().splitlines() if line and not line.startswith("#")}


def write_baseline() -> None:
    header = (
        "# Generated by write_baseline() in test_agent_instruction_paths.py.\n"
        "# Grow it only for a path that is an example or lives in another repository.\n"
    )
    BASELINE.write_text(header + "".join(f"{entry}\n" for entry in sorted(_scan())))


def test_agent_instruction_files_name_paths_that_exist() -> None:
    # An agent follows a stale path in an instruction file over the code it can read.
    found = _scan()
    baseline = _read_baseline()

    added = sorted(found - baseline)
    removed = sorted(baseline - found)
    report = "\n".join([*(f"  + {entry}" for entry in added), *(f"  - {entry}" for entry in removed)])
    enforce_baseline(
        added=added,
        removed=removed,
        blocking_from=BLOCKING_FROM,
        message=(
            f"{BASELINE.name} no longer matches the repo.\n"
            "A '+' line is an agent instruction file that names a path that does not exist. "
            "Point it at the file's current location, or delete the reference. "
            "If the path is an example or lives in another repository, add the line to the baseline.\n"
            f"A '-' line now resolves or was removed, so the baseline must drop it. Run: {REGENERATE}\n"
            f"{report}"
        ),
    )


DOC = ".agents/skills/x/SKILL.md"


@pytest.mark.parametrize(
    "token,is_link,expected",
    [
        ("products/a/backend/gone.py", False, "products/a/backend/gone.py"),
        ("products/a/backend/gone/x.py", False, "products/a/backend/gone/x.py"),
        ("products/a/backend/api.py:emit", False, None),
        ("products/a/backend/api.py:", False, None),
        ("products/a/backend/api", False, None),
        ("products/a/backend/ap", False, "products/a/backend/ap"),
        ("products/a/backend/api_v2", False, "products/a/backend/api_v2"),
        ("products/a/migrations/0001", False, None),
        ("products/<name>/backend/gone.py", False, None),
        ("packages/browser/src/gone.ts", False, None),
        (".claude/skills/x/references/gone.md", False, ".agents/skills/x/references/gone.md"),
        ("references/gone.md", True, ".agents/skills/x/references/gone.md"),
        ("references/guide.md#section", True, None),
    ],
)
def test_dead_reference(token: str, is_link: bool, expected: str | None) -> None:
    paths = RepoPaths(
        [
            "products/a/backend/api.py",
            "products/a/backend/api_helpers.py",
            "products/a/migrations/0001_initial.py",
            DOC,
            ".agents/skills/x/references/guide.md",
        ],
        dir_links={".claude/skills": ".agents/skills"},
    )

    assert dead_reference(DOC, token, is_link, paths) == expected


if __name__ == "__main__":
    write_baseline()
