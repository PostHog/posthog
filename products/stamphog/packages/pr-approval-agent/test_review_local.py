"""Tests for the offline review entrypoint's context handling."""

import sys
import json
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
import time_machine
from unittest.mock import MagicMock

# review_local pulls in review_pr, whose reviewer.py imports claude_agent_sdk (installed by
# `uv run`, not the test venv). Stub it before importing.
sys.modules.setdefault("claude_agent_sdk", MagicMock())
sys.modules.setdefault("claude_agent_sdk.types", MagicMock())

import gates  # noqa: E402
import review_pr  # noqa: E402
import review_local  # noqa: E402
import openai_reviewer  # noqa: E402
from attestations import pending_entry  # noqa: E402
from github import CommitProvenance  # noqa: E402
from policy import Attestation, BotAuthor, DenyException  # noqa: E402
from review_pr import Pipeline  # noqa: E402

_MIGRATION_RISK_APP_ID = 2492437


def _review(login: str, state: str, head_sha: str, body: str = "") -> dict:
    return {
        "user": {"login": login, "type": "User"},
        "author_association": "MEMBER",
        "state": state,
        "commit_id": head_sha,
        "submitted_at": "2026-07-15T00:00:00Z",
        "body": body,
    }


def test_commented_reviews_are_dropped_offline(monkeypatch) -> None:
    # The hosted context has no inline review threads, so a bare COMMENTED review at head carries no
    # readable feedback. If it reached PRData, _summarize_assurance would surface its author as a
    # current-head reviewer — reading as independent assurance for feedback nobody can see. It must be
    # filtered; APPROVED and CHANGES_REQUESTED (which the prerequisite gate needs) must survive.
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])
    head_sha = "abc123"
    context = {
        "repo": "PostHog/posthog",
        "head_sha": head_sha,
        "base_sha": "def456",
        "pr": {"number": 1, "title": "t", "state": "OPEN", "user": {"login": "author", "type": "User"}},
        "reviews": [
            _review("carol", "COMMENTED", head_sha),
            _review("dave", "APPROVED", head_sha),
            _review("erin", "CHANGES_REQUESTED", head_sha),
            # A comment-only "hold" carries real human feedback — it must reach the prompt, or the
            # reviewer could approve without ever seeing it.
            _review("frank", "COMMENTED", head_sha, body="Hold off, migration plan pending."),
        ],
    }

    pr = review_local._build_pr_data(context)

    assert "carol" not in {r["user"] for r in pr.reviews}
    assert "frank" in {r["user"] for r in pr.reviews}

    pipeline = Pipeline(pr_number=1, repo="PostHog/posthog")
    pipeline.pr = pr
    assurance = pipeline._summarize_assurance()
    # frank's comment is visible feedback, so counting him as a current-head commenter is factual;
    # carol's bare state must not appear (unseen feedback never reads as assurance).
    assert assurance["head_commented_users"] == ["frank"]
    assert assurance["head_approvals"] == ["dave"]


def _ownership_pipeline(ownership: dict, author: str = "alice") -> Pipeline:
    pipeline = Pipeline(pr_number=1, repo="PostHog/posthog")
    pipeline.pr = MagicMock(author=author)
    pipeline.classification = {"ownership": ownership}
    return pipeline


@pytest.mark.parametrize(
    "ownership,author_team_slugs,expected_summary,expected_on_team",
    [
        # Individuals-only ownership (team_count == 0) must not collapse to "no owned paths
        # touched". That summary would hide the owner handles that the reviewer needs for
        # escalations.
        ({"team_count": 0, "teams": [], "individuals": ["@a-handle"]}, set(), "individually owned by @a-handle", False),
        (
            {"team_count": 0, "teams": [], "individuals": ["@alice"]},
            set(),
            "individually owned by @alice (author alice is one of them)",
            False,
        ),
        ({"team_count": 0, "teams": [], "individuals": []}, set(), "no owned paths touched", None),
        (
            {"team_count": 1, "teams": ["org/devex"], "individuals": []},
            set(),
            "touches org/devex; author alice is not on any owning team",
            False,
        ),
        (
            {"team_count": 1, "teams": ["org/devex"], "individuals": []},
            {"devex"},
            "touches org/devex; author alice is on org/devex",
            True,
        ),
        (
            {"team_count": 2, "teams": ["org/a", "org/b"], "individuals": [], "cross_team": True},
            {"a"},
            "touches org/a, org/b; author alice is on org/a; cross-team change",
            True,
        ),
    ],
)
def test_ownership_summary_reflects_author_team_membership(
    ownership: dict, author_team_slugs: set, expected_summary: str, expected_on_team: bool | None
) -> None:
    # author_on_owning_team drives the reviewer prompt's "NOTE: Author is NOT on the owning team",
    # which reads the key with a default of True. An unset key tells the reviewer that every author
    # owns the code that they touched, and the note then never appears on a hosted review.
    pipeline = _ownership_pipeline(ownership)
    pipeline.author_team_slugs = author_team_slugs

    pipeline._summarize_ownership()

    assert pipeline.classification["ownership_summary"] == expected_summary
    assert pipeline.classification.get("author_on_owning_team") is expected_on_team


def _run_context(files: list[dict], check_runs: list[dict] | None = None) -> dict:
    return {
        "repo": "PostHog/posthog",
        "head_sha": "h" * 40,
        "base_sha": "b" * 40,
        "pr": {
            "number": 1,
            "title": "feat(x): add a column",
            "state": "OPEN",
            "mergeable_state": "clean",
            "user": {"login": "alice", "type": "User"},
        },
        "files": files,
        "check_runs": check_runs or [],
    }


def _api_file(filename: str, status: str = "added") -> dict:
    return {"filename": filename, "additions": 10, "deletions": 0, "status": status, "patch": "@@"}


@pytest.mark.parametrize("self_driving", [False, True])
def test_pending_migration_check_waits_instead_of_refusing(monkeypatch, self_driving: bool) -> None:
    # A migration PR whose "Migration risk" check has not reported yet matches the deny-list only
    # because the engine cannot tell a safe migration from a risky one. A REFUSED verdict would
    # start the hosted runtime's refusal path, which is a ReviewHog handoff and a trigger-label
    # strip, for a race with CI. WAIT keeps the label and runs the review again on the next push.
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])
    monkeypatch.setattr(review_local, "pr_provenance", lambda *a, **k: None)
    context = _run_context([_api_file("posthog/migrations/0999_add_col.py")])
    context["self_driving_review"] = self_driving

    result = review_local.run(context)

    assert result["final_verdict"] == "WAIT"
    assert "Migration risk" in result["reviewer"]["reasoning"]
    # No check report queues a review of an inbox run, so its WAIT must not promise one.
    assert ("when the check reports" in result["reviewer"]["reasoning"]) is not self_driving


def _evidence(state: str, head_sha: str, reviewer: str = "PostHog Review") -> dict:
    return {
        "state": state,
        "reviewer": reviewer,
        "review_kind": "Standard",
        "findings_count": 0,
        "published": False,
        "head_sha": head_sha,
    }


