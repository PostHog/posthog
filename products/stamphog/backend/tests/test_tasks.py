import uuid
import contextlib
from typing import Any

import pytest
import time_machine
from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from django.utils.dateparse import parse_datetime

import requests
from celery.exceptions import Retry

from posthog.egress.github.transport import GitHubRateLimitError
from posthog.models import Project, Team
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.scoping import team_scope

from products.stamphog.backend.facade.enums import (
    AudienceReason,
    ReviewMode,
    ReviewRunStatus,
    ReviewVerdict,
    RoutingMode,
)
from products.stamphog.backend.facade.review_requests import reviewing_team_ids
from products.stamphog.backend.logic.audiences import ResolvedAudience
from products.stamphog.backend.models import (
    PullRequest,
    PullRequestAudience,
    ReviewRun,
    StamphogInstallation,
    StamphogRepoConfig,
)
from products.stamphog.backend.tasks.tasks import (
    _INBOX_OPT_OUT_DISMISS_MESSAGE,
    STAMPHOG_PR_EVENT_IDEMPOTENCY_KEY_PREFIX,
    _parse_pr_url,
    _reject_label_request,
    _upsert_pull_request,
    process_inbox_pr_review,
    process_installation_event,
    process_pull_request_event,
)
from products.stamphog.backend.tasks.trigger_label import (
    TRIGGER_LABEL_COLOR,
    TRIGGER_LABEL_DESCRIPTION,
    create_trigger_label,
)
from products.stamphog.backend.tests.conftest import PRODUCT_DATABASES, _generate_app_private_key
from products.stamphog.backend.tests.fakes import FakeResponse
from products.tasks.backend.facade.contracts import SignalImplementationRunDTO

REPO = "acme/widgets"
INSTALLATION_ID = "1001"
# The instance's PostHog Code App slug: genuine self-driving PRs are authored by <slug>[bot], the
# identity `_is_self_driving_pr` requires. The self-driving fixtures below author as this bot.
APP_SLUG = "posthog-code"

# The registry slot stamphog's webhook carve-out reads its toggle resolver from; patched directly
# so the real review_hog resolver (registered at app-ready) never runs inside stamphog's tests.
_RESOLVER_SLOT = "products.stamphog.backend.facade.inbox_hooks._inbox_acting_reviewer_resolver"
# Deferred import inside the carve-out, so the defining module is the patch target.
# tasks.py imports the name at module top, so the use site is the patch target.
_FIND_RUN = "products.stamphog.backend.tasks.tasks.find_signal_implementation_run"
_ROUTE_AFTER_RETRACTION = "products.stamphog.backend.tasks.tasks.route_reviewers_after_approval_retracted.delay"


def _signal_run_dto(team_id: int) -> SignalImplementationRunDTO:
    return SignalImplementationRunDTO(
        run_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        team_id=team_id,
        signal_report_id=uuid.uuid4(),
        task_created_by_id=None,
    )


def _pr_payload(
    *,
    action: str = "opened",
    installation_id: str = INSTALLATION_ID,
    repo: str = REPO,
    pr_number: int = 42,
    head_sha: str = "sha-1",
    base_sha: str = "base-1",
    head_branch: str = "feature-branch",
    head_repo: str | None = None,
    author_login: str = "member-dev",
    author_id: int | None = None,
    user_type: str = "User",
    author_association: str = "MEMBER",
    draft: bool = False,
    labels: list[str] | None = None,
    added_label: str | None = None,
    updated_at: str | None = None,
    state: str = "open",
) -> dict[str, Any]:
    head: dict[str, Any] = {"sha": head_sha, "ref": head_branch}
    if head_repo is not None:
        head["repo"] = {"full_name": head_repo}
    pr: dict[str, Any] = {
        "number": pr_number,
        "state": state,
        "base": {"sha": base_sha},
        "html_url": f"https://github.com/{repo}/pull/{pr_number}",
        "head": head,
        "user": {"login": author_login, "type": user_type, **({"id": author_id} if author_id is not None else {})},
        "author_association": author_association,
        "draft": draft,
        "labels": [{"name": name} for name in labels or []],
    }
    if updated_at is not None:
        pr["updated_at"] = updated_at
    payload: dict[str, Any] = {
        "action": action,
        "installation": {"id": installation_id},
        "repository": {"full_name": repo},
        "pull_request": pr,
    }
    if added_label is not None:
        payload["label"] = {"name": added_label}
    return payload


def _run_task(
    payload: dict[str, Any],
    delivery_id: str,
    team_id: int,
    author_permission: str = "write",
    app_slug: str = APP_SLUG,
    pr_files: list[dict[str, Any]] | None = None,
    active_approval_ids: list[int] | None = None,
    compare_diffs: list[str] | None = None,
    pr_reviews: list[dict[str, Any]] | Exception | None = None,
):
    # transaction.on_commit never fires on its own outside a real commit, so run it
    # inline; execute_stamphog_review_workflow is a Temporal network call and gets mocked, as is
    # the author write-permission lookup (a GitHub API call). The App slug is set so the carve-out's
    # server-attested identity check can resolve <slug>[bot]; pass "" to exercise the fail-closed path.
    with (
        team_scope(team_id),
        override_settings(GITHUB_APP_SLUG=app_slug),
        patch("products.stamphog.backend.tasks.tasks.transaction.on_commit", side_effect=lambda fn, using=None: fn()),
        patch("products.stamphog.backend.tasks.tasks.execute_stamphog_review_workflow") as mock_execute,
        patch("products.stamphog.backend.tasks.tasks.StamphogGitHubClient") as mock_client,
    ):
        mock_client.return_value.get_collaborator_permission.return_value = author_permission
        mock_client.return_value.get_pr_files.return_value = pr_files or []
        if isinstance(pr_reviews, Exception):
            mock_client.return_value.get_pr_reviews.side_effect = pr_reviews
        else:
            mock_client.return_value.get_pr_reviews.return_value = pr_reviews or []
        # Retention reads both sides of its comparison with compare_diff, and it reads the approved
        # head first.
        if compare_diffs is None:
            mock_client.return_value.compare_diff.return_value = ""
        else:
            mock_client.return_value.compare_diff.side_effect = list(compare_diffs)
        # Retention trusts only an approval that GitHub still reports as active. Default to the id
        # that the retention tests post, so the check passes unless a test empties it on purpose.
        mock_client.return_value.list_own_active_approvals.return_value = [
            {"id": review_id} for review_id in (active_approval_ids if active_approval_ids is not None else [9])
        ]
        process_pull_request_event(payload, delivery_id)
    # This context patches the GitHub client, so a test that asserts on a GitHub call must use the
    # mock that this context created, and must not patch the same target again from outside.
    mock_execute.github = mock_client.return_value
    return mock_execute


@pytest.fixture
def repo_config(team):
    with team_scope(team.id):
        return StamphogRepoConfig.objects.create(
            team_id=team.id, repository=REPO, installation_id=INSTALLATION_ID, review_mode=ReviewMode.ALL
        )


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_queues_review_run_and_starts_workflow(team, repo_config):
    mock_execute = _run_task(_pr_payload(head_branch="feat/x"), "delivery-1", team.id)

    with team_scope(team.id):
        run = ReviewRun.objects.select_related("pull_request").get()
    assert run.status == ReviewRunStatus.QUEUED
    assert run.pull_request.pr_number == 42
    assert run.pull_request.head_branch == "feat/x"
    assert run.pull_request.repo_config_id == repo_config.id
    mock_execute.assert_called_once_with(review_run_id=str(run.id), team_id=team.id)


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_duplicate_delivery_id_is_a_noop(team, repo_config):
    _run_task(_pr_payload(), "delivery-dup", team.id)
    mock_execute = _run_task(_pr_payload(), "delivery-dup", team.id)

    with team_scope(team.id):
        assert ReviewRun.objects.count() == 1
    mock_execute.assert_not_called()


