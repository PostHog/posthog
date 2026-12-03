"""Keeps the Depot CI mirrors of the local actions in sync with their canonical copies.

A mirror equals its canonical action plus the delta recorded in `.depot/mirror-deltas/<name>.diff`,
or equals it exactly when no delta is recorded. A change made in only one copy changes the delta, so
the check fails until someone makes the change in both copies or records the new delta with `--record`.

The required `.github/workflows/shellcheck.yml` job runs this file with the runner's python3 before any
dependency install, and `hogli ci:preflight` imports it, so it must stay standard library only.
"""

from __future__ import annotations

import re
import sys
import difflib
import argparse
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
DELTAS_DIR = ".depot/mirror-deltas"
RECORD_COMMAND = "python3 tools/hogli-commands/hogli_commands/depot_mirrors.py --record"
# Depot resolves both `./.github/actions/<name>` and `./.depot/actions/<name>` from .depot/actions/<name>.
LOCAL_ACTION_USE = re.compile(r"""uses:\s*['"]?\./\.(?:github|depot)/actions/([A-Za-z0-9_-][A-Za-z0-9_.-]*)""")
# A delta masks the refs of the actions that both copies pin, so a bump of such a pin in both copies leaves the delta
# unchanged. The same-version check in `mirror_violations` still sees those refs.
ACTION_PIN = re.compile(
    r"""(?P<prefix>uses:\s*['"]?(?P<action>[\w.-]+/[\w.-]+)[^@\s'"]*@)(?P<ref>[^\s'"#]+)(?P<quote>['"]?)(?:[ \t]+#[ \t]*v?\d[\w.-]*)?"""
)


def mirror_names(root: Path) -> set[str]:
    # Every mirror directory counts, so a `uses:` path the pattern misses cannot hide a drifted mirror.
    used = {name for path in (root / ".depot").rglob("*.y*ml") for name in LOCAL_ACTION_USE.findall(path.read_text())}
    return used | {path.name for path in (root / ".depot/actions").iterdir() if path.is_dir()}