@pytest.mark.parametrize(
    "review_evidence, expected",
    [
        pytest.param([_evidence("pending", "h" * 40)], "WAIT", id="pending-on-the-head-waits"),
        pytest.param([_evidence("pending", "o" * 40)], "APPROVED", id="pending-on-an-older-head-is-ignored"),
        pytest.param([_evidence("failed", "h" * 40)], "APPROVED", id="failed-reviews-as-without-it"),
        pytest.param(
            [_evidence("completed", "h" * 40), _evidence("pending", "h" * 40, reviewer="Other Reviewer")],
            "WAIT",
            id="one-pending-among-completed-waits",
        ),
    ],
)
def test_pending_external_review_waits_instead_of_approving(
    monkeypatch, review_evidence: list[dict], expected: str
) -> None:
    # The server stops waiting when its poll budget runs out. An approval over a review that is still
    # running would stand before that review's findings reach the PR.
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])
    monkeypatch.setattr(review_local, "pr_provenance", lambda *a, **k: None)

    def fake_llm(self, gate_verdict: str) -> None:
        self.final_verdict = "APPROVED"
        self.reviewer_output = {"verdict": "APPROVE", "reasoning": "ok", "risk": "low", "issues": []}

    monkeypatch.setattr(Pipeline, "_llm_review", fake_llm)
    context = {**_run_context([_api_file("src/app.py")]), "review_evidence": review_evidence}

    result = review_local.run(context)

    assert result["final_verdict"] == expected
    if expected == "WAIT":
        assert "still reviewing this commit" in result["reviewer"]["reasoning"]


_GIT_PROVENANCE = CommitProvenance(commit_count=3, agent_commit_count=2, generated_by=("claude",), task_ids=("t-1",))


@pytest.mark.parametrize(
    "extra_context, expected",
    [
        pytest.param(
            {},
            {
                "agent_authored": True,
                "commit_count": 3,
                "agent_commit_count": 2,
                "generated_by": ["claude"],
                "task_ids": ["t-1"],
            },
            id="git-log-without-server-messages",
        ),
        pytest.param(
            {"commit_messages": ["feat: a\n\nGenerated-By: PostHog Code\nTask-Id: t-9", "fix: b"]},
            {
                "agent_authored": True,
                "commit_count": 2,
                "agent_commit_count": 1,
                "generated_by": ["PostHog Code"],
                "task_ids": ["t-9"],
            },
            id="server-messages",
        ),
        # The hosted checkout holds no PR history, so a null from the server stays null instead of
        # reading a `git log` that would see no commits.
        pytest.param({"commit_messages": None}, None, id="server-messages-unavailable"),
    ],
)
def test_offline_run_carries_commit_provenance(monkeypatch, extra_context: dict, expected: dict | None) -> None:
    # Without provenance, agent-authorship drops out of the evidence bundle and the
    # stamphog_review_completed properties on every hosted review.
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])
    monkeypatch.setattr(review_local, "pr_provenance", lambda *a, **k: _GIT_PROVENANCE)
    context = {**_run_context([_api_file("posthog/migrations/0999_add_col.py")]), **extra_context}

    result = review_local.run(context)

    assert result["provenance"] == expected


_OWNED_FACTS = {
    "commits": {"c1": {"login": "alice", "name": "Alice", "subject": "feat: x (#1)", "committed_at": 0}},
    "blame": {"src/foo.py": [{"start": 1, "end": 9, "oid": "c1"}]},
    "path_history": [],
    "file_history": {},
}


@pytest.mark.parametrize(
    "extra_context, expected_source, expected_band",
    [
        pytest.param({"familiarity_facts": _OWNED_FACTS}, "server", "STRONG", id="server-facts"),
        # A null from the server means it failed. The hosted checkout has no history for git blame,
        # so the signal stays absent instead of falling back.
        pytest.param({"familiarity_facts": None, "author_pr_numbers": [1]}, "absent", None, id="server-failed"),
        # A context from a runtime without server facts keeps the git path.
        pytest.param({"author_pr_numbers": [1]}, "git", "MODERATE", id="no-server-facts"),
        pytest.param({}, "absent", None, id="no-facts-and-no-pr-numbers"),
    ],
)
def test_familiarity_source_follows_the_context(
    monkeypatch, tmp_path, extra_context: dict, expected_source: str, expected_band: str | None
) -> None:
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])
    git_result = review_local.AuthorFamiliarity(
        band="MODERATE",
        blame_overlap_pct=0.0,
        modified_lines_owned=0,
        modified_lines_total=0,
        prior_prs_in_paths=3,
        days_since_last_touch=1,
        files_prev_count=0,
        files_total=1,
        capped=False,
        blame_incomplete_files=0,
        top_prior_authors=(),
    )
    monkeypatch.setattr(review_local, "_familiarity_offline", lambda *a, **k: git_result)
    diff_path = tmp_path / "pr.diff"
    diff_path.write_text(
        "diff --git a/src/foo.py b/src/foo.py\n--- a/src/foo.py\n+++ b/src/foo.py\n@@ -2 +2 @@\n-a\n+b\n"
    )
    context = {**_run_context([_api_file("src/foo.py", status="modified")]), **extra_context}
    pipeline = Pipeline(0, "PostHog/posthog", head_checkout=True)
    pipeline.pr = review_local._build_pr_data(context)
    pipeline.classification = {"tier": "T1-agent"}
    pipeline._diff_path = diff_path

    review_local._attach_familiarity(pipeline, context)

    assert pipeline.familiarity_source == expected_source
    band = pipeline.familiarity.band if pipeline.familiarity else None
    assert band == expected_band
    # The prompt reads the classification and telemetry reads the pipeline, so both must agree.
    assert pipeline.classification.get("familiarity") is pipeline.familiarity


def _thread_context(review_threads: list[dict]) -> dict:
    return {
        "repo": "PostHog/posthog",
        "head_sha": "abc123",
        "base_sha": "def456",
        "pr": {"number": 1, "title": "t", "state": "OPEN", "user": {"login": "author", "type": "User"}},
        "review_threads": review_threads,
    }


def _thread_comment(author: str, body: str, *, association: str = "MEMBER", is_bot: bool = False) -> dict:
    return {"author": author, "author_association": association, "author_is_bot": is_bot, "body": body}


def test_unresolved_review_threads_reach_the_prompt_and_resolved_are_dropped(monkeypatch) -> None:
    # The hosted context now carries inline review threads. Only UNRESOLVED threads must flow into
    # review_comments (which the reviewer prompt renders) — an unresolved inline "do not merge" is the
    # blocker the reviewer must see; a resolved thread is settled noise that would dilute the signal.
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])
    context = _thread_context(
        [
            {
                "is_resolved": False,
                "is_outdated": False,
                "path": "posthog/api/insight.py",
                "line": 42,
                "comments": [_thread_comment("maintainer", "this is wrong, do not merge")],
            },
            {
                "is_resolved": True,
                "is_outdated": False,
                "path": "posthog/api/other.py",
                "line": 7,
                "comments": [_thread_comment("maintainer", "was wrong, now fixed")],
            },
        ]
    )

    pr = review_local._build_pr_data(context)

    assert [c["user"] for c in pr.review_comments] == ["maintainer"]
    assert pr.review_comments[0]["body"] == "this is wrong, do not merge"
    assert pr.review_comments[0]["path"] == "posthog/api/insight.py"
    assert pr.review_comments[0]["line"] == 42
    assert all("now fixed" not in c["body"] for c in pr.review_comments)


