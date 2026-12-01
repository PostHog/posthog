"""Find agent instruction files that name repo paths which do not exist.

Run it to print the findings the baseline does not hold, or with --write-baseline to regenerate
the baseline. It reads only the git index and the instruction files, so it stays fast enough for
the pre-push hook.
"""

import os
import re
import sys
import bisect
import posixpath
import subprocess
from pathlib import Path, PurePosixPath

REPO_ROOT = Path(__file__).resolve().parents[3]
BASELINE = Path(__file__).with_name("agent_instruction_paths_baseline.txt")
REGENERATE = "python posthog/test/repo_invariants/agent_instruction_paths.py --write-baseline"

INSTRUCTION_FILE_NAMES = frozenset({"AGENTS.md", "CLAUDE.md"})
INSTRUCTION_DIRS = frozenset({".agents", ".claude"})
SYMLINK_MODE = "120000"

CODE_SPAN = re.compile(r"`([^`\s]+)`")
LINK_TARGET = re.compile(r"\]\(([^)\s]+)\)")
# Placeholders, globs, shell variables, URLs, absolute or home paths, and CLI flags name no repo path.
NOT_A_PATH = re.compile(r"[<>*{}$|()\[\]]|\.\.\.|^(?:[a-z]+:|/|~|@|-)")
# `api.py:emit_signal`, `views.py:120-140`, `test.py::TestClass`
SYMBOL_SUFFIX = re.compile(r"::.*$|:[\w.-]+$")


def _parent_dirs(paths: list[str]) -> frozenset[str]:
    dirs: set[str] = set()
    for path in paths:
        cut = path.rfind("/")
        while cut > 0 and path[:cut] not in dirs:
            dirs.add(path[:cut])
            cut = path.rfind("/", 0, cut)
    return frozenset(dirs)


class RepoPaths:
    def __init__(self, tracked: list[str], dir_links: dict[str, str] | None = None) -> None:
        self._sorted = sorted(tracked)
        self.dirs = _parent_dirs(tracked)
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


def _is_instruction_file(path: str) -> bool:
    parts = PurePosixPath(path).parts
    return parts[-1] in INSTRUCTION_FILE_NAMES or (path.endswith(".md") and bool(INSTRUCTION_DIRS & set(parts[:-1])))


def _git(*args: str, stdin: str | None = None, ok_codes: tuple[int, ...] = (0,)) -> list[str]:
    result = subprocess.run(["git", *args], cwd=REPO_ROOT, input=stdin, capture_output=True, text=True)
    if result.returncode not in ok_codes:
        raise RuntimeError(f"git {args[0]} failed: {result.stderr}")
    return result.stdout.splitlines()


def _repo_paths() -> tuple[RepoPaths, list[str]]:
    tracked: list[str] = []
    symlinks: set[str] = set()
    for line in _git("ls-files", "-s"):
        meta, path = line.split("\t", 1)
        tracked.append(path)
        if meta.startswith(SYMLINK_MODE):
            symlinks.add(path)
    dir_links = {
        link: posixpath.normpath(posixpath.join(posixpath.dirname(link), os.readlink(REPO_ROOT / link)))
        for link in symlinks
    }
    # Each symlinked CLAUDE.md shares its text with an AGENTS.md, so only regular files are read.
    return RepoPaths(tracked, dir_links), [path for path in tracked if path not in symlinks]


def scan() -> set[str]:
    paths, files = _repo_paths()
    found: set[tuple[str, str]] = set()
    for doc in files:
        # A deleted but unstaged file is still listed.
        if not _is_instruction_file(doc) or not (REPO_ROOT / doc).exists():
            continue
        text = (REPO_ROOT / doc).read_text(errors="ignore")
        for pattern, is_link in ((CODE_SPAN, False), (LINK_TARGET, True)):
            for match in pattern.finditer(text):
                dead = dead_reference(doc, match.group(1), is_link, paths)
                if dead:
                    found.add((doc, dead))
    # `git check-ignore` exits 1 when it ignores none of the paths.
    ignored = set(_git("check-ignore", "--stdin", stdin="\n".join({dead for _, dead in found}), ok_codes=(0, 1)))
    return {f"{doc}::{dead}" for doc, dead in found if dead not in ignored}


def read_baseline() -> set[str]:
    return {line for line in BASELINE.read_text().splitlines() if line and not line.startswith("#")}


def write_baseline() -> None:
    header = (
        "# Generated by agent_instruction_paths.py --write-baseline.\n"
        "# Add a path only when it is an example or lives in another repository.\n"
    )
    BASELINE.write_text(header + "".join(f"{entry}\n" for entry in sorted(scan())))


if __name__ == "__main__":
    if sys.argv[1:] == ["--write-baseline"]:
        write_baseline()
    else:
        for entry in sorted(scan() - read_baseline()):
            print(entry)  # noqa: T201
