#!/usr/bin/env python3
# ruff: noqa: T201 allow print statements
"""Delete branches whose commits stay reachable without them.

The script deletes a branch in two cases only, and keeps every other branch whatever its age:

1. A pull request from it, opened in this repository by a member, a collaborator or an installed app,
   is merged, or was closed unmerged at least MIN_CLOSED_DAYS ago,
   and refs/pull/<n>/head points at the branch's exact commit.
   Anyone can open a pull request from a branch here, so a pull request from anyone else keeps the branch.
   GitHub keeps that ref after the branch is gone, and "Restore branch" on the pull request brings the branch back.
   A branch with activity after its last pull request closed, such as a restore, stays.
2. No pull request was ever opened from it, master contains every commit on it,
   and nothing happened on it for MIN_IDLE_DAYS.

So no commit becomes unreachable.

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
import http.client
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

OWNER, NAME = "PostHog", "posthog"
URL = f"https://github.com/{OWNER}/{NAME}"
MIN_CLOSED_DAYS = 30
# Someone may still be about to push to a branch they created from master recently.
MIN_IDLE_DAYS = 30
# The default branch, Trunk's queue branches, and prefixes that rulesets or other tools manage.
EXEMPT_BRANCHES = re.compile(r"^(main|master)$|^trunk-|^release|^graphite-base/|^security|^sec/|^fork-pr/|^gh-")
# A selection over this limit points to a bug in the rules, so the run deletes nothing.
MAX_DELETIONS_PER_RUN = 1000
PUSH_BATCH_SIZE = 50
GIT_TIMEOUT_SECONDS = 120
GIT_ATTEMPTS = 3
TRUSTED_AUTHOR_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}
PRS_PER_QUERY = 100
# Each alias compares a branch with master, which costs GitHub more than a plain lookup.
BRANCHES_PER_QUERY = 50
HTTP_ATTEMPTS = 3


@dataclass(frozen=True)
class PullRequest:
    number: int
    state: str
    closed_at: datetime | None
    head_ref: str
    head_oid: str
    is_cross_repository: bool
    author_association: str
    # Only an app installed in the organization can open a pull request here as a bot.
    author_is_app: bool


@dataclass(frozen=True)
class BranchHistory:
    name: str
    sha: str
    has_pull_request: bool
    # None where the run skipped the lookup, because an earlier check already keeps the branch.
    commits_not_in_master: int | None = None
    last_activity: datetime | None = None


@dataclass(frozen=True)
class DeadBranch:
    name: str
    sha: str
    pr: int | None


def select_dead_branches(
    branches: Mapping[str, str],
    pull_heads: Mapping[int, str],
    prs: Mapping[int, PullRequest],
    open_branches: set[str],
    now: datetime,
    last_activity: Mapping[str, datetime] | None = None,
) -> list[DeadBranch]:
    """Pass last_activity to also keep a branch that someone restored or pushed after its pull requests closed."""
    prs_by_sha: dict[str, list[int]] = {}
    for number, sha in pull_heads.items():
        prs_by_sha.setdefault(sha, []).append(number)

    dead = []
    for name, sha in sorted(branches.items()):
        if EXEMPT_BRANCHES.search(name) or name in open_branches:
            continue
        matches = [
            pr
            for pr in (prs.get(n) for n in sorted(prs_by_sha.get(sha, [])))
            if pr and pr.head_ref == name and pr.head_oid == sha and not pr.is_cross_repository
        ]
        # Every pull request from this commit must be done, so a recently closed one keeps its grace period.
        if not matches or not all(_is_done(pr, now) for pr in matches):
            continue
        trusted = next((pr for pr in matches if _is_trusted(pr)), None)
        if trusted is None:
            continue
        # Only a trusted pull request sets the cut-off, so an outsider's later one cannot move it past a restore.
        last_closed = max(pr.closed_at for pr in matches if pr.closed_at and _is_trusted(pr))
        if last_activity is not None and name in last_activity and last_activity[name] > last_closed:
            continue
        dead.append(DeadBranch(name, sha, trusted.number))
    return dead


def _is_trusted(pr: PullRequest) -> bool:
    return pr.author_is_app or pr.author_association in TRUSTED_AUTHOR_ASSOCIATIONS


def _is_done(pr: PullRequest, now: datetime) -> bool:
    if pr.state == "MERGED":
        return True
    return pr.state == "CLOSED" and pr.closed_at is not None and now - pr.closed_at >= timedelta(days=MIN_CLOSED_DAYS)


def select_merged_branches_without_pr(
    histories: Iterable[BranchHistory], open_branches: set[str], now: datetime
) -> list[DeadBranch]:
    return [
        DeadBranch(h.name, h.sha, None)
        for h in sorted(histories, key=lambda h: h.name)
        if not EXEMPT_BRANCHES.search(h.name)
        and h.name not in open_branches
        and not h.has_pull_request
        and h.commits_not_in_master == 0
        and h.last_activity is not None
        and now - h.last_activity >= timedelta(days=MIN_IDLE_DAYS)
    ]


def run_git(args: list[str], env: Mapping[str, str] | None = None) -> tuple[int, str, str]:
    # git hands the transfer to helper processes that can outlive it and hold the pipes open,
    # so a timeout kills the whole process group, not only git.
    process = subprocess.Popen(
        ["git", *args], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True
    )
    try:
        out, err = process.communicate(timeout=GIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        out, err = process.communicate()
        err += f"\ngit {args[0]} timed out after {GIT_TIMEOUT_SECONDS}s"
    return process.returncode, out, err


def ls_remote(*patterns: str) -> dict[str, str]:
    for attempt in range(1, GIT_ATTEMPTS + 1):
        code, out, err = run_git(["ls-remote", URL, *patterns])
        if code == 0:
            # git ends each record with LF only. str.splitlines() also splits on characters a ref name may hold.
            return {ref: sha for sha, ref in (line.split("\t", 1) for line in out.split("\n") if line)}
        print(f"ls-remote failed ({code}), attempt {attempt}:\n{err[-2000:]}", file=sys.stderr)
        time.sleep(10 * attempt)
    raise RuntimeError("git ls-remote kept failing")


def github_api(token: str, path: str, body: Mapping[str, str] | None = None) -> Any:
    request = urllib.request.Request(
        f"https://api.github.com/{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"},
    )
    # urllib copies ordinary headers onto a redirect to any host, so the token goes only to this one.
    request.add_unredirected_header("Authorization", f"bearer {token}")
    for attempt in range(1, HTTP_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.load(response)
        # OSError covers a reset connection, which GitHub sends when a heavy query runs long.
        except (OSError, http.client.HTTPException) as error:
            client_error = isinstance(error, urllib.error.HTTPError) and error.code < 500
            if client_error or attempt == HTTP_ATTEMPTS:
                raise
            time.sleep(10 * attempt)
    raise AssertionError("unreachable")


def graphql(token: str, body: str) -> dict:
    query = f'query {{ repository(owner: "{OWNER}", name: "{NAME}") {{ {body} }} }}'
    payload = github_api(token, "graphql", {"query": query})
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
            f"p{n}: pullRequest(number: {n}) {{ number state closedAt headRefName headRefOid isCrossRepository "
            "authorAssociation author { __typename } }"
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
                    author_association=node["authorAssociation"],
                    author_is_app=(node["author"] or {}).get("__typename") == "Bot",
                )
    return prs


def fetch_branch_histories(token: str, branches: Mapping[str, str]) -> list[BranchHistory]:
    """Each lookup runs only for the branches that the cheaper lookup before it did not already keep."""
    names = sorted(branches)
    histories: list[BranchHistory] = []
    for i in range(0, len(names), PRS_PER_QUERY):
        chunk = names[i : i + PRS_PER_QUERY]
        # A fork's pull request can share the name, so only a pull request from this repository counts.
        # A full page might hide one on the next page, so it counts as having a pull request.
        body = " ".join(
            f"p{j}: pullRequests(headRefName: {json.dumps(name)}, first: 100) "
            "{ pageInfo { hasNextPage } nodes { isCrossRepository } }"
            for j, name in enumerate(chunk)
        )
        repo = graphql(token, body)
        for j, name in enumerate(chunk):
            page = repo[f"p{j}"]
            has_pr = page["pageInfo"]["hasNextPage"] or any(not n["isCrossRepository"] for n in page["nodes"])
            histories.append(BranchHistory(name, branches[name], has_pr))

    without_pr = [h for h in histories if not h.has_pull_request]
    compared: dict[str, tuple[int, datetime]] = {}
    for i in range(0, len(without_pr), BRANCHES_PER_QUERY):
        batch = without_pr[i : i + BRANCHES_PER_QUERY]
        # compare(headRef: master) on the branch counts in behindBy the commits that the branch has and master lacks.
        body = " ".join(
            f"r{j}: ref(qualifiedName: {json.dumps('refs/heads/' + h.name)}) "
            '{ target { oid ... on Commit { committedDate } } compare(headRef: "master") { behindBy } }'
            for j, h in enumerate(batch)
        )
        repo = graphql(token, body)
        for j, h in enumerate(batch):
            ref = repo.get(f"r{j}")
            # No ref means the branch is gone. No comparison means it shares no history with master.
            # A different oid means the branch moved, so the comparison says nothing about the commit the lease names.
            if ref and ref["compare"] and ref["target"]["oid"] == h.sha:
                compared[h.name] = (ref["compare"]["behindBy"], datetime.fromisoformat(ref["target"]["committedDate"]))

    for i, h in enumerate(histories):
        if h.name not in compared:
            continue
        commits_not_in_master, committed_at = compared[h.name]
        last_activity = None
        if commits_not_in_master == 0:
            last_activity = max(fetch_last_activity(token, h.name) or committed_at, committed_at)
        histories[i] = replace(h, commits_not_in_master=commits_not_in_master, last_activity=last_activity)
    return histories


def fetch_last_activity(token: str, name: str) -> datetime | None:
    """The time of the newest push, creation or other event on the branch.

    GitHub keeps activity for a limited time, so None means nothing happened on the branch within that time.
    """
    ref_name = urllib.parse.quote(f"refs/heads/{name}", safe="")
    events = github_api(token, f"repos/{OWNER}/{NAME}/activity?ref={ref_name}&per_page=1")
    return datetime.fromisoformat(events[0]["timestamp"]) if events else None


def push_deletions(token: str, scratch: str, batch: list[DeadBranch]) -> set[str]:
    """Return the refs that the push reported as deleted."""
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
    code, out, err = run_git(["-C", scratch, "push", "--porcelain", URL, *leases, *deletes], env)
    if code != 0:
        print(f"push failed ({code}):\n{out[-2000:]}\n{err[-2000:]}", file=sys.stderr)
    # --porcelain prints "-<TAB>:<ref><TAB>[deleted]" for each ref it deleted.
    fields = (line.split("\t") for line in out.split("\n"))
    return {f[1].removeprefix(":") for f in fields if len(f) >= 2 and f[0] == "-"}


@dataclass
class Outcome:
    deleted: list[DeadBranch] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def recheck(token: str, candidates: list[DeadBranch], outcome: Outcome) -> list[DeadBranch]:
    """Apply the selection rules again just before the push, because a pull request can reopen or move mid-run."""
    open_branches = fetch_open_pr_branches(token)
    with_pr = [b for b in candidates if b.pr is not None]
    still_dead: set[str] = set()
    if with_pr:
        refs = ls_remote(*[f"refs/pull/{b.pr}/head" for b in with_pr])
        # ls-remote matches a pattern against the end of a ref, so a branch named x/refs/pull/7/head matches too.
        pull_heads = {int(ref.split("/")[2]): sha for ref, sha in refs.items() if ref.startswith("refs/pull/")}
        prs = fetch_prs(token, (b.pr for b in with_pr if b.pr is not None))
        branches = {b.name: b.sha for b in with_pr}
        activity = {b.name: t for b in with_pr if (t := fetch_last_activity(token, b.name))}
        now = datetime.now(UTC)
        still_dead = {d.name for d in select_dead_branches(branches, pull_heads, prs, open_branches, now, activity)}

    # git push resolves a refs/heads/<name> destination like a short name, so a branch or tag that ends in
    # /refs/heads/<name> makes the push refuse the whole batch, or delete that ref in place of a missing branch.
    # ls-remote matches the same suffix, so it lists every such look-alike.
    live = ls_remote(*[f"refs/heads/{b.name}" for b in candidates])
    batch = []
    for b in candidates:
        ref = f"refs/heads/{b.name}"
        lookalikes = [r for r in live if r != ref and r.endswith("/" + ref)]
        if live.get(ref) != b.sha or lookalikes:
            outcome.kept.append(f"{b.name}: missing, moved, or shadowed by {lookalikes}")
        elif b.name in open_branches:
            outcome.kept.append(f"{b.name}: a pull request opened during the run")
        elif b.pr is not None and b.name not in still_dead:
            outcome.kept.append(f"{b.name}: #{b.pr} no longer qualifies")
        else:
            batch.append(b)
    return batch


def delete(token: str, dead: list[DeadBranch], outcome: Outcome) -> None:
    """Push the deletions, then read the refs back, because GitHub can apply a push whose response never arrives."""
    with tempfile.TemporaryDirectory() as scratch:
        subprocess.run(["git", "init", "--quiet", scratch], check=True)
        for i in range(0, len(dead), PUSH_BATCH_SIZE):
            batch = recheck(token, dead[i : i + PUSH_BATCH_SIZE], outcome)
            if not batch:
                continue
            acknowledged = push_deletions(token, scratch, batch)
            after = ls_remote(
                *[f"refs/heads/{b.name}" for b in batch],
                *[f"refs/pull/{b.pr}/head" for b in batch if b.pr is not None],
            )
            for b in batch:
                current = after.get(f"refs/heads/{b.name}")
                if current == b.sha:
                    outcome.problems.append(f"{b.name}: still exists")
                elif current:
                    outcome.kept.append(f"{b.name}: moved to {current[:12]} during the run")
                else:
                    if b.pr is not None and after.get(f"refs/pull/{b.pr}/head") != b.sha:
                        outcome.problems.append(f"{b.name}: refs/pull/{b.pr}/head no longer holds {b.sha}")
                    if f"refs/heads/{b.name}" in acknowledged:
                        outcome.deleted.append(b)
                    else:
                        # Someone else deleted it during the run, or the push timed out before it reported.
                        outcome.kept.append(f"{b.name}: gone, but the push did not report deleting it")


def describe(b: DeadBranch) -> str:
    if b.pr is None:
        return f"`{b.name}` (no pull request, master has every commit)"
    return f"`{b.name}` ([#{b.pr}]({URL}/pull/{b.pr}))"


def write_summary(dry_run: bool, selected: list[DeadBranch], outcome: Outcome, note: str = "") -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    listed = selected if dry_run else outcome.deleted
    lines = [
        f"### Dead branches{' (dry run)' if dry_run else ''}",
        "",
        note
        or f"{len(selected)} selected, {len(outcome.deleted)} deleted, {len(outcome.kept)} kept, "
        f"{len(outcome.problems)} problems.",
        "",
        *[f"- problem: `{p}`" for p in outcome.problems],
        *[f"- kept: `{k}`" for k in outcome.kept],
        *[f"- {describe(b)}" for b in listed],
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

    now = datetime.now(UTC)
    # The activity lookup costs one request per branch, so it runs only for the branches the other rules select.
    candidates = select_dead_branches(branches, pull_heads, prs, open_branches, now)
    last_activity = {b.name: t for b in candidates if (t := fetch_last_activity(token, b.name))}
    selected = select_dead_branches(
        {b.name: b.sha for b in candidates}, pull_heads, prs, open_branches, now, last_activity
    )
    held_by_pr = {b.name for b in candidates}
    unchecked = {
        name: sha
        for name, sha in branches.items()
        if name not in held_by_pr and name not in open_branches and not EXEMPT_BRANCHES.search(name)
    }
    histories = fetch_branch_histories(token, unchecked)
    selected += select_merged_branches_without_pr(histories, open_branches, now)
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