@pytest.mark.parametrize(
    "author,association,is_bot,expect_kept",
    [
        pytest.param("alice", "MEMBER", False, True, id="trusted-member-kept"),
        pytest.param("greptile-apps[bot]", "NONE", True, True, id="bot-reviewer-kept"),
        # A drive-by external commenter must not reach the prompt: a fake maintainer hold is both
        # griefable and forgeable — the same trust gate as reviews and discussion.
        pytest.param("outsider", "NONE", False, False, id="untrusted-external-dropped"),
        # Stamphog's own prior inline comments feed back as third-party claims about a stale
        # snapshot — later runs suspect impersonation and refuse forever.
        pytest.param("stamphog[bot]", "NONE", True, False, id="own-comment-dropped"),
    ],
)
def test_review_thread_comments_pass_the_author_trust_gate(
    monkeypatch, author: str, association: str, is_bot: bool, expect_kept: bool
) -> None:
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])
    context = _thread_context(
        [
            {
                "is_resolved": False,
                "is_outdated": False,
                "path": "a.py",
                "line": 1,
                "comments": [_thread_comment(author, "a comment", association=association, is_bot=is_bot)],
            }
        ]
    )

    pr = review_local._build_pr_data(context)

    assert ([c["user"] for c in pr.review_comments] == [author]) is expect_kept


def test_multi_comment_thread_counts_as_one_unresolved_thread(monkeypatch) -> None:
    # _summarize_assurance counts unresolved THREADS as comments with in_reply_to_id None — a single
    # chatty 3-comment thread must read as one unresolved thread, not three. Only the true thread
    # root (index 0) may carry in_reply_to_id None.
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])
    context = _thread_context(
        [
            {
                "is_resolved": False,
                "is_outdated": False,
                "path": "a.py",
                "line": 1,
                "comments": [
                    _thread_comment("alice", "root concern"),
                    _thread_comment("author", "pushed a fix"),
                    _thread_comment("alice", "still wrong"),
                ],
            }
        ]
    )

    pr = review_local._build_pr_data(context)

    assert len(pr.review_comments) == 3
    assert [c["in_reply_to_id"] for c in pr.review_comments] == [None, -1, -1]

    pipeline = Pipeline(pr_number=1, repo="PostHog/posthog")
    pipeline.pr = pr
    assert pipeline._summarize_assurance()["unresolved_threads"] == 1


def test_filtered_root_thread_counts_zero_unresolved_threads(monkeypatch) -> None:
    # Parity with the networked path. When a filter removes the true thread root (untrusted author,
    # or stamphog's own inline finding), the survivors are replies, so the thread contributes 0 to
    # unresolved_threads. The networked path's real replyTo ids produce the same count. Treatment of
    # the first survivor as a root would make the sandbox stricter on every maintainer reply to a
    # stamphog finding.
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])
    context = _thread_context(
        [
            {
                "is_resolved": False,
                "is_outdated": False,
                "path": "a.py",
                "line": 1,
                "comments": [
                    _thread_comment("rando", "drive-by root", association="NONE"),
                    _thread_comment("maintainer", "actually a fair point"),
                ],
            }
        ]
    )

    pr = review_local._build_pr_data(context)

    assert [c["user"] for c in pr.review_comments] == ["maintainer"]
    assert pr.review_comments[0]["in_reply_to_id"] == -1

    pipeline = Pipeline(pr_number=1, repo="PostHog/posthog")
    pipeline.pr = pr
    assert pipeline._summarize_assurance()["unresolved_threads"] == 0


def test_absent_review_threads_key_is_a_clean_no_op(monkeypatch) -> None:
    # A local review_pr.py run does not pass review_threads, so a context without the key must
    # default to no inline comments rather than crash. That is the engine parity contract.
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])
    context = {
        "repo": "PostHog/posthog",
        "head_sha": "abc123",
        "base_sha": "def456",
        "pr": {"number": 1, "title": "t", "state": "OPEN", "user": {"login": "author", "type": "User"}},
    }

    pr = review_local._build_pr_data(context)

    assert pr.review_comments == []


@time_machine.travel("2026-01-01T12:00:00Z", tick=False)
def test_fresh_trusted_bot_eyes_reach_pr_data_and_flag_in_flight(monkeypatch) -> None:
    # The hosted context now carries raw PR reactions; a fresh 👀 from an allowlisted reviewer bot
    # must reach PRData so the offline WAIT check can fire — hard-coding pr_reactions=[] meant
    # stamphog could approve while another required reviewer was still mid-review. Untrusted
    # reactors must be dropped (anyone can react on a public PR).
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    context = {
        "repo": "PostHog/posthog",
        "head_sha": "abc123",
        "base_sha": "def456",
        "pr": {"number": 1, "title": "t", "state": "OPEN", "user": {"login": "author", "type": "User"}},
        "pr_reactions": [
            {"user": "greptile-apps[bot]", "content": "eyes", "created_at": now_iso},
            {"user": "random-account", "content": "eyes", "created_at": now_iso},
        ],
    }

    pr = review_local._build_pr_data(context)

    assert [r["user"] for r in pr.pr_reactions] == ["greptile-apps[bot]"]
    assert pr.pr_reactions[0]["emoji"] == "👀"

    pipeline = Pipeline(pr_number=1, repo="PostHog/posthog")
    pipeline.pr = pr
    assert pipeline._in_flight_bot_reviewers() == ["greptile-apps[bot]"]


def _selfdriving_context(self_driving: bool) -> dict:
    context: dict[str, Any] = {
        "repo": "PostHog/posthog",
        "head_sha": "abc123",
        "base_sha": "def456",
        "pr": {
            "number": 9,
            "title": "feat: self-driving fix",
            "state": "OPEN",
            "draft": True,
            "user": {"login": "posthog-code[bot]", "type": "Bot"},
        },
    }
    if self_driving:
        context["self_driving_review"] = True
    return context


def test_bot_authored_context_without_the_flag_is_refused(monkeypatch) -> None:
    # An Action-shaped context (no self_driving_review key) must keep today's hard refusal for bot
    # authors — the flag defaulting open would auto-approve every dependabot/renovate PR the hosted
    # runtime sees.
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])

    result = review_local.run(_selfdriving_context(False))

    assert result["final_verdict"] == "REFUSED"
    assert "bot" in result["reviewer"]["reasoning"]


