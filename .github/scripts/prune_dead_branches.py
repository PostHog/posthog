#!/usr/bin/env python3
# ruff: noqa: T201 allow print statements
"""Delete branches whose commits a closed pull request already keeps.

The script deletes a branch only when a pull request from it, opened in this repository,
is merged or has been closed for at least MIN_CLOSED_DAYS,
and refs/pull/<n>/head points at the branch's exact commit.
GitHub keeps that ref after the branch is gone, so no commit becomes unreachable,
and "Restore branch" on the pull request brings the branch back.
The script keeps every other branch, whatever its age.

It deletes with a git push and posts no comment, so it mentions nobody.

The job runs this with the runner's python3 before any install, so it uses only the standard library.
Set DRY_RUN=true to print the selection and delete nothing.
"""

import os
import re
import sys
import json
import time
import base64
import signal
import tempfile
import subprocess
import urllib.error
import urllib.request
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

OWNER, NAME = "PostHog", "posthog"
URL = f"https://github.com/{OWNER}/{NAME}"
MIN_CLOSED_DAYS = 30
# The default branch, Trunk's queue branches, and prefixes that rulesets or other tools manage.
EXEMPT_BRANCHES = re.compile(r"^(main|master)$|^trunk-|^release|^graphite-base/|^security|^sec/|^fork-pr/|^gh-")
# A selection over this limit points to a bug in the rules, so the run deletes nothing.
MAX_DELETIONS_PER_RUN = 1000
PUSH_BATCH_SIZE = 50
# Sized so that MAX_DELETIONS_PER_RUN / PUSH_BATCH_SIZE pushes at this timeout fit inside the job's timeout-minutes.
PUSH_TIMEOUT_SECONDS = 120
PRS_PER_QUERY = 100
GRAPHQL_ATTEMPTS = 3


@dataclass(frozen=True)
class PullRequest:
    number: int
    state: str
    closed_at: datetime | None
    head_ref: str
    head_oid: str
    is_cross_repository: bool


@dataclass(frozen=True)
class DeadBranch:
    name: str
    sha: str
    pr: int


def select_dead_branches(
    branches: Mapping[str, str],
    pull_heads: Mapping[int, str],
    prs: Mapping[int, PullRequest],
    open_branches: set[str],
    now: datetime,
) -> list[DeadBranch]:
    prs_by_sha: dict[str, list[int]] = {}
    for number, sha in pull_heads.items():
        prs_by_sha.setdefault(sha, []).append(number)

    dead = []
    for name, sha in sorted(branches.items()):
        if EXEMPT_BRANCHES.search(name) or name in open_branches:
            continue
        for number in sorted(prs_by_sha.get(sha, [])):
            pr = prs.get(number)
            if pr and pr.head_ref == name and pr.head_oid == sha and not pr.is_cross_repository and _is_done(pr, now):
                dead.append(DeadBranch(name, sha, number))
                break
    return dead


def _is_done(pr: PullRequest, now: datetime) -> bool:
    if pr.state == "MERGED":
        return True
    return pr.state == "CLOSED" and pr.closed_at is not None and now - pr.closed_at >= timedelta(days=MIN_CLOSED_DAYS)


def ls_remote(*patterns: str) -> dict[str, str]:
    out = subprocess.run(["git", "ls-remote", URL, *patterns], capture_output=True, text=True, check=True).stdout
    return {ref: sha for sha, ref in (line.split("\t") for line in out.splitlines())}


