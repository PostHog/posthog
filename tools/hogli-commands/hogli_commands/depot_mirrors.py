"""Keeps the Depot CI mirrors of the local actions in sync with their canonical copies.

A mirror equals its canonical action plus the delta recorded in `.depot/mirror-deltas/<name>.diff`,
or equals it exactly when no delta is recorded. A canonical change that skips the mirror changes the
delta, so the check fails until the change is ported or the new delta is recorded with `--record`.

`.github/workflows/ci-depot-action-mirrors.yml` runs this file with the runner's python3 before any
dependency install, and `hogli ci:preflight` imports it, so it must stay standard library only.
"""

from __future__ import annotations

import re
import sys
import difflib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
DELTAS_DIR = ".depot/mirror-deltas"
RECORD_COMMAND = "python3 tools/hogli-commands/hogli_commands/depot_mirrors.py --record"
# Depot resolves both `./.github/actions/<name>` and `./.depot/actions/<name>` from .depot/actions/<name>.
LOCAL_ACTION_USE = re.compile(r"""uses:\s*['"]?\./\.(?:github|depot)/actions/([A-Za-z0-9_.-]+)""")
HUNK_HEADER = re.compile(r"^@@ .* @@$")


def used_mirrors(root: Path) -> set[str]:
    return {name for path in (root / ".depot").rglob("*.y*ml") for name in LOCAL_ACTION_USE.findall(path.read_text())}


def _file_texts(directory: Path) -> dict[str, str]:
    return {path.relative_to(directory).as_posix(): path.read_text() for path in directory.rglob("*") if path.is_file()}


def mirror_delta(root: Path, name: str) -> str:
    """The mirror's diff from its canonical action, without line numbers so a change ported to both leaves it unchanged."""
    canonical = _file_texts(root / ".github/actions" / name)
    mirror = _file_texts(root / ".depot/actions" / name)
    lines: list[str] = []
    for path in sorted(canonical.keys() | mirror.keys()):
        diff = difflib.unified_diff(
            canonical.get(path, "").splitlines(),
            mirror.get(path, "").splitlines(),
            f".github/actions/{name}/{path}",
            f".depot/actions/{name}/{path}",
            n=0,
            lineterm="",
        )
        lines.extend("@@" if HUNK_HEADER.match(line) else line for line in diff)
    return "".join(f"{line}\n" for line in lines)


def mirror_violations(root: Path) -> list[str]:
    violations: list[str] = []
    for name in sorted(used_mirrors(root)):
        canonical = f".github/actions/{name}/"
        mirror = f".depot/actions/{name}/"
        if not (root / mirror).is_dir():
            violations.append(f"A Depot file uses the {name} action, but {mirror} does not exist.")
            continue
        recorded = root / DELTAS_DIR / f"{name}.diff"
        expected = recorded.read_text() if recorded.is_file() else ""
        if mirror_delta(root, name) != expected:
            delta = f"by more than {DELTAS_DIR}/{name}.diff" if expected else "and has no recorded delta"
            violations.append(
                f"{mirror} differs from {canonical} {delta}. Port the change to both copies, "
                f"or run `{RECORD_COMMAND}` if the difference is intended."
            )
    return violations


def record_deltas(root: Path) -> None:
    deltas_dir = root / DELTAS_DIR
    deltas_dir.mkdir(exist_ok=True)
    for stale in deltas_dir.glob("*.diff"):
        stale.unlink()
    for name in used_mirrors(root):
        if delta := mirror_delta(root, name):
            (deltas_dir / f"{name}.diff").write_text(delta)


def main(args: list[str]) -> int:
    if args == ["--record"]:
        record_deltas(REPO_ROOT)
        return 0
    violations = mirror_violations(REPO_ROOT)
    sys.stdout.writelines(f"::error::{violation}\n" for violation in violations)
    if not violations:
        sys.stdout.write("The Depot action mirrors are in sync.\n")
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