def test_self_driving_flag_reviews_the_bot_authored_draft(monkeypatch) -> None:
    # The carve-out's engine half: with the flag set, the run must get PAST the bot-author refusal
    # AND the draft prerequisite (both would otherwise fire for a self-driving PR, which is a
    # bot-authored draft by construction) and reach the review stage. Classification and gates run
    # for real; only the LLM boundary is stubbed.
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])
    seen: dict = {}

    def fake_llm(self, gate_verdict: str) -> None:
        seen["gate_verdict"] = gate_verdict
        self.final_verdict = "APPROVED"
        self.reviewer_output = {"verdict": "APPROVE", "reasoning": "ok", "risk": "low", "issues": []}

    monkeypatch.setattr(Pipeline, "_llm_review", fake_llm)

    result = review_local.run(_selfdriving_context(True))

    assert result["final_verdict"] == "APPROVED"
    assert seen["gate_verdict"] != "DENIED"
    prerequisites = next(g for g in result["gates"] if g["gate"] == "prerequisites")
    assert prerequisites["passed"] is True  # the draft issue is carved out for this run
    assert result["classification"]["self_driving"] is True  # provenance rides into the output contract


def _stacked_context(base_ref: str, default_branch: str) -> dict:
    return {
        "repo": "PostHog/posthog",
        "head_sha": "abc123",
        "base_sha": "def456",
        "pr": {
            "number": 11,
            "title": "feat: child of a stack",
            "state": "OPEN",
            "draft": False,
            "user": {"login": "author", "type": "User"},
            "base": {"ref": base_ref, "sha": "def456", "repo": {"default_branch": default_branch}},
        },
    }


@pytest.mark.parametrize(
    "base_ref, default_branch, expect_stacked",
    [
        pytest.param("master", "master", False, id="trunk-pr"),
        pytest.param("feat/parent", "master", True, id="stacked-on-a-parent-branch"),
        pytest.param("main", "main", False, id="trunk-named-main"),
    ],
)
def test_stacked_detection_follows_the_repo_default_branch(
    monkeypatch, base_ref: str, default_branch: str, expect_stacked: bool
) -> None:
    # The hosted runtime reviews repos whose trunk is "main"; a hardcoded "master" would tag every
    # PR there as stacked and mis-brief the reviewer.
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])

    pr = review_local._build_pr_data(_stacked_context(base_ref, default_branch))

    assert pr.stacked is expect_stacked


def test_hosted_stacked_review_never_creates_a_worktree(monkeypatch) -> None:
    # The sandbox clones and checks out the PR head before the engine runs, so parent-PR symbols
    # already resolve. Reviving the Action's stacked-PR worktree here would be a wasted full-tree
    # checkout per stacked review, plus its symlink-rejection failure mode.
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])
    real_run = review_pr.subprocess.run

    def guarded_run(cmd, *args, **kwargs):
        assert "worktree" not in cmd, f"hosted review must not create a worktree: {cmd}"
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(review_pr.subprocess, "run", guarded_run)
    seen: dict = {}

    def fake_review(self, pr, classification, gate_context, diff_path=None):
        seen["explore_root"] = self.explore_root
        seen["stacked"] = pr.stacked
        return {"verdict": "APPROVE", "reasoning": "ok", "risk": "low", "issues": []}

    monkeypatch.setattr(openai_reviewer.OpenAIReviewer, "review", fake_review)

    result = review_local.run(_stacked_context("feat/parent", "master"))

    assert result["final_verdict"] == "APPROVED"
    assert seen["stacked"] is True
    assert seen["explore_root"] == review_pr.REPO_ROOT


def _pregate_context(
    files: list[dict],
    *,
    draft: bool = False,
    user_type: str = "User",
    check_runs: list[dict] | None = None,
    folder_policies_known: bool = False,
    author_team_slugs: list[str] | None = None,
) -> dict:
    context = _run_context(files, check_runs)
    context["pr"] = {**context["pr"], "draft": draft, "user": {"login": "alice", "type": user_type}}
    if folder_policies_known:
        context["folder_policies_known"] = True
    if author_team_slugs is not None:
        context["author_team_slugs"] = author_team_slugs
    return context


def _lines(filename: str, additions: int) -> dict:
    return {"filename": filename, "additions": additions, "deletions": 0, "status": "modified", "patch": "@@"}


_PENDING_MIGRATION_CHECK = [{"name": "Migration risk", "status": "in_progress", "conclusion": None}]


@pytest.mark.parametrize(
    "context, expect_verdict, expect_summary",
    [
        pytest.param(_pregate_context([_api_file("terraform/main.tf")]), "REFUSED", True, id="deny-list-and-t2"),
        pytest.param(_pregate_context([_api_file("src/app.py")], draft=True), "REFUSED", True, id="draft-prerequisite"),
        pytest.param(_pregate_context([_api_file("src/app.py")], user_type="Bot"), "REFUSED", False, id="bot-author"),
        pytest.param(
            _pregate_context([_lines(f"src/mod_{i}.py", 5) for i in range(80)]),
            "REFUSED",
            True,
            id="past-the-file-contract",
        ),
        # Between the global ceiling and the delegation contract, a folder AGENT_APPROVALS.md on the PR
        # head can lift the size gate, and the pre-check cannot read one.
        pytest.param(_pregate_context([_lines("src/big.py", 1300)]), None, False, id="size-a-folder-could-lift"),
        pytest.param(
            _pregate_context([_lines("src/big.py", 1300)], folder_policies_known=True),
            "REFUSED",
            True,
            id="size-with-folder-files-known",
        ),
        # The manifest scripts scan reads git, which the pre-check does not have; running it anyway fails
        # closed and would refuse every manifest edit.
        pytest.param(_pregate_context([_api_file("frontend/package.json")]), None, False, id="manifest-scan-skipped"),
        pytest.param(
            _pregate_context([_api_file("posthog/migrations/0999_add_col.py")], check_runs=_PENDING_MIGRATION_CHECK),
            None,
            False,
            id="pending-migration-check-without-folder-files",
        ),
        pytest.param(
            _pregate_context(
                [_api_file("posthog/migrations/0999_add_col.py")],
                check_runs=_PENDING_MIGRATION_CHECK,
                folder_policies_known=True,
            ),
            "WAIT",
            False,
            id="pending-migration-check-waits",
        ),
        # A manifest's scripts scan could add a second deny in the sandbox and turn the WAIT into a refusal.
        pytest.param(
            _pregate_context(
                [_api_file("posthog/migrations/0999_add_col.py"), _api_file("frontend/package.json")],
                check_runs=_PENDING_MIGRATION_CHECK,
                folder_policies_known=True,
            ),
            None,
            False,
            id="pending-migration-check-with-a-manifest",
        ),
        pytest.param(_pregate_context([_api_file("src/app.py")]), None, False, id="clean-t1"),
        pytest.param(
            _pregate_context([_api_file("nodejs/src/cdp/consumers/delivery.ts")], author_team_slugs=["team-replay"]),
            "REFUSED",
            True,
            id="owner-only-path-from-another-team",
        ),
        pytest.param(
            _pregate_context([_api_file("nodejs/src/cdp/consumers/delivery.ts")]),
            "REFUSED",
            True,
            id="owner-only-path-without-team-lookup",
        ),
        pytest.param(
            _pregate_context([_api_file("nodejs/src/cdp/consumers/delivery.ts")], author_team_slugs=["team-workflows"]),
            None,
            False,
            id="owner-only-path-from-the-owning-team",
        ),
        pytest.param(
            _pregate_context([_api_file("nodejs/src/cdp/consumers/delivery.test.ts")]),
            None,
            False,
            id="owner-only-path-test-file",
        ),
        pytest.param(
            _pregate_context(
                [
                    {
                        **_api_file("products/workflows/backend/hog_flow.py", status="renamed"),
                        "previous_filename": "products/workflows/backend/models/hog_flow.py",
                    }
                ]
            ),
            "REFUSED",
            True,
            id="owner-only-path-renamed-out",
        ),
        pytest.param(
            _pregate_context([_api_file("nodejs/src/cdp/worker\n.ts")]),
            "REFUSED",
            True,
            id="owner-only-path-with-a-newline",
        ),
    ],
)
def test_pregate_is_final_only_where_the_full_review_agrees(
    monkeypatch, context: dict, expect_verdict: str | None, expect_summary: bool
) -> None:
    # The server posts a final pre-check result as the verdict and never makes a sandbox, so a final
    # result the full review would not also reach is a wrong verdict nobody gets to overturn.
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])
    monkeypatch.setattr(review_local, "pr_provenance", lambda *a, **k: None)

    outcome = review_local.pregate(context)

    assert outcome["final"] is (expect_verdict is not None)
    assert outcome["needs_summary"] is expect_summary
    if expect_verdict is None:
        assert outcome["result"] is None
        assert outcome["not_final_reason"]
        return
    assert outcome["result"]["final_verdict"] == expect_verdict
    assert outcome["result"]["review_body"]

    def approve(self, pr, classification, gate_context, diff_path=None):
        return {"verdict": "APPROVE", "reasoning": "ok", "risk": "low", "issues": []}

    monkeypatch.setattr(openai_reviewer.OpenAIReviewer, "review", approve)
    assert review_local.run(context)["final_verdict"] == expect_verdict


