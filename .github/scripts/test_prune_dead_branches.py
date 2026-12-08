import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("prune_dead_branches.py")
spec = importlib.util.spec_from_file_location("prune_dead_branches", SCRIPT)
assert spec is not None and spec.loader is not None
prune = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prune)

NOW = datetime(2026, 12, 7, tzinfo=UTC)
SHA = "a" * 40
OTHER_SHA = "b" * 40
BRANCH = "someone/feature"


def closed_pr(**overrides):
    fields = {
        "number": 7,
        "state": "CLOSED",
        "closed_at": NOW - timedelta(days=prune.MIN_CLOSED_DAYS),
        "head_ref": BRANCH,
        "head_oid": SHA,
        "is_cross_repository": False,
        "author_association": "MEMBER",
        "author_is_app": False,
    }
    return prune.PullRequest(**{**fields, **overrides})


@pytest.mark.parametrize(
    "branch,pull_head,pr,open_branches,deleted",
    [
        ("merged", SHA, closed_pr(head_ref="merged", state="MERGED", closed_at=NOW), set(), True),
        ("closed at the age limit", SHA, closed_pr(head_ref="closed at the age limit"), set(), True),
        (BRANCH, SHA, closed_pr(closed_at=NOW - timedelta(days=prune.MIN_CLOSED_DAYS - 1)), set(), False),
        (BRANCH, OTHER_SHA, closed_pr(), set(), False),
        (BRANCH, SHA, closed_pr(head_oid=OTHER_SHA), set(), False),
        (BRANCH, SHA, closed_pr(head_ref="another/branch"), set(), False),
        (BRANCH, SHA, closed_pr(is_cross_repository=True), set(), False),
        (BRANCH, SHA, closed_pr(author_association="NONE"), set(), False),
        (BRANCH, SHA, closed_pr(author_association="CONTRIBUTOR"), set(), False),
        (
            "app branch",
            SHA,
            closed_pr(head_ref="app branch", author_association="NONE", author_is_app=True),
            set(),
            True,
        ),
        (BRANCH, SHA, closed_pr(state="OPEN", closed_at=None), set(), False),
        (BRANCH, SHA, closed_pr(), {BRANCH}, False),
        ("trunk-merge/pr-7/abc", SHA, closed_pr(head_ref="trunk-merge/pr-7/abc", state="MERGED"), set(), False),
        ("master", SHA, closed_pr(head_ref="master", state="MERGED"), set(), False),
    ],
)
def test_selects_only_branches_a_closed_pull_request_keeps(branch, pull_head, pr, open_branches, deleted):
    selected = prune.select_dead_branches(
        branches={branch: SHA},
        pull_heads={pr.number: pull_head},
        prs={pr.number: pr},
        open_branches=open_branches,
        now=NOW,
    )

    assert selected == ([prune.DeadBranch(branch, SHA, pr.number)] if deleted else [])


@pytest.mark.parametrize(
    "later_pr,last_activity,deleted",
    [
        (None, None, True),
        (None, NOW - timedelta(days=prune.MIN_CLOSED_DAYS + 11), True),
        (None, NOW - timedelta(days=1), False),
        (closed_pr(number=8, state="MERGED", closed_at=NOW), None, True),
        (closed_pr(number=8, closed_at=NOW - timedelta(days=1)), None, False),
        (
            closed_pr(number=8, closed_at=NOW - timedelta(days=prune.MIN_CLOSED_DAYS), author_association="NONE"),
            NOW - timedelta(days=prune.MIN_CLOSED_DAYS + 5),
            False,
        ),
    ],
)
def test_keeps_a_branch_that_a_later_pull_request_or_a_restore_still_uses(later_pr, last_activity, deleted):
    first_pr = closed_pr(closed_at=NOW - timedelta(days=prune.MIN_CLOSED_DAYS + 10))
    prs = [pr for pr in (first_pr, later_pr) if pr]
    selected = prune.select_dead_branches(
        branches={BRANCH: SHA},
        pull_heads={pr.number: SHA for pr in prs},
        prs={pr.number: pr for pr in prs},
        open_branches=set(),
        now=NOW,
        last_activity={BRANCH: last_activity} if last_activity else {},
    )

    assert selected == ([prune.DeadBranch(BRANCH, SHA, 7)] if deleted else [])


def test_a_branch_without_any_pull_request_is_kept():
    assert prune.select_dead_branches({BRANCH: SHA}, {}, {}, set(), NOW) == []


def idle_branch(**overrides):
    fields = {
        "name": BRANCH,
        "sha": SHA,
        "has_pull_request": False,
        "commits_not_in_master": 0,
        "last_activity": NOW - timedelta(days=prune.MIN_IDLE_DAYS),
    }
    return prune.BranchHistory(**{**fields, **overrides})


@pytest.mark.parametrize(
    "history,open_branches,deleted",
    [
        (idle_branch(), set(), True),
        (idle_branch(commits_not_in_master=1), set(), False),
        (idle_branch(commits_not_in_master=None), set(), False),
        (idle_branch(has_pull_request=True), set(), False),
        (idle_branch(last_activity=NOW - timedelta(days=prune.MIN_IDLE_DAYS - 1)), set(), False),
        (idle_branch(last_activity=None), set(), False),
        (idle_branch(), {BRANCH}, False),
        (idle_branch(name="release-1.0"), set(), False),
    ],
)
def test_deletes_a_branch_without_pull_request_only_when_master_has_every_commit(history, open_branches, deleted):
    selected = prune.select_merged_branches_without_pr([history], open_branches, NOW)

    assert selected == ([prune.DeadBranch(history.name, SHA, None)] if deleted else [])
