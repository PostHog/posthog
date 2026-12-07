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


def test_a_branch_without_any_pull_request_is_kept():
    assert prune.select_dead_branches({BRANCH: SHA}, {}, {}, set(), NOW) == []