@pytest.mark.parametrize(
    "context, expected_reason",
    [
        pytest.param(_pregate_context([_api_file("src/app.py")], folder_policies_known=True), "", id="clean-t1"),
        pytest.param(
            _pregate_context([_api_file("terraform/main.tf")], folder_policies_known=True),
            "gate_failed",
            id="deny-list",
        ),
        pytest.param(
            _pregate_context(
                [
                    {
                        **_api_file("products/workflows/backend/hog_flow.py", status="renamed"),
                        "previous_filename": "products/workflows/backend/models/hog_flow.py",
                    }
                ],
                folder_policies_known=True,
            ),
            "gate_failed",
            id="owner-only-path-renamed-out",
        ),
        pytest.param(
            _pregate_context([_api_file("src/app.py")], user_type="Bot", folder_policies_known=True),
            "bot_author",
            id="bot-author",
        ),
        pytest.param(_pregate_context([_api_file("src/app.py")]), "folder_policies_unknown", id="folder-files-unread"),
        pytest.param(
            _pregate_context([_api_file("frontend/package.json")], folder_policies_known=True),
            "dependency_manifest",
            id="manifest-texts-missing",
        ),
        pytest.param(
            {
                **_pregate_context([_api_file("frontend/package.json")], folder_policies_known=True),
                "manifest_contents": {
                    "frontend/package.json": {
                        "base": '{"version": "1.0.0", "scripts": {"build": "vite build"}}',
                        "head": '{"version": "1.0.1", "scripts": {"build": "vite build"}}',
                    }
                },
            },
            "",
            id="manifest-version-bump",
        ),
        pytest.param(
            {
                **_pregate_context([_api_file("frontend/package.json")], folder_policies_known=True),
                "manifest_contents": {
                    "frontend/package.json": {
                        "base": '{"scripts": {"build": "vite build"}}',
                        "head": '{"scripts": {"build": "vite build && node post.js"}}',
                    }
                },
            },
            "gate_failed",
            id="manifest-script-edit",
        ),
    ],
)
def test_attest_confirms_only_what_the_full_review_would_approve(
    monkeypatch, context: dict, expected_reason: str
) -> None:
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])
    monkeypatch.setattr(review_local, "pr_provenance", lambda *a, **k: None)

    outcome = review_local.attest(context)

    assert (outcome["attested"], outcome["reason"]) == (not expected_reason, expected_reason)
    if expected_reason == "dependency_manifest":
        assert outcome["manifests"] == ["frontend/package.json"]
    # The full review reads manifests from a checkout, which this test does not have.
    if expected_reason in ("folder_policies_unknown", "dependency_manifest") or "manifest_contents" in context:
        return

    def approve(self, pr, classification, gate_context, diff_path=None):
        return {"verdict": "APPROVE", "reasoning": "ok", "risk": "low", "issues": []}

    monkeypatch.setattr(openai_reviewer.OpenAIReviewer, "review", approve)
    assert (review_local.run(context)["final_verdict"] == "APPROVED") is outcome["attested"]


# Pins no publisher, so its list-form marker lifts for any author.
_COMPOSE_PROOF = Attestation(
    name="compose_proof", check="Compose proof", app_id=91, lifts=("infra_cicd",), paths=(r"^docker/",)
)
_OWNERS_PROOF = Attestation(
    name="owners_proof", check="Owners proof", app_id=92, lifts=("ownership_files",), paths=(r"owners\.yaml$",)
)


