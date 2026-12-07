#!/usr/bin/env python3
# ruff: noqa: T201 allow print statements
"""Fail when a branch changes posthog-cli, the Rust CLI in `cli/`.

posthog-cli is deprecated in favor of hog (`hog/`), so `cli/` takes no new work. CI skips this
check on a pull request with the `posthog-cli-maintenance` label, for the deprecation notices,
security fixes and the folder's removal, which Team Growth agrees to in the pull request. See
`.agents/skills/developing-the-cli/SKILL.md`.

    check-posthog-cli-frozen.py --against origin/master [--committed]
"""

from __future__ import annotations

import sys
import argparse
import subprocess

FROZEN = "cli/"
MAINTENANCE_LABEL = "posthog-cli-maintenance"


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def _paths(*args: str) -> list[str]:
    return [path for path in _git(*args).split("\0") if path]


def _changed(args: argparse.Namespace, merge_base: str) -> list[str]:
    """Paths this branch adds, edits or removes under `cli/`, including files moved out of it."""
    head = ["HEAD"] if args.committed else []
    changed = _paths("diff", "-z", "--name-only", merge_base, *head, "--", FROZEN)
    if args.committed:
        return changed
    # `git diff` ignores untracked files, and a new file is often still untracked.
    return changed + _paths("ls-files", "-z", "--others", "--exclude-standard", "--", FROZEN)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--against", default="origin/master", help="diff base ref")
    parser.add_argument("--committed", action="store_true", help="check commits only, not the working tree")
    args = parser.parse_args()

    try:
        merge_base = _git("merge-base", args.against, "HEAD").strip()
    except subprocess.CalledProcessError:
        print(f"No merge base with {args.against}, so the posthog-cli check did not run.", file=sys.stderr)
        return 2

    changed = sorted(set(_changed(args, merge_base)))
    if not changed:
        return 0

    print("This branch changes posthog-cli, which is frozen:")
    for path in changed:
        print(f"  {path}")
    print(
        "\nposthog-cli is deprecated in favor of hog, so make the change in `hog/` instead.\n"
        "A deprecation notice, a security fix or removing `cli/` needs Team Growth to agree in the\n"
        f"pull request. Then add the `{MAINTENANCE_LABEL}` label and push again: a re-run keeps the old labels.\n"
        "See `.agents/skills/developing-the-cli/SKILL.md`."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