def _tracked_action_texts(root: Path) -> dict[str, str]:
    # Only tracked files count, so a local node_modules or editor backup never reaches a recorded delta.
    listing = subprocess.run(
        ["git", "ls-files", "-z", "--", ".github/actions/", ".depot/actions/"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    paths = [path for path in listing.stdout.decode().split("\0") if path and (root / path).is_file()]
    # Strict decoding, so an undecodable byte fails the check instead of matching as a replacement character.
    return {path: (root / path).read_bytes().decode() for path in paths}


def _anchored_diff(canonical: list[str], mirror: list[str], canonical_path: str, mirror_path: str) -> list[str]:
    """Returns the diff with the least context that makes each hunk's canonical lines occur once in the canonical file.
    The hunk headers carry no line numbers, so that unique context is what ties each delta line to its place."""
    context = 1
    while True:
        diff = list(difflib.unified_diff(canonical, mirror, canonical_path, mirror_path, n=context, lineterm=""))
        anchors: list[list[str]] = []
        for line in diff[2:]:
            if line.startswith("@@"):
                anchors.append([])
            elif line[:1] in " -":
                anchors[-1].append(line[1:])
        if context >= len(canonical) or all(_occurrences(canonical, anchor) <= 1 for anchor in anchors):
            return ["@@" if line.startswith("@@") else line for line in diff]
        context += 1


def _occurrences(lines: list[str], block: list[str]) -> int:
    return sum(lines[start : start + len(block)] == block for start in range(len(lines) - len(block) + 1))


def _mirror_delta(texts: dict[str, str], name: str) -> str:
    """Returns the mirror's diff from its canonical action, which a change made in both copies leaves the same.
    Lines split only on `\\n`: `str.splitlines()` also splits on `\\r` and `\\f`, which JavaScript reads differently."""
    canonical_dir, mirror_dir = f".github/actions/{name}/", f".depot/actions/{name}/"
    relative_paths = {path.removeprefix(d) for path in texts for d in (canonical_dir, mirror_dir) if path.startswith(d)}
    shared = _shared_pins(texts, name)

    def mask(text: str) -> str:
        return ACTION_PIN.sub(
            lambda pin: f"{pin['prefix']}<pin>{pin['quote']}" if pin["action"].lower() in shared else pin[0], text
        )

    lines: list[str] = []
    for path in sorted(relative_paths):
        lines += _anchored_diff(
            mask(texts.get(canonical_dir + path, "")).split("\n"),
            mask(texts.get(mirror_dir + path, "")).split("\n"),
            canonical_dir + path,
            mirror_dir + path,
        )
    return "".join(f"{line}\n" for line in lines)


def _shared_pins(texts: dict[str, str], name: str) -> dict[str, set[str]]:
    """Returns every ref of each action that both copies pin. An action that only one copy pins keeps its ref
    in the delta, because it has no other copy to stay in sync with."""
    canonical = _pin_refs(texts, f".github/actions/{name}/")
    mirror = _pin_refs(texts, f".depot/actions/{name}/")
    return {action: canonical[action] | mirror[action] for action in canonical.keys() & mirror.keys()}


def _pin_refs(texts: dict[str, str], directory: str) -> dict[str, set[str]]:
    refs: dict[str, set[str]] = {}
    for path, text in texts.items():
        if path.startswith(directory):
            for pin in ACTION_PIN.finditer(text):
                refs.setdefault(pin["action"].lower(), set()).add(pin["ref"])
    return refs


def mirror_violations(root: Path) -> list[str]:
    texts = _tracked_action_texts(root)
    names = mirror_names(root)
    violations = [
        f"{DELTAS_DIR}/{stale.name} records a delta for an action with no Depot mirror. Delete it."
        for stale in sorted((root / DELTAS_DIR).glob("*.diff"))
        if stale.stem not in names
    ]
    for name in sorted(names):
        canonical = f".github/actions/{name}/"
        mirror = f".depot/actions/{name}/"
        if not (root / mirror).is_dir():
            violations.append(f"A Depot file uses the {name} action, but {mirror} does not exist.")
            continue
        recorded = root / DELTAS_DIR / f"{name}.diff"
        expected = recorded.read_bytes().decode() if recorded.is_file() else ""
        if _mirror_delta(texts, name) != expected:
            delta = f"by more than {DELTAS_DIR}/{name}.diff" if expected else "and has no recorded delta"
            violations.append(
                f"{mirror} differs from {canonical} {delta}. Make the change in both copies, "
                f"or run `{RECORD_COMMAND} {name}` to record an intended delta."
            )
        violations += [
            f"{action} has more than one pin across {canonical} and {mirror}. Pin every use of it to the same version."
            for action, refs in sorted(_shared_pins(texts, name).items())
            if len(refs) > 1
        ]
    return violations


def record_deltas(root: Path, names: set[str]) -> None:
    texts = _tracked_action_texts(root)
    deltas_dir = root / DELTAS_DIR
    deltas_dir.mkdir(exist_ok=True)
    for name in names:
        recorded = deltas_dir / f"{name}.diff"
        if delta := _mirror_delta(texts, name):
            recorded.write_bytes(delta.encode())
        else:
            recorded.unlink(missing_ok=True)


def main(args: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Check the Depot action mirrors against their recorded deltas.")
    parser.add_argument("--record", nargs="+", metavar="MIRROR", help="rewrite these mirrors' recorded deltas")
    names = set(parser.parse_args(args).record or ())
    if names:
        if unknown := names - mirror_names(REPO_ROOT):
            parser.error(f"these actions have no Depot mirror: {', '.join(sorted(unknown))}")
        record_deltas(REPO_ROOT, names)
        return 0
    violations = mirror_violations(REPO_ROOT)
    sys.stdout.writelines(f"::error::{violation}\n" for violation in violations)
    if not violations:
        sys.stdout.write("The Depot action mirrors are in sync.\n")
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
