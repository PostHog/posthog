#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# ///
# ruff: noqa: T201 allow print statements
"""
Print one JSON line per review thread on merged PRs that touched the given directories.

Keeps threads that a person opened, and PostHog Review findings, with their reactions and first reply.

Usage:
    uv run collect_review_threads.py 2026-06-01 products/workflows rust/cymbal > threads.jsonl
"""

import re
import sys
import json
import subprocess
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = "PostHog/posthog"
REVIEW_BOT = "posthog[bot]"


def run(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=True).stdout


def merged_prs(root: Path, since: str, dirs: list[str]) -> list[int]:
    subjects = run("git", "log", f"--since={since}", "--format=%s", "--", *dirs, cwd=root)
    return sorted({int(n) for n in re.findall(r"\(#(\d+)\)$", subjects, re.MULTILINE)})


def threads(pr: int, prefixes: tuple[str, ...]) -> list[dict]:
    pages = json.loads(run("gh", "api", "--paginate", "--slurp", f"repos/{REPO}/pulls/{pr}/comments?per_page=100"))
    comments = [comment for page in pages for comment in page]
    replies = defaultdict(list)
    for comment in comments:
        if comment.get("in_reply_to_id"):
            replies[comment["in_reply_to_id"]].append(comment)
    return [
        {
            "url": comment["html_url"],
            "path": comment["path"],
            "author": comment["user"]["login"],
            "up": comment["reactions"]["+1"],
            "down": comment["reactions"]["-1"],
            "body": comment["body"][:800],
            "replies": len(replies[comment["id"]]),
            "first_reply": replies[comment["id"]][0]["body"][:400] if replies[comment["id"]] else "",
        }
        for comment in comments
        if not comment.get("in_reply_to_id")
        and (comment["user"]["type"] != "Bot" or comment["user"]["login"] == REVIEW_BOT)
        and comment["path"].startswith(prefixes)
    ]


def main(since: str, paths: list[str]) -> None:
    root = Path(run("git", "rev-parse", "--show-toplevel").strip())
    dirs = []
    for path in paths:
        resolved = Path(path).resolve()
        if not resolved.is_dir() or resolved == root or not resolved.is_relative_to(root):
            sys.exit(f"error: {path} is not a directory inside the repository")
        dirs.append(resolved.relative_to(root).as_posix())

    if not run("git", "log", "-1", f"--before={since}", "--format=%h", cwd=root):
        sys.exit(f"error: this clone's history does not reach {since}. Run 'git fetch --unshallow' first.")

    def collect(pr: int) -> list[dict]:
        try:
            return threads(pr, tuple(f"{d}/" for d in dirs))
        except subprocess.CalledProcessError as error:
            print(f"warning: skipped PR {pr}: {error.stderr.strip()[:200]}", file=sys.stderr)
            return []

    with ThreadPoolExecutor(max_workers=8) as pool:
        for pr_threads in pool.map(collect, merged_prs(root, since, dirs)):
            for thread in pr_threads:
                print(json.dumps(thread))


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2:])