@pytest.mark.parametrize(
    "files, proofs, expected_tier, expected_verdict",
    [
        pytest.param(["apps/billing/values.yaml"], [], "T1-agent", "REFUSED", id="billing-config-not-t0"),
        pytest.param(["apps/tests/billing/values.yaml"], [], "T1-agent", "REFUSED", id="billing-test-not-t0"),
        pytest.param([".github/workflows/codeql.yml"], [], "T1-agent", "REFUSED", id="ci-category-not-t0"),
        pytest.param([".github/helm/test_chart.py"], [], "T1-agent", "REFUSED", id="ci-test-not-t0"),
        pytest.param(["docs/change.md"], [], "T0-deterministic", "ESCALATE", id="unaffected-allow-list-stays-t0"),
        pytest.param(["src/test_app.py"], [], "T0-deterministic", "ESCALATE", id="unaffected-tests-stay-t0"),
        pytest.param(
            ["apps/billing/values.yaml", "posthog/migrations/0999_add_col.py"],
            [("Migration risk", _MIGRATION_RISK_APP_ID, ["posthog/migrations/0999_add_col.py"])],
            "T1-agent",
            "REFUSED",
            id="safe-migration-ignored-in-both-scans",
        ),
        pytest.param(
            ["docker/docker-compose.yml"],
            [("Compose proof", 91, ["docker/docker-compose.yml"])],
            "T1-agent",
            "REFUSED",
            id="attestation-lift-not-t0",
        ),
        pytest.param(
            ["frontend/src/scenes/x/owners.yaml"],
            [("Owners proof", 92, ["frontend/src/scenes/x/owners.yaml"])],
            "T1-agent",
            "REFUSED",
            id="attested-addition-not-t0",
        ),
    ],
)
def test_lifted_deny_requires_full_review_in_pipeline_and_pregate(
    monkeypatch,
    tmp_path,
    files: list[str],
    proofs: list[tuple[str, int, list[str]]],
    expected_tier: str,
    expected_verdict: str,
) -> None:
    policy = replace(
        review_pr.POLICY,
        attestations=(*review_pr.POLICY.attestations, _COMPOSE_PROOF, _OWNERS_PROOF),
        deny_exceptions={
            "billing": (DenyException(keyword="billing", path_prefixes=("apps/",), extensions=(".yaml", ".yml")),),
            "infra_cicd": (DenyException(keyword=None, path_prefixes=(".github/",), extensions=()),),
            "ci_workflows": (DenyException(keyword=None, path_prefixes=(".github/",), extensions=()),),
        },
    )
    monkeypatch.setattr(review_pr, "POLICY", policy)
    monkeypatch.setattr(
        gates, "DENY_EXCEPTIONS", gates._compile_deny_exceptions(policy.deny_pattern_defs(), policy.deny_exceptions)
    )
    monkeypatch.setattr(review_pr, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(review_local, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(review_pr, "_POSTHOG_AVAILABLE", False)
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])
    diff_path = tmp_path / "change.diff"
    diff_path.write_text("+change\n")
    monkeypatch.setattr(review_pr, "write_pr_diff", lambda *a, **k: diff_path)

    def refuse(self, pr, classification, gate_context, diff_path=None):
        return {"verdict": "REFUSE", "reasoning": "Needs a safer change.", "risk": "high", "issues": []}

    monkeypatch.setattr(openai_reviewer.OpenAIReviewer, "review", refuse)
    checks = [
        {
            "name": check,
            "app": {"id": app_id},
            "status": "completed",
            "conclusion": "success",
            "output": {"summary": f"<!-- stamphog:v1 {json.dumps(proven)} -->"},
        }
        for check, app_id, proven in proofs
    ]
    context = _pregate_context(
        [_api_file(path, status="modified") for path in files],
        check_runs=checks,
        folder_policies_known=True,
        author_team_slugs=[],
    )
    context["pr"]["title"] = "fix: billing helm configuration"
    context["commit_messages"] = []
    outcome = review_local.pregate(context)
    result = review_local.run(context)

    assert outcome["final"] is False
    assert outcome["result"] is None
    assert result["classification"]["tier"] == expected_tier
    assert result["classification"]["deny_categories"] == []
    assert result["classification"]["title_scrutiny_flags"] == ["billing", "infra_cicd"]
    assert result["final_verdict"] == expected_verdict


@pytest.mark.parametrize(
    "context, expected_lines, absent",
    [
        pytest.param(
            _pregate_context([_api_file("terraform/main.tf")]),
            ["deny-list: matches: infra_cicd"],
            None,
            id="blocked-category",
        ),
        # A draft refuses whatever the check reports, so the migration is waiting on the check, not blocked.
        # max_migration.txt is a sibling file the check lifts with the migration, so it waits too.
        pytest.param(
            _pregate_context(
                [_api_file("posthog/migrations/0999_add_col.py"), _api_file("posthog/migrations/max_migration.txt")],
                draft=True,
                check_runs=_PENDING_MIGRATION_CHECK,
            ),
            [
                "deny-list: waiting on the `Migration risk` check: migrations in `posthog/migrations/0999_add_col.py`",
                "tier: T2-never while waiting on the `Migration risk` check",
            ],
            "matches: migrations",
            id="category-waiting-on-a-pending-check",
        ),
    ],
)
def test_pregate_refusal_reasoning_falls_back_to_the_gate_messages(
    monkeypatch, context: dict, expected_lines: list[str], absent: str | None
) -> None:
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])

    fallback = review_local.pregate(context)["result"]
    summarized = review_local.pregate({**context, "refusal_reasoning": "Terraform needs a human."})["result"]

    for line in expected_lines:
        assert line in fallback["reviewer"]["reasoning"]
    if absent:
        assert absent not in fallback["reviewer"]["reasoning"]
    assert summarized["reviewer"]["reasoning"] == "Terraform needs a human."
    assert summarized["review_body"].startswith("Terraform needs a human.")


def test_main_prints_the_result_with_phase_timings_as_its_last_line(monkeypatch, tmp_path, capsys) -> None:
    # The server parses only the last stdout line, and reads the phase timings from it to split the
    # sandbox's reviewer step into uv launch, LLM and exit time.
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])
    monkeypatch.setattr(review_local, "pr_provenance", lambda *a, **k: None)

    def approve(self, pr, classification, gate_context, diff_path=None):
        return {"verdict": "APPROVE", "reasoning": "ok", "risk": "low", "issues": []}

    monkeypatch.setattr(openai_reviewer.OpenAIReviewer, "review", approve)
    context_path = tmp_path / "context.json"
    context_path.write_text(json.dumps(_run_context([_api_file("src/app.py")])))
    monkeypatch.setenv(review_local.LAUNCHED_AT_ENV, str(review_local._now_ms() - 1500))
    monkeypatch.setattr(sys, "argv", ["review_local.py", "--context", str(context_path)])

    review_local.main()

    result = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert result["final_verdict"] == "APPROVED"
    assert result["timings_ms"]["launch"] >= 1500
    assert {"gates", "llm", "flush", "total"} <= set(result["timings_ms"])


_RENOVATE = BotAuthor(name="renovate", login="renovate[bot]", id=29139614)
_DOCS_PROOF = Attestation(
    name="docs_proof",
    check="Docs proof",
    app_id=77,
    lifts=("infra_cicd",),
    paths=(r"^docs/",),
    sibling_files=("index.md",),
    publisher_files=("tools/docs_proof.py",),
)
_DOCS_LINT = replace(_DOCS_PROOF, name="docs_lint", check="Docs lint", app_id=78, paths=(r"^docs/linted\.md$",))
_DOCS_NOTE = replace(_DOCS_PROOF, name="docs_note", check="Docs note", app_id=79, publisher_files=())
# Its publisher posts only for a revert, so routing must not wait for it on any other PR.
_DOCS_REVERT = replace(_DOCS_PROOF, name="docs_revert", check="Docs revert", app_id=82, title="^Revert")
_SITE_PROOF = replace(
    _DOCS_PROOF,
    name="site_proof",
    check="Site proof",
    app_id=80,
    paths=(r"^site/",),
    publisher_files=(),
    issuer="tools/site_proof/issuer.yml",
    issuer_paths=("tools/site_proof/",),
)
# A workflow publisher, which the server names to routing by its workflow and job instead of an App.
_WEB_WORKFLOW = replace(
    _SITE_PROOF,
    name="web_proof",
    check="Web proof",
    app_id=None,
    workflow=".github/workflows/web-proof.yml",
    job="Publish the Web proof check",
    events=("workflow_run",),
    paths=(r"^web/",),
)
# Its manifest was missing or invalid on the default branch, so the loader left it no paths.
_SITE_UNUSABLE = replace(
    _SITE_PROOF, name="site_unusable", check="Site unusable", app_id=81, paths=(r"^www/",), issuer_paths=()
)