@pytest.mark.parametrize(
    "mutate_payload",
    [
        lambda p: {**p, "installation": {"id": "unknown"}},
        lambda p: {**p, "repository": {"full_name": "acme/other-repo"}},
        lambda p: {**p, "action": "closed"},
        lambda p: {**p, "pull_request": {}},
    ],
    ids=["unknown_installation", "unknown_repo", "irrelevant_action", "missing_pr_number"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_unmatched_events_create_no_review_run(team, repo_config, mutate_payload):
    payload = mutate_payload(_pr_payload())
    mock_execute = _run_task(payload, "delivery-noop", team.id)

    with team_scope(team.id):
        assert ReviewRun.objects.count() == 0
    mock_execute.assert_not_called()


@pytest.mark.parametrize(
    "pr_kwargs,expect_run",
    [
        ({"draft": True}, False),
        ({"user_type": "Bot"}, False),
        ({"author_login": "renovate[bot]"}, False),
        ({"author_association": "NONE"}, False),
        ({"author_association": "CONTRIBUTOR"}, True),
        ({"author_association": "FIRST_TIME_CONTRIBUTOR"}, False),
        ({"author_association": "MEMBER"}, True),
    ],
    ids=[
        "draft",
        "bot_type",
        "bot_login",
        "none",
        "contributor_falls_through",
        "first_time_contributor",
        "member_proceeds",
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_review_path_skips_untrusted_bot_or_draft_prs(team, repo_config, pr_kwargs, expect_run):
    # Drafts, bot authors, and fork/external authors must be dropped before a sandbox is spent. The
    # fork/external drop is also a security boundary: an auto-approval must never satisfy required
    # reviews for a PR no trusted member opened. CONTRIBUTOR is NOT dropped at the payload gate — App
    # webhooks downgrade org members on private repos to CONTRIBUTOR, so it defers to the
    # write-permission gate (write here, via the harness default).
    mock_execute = _run_task(
        _pr_payload(**pr_kwargs), f"delivery-skip-{'-'.join(map(str, pr_kwargs.values()))}", team.id
    )

    with team_scope(team.id):
        count = ReviewRun.objects.count()
    if expect_run:
        assert count == 1
        mock_execute.assert_called_once()
    else:
        assert count == 0
        mock_execute.assert_not_called()


_RENOVATE_ID = 29139614
_BOT_AUTHORS_POLICY = f"bot_authors:\n  - {{name: renovate, login: 'renovate[bot]', id: {_RENOVATE_ID}}}\n"


def _renovate_pr(**overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "user_type": "Bot",
        "author_login": "renovate[bot]",
        "author_id": _RENOVATE_ID,
        "author_association": "CONTRIBUTOR",
        "head_repo": REPO,
    }
    return _pr_payload(**{**kwargs, **overrides})


@pytest.mark.parametrize(
    "payload, policy, review_mode, expect_run",
    [
        pytest.param(_renovate_pr(), _BOT_AUTHORS_POLICY, ReviewMode.ALL, True, id="named-bot"),
        pytest.param(_renovate_pr(action="synchronize"), _BOT_AUTHORS_POLICY, ReviewMode.ALL, True, id="later-push"),
        pytest.param(_renovate_pr(), _BOT_AUTHORS_POLICY, ReviewMode.LABEL, True, id="label-mode-without-the-label"),
        pytest.param(_renovate_pr(), None, ReviewMode.ALL, False, id="policy-names-no-bot"),
        pytest.param(
            _renovate_pr(),
            "bot_authors:\n  - {name: renovate, login: 'renovate[bot]'}\n",
            ReviewMode.ALL,
            False,
            id="entry-without-an-id",
        ),
        pytest.param(
            _renovate_pr(),
            f"bot_authors:\n  - {{name: renovate, login: 'renovate[bot]', id: '{_RENOVATE_ID}'}}\n",
            ReviewMode.ALL,
            False,
            id="entry-with-a-text-id",
        ),
        pytest.param(
            _renovate_pr(),
            f"bot_authors:\n  - {{name: renovate, login: 'renovate[bot]', id: {_RENOVATE_ID}, extra: 1}}\n",
            ReviewMode.ALL,
            False,
            id="entry-with-a-key-the-engine-refuses",
        ),
        pytest.param(
            _renovate_pr(),
            f"bot_authors:\n  - {{name: renovate, login: 'renovate[bot]', id: {_RENOVATE_ID}, attestations: [x]}}\n",
            ReviewMode.ALL,
            True,
            id="entry-limited-to-some-attestations",
        ),
        pytest.param(
            _renovate_pr(),
            f"bot_authors:\n  - {{name: renovate, login: 'renovate[bot]', id: {_RENOVATE_ID}, attestations: []}}\n",
            ReviewMode.ALL,
            False,
            id="entry-limited-to-no-attestation",
        ),
        pytest.param(_renovate_pr(), "bot_authors: 'renovate[bot]'\n", ReviewMode.ALL, False, id="entries-not-a-list"),
        pytest.param(_renovate_pr(), "bot_authors: [\n", ReviewMode.ALL, False, id="unreadable-policy"),
        pytest.param(
            _renovate_pr(author_id=1), _BOT_AUTHORS_POLICY, ReviewMode.ALL, False, id="same-login-other-account"
        ),
        pytest.param(
            _renovate_pr(head_repo="fork/posthog"), _BOT_AUTHORS_POLICY, ReviewMode.ALL, False, id="fork-head"
        ),
        pytest.param(_renovate_pr(user_type="User"), _BOT_AUTHORS_POLICY, ReviewMode.ALL, False, id="not-an-app"),
        pytest.param(_renovate_pr(draft=True), _BOT_AUTHORS_POLICY, ReviewMode.ALL, False, id="draft"),
        pytest.param(
            _renovate_pr(action="ready_for_review"), _BOT_AUTHORS_POLICY, ReviewMode.ALL, True, id="ready-flip"
        ),
        pytest.param(
            {**_renovate_pr(action="edited"), "changes": {"base": {"ref": {"from": "release"}}}},
            _BOT_AUTHORS_POLICY,
            ReviewMode.ALL,
            True,
            id="base-retarget",
        ),
        pytest.param(_renovate_pr(action="labeled"), _BOT_AUTHORS_POLICY, ReviewMode.ALL, False, id="label-added"),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_bot_the_policy_names_is_reviewed_on_its_own_identity(
    team, repo_config, payload: dict[str, Any], policy: str | None, review_mode: ReviewMode, expect_run: bool
):
    # The harness answers "none" for the author's permission, so a run here skipped that gate.
    with team_scope(team.id):
        repo_config.review_mode = review_mode
        repo_config.save(update_fields=["review_mode"])
    cache.delete(f"stamphog:bot_authors:{repo_config.id}")
    with patch("products.stamphog.backend.logic.bot_admission.StamphogGitHubClient") as policy_client:
        policy_client.return_value.get_default_branch_file.return_value = policy
        mock_execute = _run_task(payload, f"delivery-bot-{uuid.uuid4()}", team.id, author_permission="none")

    with team_scope(team.id):
        runs = list(ReviewRun.objects.all())
    assert len(runs) == (1 if expect_run else 0)
    assert mock_execute.call_count == (1 if expect_run else 0)
    if expect_run:
        assert runs[0].output["bot_admission"] == {"name": "renovate", "login": "renovate[bot]", "id": _RENOVATE_ID}
        assert runs[0].output["review_trigger"] == "bot_admission"
        mock_execute.github.get_collaborator_permission.assert_not_called()


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_a_rate_limited_bot_policy_read_backs_off_before_it_answers_the_pr(team, repo_config):
    with team_scope(team.id):
        repo_config.review_mode = ReviewMode.LABEL
        repo_config.save(update_fields=["review_mode"])
    cache.delete(f"stamphog:bot_authors:{repo_config.id}")
    payload = _renovate_pr(labels=[repo_config.trigger_label])
    with (
        team_scope(team.id),
        patch("products.stamphog.backend.logic.bot_admission.StamphogGitHubClient") as policy_client,
        patch("products.stamphog.backend.tasks.tasks.StamphogGitHubClient") as github,
        pytest.raises(Retry) as retry,
    ):
        policy_client.return_value.get_default_branch_file.side_effect = GitHubRateLimitError(
            "rate limited", retry_after=300
        )
        process_pull_request_event.apply(args=(payload, f"delivery-bot-{uuid.uuid4()}"))

    assert retry.value.when == 300
    github.return_value.upsert_sticky_comment.assert_not_called()
    github.return_value.remove_pr_label.assert_not_called()


@pytest.mark.parametrize(
    "author_permission,author_association,expect_run",
    [
        ("admin", "MEMBER", True),
        ("write", "MEMBER", True),
        ("read", "MEMBER", False),
        ("none", "MEMBER", False),
        ("write", "CONTRIBUTOR", True),
        ("read", "CONTRIBUTOR", False),
    ],
    ids=["admin", "write", "read_only", "no_access", "contributor_with_write", "contributor_read_only"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_review_path_requires_author_write_permission(
    team, repo_config, author_permission, author_association, expect_run
):
    # author_association alone can't prove push access (org MEMBERs and triage/read COLLABORATORs pass
    # it), so a trusted-association author below write must still be dropped before a run is queued.
    # The CONTRIBUTOR rows pin the payload-gate fall-through to this gate: a downgraded org member with
    # write gets reviewed, a genuine read-only contributor still never mints a run.
    mock_execute = _run_task(
        _pr_payload(author_association=author_association),
        f"delivery-perm-{author_permission}-{author_association}",
        team.id,
        author_permission,
    )

    with team_scope(team.id):
        count = ReviewRun.objects.count()
    if expect_run:
        assert count == 1
        mock_execute.assert_called_once()
    else:
        assert count == 0
        mock_execute.assert_not_called()


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_author_permission_skip_retracts_stale_approvals_on_head_change(team, repo_config):
    # A synchronize skipped for lost write access must not leave a standing approval from an earlier
    # head satisfying required reviews — same hazard as the LABEL-mode skip.
    _run_task(_pr_payload(), "delivery-perm-approved", team.id)

    cache.clear()  # the first run cached the author's "write" permission; the revocation must be seen
    with patch("products.stamphog.backend.tasks.tasks.dismiss_stale_approvals_for_head", return_value=1) as dismiss:
        _run_task(_pr_payload(action="synchronize"), "delivery-perm-revoked", team.id, author_permission="read")

    dismiss.assert_called_once()
    with team_scope(team.id):
        assert ReviewRun.objects.count() == 1  # no second run was queued


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_carve_out_failure_still_dismisses_stale_approval_on_head_change(team, repo_config):
    # The carve-out resolution is cross-product and fallible (tasks facade + review_hog resolver). If
    # it throws on a head-changing bot-PR delivery, the stale-approval dismissal must still run — the
    # safety retraction is never gated on the carve-out succeeding, or a stale approval keeps
    # satisfying required reviews over unreviewed commits until retries exhaust.
    _sync_repo_config(team.id, repo_config)
    with team_scope(team.id):
        pr_obj = PullRequest.objects.create(team_id=team.id, repo_config=repo_config, pr_number=42)
        ReviewRun.objects.create(team_id=team.id, pull_request=pr_obj, head_sha="sha-1", posted_review_id=9)

    with (
        patch(_FIND_RUN, side_effect=RuntimeError("tasks DB unavailable")),
        patch(_RESOLVER_SLOT, lambda team_id, report_id, created_by: 777),
        patch("products.stamphog.backend.tasks.tasks.dismiss_stale_approvals_for_head", return_value=1) as dismiss,
    ):
        # The delivery still retries afterwards to re-attempt the re-review (suppressed here); the
        # point is that the dismissal fired before that retry.
        with contextlib.suppress(Exception):
            _run_task(_selfdriving_payload(), "delivery-carveout-throws", team.id)

    dismiss.assert_called_once()


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_disabled_repo_skip_retracts_stale_approvals_on_head_change(team, repo_config):
    # Disabling a repo opts out of reviews, but the standing approval from before the disable must
    # not keep satisfying required reviews over commits pushed after it.
    _run_task(_pr_payload(), "delivery-disabled-approved", team.id)
    with team_scope(team.id):
        StamphogRepoConfig.objects.filter(id=repo_config.id).update(enabled=False)

    with patch("products.stamphog.backend.tasks.tasks.dismiss_stale_approvals_for_head", return_value=1) as dismiss:
        mock_execute = _run_task(_pr_payload(action="synchronize"), "delivery-disabled-push", team.id)

    dismiss.assert_called_once()
    mock_execute.assert_not_called()


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_untrusted_author_skip_retracts_stale_approvals_on_head_change(team, repo_config):
    # An author who loses their trusted association (left the org, collaborator removed) can still
    # push to an approved PR; the payload-only skip must retract the standing approval, not just
    # drop the event — otherwise the old approval keeps satisfying required reviews.
    _run_task(_pr_payload(), "delivery-assoc-approved", team.id)

    with patch("products.stamphog.backend.tasks.tasks.dismiss_stale_approvals_for_head", return_value=1) as dismiss:
        _run_task(_pr_payload(action="synchronize", author_association="NONE"), "delivery-assoc-revoked", team.id)

    dismiss.assert_called_once()
    with team_scope(team.id):
        assert ReviewRun.objects.count() == 1  # no second run was queued


@pytest.mark.parametrize(
    "review_mode,payload_kwargs,expect_run",
    [
        (ReviewMode.ALL, {"action": "labeled", "labels": ["stamphog", "bug"], "added_label": "bug"}, False),
        (ReviewMode.ALL, {"action": "labeled", "labels": ["stamphog"], "added_label": "stamphog"}, True),
        (
            ReviewMode.ALL,
            {"action": "labeled", "labels": ["stamphog"], "added_label": "stamphog", "state": "closed"},
            False,
        ),
        (ReviewMode.LABEL, {"action": "labeled", "labels": ["stamphog"], "added_label": "stamphog"}, True),
        (ReviewMode.LABEL, {"action": "labeled", "labels": ["stamphog", "bug"], "added_label": "bug"}, False),
        (ReviewMode.LABEL, {"action": "synchronize"}, False),
        (ReviewMode.LABEL, {"action": "synchronize", "labels": ["stamphog"]}, True),
    ],
    ids=[
        "all_mode_ignores_other_label",
        "all_mode_trigger_label_on_unreviewed_head_queues",
        "all_mode_trigger_label_on_closed_pr_skips",
        "label_mode_trigger_label_added_queues",
        "label_mode_other_label_added_skips",
        "label_mode_synchronize_without_label_skips",
        "label_mode_synchronize_with_label_queues",
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_review_mode_gates_events(team, repo_config, review_mode, payload_kwargs, expect_run):
    # LABEL mode is the Action-style opt-in: nothing runs unless the PR carries the trigger label, and
    # a `labeled` event only counts when the trigger label itself was just added. In ALL mode any other
    # label stays ignored, and the trigger label reviews a head that has no review yet.
    with team_scope(team.id):
        repo_config.review_mode = review_mode
        repo_config.save()

    # Unique per case: the delivery-id dedup cache is process-global and would swallow a repeat.
    mock_execute = _run_task(_pr_payload(**payload_kwargs), f"delivery-mode-{uuid.uuid4()}", team.id)

    with team_scope(team.id):
        count = ReviewRun.objects.count()
    if expect_run:
        assert count == 1
        mock_execute.assert_called_once()
    else:
        assert count == 0
        mock_execute.assert_not_called()


@pytest.mark.parametrize(
    "retrigger_updated_at,redeliver,expect_label_removed",
    [
        ("2026-10-15T14:03:30Z", False, True),
        ("2026-10-15T14:00:20Z", False, True),
        ("2026-10-15T14:00:10Z", False, False),
        ("2026-10-15T14:00:20Z", True, False),
    ],
    ids=["fresh_relabel", "same_second_relabel", "stale_delivery", "late_redelivery"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_labeled_rereview_cooldown_skips_rapid_retrigger(
    team, repo_config, retrigger_updated_at: str, redeliver: bool, expect_label_removed: bool
):
    # Removing and re-adding the trigger label within the cooldown must not queue a second sandbox +
    # LLM run — the cheap re-review spam the cooldown exists for.
    with team_scope(team.id):
        repo_config.review_mode = ReviewMode.LABEL
        repo_config.save()

    def labeled(updated_at: str) -> dict:
        return _pr_payload(action="labeled", labels=["stamphog"], added_label="stamphog", updated_at=updated_at)

    first_delivery = f"delivery-label-1-{uuid.uuid4()}"
    with time_machine.travel("2026-10-15T14:00:20Z", tick=False):
        first = _run_task(labeled("2026-10-15T14:00:20Z"), first_delivery, team.id)
    retrigger_delivery = first_delivery if redeliver else f"delivery-label-2-{uuid.uuid4()}"
    cache.delete(f"{STAMPHOG_PR_EVENT_IDEMPOTENCY_KEY_PREFIX}{retrigger_delivery}")
    with time_machine.travel("2026-10-15T14:03:30Z", tick=False):
        mock_execute = _run_task(labeled(retrigger_updated_at), retrigger_delivery, team.id)

    with team_scope(team.id):
        assert ReviewRun.objects.count() == 1
    mock_execute.assert_not_called()
    first.github.remove_pr_label.assert_not_called()
    if not expect_label_removed:
        mock_execute.github.remove_pr_label.assert_not_called()
        mock_execute.github.upsert_sticky_comment.assert_not_called()
        return
    mock_execute.github.remove_pr_label.assert_called_once_with(REPO, 42, "stamphog")
    _, _, body = mock_execute.github.upsert_sticky_comment.call_args.args
    assert "To request another review, ask through the PostHog MCP or comment `@posthog stamp`." in body


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_disabled_repo_config_is_a_noop(team, repo_config):
    with team_scope(team.id):
        repo_config.enabled = False
        repo_config.save()

    mock_execute = _run_task(_pr_payload(), "delivery-disabled", team.id)

    with team_scope(team.id):
        assert ReviewRun.objects.count() == 0
    mock_execute.assert_not_called()


@pytest.mark.parametrize(
    "enabled,digest_enabled,expect_capture",
    [(True, True, True), (True, False, True), (False, True, False), (False, False, False)],
    ids=["review_and_digest_captures", "review_only_captures", "review_off_drops", "fully_disabled_drops"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_merge_capture_gates_on_review_enabled(team, repo_config, enabled, digest_enabled, expect_capture):
    # Merge facts are recorded for every review-enabled repo, digest or not, because the digest gate
    # further down only decides whether audience_key gets stamped. A review-disabled repo drops the
    # merge outright, digest_enabled notwithstanding — nothing downstream can use it.
    with team_scope(team.id):
        repo_config.enabled = enabled
        repo_config.digest_enabled = digest_enabled
        repo_config.save()

    payload = _pr_payload(action="closed")
    payload["pull_request"]["merged"] = True
    payload["pull_request"]["merged_at"] = "2026-07-14T00:00:00Z"
    # Digest-eligible merges resolve their audience, which fetches the repo's declared digest
    # config from GitHub; stub the fetch as "file absent" (a transient error would now retry).
    with patch("products.stamphog.backend.logic.digest_config.StamphogGitHubClient") as digest_client_cls:
        digest_client_cls.return_value.get_default_branch_file.return_value = None
        _run_task(payload, f"delivery-merged-{enabled}-{digest_enabled}", team.id)

    with team_scope(team.id):
        captured = PullRequest.objects.filter(repo_config=repo_config, pr_number=42, merged_at__isnull=False).exists()
    assert captured is expect_capture


@pytest.mark.parametrize(
    "existing_status,expect_restart",
    [
        (ReviewRunStatus.QUEUED, True),
        (ReviewRunStatus.REVIEWING, False),
        (ReviewRunStatus.COMPLETED, False),
    ],
    ids=["queued_run_restarts", "reviewing_run_noop", "completed_run_noop"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_redelivery_restarts_only_a_still_queued_run(team, repo_config, existing_status, expect_restart):
    # A run committed by an earlier delivery whose workflow never started (Temporal was briefly down)
    # stays QUEUED. The redelivery/Celery-retry hits the unique delivery_id, and must restart that
    # run instead of logging "already processed" and silently dropping the PR. A run already past
    # QUEUED has a live/finished workflow, so its redelivery stays a plain no-op.
    with team_scope(team.id):
        pr_obj = PullRequest.objects.create(team_id=team.id, repo_config=repo_config, pr_number=42)
        ReviewRun.objects.create(
            team_id=team.id,
            pull_request=pr_obj,
            head_sha="sha-1",
            delivery_id="delivery-redelivered",
            status=existing_status,
        )

    mock_execute = _run_task(_pr_payload(head_sha="sha-1"), "delivery-redelivered", team.id)

    with team_scope(team.id):
        assert ReviewRun.objects.count() == 1  # no second run created for the duplicate delivery
        surviving = ReviewRun.objects.get()
        assert surviving.status == existing_status  # not superseded by its own redelivery
    if expect_restart:
        mock_execute.assert_called_once_with(review_run_id=str(surviving.id), team_id=team.id)
    else:
        mock_execute.assert_not_called()


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_all_mode_label_redelivery_resumes_its_own_run(team, repo_config):
    # A retry of the label add that queued a run must restart it, not reject it as a covering run.
    payload = _pr_payload(action="labeled", labels=["stamphog"], added_label="stamphog")
    _run_task(payload, "delivery-label-retry", team.id)
    cache.delete(f"{STAMPHOG_PR_EVENT_IDEMPOTENCY_KEY_PREFIX}delivery-label-retry")

    mock_execute = _run_task(payload, "delivery-label-retry", team.id)

    with team_scope(team.id):
        run = ReviewRun.objects.get()
    assert run.output["review_trigger"] == "label"
    mock_execute.assert_called_once_with(review_run_id=str(run.id), team_id=team.id)
    mock_execute.github.remove_pr_label.assert_not_called()
    mock_execute.github.upsert_sticky_comment.assert_not_called()


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_synchronize_supersedes_prior_non_terminal_run_but_not_terminal_ones(team, repo_config):
    _run_task(_pr_payload(action="opened", head_sha="sha-1"), "delivery-open", team.id)
    with team_scope(team.id):
        first_run = ReviewRun.objects.get()
        pull_request = PullRequest.objects.get(pr_number=42)
        completed_run = ReviewRun.objects.create(
            team_id=team.id,
            pull_request=pull_request,
            head_sha="sha-old",
            status=ReviewRunStatus.COMPLETED,
        )
        gated_run = ReviewRun.objects.create(
            team_id=team.id,
            pull_request=pull_request,
            head_sha="sha-older",
            status=ReviewRunStatus.GATED,
        )

    _run_task(_pr_payload(action="synchronize", head_sha="sha-2"), "delivery-sync", team.id)

    with team_scope(team.id):
        first_run.refresh_from_db()
        completed_run.refresh_from_db()
        gated_run.refresh_from_db()
        new_run = ReviewRun.objects.exclude(id__in=[first_run.id, completed_run.id, gated_run.id]).get()

    assert first_run.status == ReviewRunStatus.SUPERSEDED
    assert completed_run.status == ReviewRunStatus.COMPLETED
    assert gated_run.status == ReviewRunStatus.GATED  # a gate block is a completed outcome, not stale state
    assert new_run.status == ReviewRunStatus.QUEUED
    assert new_run.head_sha == "sha-2"


@pytest.mark.parametrize(
    "incoming_updated_at,expect_new_run",
    [
        ("2026-07-15T11:00:00Z", False),
        ("2026-07-15T12:00:00Z", True),
        ("2026-07-15T13:00:00Z", True),
    ],
    ids=["older_payload_skipped", "equal_payload_proceeds", "newer_payload_proceeds"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_out_of_order_payload_is_dropped(team, repo_config, incoming_updated_at, expect_new_run):
    # GitHub can deliver an older PR snapshot after a newer one. pull_request.updated_at is monotonic
    # per PR, so a strictly-older payload must be dropped — otherwise it supersedes the current run and
    # starts a stale review, leaving the PR unreviewed until the next push. Equal/newer proceed.
    with team_scope(team.id):
        PullRequest.objects.create(
            team_id=team.id,
            repo_config=repo_config,
            pr_number=42,
            payload_updated_at=parse_datetime("2026-07-15T12:00:00Z"),
        )

    mock_execute = _run_task(
        _pr_payload(action="synchronize", head_sha="sha-2", updated_at=incoming_updated_at),
        f"delivery-ooo-{uuid.uuid4()}",
        team.id,
    )

    with team_scope(team.id):
        count = ReviewRun.objects.count()
    if expect_new_run:
        assert count == 1
        mock_execute.assert_called_once()
    else:
        assert count == 0
        mock_execute.assert_not_called()


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_stale_payload_recheck_under_lock_does_not_supersede_newer_run(team, repo_config):
    # Concurrency guard: two deliveries for the same PR can both pass the pre-transaction stale check,
    # then the older one wins the row lock second. _upsert_pull_request advances payload_updated_at
    # monotonically, so once it returns under the lock the stored value already reflects the newer
    # delivery. The older delivery must bail then — NOT supersede the up-to-date run and start a stale
    # review against an outdated head. Single-threaded the pre-guard would catch this first, so the race
    # is injected at the row-lock seam: _upsert_pull_request returns a row whose payload_updated_at has
    # already moved past the incoming payload, exactly what a concurrent commit leaves behind.
    with team_scope(team.id):
        pull_request = PullRequest.objects.create(
            team_id=team.id,
            repo_config=repo_config,
            pr_number=42,
            payload_updated_at=parse_datetime("2026-07-15T10:00:00Z"),  # old enough that the pre-guard passes
        )
        current_run = ReviewRun.objects.create(
            team_id=team.id, pull_request=pull_request, head_sha="sha-current", status=ReviewRunStatus.QUEUED
        )

    locked_pr = PullRequest.objects.for_team(team.id).get(id=pull_request.id)
    locked_pr.payload_updated_at = parse_datetime("2026-07-15T13:00:00Z")  # concurrent newer delivery already landed

    with patch("products.stamphog.backend.tasks.tasks._upsert_pull_request", return_value=locked_pr):
        mock_execute = _run_task(
            _pr_payload(action="synchronize", head_sha="sha-2", updated_at="2026-07-15T12:00:00Z"),
            f"delivery-race-{uuid.uuid4()}",
            team.id,
        )

    with team_scope(team.id):
        assert ReviewRun.objects.count() == 1  # no new run created
        current_run.refresh_from_db()
    assert current_run.status == ReviewRunStatus.QUEUED  # the up-to-date run is left intact, not superseded
    mock_execute.assert_not_called()  # no workflow started for the stale delivery


@pytest.mark.parametrize(
    "has_base_change,expect_invalidated",
    [(True, True), (False, False)],
    ids=["base_retarget_invalidates_and_rereviews", "plain_edit_is_a_non_event"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_base_retarget_invalidates_same_head_approval(team, repo_config, has_base_change, expect_invalidated):
    # Retargeting the base rewrites the reviewed diff with the head SHA unchanged — post_verdict's
    # head guard and every head-keyed dismissal sweep are blind to it, so the standing approval and
    # any in-flight run must be invalidated explicitly and the PR re-reviewed. A plain title/body
    # edit stays a non-event.
    with team_scope(team.id):
        pull_request = PullRequest.objects.create(team_id=team.id, repo_config=repo_config, pr_number=42)
        in_flight = ReviewRun.objects.create(
            team_id=team.id, pull_request=pull_request, head_sha="sha-1", status=ReviewRunStatus.REVIEWING
        )
    payload = _pr_payload(action="edited", head_sha="sha-1")
    if has_base_change:
        payload["changes"] = {"base": {"ref": {"from": "master"}, "sha": {"from": "base-old"}}}

    with patch("products.stamphog.backend.tasks.tasks.dismiss_stale_approvals_for_head", return_value=1) as dismiss:
        mock_execute = _run_task(payload, f"delivery-retarget-{has_base_change}", team.id)

    with team_scope(team.id):
        in_flight.refresh_from_db()
        run_count = ReviewRun.objects.filter(pull_request=pull_request).count()
    if expect_invalidated:
        dismiss.assert_called_once()
        assert dismiss.call_args.args[3] == ""  # same-head exclusion disabled on purpose
        assert in_flight.status == ReviewRunStatus.SUPERSEDED
        assert run_count == 2  # the retargeted diff got a fresh run
        mock_execute.assert_called_once()
    else:
        dismiss.assert_not_called()
        assert in_flight.status == ReviewRunStatus.REVIEWING
        assert run_count == 1
        mock_execute.assert_not_called()


@pytest.mark.parametrize(
    "incoming_updated_at,expect_refreshed",
    [
        ("2026-07-15T12:00:00Z", False),
        ("2026-07-15T14:00:00Z", True),
        ("2026-07-15T13:00:00Z", True),  # equal clock: a redelivery of the current snapshot may refresh
    ],
    ids=["older_snapshot_kept_out", "newer_snapshot_applied", "equal_snapshot_applied"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_upsert_pull_request_gates_metadata_on_payload_clock(
    team, repo_config, incoming_updated_at: str, expect_refreshed: bool
):
    # Out-of-order deliveries: an older snapshot reaching the upsert after a newer one committed
    # (both passed the pre-transaction stale guard) must not regress title/branch/body — they feed
    # API reads and digest summaries. The returned object must carry the winning clock either way,
    # because the caller's locked stale recheck compares against it.
    with team_scope(team.id):
        PullRequest.objects.create(
            team_id=team.id,
            repo_config=repo_config,
            pr_number=42,
            title="fresh title",
            head_branch="feat/fresh",
            body_excerpt="fresh body",
            payload_updated_at=parse_datetime("2026-07-15T13:00:00Z"),
        )
    incoming = {
        "number": 42,
        "title": "incoming title",
        "user": {"login": "someone"},
        "html_url": f"https://github.com/{REPO}/pull/42",
        "head": {"ref": "feat/incoming", "sha": "sha-incoming"},
        "body": "incoming body",
        "updated_at": incoming_updated_at,
    }

    with team_scope(team.id):
        pr_obj = _upsert_pull_request(repo_config, incoming)

    stored = PullRequest.objects.for_team(team.id).get(pr_number=42)
    expected_title = "incoming title" if expect_refreshed else "fresh title"
    expected_clock = parse_datetime(max(incoming_updated_at, "2026-07-15T13:00:00Z"))
    assert stored.title == expected_title
    assert stored.head_branch == ("feat/incoming" if expect_refreshed else "feat/fresh")
    assert stored.payload_updated_at == expected_clock
    assert pr_obj.payload_updated_at == expected_clock  # the locked recheck reads this off the returned object


def _installation_payload(
    *,
    action: str,
    installation_id: str = INSTALLATION_ID,
    added: list[str] | None = None,
    removed: list[str] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"action": action, "installation": {"id": installation_id}}
    if added is not None or removed is not None:
        payload["repositories_added"] = [{"full_name": name} for name in added or []]
        payload["repositories_removed"] = [{"full_name": name} for name in removed or []]
    return payload


def _record_installation(team_id: int, repositories: list[str]) -> StamphogInstallation:
    with team_scope(team_id):
        return StamphogInstallation.objects.create(
            team_id=team_id, installation_id=INSTALLATION_ID, repositories=repositories, connected_by_user_id=4242
        )


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_installation_repos_added_leave_the_snapshot_alone(team, repo_config):
    # The webhook carries no user, so no member proved access to the new repo. An outside collaborator
    # who connected the installation would otherwise be offered every private repo installed later.
    installation = _record_installation(team.id, [REPO])

    process_installation_event(_installation_payload(action="added", added=["acme/new-repo"]), "delivery-inst-added")

    installation.refresh_from_db()
    assert installation.repositories == [REPO]
    assert not StamphogRepoConfig.objects.unscoped().filter(repository="acme/new-repo").exists()


@pytest.mark.parametrize(
    "payload_kwargs,expect_disabled,expected_snapshot",
    [
        ({"action": "removed", "removed": [REPO]}, True, ["acme/other"]),
        # An uninstall deletes the record, so nothing is offered for adding under a dead installation.
        ({"action": "deleted"}, True, None),
        ({"action": "suspend"}, False, ["acme/other", REPO]),
    ],
    ids=["repo_removed_disables_row", "uninstall_disables_all_rows", "other_installation_action_ignored"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_installation_removal_tombstones_rows(team, repo_config, payload_kwargs, expect_disabled, expected_snapshot):
    # Removed repos and a full uninstall tombstone the configs (disabled, rows and history kept);
    # other installation actions are acked and ignored. In-flight runs must be superseded too —
    # workflows never re-check `enabled`, so a run already in the sandbox would otherwise still
    # post a verdict for a repo that left the installation. Terminal runs are history, kept as-is.
    with team_scope(team.id):
        repo_config.digest_enabled = True
        repo_config.save()
        pull_request = PullRequest.objects.create(
            team_id=team.id, repo_config=repo_config, pr_number=7, audience_key=""
        )
        in_flight = ReviewRun.objects.create(
            team_id=team.id, pull_request=pull_request, head_sha="sha-1", status=ReviewRunStatus.REVIEWING
        )
        terminal = ReviewRun.objects.create(
            team_id=team.id, pull_request=pull_request, head_sha="sha-0", status=ReviewRunStatus.COMPLETED
        )
    _record_installation(team.id, ["acme/other", REPO])

    process_installation_event(_installation_payload(**payload_kwargs), f"delivery-inst-{payload_kwargs['action']}")

    with team_scope(team.id):
        repo_config.refresh_from_db()
        in_flight.refresh_from_db()
        terminal.refresh_from_db()
    assert repo_config.enabled is not expect_disabled
    assert repo_config.digest_enabled is not expect_disabled
    expected_in_flight = ReviewRunStatus.SUPERSEDED if expect_disabled else ReviewRunStatus.REVIEWING
    assert in_flight.status == expected_in_flight
    assert terminal.status == ReviewRunStatus.COMPLETED
    snapshots = list(StamphogInstallation.objects.unscoped().values_list("repositories", flat=True))
    assert snapshots == ([] if expected_snapshot is None else [expected_snapshot])


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_installation_event_for_unbound_installation_is_a_noop(team, repo_config):
    # No config carries this installation yet, so there is no team to attribute rows to — the
    # user-driven sync flow binds it later.
    payload = _installation_payload(action="added", installation_id="9999", added=["acme/orphan-repo"])
    process_installation_event(payload, "delivery-inst-unbound")

    assert StamphogRepoConfig.objects.unscoped().filter(repository="acme/orphan-repo").exists() is False


def _make_second_team(organization) -> Team:
    project = Project.objects.create(id=Team.objects.increment_id_sequence(), organization=organization)
    return Team.objects.create(id=project.id, project=project, organization=organization)


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
@pytest.mark.parametrize(
    "enabled,connected_by_user_id,expected_reviewing",
    [(True, 1, True), (False, 1, False), (True, None, False)],
    ids=["enabled_and_synced", "disabled", "never_synced"],
)
def test_reviewing_team_ids_applies_the_manual_request_rule(team, enabled, connected_by_user_id, expected_reviewing):
    other_team = _make_second_team(team.organization)
    environment = Team.objects.create(organization=team.organization, parent_team=team, name="env")
    with team_scope(team.id):
        StamphogRepoConfig.objects.create(
            team_id=team.id,
            repository=REPO,
            installation_id=INSTALLATION_ID,
            enabled=enabled,
            connected_by_user_id=connected_by_user_id,
        )

    # An environment reviews where its project does.
    assert reviewing_team_ids(REPO.upper(), [environment.id, team.id, other_team.id]) == (
        [environment.id, team.id] if expected_reviewing else []
    )


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_installation_uninstall_tombstones_every_owning_team(team, repo_config):
    # An installation's repos can be split across teams. An uninstall must tombstone all of them —
    # resolving to a single (oldest) team would leave the other team's rows live after the app is gone.
    second_team = _make_second_team(team.organization)
    with team_scope(second_team.id):
        second_config = StamphogRepoConfig.objects.create(
            team_id=second_team.id, repository="acme/other", installation_id=INSTALLATION_ID, digest_enabled=True
        )
    with team_scope(team.id):
        repo_config.digest_enabled = True
        repo_config.save()
        dormant_config = StamphogRepoConfig.objects.create(
            team_id=team.id,
            repository="acme/dormant",
            installation_id=INSTALLATION_ID,
            enabled=False,
            digest_enabled=False,
        )

    process_installation_event(_installation_payload(action="deleted"), "delivery-multi-uninstall")

    with team_scope(team.id):
        repo_config.refresh_from_db()
    with team_scope(second_team.id):
        second_config.refresh_from_db()
    assert (repo_config.enabled, repo_config.digest_enabled) == (False, False)
    assert (second_config.enabled, second_config.digest_enabled) == (False, False)

    # The uninstall runs as a queryset update, which the model signal cannot see, so the task logs
    # it by hand. No PostHog user is behind a webhook, so each row is a system row, and the already
    # disabled config moved nothing and gets no row.
    logs = list(ActivityLog.objects.filter(detail__trigger__job_id="delivery-multi-uninstall"))
    assert {log.item_id for log in logs} == {str(repo_config.id), str(second_config.id)}
    assert str(dormant_config.id) not in {log.item_id for log in logs}
    for log in logs:
        assert log.scope == "StamphogRepoConfig"
        assert log.activity == "updated"
        assert log.user is None
        assert log.is_system is True
        assert log.detail is not None
        enabled_change = next(change for change in log.detail["changes"] if change["field"] == "enabled")
        assert (enabled_change["before"], enabled_change["after"]) == (True, False)


def _selfdriving_payload(**overrides: Any) -> dict[str, Any]:
    """A synchronize delivery shaped like a self-driving inbox PR: bot-authored draft, repo-native branch."""
    kwargs: dict[str, Any] = {
        "action": "synchronize",
        "head_sha": "sha-2",
        "head_repo": REPO,
        "author_login": "posthog-code[bot]",
        "user_type": "Bot",
        "author_association": "NONE",
        "draft": True,
        **overrides,
    }
    return _pr_payload(**kwargs)


def _sync_repo_config(team_id: int, repo_config: StamphogRepoConfig) -> None:
    # The carve-out requires a synced config (connecting user present); the fixture row has none.
    with team_scope(team_id):
        StamphogRepoConfig.objects.filter(id=repo_config.id).update(connected_by_user_id=4242)


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_inbox_carve_out_rereviews_a_selfdriving_pr_past_every_gate(team, repo_config):
    # The whole carve-out in one delivery: a bot-authored DRAFT PR on a LABEL-mode repo with no
    # trigger label, whose author has no write permission — every pre-filter and gate would drop it —
    # still queues a re-review with inbox provenance stamped, because it is positively task-linked
    # and the acting reviewer's toggle is on. Any one gate accidentally re-applied breaks this.
    _sync_repo_config(team.id, repo_config)
    with team_scope(team.id):
        StamphogRepoConfig.objects.filter(id=repo_config.id).update(review_mode=ReviewMode.LABEL)

    dto = _signal_run_dto(team.id)
    with (
        patch(_FIND_RUN, return_value=dto) as mock_find,
        patch(_RESOLVER_SLOT, lambda team_id, report_id, created_by: 777),
    ):
        mock_execute = _run_task(_selfdriving_payload(), "delivery-inbox-sync", team.id, author_permission="read")

    with team_scope(team.id):
        run = ReviewRun.objects.select_related("pull_request").get()
    assert run.status == ReviewRunStatus.QUEUED
    assert run.head_sha == "sha-2"
    assert run.output["inbox_review"] == {
        "trigger": "webhook",
        "signal_report_id": str(dto.signal_report_id),
        "task_run_id": str(dto.run_id),
        "acting_user_id": 777,
    }
    # Stamped at creation, so a later review_mode change can't rewrite what the reviewer is told.
    # The repo is in LABEL mode here, so this also pins the precedence at the stamping site.
    assert run.output["review_trigger"] == "self_driving"
    mock_execute.assert_called_once_with(review_run_id=str(run.id), team_id=team.id)
    # Fork-safety feeds the lookup the base repo and GitHub's head ref (matched against the run's
    # server-stamped branch); the config's team scopes it.
    mock_find.assert_called_once_with(team_id=team.id, repository=REPO, head_branch="feature-branch")


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_inbox_carve_out_toggle_off_still_dismisses_stale_approvals(team, repo_config):
    # Decision: dismissal is never preference-gated. A synchronize on a task-linked PR whose acting
    # reviewer switched the toggle off must not re-review, but the standing approval from the earlier
    # head must still be retracted — otherwise it keeps satisfying required reviews over new commits.
    _sync_repo_config(team.id, repo_config)
    with (
        patch(_FIND_RUN, return_value=_signal_run_dto(team.id)),
        patch(_RESOLVER_SLOT, lambda team_id, report_id, created_by: None),
        patch("products.stamphog.backend.tasks.tasks.dismiss_stale_approvals_for_head", return_value=1) as dismiss,
    ):
        mock_execute = _run_task(_selfdriving_payload(), "delivery-inbox-off", team.id)

    with team_scope(team.id):
        assert ReviewRun.objects.count() == 0
    mock_execute.assert_not_called()
    dismiss.assert_not_called()  # no PullRequest row exists yet, so there is nothing to dismiss...

    # ...but with a prior run on record the retraction must fire.
    with team_scope(team.id):
        pr_obj = PullRequest.objects.create(team_id=team.id, repo_config=repo_config, pr_number=42)
        ReviewRun.objects.create(team_id=team.id, pull_request=pr_obj, head_sha="sha-1", posted_review_id=9)
    with (
        patch(_FIND_RUN, return_value=_signal_run_dto(team.id)),
        patch(_RESOLVER_SLOT, lambda team_id, report_id, created_by: None),
        patch("products.stamphog.backend.tasks.tasks.dismiss_stale_approvals_for_head", return_value=1) as dismiss,
    ):
        mock_execute = _run_task(_selfdriving_payload(), "delivery-inbox-off-2", team.id)

    dismiss.assert_called_once()
    # The copy must say why (nobody is opted in), not the generic no-longer-qualifies message.
    assert dismiss.call_args.kwargs["message"] == _INBOX_OPT_OUT_DISMISS_MESSAGE
    mock_execute.assert_not_called()


@pytest.mark.parametrize(
    "carve_kwargs,find_result_team_delta,resolver,expect_run",
    [
        ({}, 0, 777, True),
        ({"head_repo": "fork/widgets"}, 0, 777, False),
        ({"author_login": "dependabot[bot]"}, 0, 777, False),
        ({"action": "opened"}, 0, 777, False),
        ({"action": "ready_for_review", "draft": False}, 0, 777, False),
        ({}, 1, 777, False),
        ({}, 0, None, False),
    ],
    ids=[
        "synchronize_rereviews",
        "fork_head_is_never_linked",
        "foreign_bot_is_never_linked",
        "opened_is_the_receiver_legs_job",
        "ready_for_review_keeps_the_draft_verdict",
        "team_mismatch_fails_closed",
        "no_registered_resolver_fails_closed",
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_inbox_carve_out_scope(team, repo_config, carve_kwargs, find_result_team_delta, resolver, expect_run):
    # The carve-out must stay exactly as narrow as decided: later head-changing deliveries only
    # (opened belongs to the receiver leg; ready_for_review keeps the draft-time verdict), never for
    # fork heads, never across teams, and fail-closed when review_hog isn't there to answer the
    # toggle question. Everything else keeps today's bot-author skip.
    _sync_repo_config(team.id, repo_config)
    dto = _signal_run_dto(team.id + find_result_team_delta)
    resolver_fn = (lambda team_id, report_id, created_by: resolver) if resolver is not None else None
    with (
        patch(_FIND_RUN, return_value=dto),
        patch(_RESOLVER_SLOT, resolver_fn),
        # A ready bot PR outside the carve-out asks the repo policy whether it names the bot.
        patch("products.stamphog.backend.logic.bot_admission.StamphogGitHubClient") as policy_client,
    ):
        policy_client.return_value.get_default_branch_file.return_value = None
        mock_execute = _run_task(_selfdriving_payload(**carve_kwargs), f"delivery-scope-{uuid.uuid4()}", team.id)

    with team_scope(team.id):
        count = ReviewRun.objects.count()
    if expect_run:
        assert count == 1
        mock_execute.assert_called_once()
    else:
        assert count == 0
        mock_execute.assert_not_called()


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_inbox_carve_out_requires_task_linkage(team, repo_config):
    # A bot-authored PR with no matching implementation run (dependabot, a wizard/manual PostHog Code
    # PR) must keep today's behavior byte-for-byte: skipped, no run, no review.
    _sync_repo_config(team.id, repo_config)
    with (
        patch(_FIND_RUN, return_value=None),
        patch(_RESOLVER_SLOT, lambda team_id, report_id, created_by: 777),
    ):
        mock_execute = _run_task(_selfdriving_payload(), "delivery-inbox-unlinked", team.id)

    with team_scope(team.id):
        assert ReviewRun.objects.count() == 0
    mock_execute.assert_not_called()


@pytest.mark.parametrize(
    "pr_url,expected",
    [
        ("https://github.com/acme/widgets/pull/42", ("acme/widgets", 42)),
        # The anchor is load-bearing: unanchored, both lookalike shapes below would parse and hand
        # a caller-writable URL its pick of repo string.
        ("https://fakegithub.com/acme/widgets/pull/42", None),
        ("https://evil.example/github.com/acme/widgets/pull/42", None),
        ("not a url", None),
    ],
    ids=["canonical", "lookalike_host", "host_in_path", "garbage"],
)
def test_parse_pr_url_only_accepts_the_real_github_host(pr_url, expected):
    assert _parse_pr_url(pr_url) == expected


# Deterministic linkage ids so provenance assertions can name the exact run and report the
# patched facade lookup attests.
_LINKED_RUN_ID = uuid.UUID("00000000-0000-0000-0000-00000000aaaa")
_LINKED_REPORT_ID = uuid.UUID("00000000-0000-0000-0000-00000000bbbb")


def _linked_run_dto(team_id: int) -> SignalImplementationRunDTO:
    return SignalImplementationRunDTO(
        run_id=_LINKED_RUN_ID,
        task_id=uuid.uuid4(),
        team_id=team_id,
        signal_report_id=_LINKED_REPORT_ID,
        task_created_by_id=None,
    )


def _run_inbox_task(
    team_id: int,
    pr: dict[str, Any] | None,
    pr_url: str = f"https://github.com/{REPO}/pull/42",
    app_slug: str = APP_SLUG,
    repository: str = REPO,
    resolver=lambda team_id, report_id, preferred: (preferred or 0) + 111,
    linked: SignalImplementationRunDTO | None | str = "match",
):
    """Run process_inbox_pr_review with GitHub and Temporal mocked; returns (mock_execute, mock_client).

    The resolver default models an opted-in reviewer; the execution-time re-check fails closed
    without one (the process-global registry would otherwise resolve real, empty fixtures). It
    derives its pick from the preferred id (777 -> 888) so one provenance assertion proves both
    halves of the contract: the queued id is passed through as the preferred pick, and the
    resolver's return, not the queued id, is what gets stamped. ``linked`` is what the patched
    branch-linkage lookup returns: the default "match" models the queued run owning the PR's head
    branch; pass None or a foreign DTO to model a PR no stamped run (or a different run) owns.
    """
    find_result = _linked_run_dto(team_id) if linked == "match" else linked
    with (
        team_scope(team_id),
        override_settings(GITHUB_APP_SLUG=app_slug),
        patch(_RESOLVER_SLOT, resolver),
        patch(_FIND_RUN, return_value=find_result),
        patch("products.stamphog.backend.tasks.tasks.transaction.on_commit", side_effect=lambda fn, using=None: fn()),
        patch("products.stamphog.backend.tasks.tasks.execute_stamphog_review_workflow") as mock_execute,
        patch("products.stamphog.backend.tasks.tasks.StamphogGitHubClient") as mock_client,
    ):
        mock_client.return_value.get_pr.return_value = pr
        process_inbox_pr_review(
            team_id=team_id,
            pr_url=pr_url,
            repository=repository,
            acting_user_id=777,
            signal_report_id=str(_LINKED_REPORT_ID),
            task_run_id=str(_LINKED_RUN_ID),
        )
    return mock_execute, mock_client


def _inbox_pr(
    state: str = "open",
    head_sha: str = "sha-1",
    author_login: str = "posthog-code[bot]",
    user_type: str = "Bot",
    head_repo: str = REPO,
) -> dict[str, Any]:
    """The REST get_pr shape the receiver-leg task consumes (no webhook payload on this leg).

    A real get_pr response carries head.repo.full_name, which the server-attested identity check
    needs; defaults describe a genuine self-driving PR (App bot author, repo-native head).
    """
    return {
        "number": 42,
        "state": state,
        "html_url": f"https://github.com/{REPO}/pull/42",
        "title": "feat: self-driving fix",
        "user": {"login": author_login, "type": user_type},
        "draft": True,
        "head": {"sha": head_sha, "ref": "posthog-code/fix", "repo": {"full_name": head_repo}},
        "updated_at": "2026-07-20T00:00:00Z",
    }


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_inbox_receiver_leg_reviews_the_draft_pr(team, repo_config):
    # The receiver leg's spine: a synced+enabled config + an open (draft, bot-authored) PR fetched
    # from GitHub -> PullRequest upserted, run created with inbox provenance (what flips the engine's
    # self-driving carve-out), workflow started. Without the provenance the engine refuses the bot
    # author and the whole feature silently never reviews anything.
    _sync_repo_config(team.id, repo_config)
    mock_execute, _ = _run_inbox_task(team.id, _inbox_pr())

    with team_scope(team.id):
        run = ReviewRun.objects.select_related("pull_request").get()
    assert run.status == ReviewRunStatus.QUEUED
    assert run.head_sha == "sha-1"
    assert run.delivery_id is None
    assert run.pull_request.pr_number == 42
    assert run.output["inbox_review"] == {
        "trigger": "inbox",
        "signal_report_id": str(_LINKED_REPORT_ID),
        "task_run_id": str(_LINKED_RUN_ID),
        "acting_user_id": 888,
    }
    mock_execute.assert_called_once_with(review_run_id=str(run.id), team_id=team.id)


@pytest.mark.parametrize(
    "resolver",
    [None, lambda team_id, report_id, created_by: None],
    ids=["no_resolver_registered", "everyone_opted_out"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_inbox_receiver_leg_skips_when_opt_in_is_revoked_before_execution(team, repo_config, resolver):
    # The toggle is checked when the receiver queues the job, but broker latency and GitHub-fetch
    # retries can stretch that gap to minutes. A reviewer who opted out in between must not still
    # get the bot/draft bypass and a real approval — the execution-time re-check through the same
    # resolver hook the webhook leg uses (fail-closed when unregistered) is what this pins.
    _sync_repo_config(team.id, repo_config)
    mock_execute, _ = _run_inbox_task(team.id, _inbox_pr(), resolver=resolver)

    with team_scope(team.id):
        assert ReviewRun.objects.count() == 0
    mock_execute.assert_not_called()


@pytest.mark.parametrize(
    "linked_factory",
    [lambda team_id: None, _signal_run_dto],
    ids=["no_stamped_run_owns_the_head_branch", "head_branch_belongs_to_a_different_run"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_inbox_receiver_leg_requires_the_server_stamped_branch_linkage(team, repo_config, linked_factory):
    # The Celery args only queued this job; output.pr_url that produced them is API-writable. The
    # authorization is GitHub's head ref matching the branch the server stamped at run creation —
    # a PR no stamped run owns, or one owned by a different run than the one that queued the job,
    # must be refused, or a rewritten pr_url could aim the approve-first bypass at any App PR.
    _sync_repo_config(team.id, repo_config)
    mock_execute, _ = _run_inbox_task(team.id, _inbox_pr(), linked=linked_factory(team.id))

    with team_scope(team.id):
        assert ReviewRun.objects.count() == 0
    mock_execute.assert_not_called()


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_inbox_receiver_leg_refuses_a_pr_outside_the_linked_task_repo(team, repo_config):
    # The task->PR link this leg rides on (output.pr_url) is writable through the task-run API, so a
    # PR outside the linked task's own repository must be refused before anything is fetched —
    # otherwise a run in one repo could aim an approve-first review at any App-authored PR in
    # another repo the team happens to have configured. The webhook leg scopes its task lookup by
    # repository already; this keeps the two legs symmetric.
    _sync_repo_config(team.id, repo_config)
    mock_execute, mock_client = _run_inbox_task(
        team.id, _inbox_pr(), pr_url="https://github.com/PostHog/some-other-repo/pull/42", repository=REPO
    )

    with team_scope(team.id):
        assert ReviewRun.objects.count() == 0
    mock_client.assert_not_called()
    mock_execute.assert_not_called()


@pytest.mark.parametrize(
    "config_mutation",
    [
        lambda c: c.update(enabled=False),
        lambda c: c.update(installation_id=""),
        lambda c: c.update(connected_by_user_id=None),
        lambda c: c.update(repository="acme/other-repo"),
    ],
    ids=["disabled", "never_synced", "no_connecting_user", "different_repo"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_inbox_receiver_leg_noops_without_a_reviewable_config(team, repo_config, config_mutation):
    # Self-scoping (decision): toggle on without a synced+enabled config covering the PR's repository
    # is a silent no-op — no GitHub fetch, no run — so the toggle is inert for teams that never
    # installed the Stamphog App, and a disabled/unsynced repo can't be reviewed through the side door.
    _sync_repo_config(team.id, repo_config)
    with team_scope(team.id):
        config_mutation(StamphogRepoConfig.objects.filter(id=repo_config.id))

    mock_execute, mock_client = _run_inbox_task(team.id, _inbox_pr())

    with team_scope(team.id):
        assert ReviewRun.objects.count() == 0
    mock_execute.assert_not_called()
    mock_client.return_value.get_pr.assert_not_called()


@pytest.mark.parametrize(
    "existing_status,fetched_head,expect_started,expected_runs",
    [
        (ReviewRunStatus.QUEUED, "sha-1", "existing", 1),
        (ReviewRunStatus.COMPLETED, "sha-1", None, 1),
        (ReviewRunStatus.FAILED, "sha-1", "new", 2),
        (ReviewRunStatus.COMPLETED, "sha-2", "new", 2),
        (ReviewRunStatus.QUEUED, "sha-2", "new", 2),
    ],
    ids=[
        "stranded_queued_run_restarts",
        "completed_run_noop",
        "failed_run_recreated_on_refire",
        "missed_webhook_head_gets_reviewed",
        "stale_queued_run_superseded_for_new_head",
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_inbox_receiver_leg_refires_dedupe_on_the_current_head(
    team, repo_config, existing_status, fetched_head, expect_started, expected_runs
):
    # The TaskRun receiver re-fires on every output save carrying the PR URL. At an already-handled
    # head it must not mint a second run (and a second sandbox) per save — except a still-QUEUED run
    # whose post-commit workflow start failed, which gets restarted instead of stranded. A FAILED
    # run doesn't count as handled: the refire recreates it, so a single-commit PR whose one review
    # died isn't permanently stranded without a verdict. At a head the webhook leg never delivered
    # (a lost synchronize), the refire is the only path left that reviews the new commits, so it
    # must supersede and create.
    _sync_repo_config(team.id, repo_config)
    with team_scope(team.id):
        pr_obj = PullRequest.objects.create(team_id=team.id, repo_config=repo_config, pr_number=42)
        existing = ReviewRun.objects.create(
            team_id=team.id, pull_request=pr_obj, head_sha="sha-1", status=existing_status
        )

    mock_execute, _ = _run_inbox_task(team.id, _inbox_pr(head_sha=fetched_head))

    with team_scope(team.id):
        assert ReviewRun.objects.count() == expected_runs
        if expect_started == "existing":
            mock_execute.assert_called_once_with(review_run_id=str(existing.id), team_id=team.id)
        elif expect_started == "new":
            new_run = ReviewRun.objects.exclude(id=existing.id).get()
            assert new_run.head_sha == fetched_head
            mock_execute.assert_called_once_with(review_run_id=str(new_run.id), team_id=team.id)
        else:
            mock_execute.assert_not_called()


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_inbox_receiver_leg_stale_fetch_does_not_supersede_a_newer_run(team, repo_config):
    # Race: the receiver's REST fetch returns a pre-push snapshot while the push's synchronize
    # delivery already committed a run at the new head. Without the payload-clock recheck the
    # older snapshot would supersede that run and re-review the outdated head.
    _sync_repo_config(team.id, repo_config)
    with team_scope(team.id):
        pr_obj = PullRequest.objects.create(
            team_id=team.id,
            repo_config=repo_config,
            pr_number=42,
            payload_updated_at=parse_datetime("2026-07-21T00:00:00Z"),
        )
        newer = ReviewRun.objects.create(
            team_id=team.id, pull_request=pr_obj, head_sha="sha-2", status=ReviewRunStatus.QUEUED
        )

    # _inbox_pr's updated_at (2026-07-20) is older than the stored payload clock.
    mock_execute, _ = _run_inbox_task(team.id, _inbox_pr(head_sha="sha-1"))

    with team_scope(team.id):
        newer.refresh_from_db()
        assert newer.status == ReviewRunStatus.QUEUED
        assert ReviewRun.objects.count() == 1
    mock_execute.assert_not_called()


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_inbox_receiver_leg_skips_a_closed_pr(team, repo_config):
    # A late output save can re-fire the receiver long after the PR closed or merged; reviewing a
    # closed PR burns a sandbox to post a verdict nobody can act on.
    _sync_repo_config(team.id, repo_config)
    mock_execute, _ = _run_inbox_task(team.id, _inbox_pr(state="closed"))

    with team_scope(team.id):
        assert ReviewRun.objects.count() == 0
    mock_execute.assert_not_called()


@pytest.mark.parametrize(
    "pr_kwargs,app_slug",
    [
        ({"author_login": "dependabot[bot]", "user_type": "Bot"}, APP_SLUG),
        ({"head_repo": "fork/widgets"}, APP_SLUG),
        ({"author_login": "human-dev", "user_type": "User"}, APP_SLUG),
        ({}, ""),
    ],
    ids=["foreign_bot", "fork_head", "human_author", "app_slug_unconfigured"],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_inbox_receiver_leg_refuses_non_self_driving_prs(team, repo_config, pr_kwargs, app_slug):
    # output.pr_url is caller-writable, so the receiver re-verifies server-attested identity before
    # stamping inbox provenance: a foreign bot, a fork head, a human author, or an instance with no
    # App slug configured must never mint an inbox-provenance run (the stamp that flips the engine's
    # bot/draft bypass). Guards the escalation where a member points a signal-report run at an
    # arbitrary open PR in a configured repo to win an approve-first review past every gate.
    _sync_repo_config(team.id, repo_config)
    mock_execute, _ = _run_inbox_task(team.id, _inbox_pr(**pr_kwargs), app_slug=app_slug)

    with team_scope(team.id):
        assert ReviewRun.objects.count() == 0
    mock_execute.assert_not_called()


_APPROVED = """diff --git a/posthog/api/thing.py b/posthog/api/thing.py
index aaa..bbb 100644
--- a/posthog/api/thing.py
+++ b/posthog/api/thing.py
@@ -1,2 +1,3 @@
 keep
+added
"""


def _approved_run(team_id: int, *, lifted: bool | None = False) -> None:
    attestation = {} if lifted is None else {"gate_attestation": {"attested": True, "lifted": lifted}}
    with team_scope(team_id):
        ReviewRun.objects.filter(pull_request__pr_number=42).update(
            verdict=ReviewVerdict.APPROVED,
            posted_review_id=9,
            output={"pr": {"base": {"sha": "base-1"}}, **attestation},
            # The sandbox's own report, which says no check lifted anything and must decide nothing.
            gate_result={"classification": {"lifted_files": {}}},
        )


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
@pytest.mark.parametrize(
    "review_mode,author_permission,same_diff,clean_base_merge,lifted,expect_retained",
    [
        (ReviewMode.ALL, "write", True, False, False, True),
        (ReviewMode.ALL, "write", False, False, False, False),
        (ReviewMode.ALL, "write", False, True, False, True),
        (ReviewMode.ALL, "write", True, False, True, False),
        (ReviewMode.ALL, "write", True, False, None, False),
        # The push lacks the trigger label, so it skips the review. A silent approval survives a clean base merge.
        (ReviewMode.LABEL, "write", False, True, False, True),
        (ReviewMode.LABEL, "write", False, False, False, False),
        # The main path drops an author below write before retention, so the label skip retains nothing for one.
        (ReviewMode.LABEL, "read", True, False, False, False),
    ],
    ids=[
        "identical_diff_retains",
        "changed_diff_dismisses",
        "clean_base_merge_retains",
        "lifted_approval_dismisses",
        "approval_the_worker_did_not_record_dismisses",
        "label_skip_clean_base_merge_retains",
        "label_skip_changed_diff_dismisses",
        "label_skip_author_below_write_dismisses",
    ],
)
def test_push_retains_the_approval_only_when_the_diff_is_identical(
    team, repo_config, review_mode, author_permission, same_diff, clean_base_merge, lifted, expect_retained
):
    # A merge of the base branch does not change any blob in the PR's own diff, so there is nothing
    # new to review, and a dismissal would drop the PR out of merge readiness. A blob that did move
    # is content that the approval no longer covers, and that case keeps the stale-approval
    # invariant intact, unless the push is a proven clean merge of the base branch.
    #
    # Each case uses its own delivery id, because _mark_pr_event_processed writes to the
    # process-wide cache. A shared id would let the first case remove the second case's deliveries
    # as duplicates.
    case = f"{review_mode}-{author_permission}-{same_diff}-{clean_base_merge}-{lifted}"
    current_diff = _APPROVED if same_diff else _APPROVED.replace("+added", "+something else")
    _run_task(_pr_payload(), f"delivery-retention-approved-{case}", team.id)
    _approved_run(team.id, lifted=lifted)
    with team_scope(team.id):
        StamphogRepoConfig.objects.filter(id=repo_config.id).update(
            review_mode=review_mode, routing_mode=RoutingMode.FALLBACK
        )
    # The first run cached the author's write permission.
    cache.clear()

    with (
        patch("products.stamphog.backend.tasks.tasks.dismiss_stale_approvals_for_head", return_value=1) as dismiss,
        patch("products.stamphog.backend.tasks.tasks.base_merge_is_clean", return_value=clean_base_merge),
        patch(_ROUTE_AFTER_RETRACTION) as route_after_retraction,
    ):
        mock_execute = _run_task(
            _pr_payload(action="synchronize", head_sha="sha-2"),
            f"delivery-retention-push-{case}",
            team.id,
            author_permission=author_permission,
            compare_diffs=[_APPROVED, current_diff],
        )

    with team_scope(team.id):
        run_count = ReviewRun.objects.count()
    if expect_retained:
        dismiss.assert_not_called()
        mock_execute.assert_not_called()
        route_after_retraction.assert_not_called()
        assert run_count == 1
    elif review_mode == ReviewMode.LABEL:
        dismiss.assert_called_once()
        mock_execute.assert_not_called()
        route_after_retraction.assert_called_once_with(
            team_id=team.id, repo_config_id=str(repo_config.id), pr_number=42
        )
        assert run_count == 1
    else:
        mock_execute.assert_called_once()
        route_after_retraction.assert_not_called()
        assert run_count == 2


_PERSON_APPROVED = {
    "user": {"login": "maintainer", "type": "User"},
    "state": "APPROVED",
    "author_association": "MEMBER",
}


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
@pytest.mark.parametrize(
    "earlier_trigger,earlier_verdict,pr_reviews,clean_review_switch,head_repo,expect_silent",
    [
        ("manual", ReviewVerdict.APPROVED, [], False, REPO, False),
        ("label", ReviewVerdict.REFUSED, [], False, REPO, True),
        ("reviewhog_clean", ReviewVerdict.APPROVED, [], True, REPO, True),
        ("reviewhog_clean", ReviewVerdict.APPROVED, [], False, REPO, None),
        ("manual", ReviewVerdict.APPROVED, [_PERSON_APPROVED], False, REPO, None),
        ("manual", ReviewVerdict.APPROVED, [], False, "someone/widgets-fork", None),
        ("all", ReviewVerdict.APPROVED, [], False, REPO, None),
    ],
    ids=[
        "requested_approval_follows_up_visibly",
        "refusal_follows_up_silently",
        "silent_approval_follows_up_silently",
        "clean_review_switch_off_ends_the_request",
        "person_approval_ends_the_request",
        "fork_head_needs_a_fresh_request",
        "unrequested_run_skips",
    ],
)
def test_label_mode_push_follows_up_an_earlier_request(
    team, repo_config, earlier_trigger, earlier_verdict, pr_reviews, clean_review_switch, head_repo, expect_silent
):
    with team_scope(team.id):
        StamphogRepoConfig.objects.filter(id=repo_config.id).update(
            review_mode=ReviewMode.LABEL, review_on_clean_external_review=clean_review_switch
        )
        pr_obj = PullRequest.objects.create(team_id=team.id, repo_config=repo_config, pr_number=42)
        earlier = ReviewRun.objects.create(
            team_id=team.id,
            pull_request=pr_obj,
            head_sha="sha-1",
            status=ReviewRunStatus.COMPLETED,
            verdict=earlier_verdict,
            output={"review_trigger": earlier_trigger},
        )

    with patch("products.stamphog.backend.tasks.tasks.dismiss_stale_approvals_for_head", return_value=0) as dismiss:
        mock_execute = _run_task(
            _pr_payload(action="synchronize", head_sha="sha-2", head_repo=head_repo),
            f"delivery-follow-up-{uuid.uuid4()}",
            team.id,
            pr_reviews=pr_reviews,
        )

    with team_scope(team.id):
        follow_up = ReviewRun.objects.filter(head_sha="sha-2").first()
    if expect_silent is None:
        assert follow_up is None
        mock_execute.assert_not_called()
        dismiss.assert_called_once()
        return
    assert follow_up is not None
    assert follow_up.output["review_trigger"] == "follow_up"
    assert follow_up.output["follow_up"] == {
        "silent": expect_silent,
        "after_run_id": str(earlier.id),
        "origin": earlier_trigger,
    }
    assert follow_up.is_silent is expect_silent
    mock_execute.assert_called_once_with(review_run_id=str(follow_up.id), team_id=team.id)


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
@pytest.mark.parametrize("quiet_misses,expect_follow_up", [(4, True), (5, False)], ids=["below_cap", "at_cap"])
def test_label_mode_push_stops_after_the_quiet_cap(team, repo_config, quiet_misses, expect_follow_up):
    with team_scope(team.id):
        StamphogRepoConfig.objects.filter(id=repo_config.id).update(review_mode=ReviewMode.LABEL)
        pr_obj = PullRequest.objects.create(team_id=team.id, repo_config=repo_config, pr_number=42)
        for index in range(quiet_misses):
            ReviewRun.objects.create(
                team_id=team.id,
                pull_request=pr_obj,
                head_sha=f"sha-old-{index}",
                status=ReviewRunStatus.COMPLETED,
                verdict=ReviewVerdict.REFUSED,
                output={"review_trigger": "follow_up", "follow_up": {"silent": True, "after_run_id": "x"}},
            )

    _run_task(
        _pr_payload(action="synchronize", head_sha="sha-2", head_repo=REPO),
        f"delivery-follow-up-cap-{uuid.uuid4()}",
        team.id,
    )

    with team_scope(team.id):
        assert ReviewRun.objects.filter(head_sha="sha-2").exists() is expect_follow_up


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_failed_follow_up_lookup_retracts_the_approval_before_retrying(team, repo_config):
    with team_scope(team.id):
        StamphogRepoConfig.objects.filter(id=repo_config.id).update(review_mode=ReviewMode.LABEL)
        pr_obj = PullRequest.objects.create(team_id=team.id, repo_config=repo_config, pr_number=42)
        ReviewRun.objects.create(
            team_id=team.id,
            pull_request=pr_obj,
            head_sha="sha-1",
            status=ReviewRunStatus.COMPLETED,
            verdict=ReviewVerdict.APPROVED,
            posted_review_id=9,
            output={"review_trigger": "manual"},
        )

    with (
        patch("products.stamphog.backend.tasks.tasks.dismiss_stale_approvals_for_head", return_value=1) as dismiss,
        pytest.raises(requests.ConnectionError),
    ):
        _run_task(
            _pr_payload(action="synchronize", head_sha="sha-2", head_repo=REPO),
            f"delivery-follow-up-error-{uuid.uuid4()}",
            team.id,
            pr_reviews=requests.ConnectionError("github down"),
        )

    dismiss.assert_called_once()
    with team_scope(team.id):
        assert not ReviewRun.objects.filter(head_sha="sha-2").exists()


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_retention_reads_both_sides_from_pinned_commits(team, repo_config):
    # get_pr_files answers for the head that is live when the request runs. A contributor could push
    # the approved content, wait for the comparison, and then push the unreviewed head again. Two
    # immutable commits leave no such window. Retention must therefore never call the PR-files
    # endpoint, and must pin each side to the base and the head that it decides about.
    _run_task(_pr_payload(), "delivery-pinned-approved", team.id)
    _approved_run(team.id)

    mock_execute = _run_task(
        _pr_payload(action="synchronize", head_sha="sha-2", base_sha="base-2"),
        "delivery-pinned-push",
        team.id,
        compare_diffs=[_APPROVED, _APPROVED],
    )

    client = mock_execute.github
    client.get_pr_files.assert_not_called()
    assert [call.args[1:] for call in client.compare_diff.call_args_list] == [
        ("base-1", "sha-1"),
        ("base-2", "sha-2"),
    ]


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_manually_dismissed_approval_is_not_retained(team, repo_config):
    # A maintainer who dismisses stamphog's review on GitHub updates nothing in the product DB, so
    # the stored review id still looks like a standing approval. Retention over it would skip the
    # replacement review and leave the PR with no approval at all.
    _run_task(_pr_payload(), "delivery-dismissed-approved", team.id)
    _approved_run(team.id)

    mock_execute = _run_task(
        _pr_payload(action="synchronize", head_sha="sha-2"),
        "delivery-dismissed-push",
        team.id,
        compare_diffs=[_APPROVED, _APPROVED],
        active_approval_ids=[],
    )

    mock_execute.assert_called_once()
    with team_scope(team.id):
        assert ReviewRun.objects.count() == 2


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_retained_approval_still_counts_as_approved_at_merge(team, repo_config):
    # The merge handler matches an approving run on head_sha alone. A retained approval was posted
    # at an earlier head, so without the retained-head record the merge reads as unapproved, and the
    # PR drops out of the daily digest permanently, because merged_at makes the redelivery a
    # no-op.
    with team_scope(team.id):
        repo_config.digest_enabled = True
        repo_config.save()
    _run_task(_pr_payload(), "delivery-retain-merge-approved", team.id)
    _approved_run(team.id)

    _run_task(
        _pr_payload(action="synchronize", head_sha="sha-2"),
        "delivery-retain-merge-push",
        team.id,
        compare_diffs=[_APPROVED, _APPROVED],
    )
    with team_scope(team.id):
        run = ReviewRun.objects.get(pull_request__pr_number=42)
        assert run.output["retained_head_shas"] == ["sha-2"]

    payload = _pr_payload(action="closed", head_sha="sha-2")
    payload["pull_request"]["merged"] = True
    payload["pull_request"]["merged_at"] = "2026-08-19T00:00:00Z"
    # Audience resolution calls GitHub for team membership. Stub it, so that the assertion covers
    # only whether the merge counted as approved, which is the one thing that the retained head
    # decides.
    audience = ResolvedAudience(key="team:devex", reason=AudienceReason.AUTHORED)
    with patch("products.stamphog.backend.tasks.tasks.resolve_audiences", return_value=[audience]) as resolve:
        _run_task(payload, "delivery-retain-merge-closed", team.id)

    resolve.assert_called_once()
    with team_scope(team.id):
        merged = PullRequest.objects.get(repo_config=repo_config, pr_number=42)
        assert merged.merged_at is not None
        assert list(PullRequestAudience.objects.filter(pull_request=merged).values_list("audience_key", flat=True)) == [
            "team:devex"
        ]


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
@pytest.mark.parametrize(
    "output",
    [{}, {"pr": None}, {"pr": {"base": None}}, {"pr": {"base": {}}}],
    ids=["no_pr", "null_pr", "null_base", "empty_base"],
)
def test_retention_needs_a_usable_approved_base_sha(team, repo_config, output):
    # Without the base, the code cannot pin the approved side. A malformed payload must therefore
    # read as "cannot answer", and must not raise into the caller's catch-all.
    _run_task(_pr_payload(), f"delivery-base-{list(output)}-{output}", team.id)
    with team_scope(team.id):
        ReviewRun.objects.filter(pull_request__pr_number=42).update(posted_review_id=9, output=output)

    mock_execute = _run_task(
        _pr_payload(action="synchronize", head_sha="sha-2"),
        f"delivery-base-push-{list(output)}-{output}",
        team.id,
        compare_diffs=[_APPROVED, _APPROVED],
    )

    mock_execute.assert_called_once()


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
@pytest.mark.parametrize(
    "action,policy,expect_removal,expect_comment",
    [
        ("labeled", None, True, True),
        ("synchronize", None, True, False),
        # Stamphog reviews this bot's PRs, so the explanation would be false.
        ("labeled", _BOT_AUTHORS_POLICY, False, False),
    ],
)
def test_trigger_label_is_taken_back_off_a_bot_pr(team, repo_config, action, policy, expect_removal, expect_comment):
    # A labeled bot PR gets an explanation and loses the label again. Without that removal
    # the label stays on the PR while every later delivery silently takes the bot-author skip, so
    # the PR looks reviewed but never is. The explanation is posted only where a person just
    # acted.
    with team_scope(team.id):
        repo_config.review_mode = ReviewMode.LABEL
        repo_config.save()
    cache.delete(f"stamphog:bot_authors:{repo_config.id}")
    payload = _renovate_pr(action=action, labels=["stamphog"], added_label="stamphog")

    with patch("products.stamphog.backend.logic.bot_admission.StamphogGitHubClient") as policy_client:
        policy_client.return_value.get_default_branch_file.return_value = policy
        client = _run_task(payload, f"delivery-bot-label-{action}-{policy is None}", team.id).github
    assert client.remove_pr_label.called is expect_removal
    if expect_removal:
        client.remove_pr_label.assert_called_once_with(REPO, 42, "stamphog")
    assert client.upsert_sticky_comment.called is expect_comment
    with team_scope(team.id):
        assert ReviewRun.objects.count() == 0


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_rejected_label_request_retries_a_kept_label_and_comments_once(team, repo_config):
    pr = _pr_payload(action="labeled", labels=["stamphog"], added_label="stamphog")["pull_request"]
    with patch("products.stamphog.backend.tasks.tasks.StamphogGitHubClient") as client_class:
        client = client_class.return_value
        client.remove_pr_label.side_effect = requests.ConnectionError("down")
        with pytest.raises(requests.ConnectionError):
            _reject_label_request(repo_config, pr, "Nothing new.")
        client.upsert_sticky_comment.assert_not_called()

        client.remove_pr_label.side_effect = None
        for notice in ("Nothing new.", "Nothing new.", "A review is running."):
            _reject_label_request(repo_config, pr, notice)

    assert [posted.args[2] for posted in client.upsert_sticky_comment.call_args_list] == [
        "Nothing new.",
        "A review is running.",
    ]


@pytest.mark.parametrize(
    "review_mode,enabled,github_answer,expect_post",
    [
        pytest.param(ReviewMode.LABEL, True, FakeResponse(201), True, id="created"),
        pytest.param(ReviewMode.LABEL, True, FakeResponse(422), True, id="already_exists"),
        pytest.param(ReviewMode.LABEL, True, FakeResponse(403), True, id="not_permitted"),
        pytest.param(ReviewMode.LABEL, True, requests.ConnectionError("down"), True, id="network_error"),
        pytest.param(ReviewMode.ALL, True, FakeResponse(201), True, id="all_mode"),
        pytest.param(ReviewMode.LABEL, False, FakeResponse(201), False, id="paused"),
    ],
)
@pytest.mark.django_db(databases=PRODUCT_DATABASES)
def test_create_trigger_label_never_raises(team, repo_config, review_mode, enabled, github_answer, expect_post):
    StamphogRepoConfig.objects.unscoped().filter(id=repo_config.id).update(
        review_mode=review_mode, enabled=enabled, trigger_label="review-me"
    )
    calls: list[tuple[str, str, Any]] = []

    def fake_request(method: str, url: str, **kwargs: Any) -> FakeResponse:
        if url.endswith("/access_tokens"):
            return FakeResponse(201, json_data={"token": "t", "expires_at": "2999-01-01T00:00:00Z"})
        calls.append((method, url, kwargs.get("json")))
        if isinstance(github_answer, Exception):
            raise github_answer
        return github_answer

    _GH = "products.stamphog.backend.logic.github_client"
    with (
        override_settings(STAMPHOG_GITHUB_APP_ID="1", STAMPHOG_GITHUB_APP_PRIVATE_KEY=_generate_app_private_key()),
        patch(f"{_GH}.github_request", fake_request),
        patch(f"{_GH}.remember_observed_core_limit", lambda *a, **k: None),
        patch(f"{_GH}.raise_if_github_rate_limited", lambda *a, **k: None),
    ):
        create_trigger_label(team.id, str(repo_config.id))

    expected_body = {"name": "review-me", "color": TRIGGER_LABEL_COLOR, "description": TRIGGER_LABEL_DESCRIPTION}
    assert calls == ([("POST", f"https://api.github.com/repos/{REPO}/labels", expected_body)] if expect_post else [])