def graphql(token: str, body: str) -> dict:
    query = f'query {{ repository(owner: "{OWNER}", name: "{NAME}") {{ {body} }} }}'
    request = urllib.request.Request(
        "https://api.github.com/graphql",
        data=json.dumps({"query": query}).encode(),
        headers={"Authorization": f"bearer {token}", "Content-Type": "application/json"},
    )
    for attempt in range(1, GRAPHQL_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                payload = json.load(response)
            break
        except urllib.error.URLError as error:
            client_error = isinstance(error, urllib.error.HTTPError) and error.code < 500
            if client_error or attempt == GRAPHQL_ATTEMPTS:
                raise
            time.sleep(10 * attempt)
    # A pull ref can outlive its pull request. GraphQL then returns a null alias and a NOT_FOUND error.
    errors = [e for e in payload.get("errors", []) if e.get("type") != "NOT_FOUND"]
    if errors:
        raise RuntimeError(f"GraphQL errors: {errors}")
    return payload["data"]["repository"]


def fetch_open_pr_branches(token: str) -> set[str]:
    """Branches that an open pull request uses as its head or its base."""
    branches: set[str] = set()
    after = ""
    while True:
        page = graphql(
            token,
            f"pullRequests(states: OPEN, first: 100{after}) "
            "{ pageInfo { hasNextPage endCursor } nodes { headRefName baseRefName isCrossRepository } }",
        )["pullRequests"]
        for pr in page["nodes"]:
            branches.add(pr["baseRefName"])
            if not pr["isCrossRepository"]:
                branches.add(pr["headRefName"])
        if not page["pageInfo"]["hasNextPage"]:
            return branches
        after = f", after: {json.dumps(page['pageInfo']['endCursor'])}"


def fetch_prs(token: str, numbers: Iterable[int]) -> dict[int, PullRequest]:
    ordered = sorted(numbers)
    prs = {}
    for i in range(0, len(ordered), PRS_PER_QUERY):
        body = " ".join(
            f"p{n}: pullRequest(number: {n}) {{ number state closedAt headRefName headRefOid isCrossRepository }}"
            for n in ordered[i : i + PRS_PER_QUERY]
        )
        for node in graphql(token, body).values():
            if node:
                prs[node["number"]] = PullRequest(
                    number=node["number"],
                    state=node["state"],
                    closed_at=datetime.fromisoformat(node["closedAt"]) if node["closedAt"] else None,
                    head_ref=node["headRefName"],
                    head_oid=node["headRefOid"],
                    is_cross_repository=node["isCrossRepository"],
                )
    return prs


def push_deletions(token: str, scratch: str, batch: list[DeadBranch]) -> None:
    # The lease makes GitHub refuse to delete a branch that moved after this run selected it.
    # The push is not atomic, so that refusal keeps only that branch and the rest of the batch goes ahead.
    leases = [f"--force-with-lease=refs/heads/{b.name}:{b.sha}" for b in batch]
    deletes = [f":refs/heads/{b.name}" for b in batch]
    env = {
        **os.environ,
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": "AUTHORIZATION: basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode(),
    }
    # git hands the transfer to helper processes that can outlive it and hold the pipes open,
    # so a timeout has to kill the whole process group, not only git.
    process = subprocess.Popen(
        ["git", "-C", scratch, "push", "--porcelain", URL, *leases, *deletes],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out, err = process.communicate(timeout=PUSH_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        out, err = process.communicate()
        err += f"\npush timed out after {PUSH_TIMEOUT_SECONDS}s"
    if process.returncode != 0:
        print(f"push failed ({process.returncode}):\n{out[-2000:]}\n{err[-2000:]}", file=sys.stderr)


@dataclass
class Outcome:
    deleted: list[DeadBranch] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def delete(token: str, dead: list[DeadBranch], outcome: Outcome) -> None:
    """Push the deletions, then read the refs back, because GitHub can apply a push whose response never arrives."""
    with tempfile.TemporaryDirectory() as scratch:
        subprocess.run(["git", "init", "--quiet", scratch], check=True)
        for i in range(0, len(dead), PUSH_BATCH_SIZE):
            # A pull request reopened since the selection must keep its branch, so check again just before the push.
            open_branches = fetch_open_pr_branches(token)
            batch = []
            for b in dead[i : i + PUSH_BATCH_SIZE]:
                if b.name in open_branches:
                    outcome.kept.append(f"{b.name}: a pull request opened during the run")
                else:
                    batch.append(b)
            if not batch:
                continue
            push_deletions(token, scratch, batch)
            after = ls_remote(*[f"refs/heads/{b.name}" for b in batch], *[f"refs/pull/{b.pr}/head" for b in batch])
            for b in batch:
                current = after.get(f"refs/heads/{b.name}")
                if current == b.sha:
                    outcome.problems.append(f"{b.name}: still exists")
                elif current:
                    outcome.kept.append(f"{b.name}: moved to {current[:12]} during the run")
                else:
                    outcome.deleted.append(b)
                    if after.get(f"refs/pull/{b.pr}/head") != b.sha:
                        outcome.problems.append(f"{b.name}: refs/pull/{b.pr}/head no longer holds {b.sha}")


def write_summary(dry_run: bool, selected: list[DeadBranch], outcome: Outcome, note: str = "") -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    listed = selected if dry_run else outcome.deleted
    lines = [
        f"### Branches of closed pull requests{' (dry run)' if dry_run else ''}",
        "",
        note
        or f"{len(selected)} selected, {len(outcome.deleted)} deleted, {len(outcome.kept)} kept, "
        f"{len(outcome.problems)} problems.",
        "",
        *[f"- problem: `{p}`" for p in outcome.problems],
        *[f"- kept: `{k}`" for k in outcome.kept],
        *[f"- `{b.name}` ([#{b.pr}]({URL}/pull/{b.pr}))" for b in listed],
    ]
    with open(path, "a") as f:
        f.write("\n".join(lines) + "\n")


def main() -> int:
    token = os.environ["GH_TOKEN"]
    dry_run = os.environ.get("DRY_RUN", "").lower() == "true"

    refs = ls_remote("refs/heads/*", "refs/pull/*/head")
    branches = {ref.removeprefix("refs/heads/"): sha for ref, sha in refs.items() if ref.startswith("refs/heads/")}
    pull_heads = {int(ref.split("/")[2]): sha for ref, sha in refs.items() if ref.startswith("refs/pull/")}
    branch_shas = set(branches.values())
    open_branches = fetch_open_pr_branches(token)
    prs = fetch_prs(token, (n for n, sha in pull_heads.items() if sha in branch_shas))

    selected = select_dead_branches(branches, pull_heads, prs, open_branches, datetime.now(UTC))
    for b in selected:
        print(f"{'would delete' if dry_run else 'delete'} {b.name} (#{b.pr}, {b.sha[:12]})")

    outcome = Outcome()
    if len(selected) > MAX_DELETIONS_PER_RUN:
        note = f"{len(selected)} branches selected, over the {MAX_DELETIONS_PER_RUN} limit, so nothing was deleted."
        print(note, file=sys.stderr)
        write_summary(dry_run, [], outcome, note)
        return 1
    if dry_run:
        write_summary(dry_run, selected, outcome)
        return 0

    try:
        delete(token, selected, outcome)
    finally:
        print(
            f"selected={len(selected)} deleted={len(outcome.deleted)} kept={len(outcome.kept)} "
            f"problems={len(outcome.problems)}"
        )
        for line in outcome.kept + outcome.problems:
            print(line, file=sys.stderr)
        write_summary(dry_run, selected, outcome)
    return 1 if outcome.problems else 0


if __name__ == "__main__":
    sys.exit(main())