def _bot_context(
    files: list[str | dict], check_runs: list[dict], *, login: str = "renovate[bot]", user_id: int = 29139614
) -> dict:
    context = _run_context([_api_file(f, status="modified") if isinstance(f, str) else f for f in files], check_runs)
    context["pr"] = {**context["pr"], "user": {"login": login, "type": "Bot", "id": user_id}}
    context["merge_base_sha"] = "m" * 40
    context["admitted_bot"] = "renovate[bot]"
    context["folder_policies_known"] = True
    return context


def _docs_proof(files: list[str]) -> dict:
    marker = {
        "files": files,
        "pr": 1,
        "head_sha": "h" * 40,
        "merge_base": "m" * 40,
        "blobs": {"tools/docs_proof.py": "c" * 40},
    }
    return {
        **_proof("Docs proof", 77, []),
        "output": {"summary": f"<!-- stamphog:v1 {json.dumps(marker)} -->"},
        "pinned_blobs_current": True,
    }


def _site_proof(check: str, app_id: int, files: list[str]) -> dict:
    marker = {
        "files": files,
        "pr": 1,
        "head_sha": "h" * 40,
        "merge_base": "m" * 40,
        "blobs": {"tools/site_proof/": "c" * 40},
    }
    return {
        **_proof(check, app_id, []),
        "output": {"summary": f"<!-- stamphog:v1 {json.dumps(marker)} -->"},
        "pinned_blobs_current": True,
    }


def _proof(check: str, app_id: int, files: list[str]) -> dict:
    return {
        "name": check,
        "app": {"id": app_id},
        "status": "completed",
        "conclusion": "success",
        "output": {"summary": f"<!-- stamphog:v1 {json.dumps(files)} -->"},
    }


_MIGRATION = "posthog/migrations/0999_add_col.py"
_DOCS_MIGRATION = "docs/migrations/0999_add_col.py"


@pytest.mark.parametrize(
    "bot_authors, context, expect_verdict, failed_gate, proof_checks, proven",
    [
        pytest.param((), _bot_context([_MIGRATION], []), "REFUSED", None, [], False, id="policy-names-no-bot"),
        pytest.param(
            (_RENOVATE,), _bot_context([_MIGRATION], [], login="other[bot]"), "REFUSED", None, [], False, id="other-bot"
        ),
        pytest.param(
            (_RENOVATE,),
            _bot_context([_MIGRATION], [], user_id=1),
            "REFUSED",
            None,
            [],
            False,
            id="same-login-other-account",
        ),
        pytest.param(
            (_RENOVATE,),
            _bot_context(["docs/a.md", ".github/workflows/ci.yml"], [_docs_proof(["docs/a.md"])]),
            "REFUSED",
            "every_file_attested",
            [],
            False,
            id="a-file-outside-every-proof",
        ),
        pytest.param(
            (_RENOVATE,),
            _bot_context(
                [{**_api_file("docs/a.md", status="renamed"), "previous_filename": "docs/old.md"}],
                [_docs_proof(["docs/a.md"])],
            ),
            "REFUSED",
            "every_file_attested",
            ["Docs proof"],
            False,
            id="a-rename-leaves-its-old-path-unproven",
        ),
        pytest.param(
            (_RENOVATE,),
            _bot_context(
                [{**_api_file("docs/a.md", status="renamed"), "previous_filename": "docs/old.md"}],
                [_docs_proof(["docs/a.md", "docs/old.md"])],
            ),
            None,
            None,
            ["Docs proof"],
            True,
            id="a-rename-with-both-paths-proven",
        ),
        pytest.param(
            (_RENOVATE,),
            _bot_context(
                [_DOCS_MIGRATION],
                [_docs_proof([_DOCS_MIGRATION]), _proof("Migration risk", 2492437, [_DOCS_MIGRATION])],
            ),
            "REFUSED",
            "deny-list",
            ["Docs proof"],
            True,
            id="a-deny-that-only-an-unpinned-check-lifts",
        ),
        pytest.param(
            (_RENOVATE,),
            _bot_context(["docs/a.md", "docs/index.md"], [_docs_proof(["docs/a.md"])]),
            "REFUSED",
            "every_file_attested",
            ["Docs proof"],
            False,
            id="a-sibling-file-the-proof-does-not-name",
        ),
        pytest.param(
            (_RENOVATE,),
            _bot_context([_MIGRATION], [_proof("Migration risk", 2492437, [_MIGRATION])]),
            "REFUSED",
            "every_file_attested",
            [],
            False,
            id="a-proof-without-a-pinned-publisher",
        ),
        pytest.param(
            (_RENOVATE,),
            _bot_context([_MIGRATION], _PENDING_MIGRATION_CHECK),
            "REFUSED",
            "every_file_attested",
            [],
            False,
            id="pending-proof-without-a-pinned-publisher",
        ),
        pytest.param(
            (_RENOVATE,),
            _bot_context(["docs/a.md"], [{"name": "Docs proof", "status": "in_progress", "conclusion": None}]),
            "WAIT",
            None,
            ["Docs proof"],
            False,
            id="pending-proof",
        ),
        pytest.param(
            (_RENOVATE,),
            _bot_context(["docs/linted.md"], [_docs_proof(["docs/linted.md"])]),
            None,
            None,
            ["Docs proof", "Docs lint"],
            True,
            id="every-file-proven-while-another-check-runs",
        ),
        pytest.param(
            (_RENOVATE,),
            _bot_context(["site/a.md"], [_site_proof("Site proof", 80, ["site/a.md"])]),
            None,
            None,
            ["Site proof"],
            True,
            id="every-file-proven-by-an-issuer-entry",
        ),
        # A bot limited to one lane gets nothing from another lane's proof, such as an any-author revert proof.
        pytest.param(
            (replace(_RENOVATE, attestations=("site_proof",)),),
            _bot_context(["docs/a.md"], [_docs_proof(["docs/a.md"])]),
            "REFUSED",
            "every_file_attested",
            [],
            False,
            id="a-proof-from-a-lane-the-bot-is-not-limited-to",
        ),
        # Reviewer routing builds its context without admission, and the limit still applies there.
        pytest.param(
            (replace(_RENOVATE, attestations=("site_proof",)),),
            {**_bot_context(["docs/a.md"], [_docs_proof(["docs/a.md"])]), "admitted_bot": ""},
            "REFUSED",
            None,
            [],
            False,
            id="routing-without-admission-keeps-the-limit",
        ),
        pytest.param(
            (replace(_RENOVATE, attestations=("site_proof",)),),
            _bot_context(["site/a.md"], [_site_proof("Site proof", 80, ["site/a.md"])]),
            None,
            None,
            ["Site proof"],
            True,
            id="a-proof-from-the-lane-the-bot-is-limited-to",
        ),
        pytest.param(
            (_RENOVATE,),
            _bot_context(["www/a.md"], [_site_proof("Site unusable", 81, ["www/a.md"])]),
            "REFUSED",
            "every_file_attested",
            [],
            False,
            id="an-issuer-entry-whose-manifest-is-unusable",
        ),
        pytest.param(
            (_RENOVATE,),
            _bot_context(["web/a.md"], []),
            "WAIT",
            None,
            ["Web proof"],
            False,
            id="pending-workflow-proof",
        ),
    ],
)
def test_an_admitted_bot_is_reviewed_only_when_every_file_is_proven(
    monkeypatch,
    bot_authors: tuple[BotAuthor, ...],
    context: dict,
    expect_verdict: str | None,
    failed_gate: str | None,
    proof_checks: list[str],
    proven: bool,
) -> None:
    # `Docs lint` never reports here, and it must not hold back a PR whose files are all proven.
    # `Docs note` pins no publisher, so it never counts for a bot.
    # `Docs revert` covers the same files, but no title here starts with `Revert`.
    policy = replace(
        review_pr.POLICY,
        bot_authors=bot_authors,
        attestations=(
            *review_pr.POLICY.attestations,
            _DOCS_PROOF,
            _DOCS_LINT,
            _DOCS_NOTE,
            _DOCS_REVERT,
            _SITE_PROOF,
            _SITE_UNUSABLE,
            _WEB_WORKFLOW,
        ),
    )
    monkeypatch.setattr(review_pr, "POLICY", policy)
    monkeypatch.setattr(review_local, "_git_diff_files", lambda *a, **k: [])
    monkeypatch.setattr(review_local, "pr_provenance", lambda *a, **k: None)

    outcome = review_local.pregate(context)

    # The worker's check before an approval is posted must agree with the pre-check.
    assert review_local.attest(context)["attested"] is (expect_verdict is None)
    proof = review_local.attestation_proof(context)
    assert ([check["check"] for check in proof["checks"]], proof["proven"]) == (proof_checks, proven)
    # Routing polls each check by its publisher, so an entry names the publisher in full.
    by_check = {attestation.check: attestation for attestation in policy.attestations}
    assert proof["checks"] == [pending_entry(by_check[name]) for name in proof_checks]
    assert outcome["final"] is (expect_verdict is not None)
    if expect_verdict is None:
        assert outcome["not_final_reason"]
        return
    result = outcome["result"]
    assert result["final_verdict"] == expect_verdict
    if expect_verdict == "WAIT":
        # The server polls for every check listed here, and `Docs note` would never report. Routing waits
        # for the same checks.
        assert result["classification"]["attestations"]["pending"] == proof["checks"]
    failed = {gate["gate"] for gate in result["gates"] if not gate["passed"]}
    if failed_gate is not None:
        assert failed_gate in failed
        assert result["classification"]["admitted_bot"] == "renovate[bot]"
    elif expect_verdict == "REFUSED":
        assert "bot" in result["reviewer"]["reasoning"].lower()


def _git_commit(repo, message: str) -> str:
    env = {"GIT_AUTHOR_NAME": "alice", "GIT_AUTHOR_EMAIL": "alice@example.com"}
    env |= {"GIT_COMMITTER_NAME": "alice", "GIT_COMMITTER_EMAIL": "alice@example.com", "PATH": "/usr/bin:/bin"}
    git = ["git", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "add", "-A"], cwd=repo, check=True, env=env)
    subprocess.run([*git, "commit", "-q", "-m", message], cwd=repo, check=True, env=env)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _model_answer(facts: dict) -> SimpleNamespace:
    usage = SimpleNamespace(
        input_tokens=1,
        input_tokens_details=SimpleNamespace(cached_tokens=0),
        output_tokens=1,
        output_tokens_details=SimpleNamespace(reasoning_tokens=0),
    )
    return SimpleNamespace(
        status="completed", output=[SimpleNamespace(type="message")], output_text=json.dumps(facts), usage=usage
    )


_RETRY_FINDING = "Retries never stop on a 4xx."
_REFUSING_FACTS = {
    "risky_areas": [],
    "reviews_on_current_head": [],
    "owning_team_author": False,
    "strong_familiarity": False,
    "unresolved_substantive_concerns": [f"@coderabbitai on src/app.py: {_RETRY_FINDING}"],
    "other_refusal_grounds": [],
    "reasoning": "CodeRabbit's open concern in src/app.py is not fixed in the current code.",
    "change_summary": "Failed sends now retry.",
}


_BOT, _PERSON = ("coderabbitai", True), ("maintainer", False)
_OTHER_GROUNDS_ONLY = {**_REFUSING_FACTS, "unresolved_substantive_concerns": [], "other_refusal_grounds": ["No tests."]}


@pytest.mark.parametrize(
    "changed_path, thread_authors, is_resolved, facts, expect_verdict, expect_hint",
    [
        pytest.param("src/app.py", [_BOT], False, _REFUSING_FACTS, "REFUSED", True, id="open-bot-thread"),
        pytest.param("src/app.py", [_BOT], True, _REFUSING_FACTS, "REFUSED", False, id="resolved-bot-thread"),
        pytest.param("src/app.py", [_PERSON], False, _REFUSING_FACTS, "REFUSED", False, id="person-thread"),
        pytest.param("src/app.py", [_PERSON, _BOT], False, _REFUSING_FACTS, "REFUSED", False, id="bot-reply"),
        pytest.param("src/app.py", [_BOT], False, _OTHER_GROUNDS_ONLY, "REFUSED", False, id="no-concerns"),
        pytest.param("docs/app.md", [_BOT], False, _REFUSING_FACTS, "ESCALATE", False, id="t0-escalates"),
        pytest.param(".github/workflows/ci.yml", [_BOT], False, _REFUSING_FACTS, "REFUSED", False, id="gate-denied"),
    ],
)
def test_refusal_with_an_open_bot_thread_tells_the_author_how_to_settle_a_wrong_finding(
    monkeypatch,
    tmp_path,
    changed_path: str,
    thread_authors: list[tuple[str, bool]],
    is_resolved: bool,
    facts: dict,
    expect_verdict: str,
    expect_hint: bool,
) -> None:
    repo = tmp_path / "repo"
    changed = repo / changed_path
    changed.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    changed.write_text("def send():\n    return post()\n")
    base_sha = _git_commit(repo, "feat: send")
    changed.write_text("def send():\n    while not post():\n        pass\n")
    head_sha = _git_commit(repo, "fix: retry failed sends")
    monkeypatch.setattr(review_pr, "REPO_ROOT", repo)
    monkeypatch.setattr(review_local, "REPO_ROOT", repo)
    monkeypatch.setattr(review_pr, "_POSTHOG_AVAILABLE", False)
    model = SimpleNamespace(responses=SimpleNamespace(create=lambda **kwargs: _model_answer(facts)))
    monkeypatch.setattr(openai_reviewer.OpenAIReviewer, "_new_client", lambda *args: model)
    context = {
        **_run_context([_api_file(changed_path, status="modified")]),
        "base_sha": base_sha,
        "head_sha": head_sha,
        "merge_base_sha": base_sha,
        "review_threads": [
            {
                "is_resolved": is_resolved,
                "is_outdated": False,
                "path": changed_path,
                "line": 2,
                "comments": [
                    _thread_comment(author, _RETRY_FINDING, is_bot=is_bot) for author, is_bot in thread_authors
                ],
            }
        ],
    }

    result = review_local.run(context)

    assert result["final_verdict"] == expect_verdict
    assert ("reply in its thread to say why and ask a teammate to resolve it" in result["review_body"]) is expect_hint
