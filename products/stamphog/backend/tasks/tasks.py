"""Celery tasks for stamphog — the inbound PR review path.

``process_pull_request_event`` is the durable hand-off from the GitHub webhook:
it dedupes redeliveries, resolves the repo config, upserts the PR-grain
``PullRequest`` row, supersedes any stale in-flight run for the same PR, creates
a fresh ReviewRun, and kicks off the Temporal review workflow once the row commits.
"""

import re
import hashlib
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any, cast

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, router, transaction
from django.db.models import Q, QuerySet
from django.db.models.fields.json import KeyTransform
from django.utils import timezone
from django.utils.dateparse import parse_datetime

import requests
import structlog
from celery import Task, shared_task

from posthog.dataclasses import frozen
from posthog.egress.github.transport import GitHubEgressBudgetExhausted, GitHubRateLimitError
from posthog.egress.limiter.policies import Priority
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.models.team import Team

from products.stamphog.backend.activity_logging import DISABLED_FIELDS, log_repo_configs_disabled_by_webhook
from products.stamphog.backend.facade.contracts import ReviewRequestRefusedError, StamphogGitHubError
from products.stamphog.backend.facade.enums import (
    ACTIVE_BROADCAST_REQUEST_STATUSES,
    ROUTING_ACTIONS,
    TERMINAL_STATUSES,
    ReviewMode,
    ReviewRequestRefusal,
    ReviewRunStatus,
    ReviewTrigger,
    ReviewVerdict,
)
from products.stamphog.backend.facade.inbox_hooks import get_inbox_acting_reviewer_resolver
from products.stamphog.backend.logic.approval_retention import (
    CLEAN_BASE_MERGE,
    MAX_RETAINED_HEADS,
    RETAINED_HEADS_KEY,
    UNCHANGED_DIFF,
    approved_diff_unchanged,
    base_merge_is_clean,
)
from products.stamphog.backend.logic.approvals import DEFAULT_DISMISS_MESSAGE, dismiss_stale_approvals_for_head
from products.stamphog.backend.logic.attestation_checks import AttestationCheck, all_reported, attestation_check
from products.stamphog.backend.logic.audiences import ResolvedAudience, resolve_audiences
from products.stamphog.backend.logic.bot_admission import admitted_bot_author
from products.stamphog.backend.logic.broadcast_requests import (
    BroadcastRequestAsk,
    OpenedBroadcastRequest,
    open_broadcast_request,
)
from products.stamphog.backend.logic.broadcast_settings import broadcast_channel
from products.stamphog.backend.logic.decision_fingerprint import WITHHELD_RUN_OUTPUT_KEY
from products.stamphog.backend.logic.follow_up import (
    FOLLOW_UP_HISTORY_RUNS,
    QUIET_FOLLOW_UPS_PER_PR,
    FollowUp,
    follow_up_after,
    follow_up_origin,
    person_decided,
    quiet_misses,
)
from products.stamphog.backend.logic.github_client import StamphogGitHubClient
from products.stamphog.backend.logic.installations import (
    delete_installation,
    remove_from_installation_snapshot,
    reviewable_repo_config,
    reviewable_repo_configs,
)
from products.stamphog.backend.logic.merge_approval import approving_run_at_head
from products.stamphog.backend.logic.rerun_evidence import evidence_fingerprint
from products.stamphog.backend.logic.review_trigger import FOLLOW_UP_OUTPUT_KEY, derive_review_trigger, is_silent_output
from products.stamphog.backend.logic.reviewer import parse_reviewer_output
from products.stamphog.backend.logic.routing.service import ROUTING_SAFETY_NET_SECONDS, RoutingBusy, is_fork
from products.stamphog.backend.logic.routing.triggers import (
    FinishedReview,
    ReviewPath,
    route_after_approval_retracted,
    route_after_attestation_poll,
    route_after_external_review,
    route_after_head_change,
    route_after_verdict,
    route_on_pull_request_event,
    route_on_safety_net,
    routes_after_review,
    verdict_outcome,
)
from products.stamphog.backend.logic.scrubbing import neutralize_active_markdown, scrub_credentials
from products.stamphog.backend.logic.workflow_proofs import seen_on_head
from products.stamphog.backend.models import (
    BroadcastRequest,
    PullRequest,
    PullRequestAudience,
    ReviewRun,
    StamphogInstallation,
    StamphogRepoConfig,
)
from products.stamphog.backend.tasks.broadcast_requests import (
    queue_broadcast_request_refresh,
    refresh_broadcast_requests_for_pull_request,
)
from products.stamphog.backend.temporal.client import execute_stamphog_review_workflow
from products.tasks.backend.facade.api import find_signal_implementation_run

logger = structlog.get_logger(__name__)

# Redelivery dedup: GitHub retries the same X-GitHub-Delivery on 5xx/timeouts for a
# while, so we swallow repeats within this window (workflow start is idempotent too).
STAMPHOG_PR_EVENT_IDEMPOTENCY_TTL_SECONDS = 6 * 60
STAMPHOG_PR_EVENT_IDEMPOTENCY_KEY_PREFIX = "stamphog:github:pr_event:"

# PR actions worth a (re)review. Anything else (closed, assigned, edited, ...) is dropped.
# `labeled` counts only for the repo's trigger label (_review_mode_skip_reason). Every add fires a new delivery
# id, so LABEL mode queues under a cooldown and ALL mode re-reviews only on new evidence.
RELEVANT_PR_ACTIONS = frozenset({"opened", "synchronize", "ready_for_review", "reopened", "labeled"})

# Actions that (may) move the PR head. When one of these is skipped by the LABEL-mode gate, a prior
# stamphog approval at the old head must still be retracted — the review workflow that normally does it
# is skipped. `reopened` doesn't move the head itself but is included defensively.
_HEAD_CHANGING_ACTIONS = frozenset({"synchronize", "reopened"})
# Actions that can leave a PR at a head that no run covers. A draft's pushes start no review, so
# marking it ready counts too.
_FOLLOW_UP_ACTIONS = frozenset({"synchronize", "reopened", "ready_for_review"})


def _is_base_retarget(payload: dict[str, Any]) -> bool:
    # A base retarget arrives as `edited` with a `changes.base` entry.
    return payload.get("action") == "edited" and bool((payload.get("changes") or {}).get("base"))


# Approval dismissal message for the LABEL-mode skip path. Unlike the workflow's dismissal, no re-review
# follows here (the trigger label is absent), so the copy tells the author how to request one.
_LABEL_SKIP_DISMISS_MESSAGE = (
    "New commits were pushed, so the auto-approval from an earlier commit is dismissed. "
    "To request a fresh review, ask through the PostHog MCP or comment `@posthog stamp`."
)

_AUTHOR_SKIP_DISMISS_MESSAGE = (
    "New commits were pushed, so the auto-approval from an earlier commit is dismissed. "
    "The PR author no longer has write access to this repository, so no new review runs."
)

_UNTRUSTED_SKIP_DISMISS_MESSAGE = (
    "New commits were pushed, so the auto-approval from an earlier commit is dismissed. "
    "This PR no longer qualifies for automatic review."
)

# Used when a self-driving PR is skipped only because its acting reviewer is not opted in.
# The generic message above would wrongly suggest the author isn't trusted.
_INBOX_OPT_OUT_DISMISS_MESSAGE = (
    "New commits were pushed, so the auto-approval from an earlier commit is dismissed. "
    'No reviewer has "Auto-approve my Inbox PRs" turned on for this self-driving PR, '
    "so no new review runs."
)

# Per-PR cooldown for label-triggered re-reviews, so removing/re-adding the trigger label can't spam
# sandbox + LLM runs. Set only when a `labeled` event actually queues a run in LABEL mode. The value is
# the epoch second the cooldown ends, so a rejected relabel can tell the author when to try again.
STAMPHOG_LABEL_REREVIEW_COOLDOWN_SECONDS = 10 * 60
STAMPHOG_LABEL_REREVIEW_KEY_PREFIX = "stamphog:label_rereview:"

# PR body is trimmed to this at capture time so rows (and the digest LLM prompt) stay bounded.
PR_BODY_EXCERPT_MAX_CHARS = 2000

# Only these author associations may be auto-reviewed. A fork/external-contributor PR must never be:
# an auto-approval could satisfy required reviews with zero human in the loop, and anyone could open
# PRs to burn sandbox + LLM credits. (GitHub's association vocabulary; the trusted subset.)
TRUSTED_AUTHOR_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})

# CONTRIBUTOR additionally passes the payload gate — not because it is trusted, but because the field
# is unreliable in App-delivered payloads: GitHub computes author_association with less context than a
# user-token API call, and org members on private repos arrive downgraded to CONTRIBUTOR (observed on
# real deliveries with members:read granted and public org membership). Hard-dropping it silently
# disables reviews for legitimate authors, so CONTRIBUTOR falls through to
# _author_lacks_write_permission — the authoritative installation-token gate every run must pass
# anyway. The associations still dropped here (NONE, FIRST_TIME_CONTRIBUTOR, ...) are fork drive-bys
# with no repo relationship at all; a fall-through would cost only a cached permission lookup, but
# there is no legitimate case to admit.
PAYLOAD_GATE_AUTHOR_ASSOCIATIONS = TRUSTED_AUTHOR_ASSOCIATIONS | {"CONTRIBUTOR"}

# The association gate above is necessary but not sufficient: MEMBER says nothing about repo-level
# access, and COLLABORATOR covers read/triage-only invites. Auto-approval must also require that the
# author can push — otherwise an under-privileged user gets an approval that satisfies branch
# protection. GitHub's legacy permission field folds maintain into write and triage into read.
#
# Asymmetric cache TTLs: a cached ALLOW is a revocation window (a just-removed collaborator could
# still mint an approval until it expires), so it stays short — just enough to absorb a synchronize
# burst. A cached DENY only delays a just-granted collaborator's first review, which is benign.
WRITE_PERMISSIONS = frozenset({"admin", "write"})
_AUTHOR_PERMISSION_ALLOW_CACHE_SECONDS = 60
_AUTHOR_PERMISSION_DENY_CACHE_SECONDS = 10 * 60

_REREVIEW_MAX_RETRIES = 4
_REREVIEW_RETRY_BASE_SECONDS = 30


# Anchored to the canonical host so a lookalike ("fakegithub.com", a github.com path segment on
# another host) never parses; output.pr_url is caller-writable, and the host must not be one more
# thing downstream checks have to reason about.
_PR_URL_RE = re.compile(r"^https://github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)")


def _parse_pr_url(pr_url: str) -> tuple[str, int] | None:
    """(owner/repo, pr_number) out of a GitHub PR URL, or None when it doesn't look like one."""
    match = _PR_URL_RE.search(pr_url or "")
    if match is None:
        return None
    return match.group(1), int(match.group(2))


def _is_bot_authored(pr: dict[str, Any]) -> bool:
    """The bot check the webhook pre-filter uses (see _review_skip_reason), callable on its own."""
    user = pr.get("user") or {}
    return user.get("type") == "Bot" or "[bot]" in (user.get("login") or "")


def _self_driving_pr_author_login() -> str | None:
    """The GitHub login that authors genuine self-driving PRs on this instance.

    Signal-report implementation runs push with ``PrAuthorshipMode.BOT``, so the PR is opened by the
    team's PostHog GitHub App and authored by its machine user, ``<slug>[bot]``. Returns ``None``
    when the App slug isn't configured, so callers fail closed instead of trusting an identity they
    can't verify (the same posture as ``allow_any_bot=False`` on the approval writes).
    """
    slug = settings.GITHUB_APP_SLUG
    return f"{slug}[bot]" if slug else None


def _is_self_driving_pr(pr: dict[str, Any], repo: str) -> bool:
    """Check that a PR really is a self-driving inbox PR, using facts only GitHub can attest.

    Before granting the bot/fork/mode/write bypass, confirm two things no team member can forge:
    the PR was opened by this instance's PostHog GitHub App machine user, and its head is in the
    base repo, never a fork (a fork's head.ref is attacker-controlled while
    ``repository.full_name`` stays the base repo). The repo-native requirement is also what makes
    the run->PR binding sound: ``find_signal_implementation_run`` matches the head ref against the
    branch name the server stamped into protected run state at creation, and that ref is only
    GitHub's word when the head lives in the base repo. Returns False when the App slug is
    unconfigured, because the identity can't be established then.
    """
    user = pr.get("user") or {}
    if user.get("type") != "Bot":
        return False
    head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name") or ""
    if head_repo.strip().lower() != repo.strip().lower():
        return False
    expected_login = _self_driving_pr_author_login()
    if expected_login is None:
        return False
    return (user.get("login") or "").lower() == expected_login.lower()


@dataclass(frozen=True)
class _InboxCarveOut:
    """Result of resolving the self-driving re-review carve-out for one webhook delivery.

    ``provenance`` set: the delivery re-reviews despite the pre-filters. ``opted_out`` True: the PR
    is a self-driving PR but no acting reviewer is opted in, so the skip path can say that instead
    of implying the author isn't trusted. Both unset: not a self-driving PR, so the normal behavior
    applies unchanged.
    """

    provenance: dict[str, Any] | None = None
    opted_out: bool = False


def _inbox_rereview_carve_out(
    installation_id: str, repo: str, pr: dict[str, Any], action: str, base_retargeted: bool
) -> _InboxCarveOut:
    """Whether this delivery re-reviews a self-driving inbox PR, and with what provenance.

    Self-driving inbox PRs are bot-authored drafts opened by a self-driving Inbox implementation
    run, so they trip every pre-filter and gate on this path (bot author, draft, author association,
    write permission, review mode). Their real gate is the acting reviewer's
    ``stamphog_review_inbox_prs`` toggle. A carve-out comes back only when everything is identified:
    a head branch in the base repo rather than a fork, a synced and enabled config, a tasks-facade
    match binding the PR's head ref to the branch the server stamped at run creation, for this
    exact repo scoped to the config's team, carrying a signal report on an undeleted task whose
    run didn't fail (COMPLETED counts: success ends the run right after the PR opens) at
    ``ai_stage="implementation"``, and an assigned reviewer who is opted in. Anything else returns an
    empty carve-out and the caller behaves exactly as before, so dependabot, renovate, posthog-bot
    and foreign Apps stay refused. An identified PR with no opted-in reviewer returns ``opted_out``.

    Only later deliveries are in scope (synchronize / reopen / base retarget). The first review is
    handled by ``process_inbox_pr_review``, and a ready_for_review flip alone doesn't invalidate the
    draft-time verdict, because an approval pinned to the head takes effect when the PR flips to
    ready. A toggle switched off mid-PR lands in the caller's skip path, which still dismisses the
    stale approval on a head change, so safety is never preference-gated.
    """
    if action not in _HEAD_CHANGING_ACTIONS and not base_retargeted:
        return _InboxCarveOut()
    if not _is_bot_authored(pr):
        # Self-driving PRs are always authored by the team's GitHub App machine user, so this skips
        # the DB work for every human PR on this path.
        return _InboxCarveOut()
    # Without review_hog's resolver there is no toggle to check, so the carve-out is empty anyway.
    # Resolving it first saves the lookups below on every bot-authored head-changing delivery.
    resolver = get_inbox_acting_reviewer_resolver()
    if resolver is None:
        return _InboxCarveOut()
    # The facade match keys on the PR's head ref, so the fork check here is load-bearing: only a
    # repo-native head ref is GitHub's word rather than an attacker-controlled fork branch name.
    if not _is_self_driving_pr(pr, repo):
        return _InboxCarveOut()
    repo_config = _resolve_repo_config(installation_id, repo)
    if (
        repo_config is None
        or not repo_config.enabled
        or not repo_config.installation_id
        or repo_config.connected_by_user_id is None
    ):
        return _InboxCarveOut()
    run = find_signal_implementation_run(
        team_id=repo_config.team_id,
        repository=repo,
        head_branch=(pr.get("head") or {}).get("ref") or None,
    )
    # The facade already enforces the team scope. Rechecking here keeps a compromised or refactored
    # facade from silently widening the tenant boundary.
    if run is None or run.team_id != repo_config.team_id:
        return _InboxCarveOut()
    acting_user_id = resolver(repo_config.team_id, str(run.signal_report_id), run.task_created_by_id)
    if acting_user_id is None:
        return _InboxCarveOut(opted_out=True)
    return _InboxCarveOut(
        provenance={
            "trigger": "webhook",
            "signal_report_id": str(run.signal_report_id),
            "task_run_id": str(run.run_id),
            "acting_user_id": acting_user_id,
        }
    )


def _review_skip_reason(pr: dict[str, Any]) -> str | None:
    """Why this PR must not enter the sandbox review path, or None to proceed.

    Cheap, payload-only pre-filters that would otherwise burn a full sandbox + LLM run just to be
    gate-refused inside it. The engine keeps the same bot/draft refusals as defense in depth; this is
    only the early-out. Fork/external PRs are dropped here for security, not just cost (see the
    TRUSTED_AUTHOR_ASSOCIATIONS note).
    """
    if pr.get("draft"):
        # Drafts re-trigger via ready_for_review once opened for review, so reviewing one now is wasted.
        return "draft"
    if _is_bot_authored(pr):
        # Bot authors (dependabot, renovate, ...) always need a human.
        return "bot_author"
    if pr.get("author_association") not in PAYLOAD_GATE_AUTHOR_ASSOCIATIONS:
        return "untrusted_author_association"
    return None


def _author_lacks_write_permission(repo_config: StamphogRepoConfig, repo: str, pr: dict[str, Any]) -> bool:
    """Whether the PR author's effective repo permission is below write.

    Unlike the payload-only pre-filters this costs a GitHub API call, so it runs last of the gates
    and the result is cached briefly per (repo config, login) to absorb synchronize bursts. Lookup
    errors propagate — the caller retries the delivery rather than failing open or dropping it.
    """
    login = (pr.get("user") or {}).get("login") or ""
    if not login:
        return True
    cache_key = f"stamphog:author_permission:{repo_config.id}:{login}"
    permission = cache.get(cache_key)
    if permission is None:
        permission = StamphogGitHubClient(repo_config.installation_id).get_collaborator_permission(repo, login)
        ttl = (
            _AUTHOR_PERMISSION_ALLOW_CACHE_SECONDS
            if permission in WRITE_PERMISSIONS
            else _AUTHOR_PERMISSION_DENY_CACHE_SECONDS
        )
        cache.set(cache_key, permission, ttl)
    return permission not in WRITE_PERMISSIONS


def _pr_has_trigger_label(repo_config: StamphogRepoConfig, pr: dict[str, Any]) -> bool:
    label_names = {(label or {}).get("name") for label in pr.get("labels") or []}
    return repo_config.trigger_label in label_names


def _label_cooldown_key(repo_config: StamphogRepoConfig, pr_number: int) -> str:
    return f"{STAMPHOG_LABEL_REREVIEW_KEY_PREFIX}{repo_config.id}:{pr_number}"


def _review_mode_skip_reason(
    repo_config: StamphogRepoConfig, action: str, payload: dict[str, Any], pr: dict[str, Any]
) -> str | None:
    """Why the repo's review mode drops this event, or None to proceed.

    ALL mode reviews every relevant action. It ignores `labeled` unless the trigger label was just
    added, and that add goes through the manual request's evidence gate (`_review_label_request_in_all_mode`)
    instead of the unconditional path. It has no cooldown, because the evidence gate and the per-head
    cap already bound how often it re-runs a head. LABEL mode requires the trigger label to be present
    on the PR for every action, and for `labeled` specifically also requires that the trigger label is
    what was just added — plus a per-PR cooldown so label toggling can't spam runs.
    """
    added_label = (payload.get("label") or {}).get("name") or ""
    if repo_config.review_mode != ReviewMode.LABEL:
        if action == "labeled" and added_label != repo_config.trigger_label:
            return "labeled_ignored_in_all_mode"
        return None

    if not _pr_has_trigger_label(repo_config, pr):
        return "label_absent"
    if action == "labeled":
        if added_label != repo_config.trigger_label:
            return "other_label_added"
        if cache.get(_label_cooldown_key(repo_config, pr["number"])) is not None:
            return "label_cooldown"
    return None


def _pr_runs(repo_config: StamphogRepoConfig, pr_number: int) -> QuerySet[ReviewRun]:
    """The PR's runs, newest first. Writer-pinned, because every caller decides on them whether to start a run."""
    return (
        ReviewRun.objects.for_team(repo_config.team_id)
        .using(router.db_for_write(ReviewRun))
        .filter(pull_request__repo_config=repo_config, pull_request__pr_number=pr_number)
        .order_by("-created_at")
    )


def _follow_up_of_request(repo_config: StamphogRepoConfig, pr: dict[str, Any], *, base_moved: bool) -> FollowUp | None:
    """The follow-up review that this head gets because the PR's latest run answered a request, or None.

    Raises on a DB or GitHub error, so the caller can retract the approval and retry.
    """
    pr_number: int = pr["number"]
    if is_fork(pr, repo_config.repository):
        return None
    runs = _pr_runs(repo_config, pr_number)
    latest = runs.first()
    if latest is None:
        return None
    follow_up = follow_up_after(latest, head_sha=(pr.get("head") or {}).get("sha") or "", base_moved=base_moved)
    if follow_up is None:
        return None
    if follow_up.origin == ReviewTrigger.REVIEWHOG_CLEAN and not repo_config.review_on_clean_external_review:
        return None
    if follow_up.silent:
        # Without superseded runs, so that a burst of pushes cannot hide earlier misses from the cap.
        history = runs.exclude(status=ReviewRunStatus.SUPERSEDED).values(
            "status", "verdict", follow_up=KeyTransform(FOLLOW_UP_OUTPUT_KEY, "output")
        )[:FOLLOW_UP_HISTORY_RUNS]
        if quiet_misses(history) >= QUIET_FOLLOW_UPS_PER_PR:
            return None
    reviews = StamphogGitHubClient(repo_config.installation_id).get_pr_reviews(repo_config.repository, pr_number)
    if person_decided(reviews, (pr.get("user") or {}).get("login") or ""):
        return None
    return follow_up


def _resolve_repo_config(installation_id: str, repo: str) -> StamphogRepoConfig | None:
    """Resolve the (installation, repo) to its owning config, oldest-wins.

    unscoped(): the team is unknown until this installation->config resolution completes — the one
    genuinely cross-team read on the webhook path; everything after it is for_team-scoped. Oldest
    config wins so a later duplicate registration can't non-deterministically hijack whose team runs.
    Pinned to the writer: a config synced or toggled moments before the webhook may not have
    replicated to the product-DB reader yet, and a miss here silently drops the delivery.
    """
    return (
        StamphogRepoConfig.objects.unscoped()
        .using(router.db_for_write(StamphogRepoConfig))
        .filter(provider="github", installation_id=installation_id, repository=repo)
        .order_by("created_at", "id")
        .first()
    )


def _is_duplicate_pr_event(delivery_id: str) -> bool:
    return cache.get(f"{STAMPHOG_PR_EVENT_IDEMPOTENCY_KEY_PREFIX}{delivery_id}") is not None


def _mark_pr_event_processed(delivery_id: str) -> None:
    cache.set(
        f"{STAMPHOG_PR_EVENT_IDEMPOTENCY_KEY_PREFIX}{delivery_id}",
        True,
        timeout=STAMPHOG_PR_EVENT_IDEMPOTENCY_TTL_SECONDS,
    )


def _upsert_pull_request(repo_config: StamphogRepoConfig, pr_payload: dict[str, Any]) -> PullRequest:
    """Upsert the PR-grain row, refreshing the descriptive fields from a not-older payload.

    Webhook deliveries can arrive out of order, so the refresh is gated on the payload's
    ``updated_at`` clock — an older snapshot must not regress the stored title/branch/body (they
    feed API reads and digest summaries). The gate lives in the UPDATE's WHERE clause so a
    concurrent delivery carrying a newer snapshot wins the write race too.
    """
    team_id = repo_config.team_id
    head = pr_payload.get("head") or {}
    incoming_updated_at = parse_datetime(pr_payload.get("updated_at") or "")
    descriptive = {
        "title": (pr_payload.get("title") or "")[:512],
        "author_login": ((pr_payload.get("user") or {}).get("login") or "")[:255],
        "pr_url": pr_payload.get("html_url", ""),
        "head_branch": head.get("ref", ""),
        "body_excerpt": (pr_payload.get("body") or "")[:PR_BODY_EXCERPT_MAX_CHARS],
    }
    # for_team scopes the lookup, but get_or_create still needs team_id in defaults
    # explicitly — queryset filters don't propagate into row creation.
    pr_obj, created = PullRequest.objects.for_team(team_id).get_or_create(
        repo_config=repo_config,
        pr_number=pr_payload["number"],
        defaults={"team_id": team_id, "payload_updated_at": incoming_updated_at, **descriptive},
    )
    if created:
        return pr_obj
    if incoming_updated_at is None:
        # An unordered payload can't be placed on the clock — keep the stored snapshot.
        return pr_obj
    refreshed = (
        PullRequest.objects.for_team(team_id)
        .filter(id=pr_obj.id)
        .filter(Q(payload_updated_at__isnull=True) | Q(payload_updated_at__lte=incoming_updated_at))
        .update(payload_updated_at=incoming_updated_at, updated_at=timezone.now(), **descriptive)
    )
    if refreshed:
        for field, value in descriptive.items():
            setattr(pr_obj, field, value)
        pr_obj.payload_updated_at = incoming_updated_at
    else:
        # Lost to a newer committed snapshot. Reload the clock so the caller's locked recheck
        # (which compares pr_obj.payload_updated_at) sees the winning value, not the stale read.
        pr_obj.refresh_from_db(fields=["payload_updated_at"])
    return pr_obj


def _start_review_workflow(review_run_id: str, team_id: int) -> None:
    """Start the review workflow, treating an already-live workflow as a no-op.

    The workflow id is derived from ``review_run_id`` (see temporal/client.py) under
    ``ALLOW_DUPLICATE_FAILED_ONLY``, so re-issuing a start for a run whose workflow is
    already running raises ``WorkflowAlreadyStartedError`` — safe to swallow. Any other
    failure (Temporal unreachable) propagates so the caller can retry the Celery task.
    """
    # Function-local: this module sits on the webhook view's import path (every web boot), and the
    # startup-import-budget test's policy is that only workers and call-time paths load temporalio.
    from temporalio.exceptions import WorkflowAlreadyStartedError  # noqa: PLC0415

    try:
        execute_stamphog_review_workflow(review_run_id=review_run_id, team_id=team_id)
    except WorkflowAlreadyStartedError:
        logger.info("stamphog_review_workflow_already_running", review_run_id=review_run_id)


def _resume_existing_delivery_run(delivery_id: str, team_id: int, repo: str) -> bool:
    """If a run already exists for this delivery, resume it and return True; else return False.

    A still-QUEUED run committed its row but never started its workflow (the post-commit start
    failed, e.g. Temporal briefly down), so restart it rather than dropping the PR. Any other status
    already has a live or finished workflow, so it's a no-op. Raises if the restart itself fails, so
    the caller can retry the Celery task.
    """
    # Writer pin: this is a read-after-write recovery path — the first delivery attempt committed
    # the QUEUED row moments ago, and a lagged reader missing it would send the retry down the
    # create path into the unique delivery_id, stranding the queued run with no workflow.
    existing = (
        ReviewRun.objects.for_team(team_id)
        .using(router.db_for_write(ReviewRun))
        .filter(delivery_id=delivery_id)
        .first()
    )
    if existing is None:
        return False
    if existing.status == ReviewRunStatus.QUEUED:
        logger.info(
            "stamphog_pr_event_restarting_queued_run",
            delivery_id=delivery_id,
            review_run_id=str(existing.id),
            repo=repo,
        )
        _start_review_workflow(str(existing.id), team_id)
    else:
        logger.info("stamphog_pr_event_delivery_already_processed", delivery_id=delivery_id, repo=repo)
    return True


def _supersede_prior_runs(pr_obj: PullRequest) -> None:
    """Mark every non-terminal run for this PR as superseded, under a row lock.

    A new push (synchronize) or reopen makes any queued/in-flight run stale — its
    head SHA no longer matches. Locking the rows first keeps two concurrent
    deliveries for the same PR from both leaving a live run behind.
    """
    stale_ids = list(
        ReviewRun.objects.for_team(pr_obj.team_id)
        .select_for_update()
        .filter(pull_request=pr_obj)
        .exclude(status__in=TERMINAL_STATUSES)
        .values_list("id", flat=True)
    )
    if stale_ids:
        ReviewRun.objects.for_team(pr_obj.team_id).filter(id__in=stale_ids).update(
            status=ReviewRunStatus.SUPERSEDED, updated_at=timezone.now()
        )


_BASE_RETARGET_DISMISS_MESSAGE = (
    "The PR was retargeted to a different base branch, so the approved diff is no longer what was "
    "reviewed. A new review runs automatically."
)


def _retract_approvals_on_base_retarget(repo_config: StamphogRepoConfig, pr: dict[str, Any]) -> None:
    """Invalidate approvals and in-flight runs when a PR's base branch changes.

    A retarget rewrites the reviewed diff while the head SHA stays put, so post_verdict's head
    guard and every head-keyed dismissal sweep are blind to it — an approval granted against the
    old base would keep satisfying required reviews over a completely different diff. Supersede
    in-flight runs (their sandbox is reviewing the old base's diff) and dismiss standing approvals
    at EVERY head: current_head_sha="" disables the sweep's same-head exclusion on purpose, because
    here the head not moving is exactly the problem.
    """
    team_id = repo_config.team_id
    pr_number = pr.get("number")
    if pr_number is None:
        return
    # Writer pin: same rationale as the skip-path retraction — this read gates the dismissal.
    pull_request = (
        PullRequest.objects.for_team(team_id)
        .using(router.db_for_write(PullRequest))
        .filter(repo_config=repo_config, pr_number=pr_number)
        .first()
    )
    if pull_request is None:
        return
    superseded = (
        ReviewRun.objects.for_team(team_id)
        .filter(pull_request=pull_request)
        .exclude(status__in=TERMINAL_STATUSES)
        .update(status=ReviewRunStatus.SUPERSEDED, updated_at=timezone.now())
    )
    dismissed = dismiss_stale_approvals_for_head(
        team_id, pull_request, repo_config, "", message=_BASE_RETARGET_DISMISS_MESSAGE
    )
    if superseded or dismissed:
        logger.info(
            "stamphog_pr_event_base_retarget_invalidated",
            repo=repo_config.repository,
            pr_number=pr_number,
            superseded=superseded,
            dismissed=dismissed,
        )
    if dismissed:
        queue_routing_after_approval_retracted(repo_config, pr_number=pr_number)


def _standing_approval_retention(repo_config: StamphogRepoConfig, pr: dict[str, Any]) -> str | None:
    """Why a standing approval survives this push, or None when it is dismissed and re-reviewed.

    Compares the PR's own diff at the head that the approval was posted for against its diff at the
    head that this delivery carries. ``compare_diff`` reads both sides from commit shas that the
    payload and the run already fixed, so a contributor cannot point either side at content that the
    PR is not on. When the two diffs differ, the push still retains if it is a clean merge of the
    base branch into an approved head, see ``base_merge_is_clean``.

    Returns None for everything ambiguous: no PR row, no standing approval, an approval already at
    this head, a run with no recorded base sha, an empty diff on either side, or any GitHub error. A
    diff too large for GitHub to render is one such error. A same-head re-review is allowed to void
    the approval on purpose.
    """
    team_id = repo_config.team_id
    pr_number = pr.get("number")
    head_sha = (pr.get("head") or {}).get("sha") or ""
    base_sha = (pr.get("base") or {}).get("sha") or ""
    if pr_number is None or not head_sha or not base_sha:
        return None

    # Writer pin for the same reason that _retract_stale_approvals_on_skip uses one. This read
    # decides whether an approval stands, and a lagged reader that misses the approving run falls
    # through to a dismissal that the approval did not need.
    pull_request = (
        PullRequest.objects.for_team(team_id)
        .using(router.db_for_write(PullRequest))
        .filter(repo_config=repo_config, pr_number=pr_number)
        .first()
    )
    if pull_request is None:
        return None

    standing = (
        ReviewRun.objects.for_team(team_id)
        .using(router.db_for_write(ReviewRun))
        .filter(
            pull_request=pull_request,
            posted_review_id__isnull=False,
            approval_dismissed_at__isnull=True,
        )
        .exclude(head_sha=head_sha)
        .order_by("-created_at")
        .first()
    )
    if standing is None or standing.posted_review_id is None or not standing.head_sha:
        return None
    # An approval that a CI check made possible depends on that check's result for the approved head.
    # The new head has no result yet, so the approval does not carry over. Only the worker's own
    # gate run says whether a check lifted a deny, because the sandbox's report is unauthenticated.
    # An approval with no such record does not carry over either.
    attestation = (standing.output or {}).get("gate_attestation")
    if not isinstance(attestation, dict) or attestation.get("lifted") is not False:
        return None

    approved_pr = (standing.output or {}).get("pr")
    approved_base = (approved_pr or {}).get("base") if isinstance(approved_pr, dict) else None
    approved_base_sha = (approved_base or {}).get("sha") if isinstance(approved_base, dict) else ""
    if not approved_base_sha:
        return None

    client = StamphogGitHubClient(repo_config.installation_id)
    # posted_review_id records that stamphog approved, and not that the approval still stands. A
    # maintainer who dismisses it by hand on GitHub updates nothing here. Retention over a dismissed
    # approval would skip the replacement review and leave the PR with no approval at all. An
    # unreadable or unconfigured identity yields an empty list, which falls through to the review.
    active_ids = {review.get("id") for review in client.list_own_active_approvals(repo_config.repository, pr_number)}
    if standing.posted_review_id not in active_ids:
        return None

    approved_diff = client.compare_diff(repo_config.repository, approved_base_sha, standing.head_sha)
    current_diff = client.compare_diff(repo_config.repository, base_sha, head_sha)
    if approved_diff_unchanged(approved_diff, current_diff):
        reason = UNCHANGED_DIFF
    elif base_merge_is_clean(
        client,
        repo_config.repository,
        approved_heads={standing.head_sha, *_retained_heads(standing)},
        head_sha=head_sha,
        base_sha=base_sha,
    ):
        reason = CLEAN_BASE_MERGE
    else:
        return None
    _record_retained_head(standing, head_sha)
    return reason


def _retained_heads(run: ReviewRun) -> list[str]:
    stored = (run.output or {}).get(RETAINED_HEADS_KEY) or []
    return [sha for sha in stored if isinstance(sha, str)]


def _record_retained_head(run: ReviewRun, head_sha: str) -> None:
    """Note that this run's approval also covers ``head_sha``.

    ``_record_merged_pull_request`` matches an approving run on ``head_sha`` alone. Without this
    record a retained PR merges as unapproved, and it drops out of the daily digest permanently,
    because ``merged_at`` makes the redelivery a no-op. The reviewed head stays on ``head_sha``
    itself, which the dismissal sweep and ``post_verdict``'s guards read.
    """
    retained = _retained_heads(run)
    if head_sha in retained:
        return
    retained.append(head_sha)
    run.output = {**(run.output or {}), RETAINED_HEADS_KEY: retained[-MAX_RETAINED_HEADS:]}
    run.save(update_fields=["output", "updated_at"])


def _approval_retention_on_label_skip(
    repo_config: StamphogRepoConfig, repo: str, pr: dict[str, Any], delivery_id: str
) -> str | None:
    """Why a standing approval survives a push that the missing trigger label skips, or None to dismiss it.

    The main path decides retention only after the author write-permission gate, which the label skip
    runs before. This checks that gate too, so the skip retains an approval only where the main path
    would retain it. The gate runs last because it calls GitHub, and most unlabeled pushes have no
    standing approval, so retention answers None from the database first. Any error answers None,
    which dismisses, like the main path's fallback.
    """
    try:
        reason = _standing_approval_retention(repo_config, pr)
        if reason is None or _author_lacks_write_permission(repo_config, repo, pr):
            return None
        return reason
    except Exception:
        logger.warning("stamphog_pr_event_retention_check_failed", delivery_id=delivery_id, exc_info=True)
        return None


_BOT_AUTHOR_LABEL_MESSAGE = (
    "Auto-approval does not review bot-authored pull requests, so the trigger label has been removed. "
    "This change needs a human reviewer."
)


def _bot_admission(installation_id: str, repo: str, pr: dict[str, Any], action: str) -> dict[str, Any] | None:
    """The provenance stamped on a run for a PR whose author the repo policy admits, or None."""
    # Admission stands in for the review mode, and a label on a PR that needs none starts no review.
    if action == "labeled":
        return None
    repo_config = _resolve_repo_config(installation_id, repo)
    if repo_config is None or not repo_config.enabled:
        return None
    return admitted_bot_author(repo_config, pr)


def _clear_trigger_label_from_bot_pr(installation_id: str, repo: str, pr: dict[str, Any], action: str) -> None:
    """Remove the trigger label from a bot-authored PR that somebody labeled.

    Without this removal the label stays on the PR, and every later delivery silently takes the
    bot-author skip. The PR then looks reviewed, but it never is. The comment explains the removal
    only on the paths where a person just acted, because a later synchronize is a cleanup and not a
    response.

    This is best effort. A bot PR that carries a stray label is a cosmetic problem next to the
    review path that runs beside it, so a GitHub failure is logged and not retried.
    """
    pr_number = pr.get("number")
    if pr_number is None:
        return
    try:
        repo_config = _resolve_repo_config(installation_id, repo)
        # LABEL mode only. In other modes the trigger label carries no meaning, and the removal of
        # a label that the repo does not act on would surprise the author rather than clean
        # anything up.
        if repo_config is None or not repo_config.enabled or repo_config.review_mode != ReviewMode.LABEL:
            return
        if not _pr_has_trigger_label(repo_config, pr):
            return
        # Stamphog reviews a bot the policy names without the label, so the message below is wrong
        # for its PR.
        if admitted_bot_author(repo_config, pr) is not None:
            return
        client = StamphogGitHubClient(repo_config.installation_id)
        if action != "synchronize":
            client.upsert_sticky_comment(repo, pr_number, _BOT_AUTHOR_LABEL_MESSAGE)
        client.remove_pr_label(repo, pr_number, repo_config.trigger_label)
    except Exception:
        logger.warning("stamphog_pr_event_bot_label_cleanup_failed", repo=repo, pr_number=pr_number, exc_info=True)


def _label_cooldown_message(trigger_label: str) -> str:
    return (
        f"**No review started.** A review of this pull request started less than "
        f"{STAMPHOG_LABEL_REREVIEW_COOLDOWN_SECONDS // 60} minutes ago, and a label can request at most one "
        f"review per {STAMPHOG_LABEL_REREVIEW_COOLDOWN_SECONDS // 60} minutes. "
        f"The `{trigger_label}` label has been removed. To request another review, ask through the PostHog MCP "
        "or comment `@posthog stamp`."
    )


def _reject_label_in_cooldown(repo_config: StamphogRepoConfig, pr: dict[str, Any], delivery_id: str) -> None:
    """Take the trigger label back off a PR that was relabeled inside the cooldown, and say why.

    Left alone, the label would sit on the PR as if a review had been requested while nothing runs.
    The status comment is edited in place, so toggling the label repeatedly can't stack comments.

    This is best effort, like the bot-author cleanup: a GitHub failure is logged and not retried.
    """
    pr_number = pr["number"]
    try:
        # A delayed delivery of the label add that armed the cooldown must not remove a newer label.
        incoming_updated_at = parse_datetime(pr.get("updated_at") or "")
        stored_updated_at = (
            PullRequest.objects.for_team(repo_config.team_id)
            .using(router.db_for_write(PullRequest))
            .filter(repo_config=repo_config, pr_number=pr_number)
            .values_list("payload_updated_at", flat=True)
            .first()
        )
        if incoming_updated_at and stored_updated_at and incoming_updated_at < stored_updated_at:
            return
        # A late redelivery of the add that armed the cooldown can outlive the delivery dedup.
        if (
            delivery_id
            and ReviewRun.objects.for_team(repo_config.team_id)
            .using(router.db_for_write(ReviewRun))
            .filter(delivery_id=delivery_id)
            .exists()
        ):
            return
        client = StamphogGitHubClient(repo_config.installation_id)
        client.remove_pr_label(repo_config.repository, pr_number, repo_config.trigger_label)
        # upsert_sticky_comment reads then creates, so overlapping deliveries could each post a comment.
        if not cache.add(f"{_label_cooldown_key(repo_config, pr_number)}:notice", True, timeout=60):
            return
        client.upsert_sticky_comment(
            repo_config.repository,
            pr_number,
            neutralize_active_markdown(scrub_credentials(_label_cooldown_message(repo_config.trigger_label))),
        )
    except Exception:
        logger.warning(
            "stamphog_pr_event_label_cooldown_notice_failed",
            repo=repo_config.repository,
            pr_number=pr_number,
            exc_info=True,
        )


def _retract_stale_approvals_on_skip(repo_config: StamphogRepoConfig, pr: dict[str, Any], message: str) -> None:
    """Retract a standing stamphog approval when a head-changing event is skipped before the workflow.

    A skipped `synchronize`/`reopened` (missing trigger label, author lost write access) never reaches
    the workflow's dismiss_stale_approvals step, so a prior approval would keep satisfying required
    reviews over the newly pushed, unreviewed commits. Retract it here with the payload's head sha. No
    PR row yet means no prior run, so nothing to do. Raises on failure so the caller can retry — a
    dropped dismissal would leave the stale approval standing. No explicit transaction: the helper's
    per-run saves route to the model's DB on their own, and wrapping the GitHub dismissal in an atomic
    block is what we avoid.
    """
    team_id = repo_config.team_id
    pr_number = pr.get("number")
    if pr_number is None:
        return
    head_sha = (pr.get("head") or {}).get("sha") or ""
    # Writer pin: this read gates the dismissal side effect — a lagged reader missing a PR row
    # committed moments ago would silently skip retracting an approval over unreviewed commits.
    pull_request = (
        PullRequest.objects.for_team(team_id)
        .using(router.db_for_write(PullRequest))
        .filter(repo_config=repo_config, pr_number=pr_number)
        .first()
    )
    if pull_request is None:
        return
    dismissed = dismiss_stale_approvals_for_head(team_id, pull_request, repo_config, head_sha, message=message)
    if dismissed:
        logger.info(
            "stamphog_pr_event_skip_dismissed_stale_approvals",
            repo=repo_config.repository,
            pr_number=pr_number,
            dismissed=dismissed,
        )
        queue_routing_after_approval_retracted(repo_config, pr_number=pr_number)


def _retract_before_follow_up_retry(repo_config: StamphogRepoConfig, pr: dict[str, Any], action: str) -> None:
    """Retract a pushed PR's approval before a follow-up delivery retries.

    A follow-up skips the skip path's retraction, so a retry series that runs out would otherwise leave
    the approval standing. A failed retraction is only logged, because the retry tries it again.
    """
    if action not in _HEAD_CHANGING_ACTIONS:
        return
    try:
        _retract_stale_approvals_on_skip(repo_config, pr, DEFAULT_DISMISS_MESSAGE)
    except Exception:
        logger.exception("stamphog_follow_up_retry_dismiss_failed", repo=repo_config.repository, pr_number=pr["number"])


def _stamp_digest_audiences(team_id: int, pr_obj: PullRequest, audiences: list[ResolvedAudience]) -> None:
    """Create the audience rows the daily digest claims from.

    ``ignore_conflicts`` covers a webhook redelivery racing the first capture: the unique
    constraint decides, and a row that already exists keeps whatever digest_run it carries rather
    than being reset to unclaimed.
    """
    if not audiences:
        return
    PullRequestAudience.objects.for_team(team_id).bulk_create(
        [
            PullRequestAudience(
                team_id=team_id,
                pull_request=pr_obj,
                audience_key=audience.key,
                reason=audience.reason,
                owned_files=audience.owned_files,
                owned_file_count=audience.owned_file_count,
            )
            for audience in audiences
        ],
        ignore_conflicts=True,
    )


def _record_merged_pull_request(payload: dict[str, Any], delivery_id: str) -> None:
    """Record merge facts on the PullRequest; stamp the digest audience only if eligible.

    Merge state is truth regardless of approval, so the facts are always recorded once
    the repo config resolves and is enabled. The digest gate (digest_enabled + a
    stamphog-approved run) only decides whether audience_key gets stamped — the digest
    filters on audience_key, so an unstamped merge never reaches Slack. A redelivery
    is a no-op: merged_at already being set means this merge was recorded.
    """
    installation_id = str((payload.get("installation") or {}).get("id", ""))
    repo = (payload.get("repository") or {}).get("full_name", "")
    pr = payload.get("pull_request") or {}
    pr_number = pr.get("number")
    if not installation_id or not repo or not pr_number:
        logger.warning("stamphog_merged_pr_missing_fields", has_installation=bool(installation_id), repo=repo)
        return

    repo_config = _resolve_repo_config(installation_id, repo)
    if not repo_config:
        logger.info("stamphog_merged_pr_repo_not_configured", repo=repo, installation_id=installation_id)
        return
    if not repo_config.enabled:
        logger.info("stamphog_merged_pr_repo_disabled", repo=repo)
        return

    team_id = repo_config.team_id
    pr_obj = _upsert_pull_request(repo_config, pr)
    if pr_obj.merged_at is not None:
        logger.info("stamphog_merged_pr_already_recorded", repo=repo, pr_number=pr_number, delivery_id=delivery_id)
        return

    pr_obj.merged_at = parse_datetime(pr.get("merged_at") or "") or timezone.now()
    pr_obj.merge_commit_sha = pr.get("merge_commit_sha") or ""
    pr_obj.additions = pr.get("additions") or 0
    pr_obj.deletions = pr.get("deletions") or 0
    pr_obj.changed_files = pr.get("changed_files") or 0
    update_fields = ["merged_at", "merge_commit_sha", "additions", "deletions", "changed_files", "updated_at"]

    # Digest eligibility: opt-in per repo, and the digest reports what stamphog
    # approved, not everything that merged. Ineligible merges keep their facts but
    # stay out of the digest (blank audience_key).
    #
    # The approval must belong to the commit that actually got merged. pull_request.head.sha
    # is that commit (merge_commit_sha is the synthetic merge commit GitHub creates, not the
    # reviewed head, so it can't be used here). Without this check, a PR approved at an earlier
    # head that's later pushed to and merged without re-review would still count as approved --
    # normally `synchronize` supersedes and re-reviews, so this only closes that narrow gap.
    pr_head_sha = ((pr.get("head") or {}).get("sha") or "").strip()
    approving_run = None
    if not pr_head_sha:
        logger.warning("stamphog_merged_pr_missing_head_sha", repo=repo, pr_number=pr_number)
    else:
        # Writer pin: an auto-merge fires this webhook the instant GitHub records the approval, so
        # the APPROVED run post_verdict just committed may not have replicated to the reader yet.
        # A retained approval counts too: without it every retained merge would read as unapproved
        # and drop out of the digest for good (see _record_retained_head).
        approving_run = approving_run_at_head(
            ReviewRun.objects.for_team(team_id).using(router.db_for_write(ReviewRun)).filter(pull_request=pr_obj),
            pr_head_sha,
        )

    approved = approving_run is not None
    if repo_config.digest_enabled and approving_run is not None:
        # The approving run reviewed exactly the head that merged, so its summary describes what
        # landed and its ownership names the teams whose code moved. The digest has neither.
        pr_obj.summary_line = approving_run.change_summary
        update_fields.append("summary_line")
        audiences = resolve_audiences(repo_config, approving_run.gate_result)
    else:
        audiences = []
    if not audiences:
        logger.info(
            "stamphog_merged_pr_not_digest_eligible",
            repo=repo,
            pr_number=pr_number,
            digest_enabled=repo_config.digest_enabled,
            approved=approved,
        )
    # One transaction: `merged_at` is the redelivery guard at the top of this function, so committing
    # it without the audience rows would let a retry return early and drop the merge from every
    # digest for good. Both writes are local — the GitHub calls behind `audiences` already happened.
    with transaction.atomic(using=router.db_for_write(PullRequest)):
        pr_obj.save(update_fields=update_fields)
        _stamp_digest_audiences(team_id, pr_obj, audiences)

    if delivery_id:
        _mark_pr_event_processed(delivery_id)
    logger.info("stamphog_merged_pr_recorded", repo=repo, pr_number=pr_number, team_id=team_id)


def _resolve_installation_team_ids(installation_id: str) -> list[int]:
    """Every distinct team carrying this installation, through its installation record or a bound row.

    An installation's repos can legitimately be split across teams — each team syncs only the repos its
    members can access — so lifecycle events must fan out to all owning teams, not just the oldest
    config's. Resolving to a single (oldest) team would leave other teams' rows live after an uninstall
    and could add a new repo to a team its adder never intended. The bound rows count too, so that a
    team whose record is gone still has its rows tombstoned. unscoped(): the owning teams are exactly
    what's being resolved here — the one cross-team read on this path (mirrors _resolve_repo_config,
    writer pin included: a lagged reader returning no teams would silently and permanently skip the
    lifecycle mutation for a just-synced installation).
    """
    write_db = router.db_for_write(StamphogInstallation)
    recorded = (
        StamphogInstallation.objects.unscoped()
        .using(write_db)
        .filter(provider="github", installation_id=installation_id)
        .values_list("team_id", flat=True)
    )
    bound = (
        StamphogRepoConfig.objects.unscoped()
        .using(write_db)
        .filter(provider="github", installation_id=installation_id)
        .values_list("team_id", flat=True)
        .distinct()
    )
    return sorted(set(recorded) | set(bound))


def _supersede_runs_for_configs(team_id: int, config_ids: list[Any]) -> None:
    """A removed/uninstalled repo must also stop reviews already in flight.

    Workflows only bail on SUPERSEDED — they never re-check ``enabled`` — so a run already in the
    sandbox could still post a verdict after the repo left the installation. Mirrors the API
    disable path (``_supersede_active_runs`` in presentation/views.py).
    """
    if not config_ids:
        return
    superseded = (
        ReviewRun.objects.for_team(team_id)
        .filter(pull_request__repo_config_id__in=config_ids)
        .exclude(status__in=TERMINAL_STATUSES)
        .update(status=ReviewRunStatus.SUPERSEDED, updated_at=timezone.now())
    )
    if superseded:
        logger.info("stamphog_repo_removal_superseded_runs", team_id=team_id, superseded=superseded)


def _disable_installation_repos(
    team_id: int,
    installation_id: str,
    *,
    action: str,
    delivery_id: str,
    repository_names: list[str] | None = None,
) -> None:
    """Tombstone configs for repos that left the installation: disable, keep the rows and history.

    `repository_names` names the repos that were removed. `None` means every repo of the
    installation, which is what an uninstall takes away.
    """
    if repository_names is not None and not repository_names:
        return
    write_db = router.db_for_write(StamphogRepoConfig)
    # One transaction over the snapshot, the disable and the supersede, with the rows locked: a
    # concurrent API write between the read and the update would otherwise be logged as this
    # webhook's change, or lost. Writer pin: a lagged reader missing a just-restamped row would
    # leave the removed repo's config live and its runs posting. The full rows, not just the ids:
    # they are the before-state the activity log needs.
    with transaction.atomic(using=write_db):
        configs = (
            StamphogRepoConfig.objects.for_team(team_id)
            .using(write_db)
            .select_for_update()
            .filter(provider="github", installation_id=installation_id)
        )
        if repository_names is not None:
            configs = configs.filter(repository__in=repository_names)
        before_rows = list(configs.values("id", "repository", *DISABLED_FIELDS))
        config_ids = [row["id"] for row in before_rows]
        # updated_at explicitly: auto_now doesn't fire on queryset update().
        disabled = (
            StamphogRepoConfig.objects.for_team(team_id)
            .filter(id__in=config_ids)
            .update(enabled=False, digest_enabled=False, updated_at=timezone.now())
        )
        # Supersede first: an in-flight run must stop before anything that can fail, or a retry
        # finds it terminal and the approval it posted meanwhile stands.
        _supersede_runs_for_configs(team_id, config_ids)
        log_repo_configs_disabled_by_webhook(
            team_id, before_rows, delivery_id=delivery_id, action=action, installation_id=installation_id
        )
    event = (
        "stamphog_installation_repos_removed" if repository_names is not None else "stamphog_installation_uninstalled"
    )
    logger.info(event, installation_id=installation_id, team_id=team_id, disabled=disabled)


@shared_task(ignore_result=True, max_retries=3, default_retry_delay=5)
def process_installation_event(payload: dict[str, Any], delivery_id: str) -> None:
    """Mirror installation lifecycle changes (repos removed, app uninstalled) onto snapshots and rows.

    `installation_repositories` payloads carry repositories_added/removed; a plain `installation`
    event with action "deleted" means the app was uninstalled.

    An installation's repos can be split across several teams, so removals and uninstalls fan out to
    EVERY owning team: the repos leave each snapshot, and their rows are tombstoned (rows and history
    are kept). An uninstall also deletes each team's installation record.

    A repo added on GitHub changes nothing. The snapshot holds only repos a member proved access to
    with their own GitHub token, and a webhook carries no user. An outside collaborator on one repo
    can connect the installation, so adding every later repo to their team's snapshot would let that
    team review private repos nobody on it can see. The repo becomes addable when a member syncs again.
    """
    if delivery_id and _is_duplicate_pr_event(delivery_id):
        logger.info("stamphog_installation_event_duplicate_skipped", delivery_id=delivery_id)
        return

    installation_id = str((payload.get("installation") or {}).get("id", ""))
    if not installation_id:
        logger.warning("stamphog_installation_event_missing_installation")
        return

    # Retry (don't drop) on a transient DB error: the webhook is already ACKed, and a lifecycle
    # mutation that silently fails here is permanently skipped until a manual resync.
    try:
        team_ids = _resolve_installation_team_ids(installation_id)
    except Exception as e:
        logger.exception("stamphog_installation_team_resolution_failed", delivery_id=delivery_id, error=str(e))
        raise cast(Any, process_installation_event).retry(exc=e)
    if not team_ids:
        # No team holds this installation yet. The user-driven sync flow binds it to a team.
        logger.info("stamphog_installation_event_unbound", installation_id=installation_id)
        return

    action = payload.get("action", "")
    # Retry on failure like the review path: the webhook is already ACKed, so a transient product-DB
    # blip during the config mutations must not permanently drop the lifecycle event (a repo removed
    # on GitHub would then stay live and addable). Mark the delivery
    # processed only after the mutations succeed, so a retried delivery still does its work.
    try:
        if "repositories_added" in payload or "repositories_removed" in payload:
            if payload.get("repositories_added"):
                logger.info(
                    "stamphog_installation_repos_added_awaiting_sync",
                    installation_id=installation_id,
                    added=len(payload["repositories_added"]),
                )
            removed = payload.get("repositories_removed") or []
            names = [name for repo in removed if (name := (repo or {}).get("full_name"))]
            for team_id in team_ids:
                remove_from_installation_snapshot(team_id, installation_id, names)
                _disable_installation_repos(
                    team_id, installation_id, action="removed", delivery_id=delivery_id, repository_names=names
                )
        elif action == "deleted":
            for team_id in team_ids:
                # Record first: the delete waits for an add_repository that holds the record's lock, so
                # the disable below sees the row that add created. A retry still finds this team
                # through its bound rows.
                delete_installation(team_id, installation_id)
                _disable_installation_repos(team_id, installation_id, action=action, delivery_id=delivery_id)
        else:
            logger.info("stamphog_installation_event_ignored", action=action)
    except Exception as e:
        logger.exception("stamphog_installation_event_failed", delivery_id=delivery_id, error=str(e))
        raise cast(Any, process_installation_event).retry(exc=e)

    if delivery_id:
        _mark_pr_event_processed(delivery_id)


@shared_task(ignore_result=True, max_retries=3, default_retry_delay=5)
def process_pull_request_event(payload: dict[str, Any], delivery_id: str) -> None:
    """Turn one verified pull_request webhook delivery into a queued ReviewRun."""
    _process_pull_request_event(payload, delivery_id)
    # A broadcast request reads "no run at the head" as "no review is coming" and opens its card only on this
    # refresh, because it runs after this delivery created the head's run or skipped the head. A retry raises
    # above, and its own attempt refreshes once it decides.
    if payload.get("action") in _HEAD_CHANGING_ACTIONS or _is_base_retarget(payload):
        _refresh_broadcast_requests_after_review_decision(payload)


def _refresh_broadcast_requests_after_review_decision(payload: dict[str, Any]) -> None:
    repository = (payload.get("repository") or {}).get("full_name")
    pr_number = (payload.get("pull_request") or {}).get("number")
    if not repository or not isinstance(pr_number, int):
        return
    try:
        refresh_broadcast_requests_for_pull_request(
            repository=repository,
            pr_number=pr_number,
            installation_id=str((payload.get("installation") or {}).get("id", "")),
            decided_head_sha=((payload.get("pull_request") or {}).get("head") or {}).get("sha") or "",
        )
    except Exception:
        logger.exception("stamphog_broadcast_request_refresh_after_review_failed", repo=repository, pr_number=pr_number)


def _process_pull_request_event(payload: dict[str, Any], delivery_id: str) -> None:
    if delivery_id and _is_duplicate_pr_event(delivery_id):
        logger.info("stamphog_pr_event_duplicate_skipped", delivery_id=delivery_id)
        return

    action = payload.get("action", "")
    # Merged PRs feed the digest, not the review path — handle before the relevance drop below,
    # which discards "closed" entirely. An unmerged close is a no-op.
    if action == "closed":
        if (payload.get("pull_request") or {}).get("merged"):
            # Retry on failure like the review path below: the webhook is already ACKed, so a transient
            # product-DB blip during the upsert/save must not silently drop the merge from the digest.
            try:
                _record_merged_pull_request(payload, delivery_id)
            except Exception as e:
                logger.exception("stamphog_merged_pr_record_failed", delivery_id=delivery_id, error=str(e))
                raise cast(Any, process_pull_request_event).retry(exc=e)
        else:
            logger.info("stamphog_pr_event_closed_unmerged_ignored")
        return

    # A base retarget changes the reviewed diff without moving the head, so it flows through the full
    # pipeline like a synchronize — plus an explicit retraction below, because every head-keyed sweep
    # is blind to a same-head approval.
    base_retargeted = _is_base_retarget(payload)
    if action not in RELEVANT_PR_ACTIONS and not base_retargeted:
        logger.info("stamphog_pr_event_action_ignored", action=action)
        return

    installation_id = str((payload.get("installation") or {}).get("id", ""))
    repo = (payload.get("repository") or {}).get("full_name", "")
    pr = payload.get("pull_request") or {}
    pr_number = pr.get("number")
    if not installation_id or not repo or not pr_number:
        logger.warning(
            "stamphog_pr_event_missing_fields",
            has_installation=bool(installation_id),
            repo=repo,
            pr_number=pr_number,
        )
        return

    if base_retargeted:
        # Before any skip below can return: the standing approval now covers a different diff, and
        # no downstream path can see it (they all key on head moves). Retry (don't drop) on failure —
        # the webhook is ACKed, and a transient blip must not leave the approval standing.
        try:
            retarget_config = _resolve_repo_config(installation_id, repo)
            if retarget_config is not None:
                _retract_approvals_on_base_retarget(retarget_config, pr)
        except Exception as e:
            logger.exception("stamphog_pr_event_retarget_dismiss_failed", delivery_id=delivery_id, error=str(e))
            raise cast(Any, process_pull_request_event).retry(exc=e)

    # Cheap pre-sandbox drops (drafts, bots, fork/external authors) before we resolve config or spend a
    # sandbox. Only affects the review path — the merged/closed digest capture returned above already.
    # Exception: an identified self-driving inbox PR with an opted-in reviewer re-reviews anyway,
    # bypassing these filters plus the review-mode and write-permission gates below.
    skip_reason = _review_skip_reason(pr)
    carve_out = _InboxCarveOut()
    carve_out_error: Exception | None = None
    if skip_reason is not None:
        # The stale-approval dismissal below must still run on a head-changing skip even if this
        # cross-product lookup fails, so record the error, fall through to it, then retry.
        try:
            carve_out = _inbox_rereview_carve_out(installation_id, repo, pr, action, base_retargeted)
        except Exception as e:
            logger.exception("stamphog_pr_event_inbox_carve_out_failed", delivery_id=delivery_id, error=str(e))
            carve_out_error = e
    inbox_review = carve_out.provenance
    # A bot the repo policy names under `bot_authors` passes the bot-author skip and, like an inbox
    # re-review, the review-mode and write-permission gates. The engine holds it to every other gate
    # and refuses it unless an attestation vouches for each of its files.
    bot_admission: dict[str, Any] | None = None
    if skip_reason == "bot_author" and inbox_review is None:
        try:
            bot_admission = _bot_admission(installation_id, repo, pr, action)
        except Exception as e:
            logger.exception("stamphog_pr_event_bot_admission_failed", delivery_id=delivery_id, error=str(e))
            carve_out_error = e
    carved_out = inbox_review is not None or bot_admission is not None
    if skip_reason is not None and not carved_out:
        # A head-changing event skipped here still invalidates any standing approval — the author may
        # have lost their trusted association, or the PR flipped to draft, since the approval was
        # granted. Same hazard as the mode/permission skips below: without retraction the old approval
        # keeps satisfying required reviews over the newly pushed commits. Retry (don't drop) on
        # failure so a transient blip can't leave the stale approval live.
        if action in _HEAD_CHANGING_ACTIONS:
            # Retry (don't drop) the whole lookup+retraction: the webhook is ACKed, so a transient
            # DB error on either step would otherwise silently skip the dismissal.
            try:
                skip_repo_config = _resolve_repo_config(installation_id, repo)
                # No .enabled filter: a disabled repo's standing approval must not survive a push either.
                if skip_repo_config is not None:
                    _retract_stale_approvals_on_skip(
                        skip_repo_config,
                        pr,
                        _INBOX_OPT_OUT_DISMISS_MESSAGE if carve_out.opted_out else _UNTRUSTED_SKIP_DISMISS_MESSAGE,
                    )
            except Exception as e:
                logger.exception(
                    "stamphog_pr_event_untrusted_skip_dismiss_failed", delivery_id=delivery_id, error=str(e)
                )
                raise cast(Any, process_pull_request_event).retry(exc=e)
        if carve_out_error is not None:
            # The dismissal above already ran, so the stale-approval invariant holds however many
            # retries fail. Retry so the carve-out re-review is re-attempted once the failure clears.
            # The retry also decides whether this is a bot PR that stamphog skips, so the label
            # cleanup below waits for it.
            countdown = (
                max(carve_out_error.retry_after or 0, 60) if isinstance(carve_out_error, GitHubRateLimitError) else None
            )
            raise cast(Any, process_pull_request_event).retry(exc=carve_out_error, countdown=countdown)
        if skip_reason == "bot_author":
            _clear_trigger_label_from_bot_pr(installation_id, repo, pr, action)
        logger.info(
            "stamphog_pr_event_skipped",
            repo=repo,
            pr_number=pr_number,
            reason="inbox_opt_out" if carve_out.opted_out else skip_reason,
        )
        if delivery_id:
            _mark_pr_event_processed(delivery_id)
        return

    # Creation is guarded against cross-team duplicates (see StamphogRepoConfigViewSet). Retry (don't
    # drop) on a transient DB error: this is the first DB touch on the main path, and the webhook was
    # already ACKed, so an unhandled blip here would silently lose the delivery.
    try:
        repo_config = _resolve_repo_config(installation_id, repo)
    except Exception as e:
        logger.exception("stamphog_pr_event_config_resolution_failed", delivery_id=delivery_id, error=str(e))
        raise cast(Any, process_pull_request_event).retry(exc=e)
    if not repo_config:
        logger.info("stamphog_pr_event_repo_not_configured", repo=repo, installation_id=installation_id)
        return
    if not repo_config.enabled:
        # Disabling a repo opts out of reviews, but a standing approval from before the disable must
        # still not survive new commits — same retraction as every other head-changing skip path.
        if action in _HEAD_CHANGING_ACTIONS:
            try:
                _retract_stale_approvals_on_skip(repo_config, pr, _UNTRUSTED_SKIP_DISMISS_MESSAGE)
            except Exception as e:
                logger.exception(
                    "stamphog_pr_event_disabled_skip_dismiss_failed", delivery_id=delivery_id, error=str(e)
                )
                raise cast(Any, process_pull_request_event).retry(exc=e)
        logger.info("stamphog_pr_event_repo_disabled", repo=repo)
        if delivery_id:
            _mark_pr_event_processed(delivery_id)
        return

    # Inbox re-reviews bypass the per-repo review mode: the reviewer's opt-in is the gate, and the
    # bot author can't apply a LABEL-mode trigger label anyway. review_mode still governs human PRs.
    mode_skip_reason = None if carved_out else _review_mode_skip_reason(repo_config, action, payload, pr)
    follow_up: FollowUp | None = None
    if mode_skip_reason == "label_absent" and (action in _FOLLOW_UP_ACTIONS or base_retargeted):
        try:
            follow_up = _follow_up_of_request(repo_config, pr, base_moved=base_retargeted)
        except Exception as e:
            logger.exception("stamphog_pr_event_follow_up_check_failed", delivery_id=delivery_id, error=str(e))
            _retract_before_follow_up_retry(repo_config, pr, action)
            countdown = max(e.retry_after or 0, 60) if isinstance(e, GitHubRateLimitError) else None
            raise cast(Any, process_pull_request_event).retry(exc=e, countdown=countdown)
        if follow_up is not None:
            mode_skip_reason = None
    if mode_skip_reason is not None:
        # Safety net before dropping the event: a LABEL-mode head change skipped for a missing trigger
        # label still invalidates any standing approval. Retract it before marking the delivery processed,
        # and retry (don't drop) on failure so a transient blip can't leave the stale approval live.
        if action in _HEAD_CHANGING_ACTIONS and repo_config.review_mode == ReviewMode.LABEL:
            retention_reason = _approval_retention_on_label_skip(repo_config, repo, pr, delivery_id)
            if retention_reason is not None:
                logger.info(
                    "stamphog_pr_event_approval_retained", repo=repo, pr_number=pr_number, reason=retention_reason
                )
            else:
                try:
                    _retract_stale_approvals_on_skip(repo_config, pr, _LABEL_SKIP_DISMISS_MESSAGE)
                except Exception as e:
                    logger.exception(
                        "stamphog_pr_event_label_skip_dismiss_failed", delivery_id=delivery_id, error=str(e)
                    )
                    raise cast(Any, process_pull_request_event).retry(exc=e)
        if mode_skip_reason == "label_cooldown":
            _reject_label_in_cooldown(repo_config, pr, delivery_id)
        logger.info("stamphog_pr_event_skipped", repo=repo, pr_number=pr_number, reason=mode_skip_reason)
        if delivery_id:
            _mark_pr_event_processed(delivery_id)
        return

    # author_association alone can't prove push access (see WRITE_PERMISSIONS), so the last gate before
    # spending a run verifies it against the repo. Retry (don't drop) on lookup failure: fail-open would
    # let a transient GitHub blip mint approvals for under-privileged authors, and dropping would lose
    # legitimate reviews to the same blip. Inbox re-reviews skip the check: the App's machine user is
    # never a collaborator, so the task linkage and the reviewer's toggle stand in for author trust.
    try:
        author_below_write = False if carved_out else _author_lacks_write_permission(repo_config, repo, pr)
    except GitHubRateLimitError as e:
        # Honor GitHub's own backoff hint: the default 5s retry delay lands inside the same rate
        # window and burns the attempt budget without ever succeeding.
        logger.warning("stamphog_pr_event_author_permission_rate_limited", delivery_id=delivery_id)
        if follow_up is not None:
            _retract_before_follow_up_retry(repo_config, pr, action)
        raise cast(Any, process_pull_request_event).retry(exc=e, countdown=max(e.retry_after or 0, 60))
    except Exception as e:
        logger.exception("stamphog_pr_event_author_permission_failed", delivery_id=delivery_id, error=str(e))
        if follow_up is not None:
            _retract_before_follow_up_retry(repo_config, pr, action)
        raise cast(Any, process_pull_request_event).retry(exc=e)
    if author_below_write:
        # Same stale-approval hazard as the label skip: a head change that never reaches the workflow
        # must not leave an approval from an earlier head satisfying required reviews.
        if action in _HEAD_CHANGING_ACTIONS:
            try:
                _retract_stale_approvals_on_skip(repo_config, pr, _AUTHOR_SKIP_DISMISS_MESSAGE)
            except Exception as e:
                logger.exception("stamphog_pr_event_author_skip_dismiss_failed", delivery_id=delivery_id, error=str(e))
                raise cast(Any, process_pull_request_event).retry(exc=e)
        logger.info("stamphog_pr_event_skipped", repo=repo, pr_number=pr_number, reason="author_below_write")
        if delivery_id:
            _mark_pr_event_processed(delivery_id)
        return

    # A push that leaves the approved diff untouched needs no fresh verdict. A dismissal would drop
    # the PR out of merge readiness while a full sandboxed review derives the same answer again.
    # This check sits after every trust gate above, so the code retains an approval only on a push
    # that this same path would have reviewed. Self-driving inbox runs are excluded, which keeps
    # their head-pinning carve-out untouched.
    if action in _HEAD_CHANGING_ACTIONS and not carved_out:
        try:
            retention_reason = _standing_approval_retention(repo_config, pr)
        except Exception:
            # This is an optimization, so it must never cost a review. An unreachable GitHub or an
            # unexpected payload falls through to the full path, and never retries or retains.
            logger.warning("stamphog_pr_event_retention_check_failed", delivery_id=delivery_id, exc_info=True)
            retention_reason = None
        if retention_reason is not None:
            logger.info(
                "stamphog_pr_event_approval_retained",
                repo=repo,
                pr_number=pr_number,
                reason=retention_reason,
            )
            if delivery_id:
                _mark_pr_event_processed(delivery_id)
            return

    team_id = repo_config.team_id

    # Recovery fast path: a run for this delivery already exists (a redelivery/Celery retry that
    # slipped past the cache dedup). If it's still QUEUED, its earlier attempt committed the row but
    # never started the workflow (Temporal was briefly down and the post-commit start failed) — so
    # restart it here instead of silently dropping the PR. Any other status has a live/finished
    # workflow, so this is a plain no-op. Doing this before the create also keeps the recovery off
    # the post-IntegrityError path, where the aborted transaction can't run further queries.
    if delivery_id:
        try:
            resumed = _resume_existing_delivery_run(delivery_id, team_id, repo)
        except Exception as e:
            logger.exception("stamphog_pr_event_restart_queued_run_failed", delivery_id=delivery_id, error=str(e))
            if follow_up is not None:
                _retract_before_follow_up_retry(repo_config, pr, action)
            raise cast(Any, process_pull_request_event).retry(exc=e)
        if resumed:
            _mark_pr_event_processed(delivery_id)
            return

    # Out-of-order guard: GitHub can deliver (or fan out) an older PR snapshot after a newer one.
    # pull_request.updated_at is monotonic per PR, so a payload strictly older than the one we last
    # applied is stale — superseding the current run for it would cancel the up-to-date review and start
    # one against an outdated head, leaving the PR unreviewed until the next push. Drop it; the newer
    # delivery already queued the correct run. Equal timestamps proceed (a redelivery of the current head).
    incoming_updated_at = parse_datetime(pr.get("updated_at") or "")
    if incoming_updated_at is not None:
        stored_updated_at = (
            PullRequest.objects.for_team(team_id)
            .filter(repo_config=repo_config, pr_number=pr_number)
            .values_list("payload_updated_at", flat=True)
            .first()
        )
        if stored_updated_at is not None and incoming_updated_at < stored_updated_at:
            logger.info("stamphog_pr_event_stale_payload", repo=repo, pr_number=pr_number, action=action)
            if delivery_id:
                _mark_pr_event_processed(delivery_id)
            return

    if action == "labeled" and repo_config.review_mode == ReviewMode.ALL and not carved_out:
        try:
            _review_label_request_in_all_mode(repo_config, pr, delivery_id)
        except Exception as e:
            logger.exception("stamphog_pr_event_label_request_failed", delivery_id=delivery_id, error=str(e))
            raise cast(Any, process_pull_request_event).retry(exc=e)
        if delivery_id:
            _mark_pr_event_processed(delivery_id)
        return

    # Bind the transaction and its on_commit hook to the model's routed DB. A bare atomic() opens on
    # the default connection, so when the product DB is configured the select_for_update in
    # _supersede_prior_runs and this create would run outside any transaction, and on_commit would fire
    # against the wrong connection.
    write_db = router.db_for_write(ReviewRun)
    try:
        # Looked up before the transaction, so the PR-row lock is not held for it.
        withheld_output: dict[str, Any] = {}
        if action == "labeled" and (payload.get("label") or {}).get("name") == repo_config.trigger_label:
            withheld_output = _withheld_run_output(repo_config, pr)
        with transaction.atomic(using=write_db):
            pr_obj = _upsert_pull_request(repo_config, pr)
            # Race-safe recheck of the stale-payload guard. The check above runs before this
            # transaction, so two concurrent deliveries can both pass it; the older one would then
            # still supersede the newer run. _upsert_pull_request's conditional refresh UPDATE takes
            # the PR row lock when this payload is current (held to commit, serializing deliveries)
            # and reloads the winning clock when it lost, so once it returns pr_obj carries
            # max(previous, incoming). A stored value strictly newer than this payload means a newer
            # delivery already committed its run — bail before supersede/create so we don't cancel
            # the up-to-date review for a stale head.
            if (
                incoming_updated_at is not None
                and pr_obj.payload_updated_at is not None
                and pr_obj.payload_updated_at > incoming_updated_at
            ):
                logger.info("stamphog_pr_event_stale_payload_locked", repo=repo, pr_number=pr_number, action=action)
                if delivery_id:
                    _mark_pr_event_processed(delivery_id)
                return
            _supersede_prior_runs(pr_obj)
            head = pr.get("head") or {}
            review_run = ReviewRun.objects.for_team(team_id).create(
                team_id=team_id,
                pull_request=pr_obj,
                head_sha=head.get("sha", ""),
                delivery_id=delivery_id or None,
                status=ReviewRunStatus.QUEUED,
                # Inbox provenance for a carved-out re-review. The engine turns on its self-driving
                # behavior from this, and it attributes the run in the UI and analytics.
                # review_trigger is stamped now, not derived when the sandbox runs: the reviewer is
                # told this as fact in its trusted block, and re-deriving it later would read a
                # review_mode an admin may have changed since this delivery was admitted.
                output={
                    **({"inbox_review": inbox_review} if inbox_review is not None else {}),
                    **({"bot_admission": bot_admission} if bot_admission is not None else {}),
                    **(follow_up.as_output() if follow_up is not None else {}),
                    **withheld_output,
                    "review_trigger": ReviewTrigger.FOLLOW_UP.value
                    if follow_up is not None
                    else derive_review_trigger(
                        has_inbox_review=inbox_review is not None,
                        has_bot_admission=bot_admission is not None,
                        review_mode=repo_config.review_mode,
                    ).value,
                },
            )
            # Only start the workflow once the row is durably committed — an aborted
            # transaction must not leave a workflow chasing a run that never existed.
            review_run_id = str(review_run.id)
            # Let a post-commit start failure propagate: it lands in the `except Exception`
            # below and retries the Celery task. The retry re-enters through the recovery fast
            # path above and restarts the still-QUEUED run — the durable recovery for a
            # committed-but-unstarted run.
            transaction.on_commit(lambda: _start_review_workflow(review_run_id, team_id), using=write_db)
    except IntegrityError:
        # The unique delivery_id already has a run — two near-simultaneous deliveries raced past the
        # fast-path check and both tried to create. Resume the winner's run: if it committed QUEUED but
        # its post-commit workflow start failed, restart it here instead of marking the delivery done
        # and stranding a run no workflow ever picks up. The aborted transaction is already rolled back,
        # so these reads run clean.
        if delivery_id:
            try:
                _resume_existing_delivery_run(delivery_id, team_id, repo)
            except Exception as e:
                logger.exception("stamphog_pr_event_restart_queued_run_failed", delivery_id=delivery_id, error=str(e))
                if follow_up is not None:
                    _retract_before_follow_up_retry(repo_config, pr, action)
                raise cast(Any, process_pull_request_event).retry(exc=e)
            _mark_pr_event_processed(delivery_id)
        return
    except Exception as e:
        logger.exception("stamphog_pr_event_create_run_failed", repo=repo, pr_number=pr_number, error=str(e))
        if follow_up is not None:
            _retract_before_follow_up_retry(repo_config, pr, action)
        raise cast(Any, process_pull_request_event).retry(exc=e)

    # Arm the cooldown only once a label-triggered run actually queued, so a skipped or failed
    # attempt doesn't block the next legitimate label add.
    if action == "labeled" and repo_config.review_mode == ReviewMode.LABEL:
        cache.set(
            _label_cooldown_key(repo_config, pr_number),
            timezone.now().timestamp() + STAMPHOG_LABEL_REREVIEW_COOLDOWN_SECONDS,
            timeout=STAMPHOG_LABEL_REREVIEW_COOLDOWN_SECONDS,
        )

    logger.info(
        "stamphog_pr_event_queued",
        repo=repo,
        pr_number=pr_number,
        action=action,
        review_run_id=review_run_id,
    )

    if delivery_id:
        _mark_pr_event_processed(delivery_id)


def reviewing_team_ids(repository: str, team_ids: Collection[int]) -> list[int]:
    """The teams among ``team_ids``, environments included, where a manual review of ``repository``
    would find its config."""
    # Configs live on the parent project. One query for the projects and one for every candidate
    # config, so the caller's choice of project costs no loop.
    rows = Team.objects.filter(id__in=team_ids).values_list("id", "parent_team_id")
    project_ids = {team_id: parent_team_id or team_id for team_id, parent_team_id in rows}
    configs = StamphogRepoConfig.objects.unscoped().filter(team_id__in=set(project_ids.values()))
    reviewing = set(reviewable_repo_configs(configs, repository).values_list("team_id", flat=True))
    return [team_id for team_id in team_ids if project_ids.get(team_id) in reviewing]


def _reviewed_base_ref(run: ReviewRun) -> str:
    """The base branch the run reviewed against, or "" before the workflow recorded the PR."""
    reviewed_pr = (run.output or {}).get("pr") or {}
    return (reviewed_pr.get("base") or {}).get("ref") or ""


# A WAIT is never reused: it can end with time alone (a reviewer bot's 👀 ages out), and nothing
# stored shows that.
_REUSABLE_WITHHELD_VERDICTS = frozenset({ReviewVerdict.REFUSED, ReviewVerdict.ESCALATE})


def _latest_run(repo_config: StamphogRepoConfig, pr_number: int) -> ReviewRun | None:
    """The PR's newest run. Writer-pinned, because every caller decides on it whether to start a run."""
    return _pr_runs(repo_config, pr_number).select_related("pull_request__repo_config").first()


def _reusable_withheld_run(repo_config: StamphogRepoConfig, pr: dict[str, Any]) -> ReviewRun | None:
    """The PR's latest run, when it is a silent run that withheld a refusal or an escalation of the
    PR's current head and base branch."""
    pr_number = pr.get("number")
    if not isinstance(pr_number, int):
        return None
    latest = _latest_run(repo_config, pr_number)
    if latest is None or not latest.verdict_withheld or latest.verdict == ReviewVerdict.APPROVED:
        return None
    if latest.head_sha != ((pr.get("head") or {}).get("sha") or ""):
        return None
    if _reviewed_base_ref(latest) != ((pr.get("base") or {}).get("ref") or ""):
        return None
    parsed = parse_reviewer_output((latest.output or {}).get("reviewer_raw", ""))
    if parsed.verdict not in _REUSABLE_WITHHELD_VERDICTS:
        return None
    return latest


def _withheld_run_output(repo_config: StamphogRepoConfig, pr: dict[str, Any]) -> dict[str, Any]:
    """Point a visible request's new run at the withheld silent verdict it may publish, if there is one."""
    withheld = _reusable_withheld_run(repo_config, pr)
    return {WITHHELD_RUN_OUTPUT_KEY: str(withheld.id)} if withheld is not None else {}


_UNPUBLISHED_SILENT_RUN = (
    Q(output__contains={"review_trigger": ReviewTrigger.REVIEWHOG_CLEAN.value})
    | Q(output__contains={FOLLOW_UP_OUTPUT_KEY: {"silent": True}})
) & Q(verdict_posted_at__isnull=True)

EVIDENCE_RERUN_OUTPUT_KEY = "evidence_rerun_of"
_EVIDENCE_RERUNS_PER_HEAD = 3
BROADCAST_REVISIT_OUTPUT_KEY = "broadcast_revisit_of"
_BROADCAST_REVISITS_PER_HEAD = 3
MIGRATION_GATE_REVISIT_OUTPUT_KEY = "migration_gate_revisit_of"
_MIGRATION_GATE_REVISITS_PER_HEAD = 3
_DELIVERED_STATUSES = (ReviewRunStatus.COMPLETED, ReviewRunStatus.GATED)


def _covering_run(runs_at_head: QuerySet[ReviewRun], *, visible: bool) -> ReviewRun | None:
    """The newest run that covers the head. A silent run covers a visible request only once its verdict is posted."""
    covering = runs_at_head.exclude(status__in=(ReviewRunStatus.SUPERSEDED, ReviewRunStatus.FAILED))
    if visible:
        covering = covering.exclude(_UNPUBLISHED_SILENT_RUN)
    return covering.order_by("-created_at").first()


def _reruns_used(runs_at_head: QuerySet[ReviewRun], key: str) -> int:
    """How many re-runs stamped with ``key`` count against a per-head cap. A re-run that failed or was
    superseded reviewed nothing, so it does not count."""
    return (
        runs_at_head.filter(output__has_key=key)
        .exclude(status__in=(ReviewRunStatus.SUPERSEDED, ReviewRunStatus.FAILED))
        .count()
    )


def _is_migrations_only_gate_denial(run: ReviewRun) -> bool:
    """Whether ``run`` is a gate denial on migrations alone. A re-run of the `Migration risk` check at
    the same head can lift that denial, so a request may review the head again."""
    if run.status != ReviewRunStatus.GATED or run.verdict != ReviewVerdict.WAIT:
        return False
    gate_result = run.gate_result or {}
    if not gate_result.get("gate_blocked"):
        return False
    if gate_result.get("final_verdict") not in ("REFUSED", "ESCALATE"):
        return False
    return (gate_result.get("classification") or {}).get("deny_categories") == ["migrations"]


def _may_rerun_on_evidence(runs_at_head: QuerySet[ReviewRun], covering: ReviewRun) -> bool:
    """Whether new evidence may review the head again: the covering run is a refusal or an escalation that
    the PR saw, and the head has an evidence re-run left. A gate denial is stored as a GATED WAIT, so it
    never qualifies. A silent run's withheld verdict has its own path."""
    if covering.status != ReviewRunStatus.COMPLETED or covering.verdict not in _REUSABLE_WITHHELD_VERDICTS:
        return False
    if covering.is_silent:
        return False
    return _reruns_used(runs_at_head, EVIDENCE_RERUN_OUTPUT_KEY) < _EVIDENCE_RERUNS_PER_HEAD


def _reviewed_evidence(runs_at_head: QuerySet[ReviewRun], base_ref: str) -> set[str]:
    """The evidence fingerprints that finished reviews of this head and base saw, from the context each
    run stored. Reads only the fields the fingerprint covers, never the files or the patches."""
    rows = runs_at_head.filter(status__in=_DELIVERED_STATUSES).values(
        "output__pr", "output__reviews", "output__discussion", "output__review_threads"
    )
    return {
        evidence_fingerprint(
            row["output__pr"],
            reviews=row["output__reviews"],
            discussion=row["output__discussion"],
            review_threads=row["output__review_threads"],
        )
        for row in rows
        if isinstance(row["output__pr"], dict) and (row["output__pr"].get("base") or {}).get("ref") == base_ref
    }


@frozen
class _HeadQueueResult:
    """What ``_queue_review_at_head`` did for one PR head."""

    # None when a newer PR snapshot already committed, so this caller's head is stale.
    run: ReviewRun | None
    created: bool
    # The pull request's active Broadcast request, or the final one this ask recorded. None unless the caller asked.
    allow_broadcast: OpenedBroadcastRequest | None = None


def _queue_review_at_head(
    repo_config: StamphogRepoConfig,
    pr: dict[str, Any],
    head_sha: str,
    *,
    output: dict[str, Any],
    revisit_wait: bool = False,
    revisit_engine_wait: bool = False,
    revisit_migration_gate: bool = False,
    evidence: str | None = None,
    delivery_id: str = "",
    allow_broadcast: BroadcastRequestAsk | None = None,
) -> _HeadQueueResult:
    """Create a QUEUED run for the PR's current head, or return the run that already covers it.

    Shared by the entries that fetch the PR from GitHub themselves rather than receive a webhook
    payload. Same transaction and on_commit shape as ``process_pull_request_event``. A live or
    delivered run at this head is returned as is, and a QUEUED one lost its workflow start, so its
    workflow restarts on commit. Otherwise older live runs are superseded and a fresh run starts
    once the row commits. Errors propagate so the caller can retry or report them.

    ``revisit_wait`` stops a delivered WAIT at this head, engine or gated, from counting as covering
    it, because the caller wants that verdict revisited. A newer run at this head still counts, so
    repeated requests collapse into one run. ``revisit_engine_wait`` does the same for an engine WAIT
    only, so a gate denial, stored as a GATED WAIT, still covers the head. It revisits a head at most
    ``_BROADCAST_REVISITS_PER_HEAD`` times, and a re-run that failed or was superseded does not count.
    ``revisit_migration_gate`` does the same for a gate denial on migrations alone, at most
    ``_MIGRATION_GATE_REVISITS_PER_HEAD`` times, and every other gate denial still covers the head.

    ``evidence`` is the caller's evidence fingerprint of the PR as it is now. When the newest run at
    this head is a delivered refusal, the head is reviewed again only for evidence that no finished
    review of this head saw, and at most ``_EVIDENCE_RERUNS_PER_HEAD`` times.

    ``delivery_id`` is the webhook delivery that asked, if any. The new run carries it, so a retry of
    that delivery resumes the run instead of reading it as a request that a run already covers.

    The request's stamped trigger decides how a silent run counts. A silent run covers only another
    silent request until its verdict is posted. A visible request's new run is pointed at a verdict
    that a silent run withheld for this head, which its workflow publishes when nothing changed.

    ``allow_broadcast`` also gets or creates the pull request's Broadcast request in this transaction, while the
    returned run is locked, so a run that finishes right after the commit always sees the request.
    """
    team_id = repo_config.team_id
    visible = not is_silent_output(output)
    if visible:
        output = {**output, **_withheld_run_output(repo_config, pr)}
    run_write_db = router.db_for_write(ReviewRun)
    with transaction.atomic(using=run_write_db):
        pr_obj = _upsert_pull_request(repo_config, pr)
        # This fetch raced a push and a newer webhook snapshot already committed, so superseding
        # its run for this older head would cancel the up-to-date review.
        incoming_updated_at = parse_datetime(pr.get("updated_at") or "")
        if (
            incoming_updated_at is not None
            and pr_obj.payload_updated_at is not None
            and pr_obj.payload_updated_at > incoming_updated_at
        ):
            return _HeadQueueResult(run=None, created=False)
        # Dedupe repeat requests against the current head; the row lock serializes races.
        runs_at_head = (
            ReviewRun.objects.for_team(team_id).using(run_write_db).filter(pull_request=pr_obj, head_sha=head_sha)
        )
        existing = _covering_run(runs_at_head.select_for_update(), visible=visible)
        # Only the newest run counts. An older verdict at this head, from before the WAIT, does not
        # cover it either, because the WAIT replaced that verdict.
        if existing is not None and existing.verdict == ReviewVerdict.WAIT:
            if revisit_wait and existing.status in (ReviewRunStatus.COMPLETED, ReviewRunStatus.GATED):
                existing = None
            elif (
                revisit_engine_wait
                and existing.status == ReviewRunStatus.COMPLETED
                and _reruns_used(runs_at_head, BROADCAST_REVISIT_OUTPUT_KEY) < _BROADCAST_REVISITS_PER_HEAD
            ):
                output = {**output, BROADCAST_REVISIT_OUTPUT_KEY: str(existing.id)}
                existing = None
            elif (
                revisit_migration_gate
                and _is_migrations_only_gate_denial(existing)
                and _reruns_used(runs_at_head, MIGRATION_GATE_REVISIT_OUTPUT_KEY) < _MIGRATION_GATE_REVISITS_PER_HEAD
            ):
                output = {**output, MIGRATION_GATE_REVISIT_OUTPUT_KEY: str(existing.id)}
                existing = None
        # A retarget changes the diff without moving the head, and in label mode no webhook run
        # replaces the old verdict. A run that reviewed another base branch does not cover this one.
        reviewed_base_ref = _reviewed_base_ref(existing) if existing is not None else ""
        if reviewed_base_ref and reviewed_base_ref != (pr.get("base") or {}).get("ref"):
            existing = None
        if (
            existing is not None
            and evidence is not None
            and _may_rerun_on_evidence(runs_at_head, existing)
            and evidence not in _reviewed_evidence(runs_at_head, (pr.get("base") or {}).get("ref") or "")
        ):
            output = {**output, EVIDENCE_RERUN_OUTPUT_KEY: str(existing.id)}
            existing = None
        if existing is not None:
            if existing.status == ReviewRunStatus.QUEUED:
                existing_run_id = str(existing.id)
                transaction.on_commit(lambda: _start_review_workflow(existing_run_id, team_id), using=run_write_db)
            opened = _open_broadcast_request(pr_obj, existing, allow_broadcast, using=run_write_db)
            return _HeadQueueResult(run=existing, created=False, allow_broadcast=opened)
        _supersede_prior_runs(pr_obj)
        review_run = ReviewRun.objects.for_team(team_id).create(
            team_id=team_id,
            pull_request=pr_obj,
            head_sha=head_sha,
            delivery_id=delivery_id or None,
            status=ReviewRunStatus.QUEUED,
            output=output,
        )
        review_run_id = str(review_run.id)
        # A post-commit start failure propagates to the caller. A retry re-enters through the
        # dedupe above and restarts the still-QUEUED run.
        transaction.on_commit(lambda: _start_review_workflow(review_run_id, team_id), using=run_write_db)
        opened = _open_broadcast_request(pr_obj, review_run, allow_broadcast, using=run_write_db)
    return _HeadQueueResult(run=review_run, created=True, allow_broadcast=opened)


def _open_broadcast_request(
    pr_obj: PullRequest, run: ReviewRun, ask: BroadcastRequestAsk | None, *, using: str
) -> OpenedBroadcastRequest | None:
    """Get or create the Broadcast request of ``ask``, and queue its refresh once the transaction commits."""
    if ask is None:
        return None
    opened = open_broadcast_request(pr_obj, run, ask, using=using)
    request = opened.request
    # A request that the run already decided is OPEN with no card yet, and an older request can be stranded.
    # The refresh is idempotent, so queue it on every ask while the request is active.
    if request.status in ACTIVE_BROADCAST_REQUEST_STATUSES:
        team_id, request_id = request.team_id, str(request.id)
        transaction.on_commit(lambda: queue_broadcast_request_refresh(team_id, request_id), using=using)
    return opened


@shared_task(ignore_result=True, max_retries=3, default_retry_delay=5)
def process_inbox_pr_review(
    team_id: int, pr_url: str, repository: str, acting_user_id: int, signal_report_id: str, task_run_id: str
) -> None:
    """Run the first hosted review of a self-driving inbox PR.

    Queued through the ``queue_inbox_pr_review`` facade after review_hog's TaskRun receiver found an
    assigned reviewer with the ``stamphog_review_inbox_prs`` toggle on — re-checked below at
    execution time through the same resolver hook the webhook leg uses. The webhook path can't do the
    first review, because the PR is a bot-authored draft and that path filters both out, and the
    verdict has to land while the PR is still a draft so it's there at Inbox triage time. Later
    deliveries (synchronize / reopen / base retarget) re-review through the webhook carve-out.

    There is no webhook payload here, so the PR is fetched from GitHub. The rest mirrors
    ``process_pull_request_event``'s sequence (upsert, supersede, create, start on commit) with inbox
    provenance stamped on the run. It quietly does nothing without a synced and enabled config for
    the PR's repository, which keeps it inert for teams without the Stamphog App installed. The
    receiver re-fires on every TaskRun output save carrying the PR URL, so the dedupe keys on the
    PR's current head: a live or delivered run at that head is a no-op (it only restarts a stranded
    QUEUED run's workflow), while a refire after a head the webhook never delivered, such as a lost
    synchronize, still reviews the new commits.

    ``repository`` is the linked task's own repo and the PR must be in it — a cheap early refusal
    that also selects the repo config. The binding that authorizes the review happens after the
    fetch: the PR's head ref must match the branch the server stamped into the run's protected
    state at creation (``find_signal_implementation_run``), so the API-writable ``output.pr_url``
    that queued this job never decides what gets reviewed. The webhook path scopes its own task
    lookup by repository too.
    """
    parsed = _parse_pr_url(pr_url)
    if parsed is None:
        logger.warning("stamphog_inbox_pr_unparseable_url", team_id=team_id)
        return
    pr_repository, pr_number = parsed
    if pr_repository.strip().lower() != repository.strip().lower():
        logger.warning(
            "stamphog_inbox_pr_repository_mismatch",
            team_id=team_id,
            task_repository=repository,
            pr_repository=pr_repository,
        )
        return

    # iexact because tasks stores repository slugs lowercased while configs keep GitHub's casing.
    try:
        repo_config = reviewable_repo_config(team_id, repository)
    except Exception as e:
        logger.exception("stamphog_inbox_pr_config_resolution_failed", team_id=team_id, error=str(e))
        raise cast(Any, process_inbox_pr_review).retry(exc=e)
    if repo_config is None:
        logger.info("stamphog_inbox_pr_repo_not_reviewable", team_id=team_id, repository=repository)
        return

    # Retry rather than drop: this first review has no webhook redelivery behind it, so a transient
    # GitHub blip must not lose it. The fetch comes first because the dedupe keys on the current head.
    try:
        pr = StamphogGitHubClient(repo_config.installation_id).get_pr(repo_config.repository, pr_number)
    except GitHubRateLimitError as e:
        logger.warning("stamphog_inbox_pr_fetch_rate_limited", repository=repository, pr_number=pr_number)
        raise cast(Any, process_inbox_pr_review).retry(exc=e, countdown=max(e.retry_after or 0, 60))
    except Exception as e:
        logger.exception("stamphog_inbox_pr_fetch_failed", repository=repository, pr_number=pr_number, error=str(e))
        raise cast(Any, process_inbox_pr_review).retry(exc=e)
    if (pr.get("state") or "") != "open":
        # A late TaskRun output save can re-fire the receiver long after the PR closed or merged.
        logger.info("stamphog_inbox_pr_not_open", repository=repository, pr_number=pr_number)
        return
    head_sha = ((pr.get("head") or {}).get("sha") or "").strip()
    if not head_sha:
        # The head-keyed dedupe below would collide every refire on "", so bail rather than guess.
        logger.warning("stamphog_inbox_pr_missing_head_sha", repository=repository, pr_number=pr_number)
        return
    # TaskRun.output.pr_url routed us here and any team member can write it, so re-verify author and
    # head against GitHub. repo_config.repository has GitHub's casing, which the fork check needs.
    if not _is_self_driving_pr(pr, repo_config.repository):
        logger.warning("stamphog_inbox_pr_not_self_driving", repository=repository, pr_number=pr_number)
        return
    # The binding that counts: GitHub's head ref against the branch the server stamped into
    # protected run state at creation. The Celery args only queued this job; a PR whose head ref
    # matches no stamped run, or a different run than the one that queued it, is not this run's
    # work — refuse rather than review it. Safe to match by ref because _is_self_driving_pr just
    # established the head is repo-native.
    head_ref = ((pr.get("head") or {}).get("ref") or "").strip()
    linked = find_signal_implementation_run(
        team_id=team_id, repository=repo_config.repository, head_branch=head_ref or None
    )
    if linked is None or str(linked.run_id) != task_run_id:
        logger.warning("stamphog_inbox_pr_not_linked", repository=repository, pr_number=pr_number)
        return
    # Execution-time opt-in re-check, mirroring the webhook leg: the receiver checked the toggle
    # when it queued this job, but broker latency and the fetch retries above can stretch that gap
    # to minutes — the strictest read belongs at the moment of action, so a revoked opt-in must not
    # still earn the gate bypass. No registered resolver fails closed, same as the webhook leg.
    # The provenance stamps the resolver's pick, not the queued id: if the queued reviewer opted out
    # and someone else's opt-in is what keeps the run alive, attribution must follow that toggle.
    # Passing the queued id as the preferred pick keeps attribution stable while they stay opted in.
    resolver = get_inbox_acting_reviewer_resolver()
    acting_reviewer_id = (
        resolver(team_id, str(linked.signal_report_id), acting_user_id) if resolver is not None else None
    )
    if acting_reviewer_id is None:
        logger.info("stamphog_inbox_pr_opt_out", repository=repository, pr_number=pr_number)
        return

    # Server-derived values from the verified linkage, not the Celery args, so both legs stamp
    # identically sourced provenance.
    inbox_review = {
        "trigger": "inbox",
        "signal_report_id": str(linked.signal_report_id),
        "task_run_id": str(linked.run_id),
        "acting_user_id": acting_reviewer_id,
    }
    try:
        queued = _queue_review_at_head(
            repo_config,
            pr,
            head_sha,
            # Always self-driving on this leg: it exists only for inbox-linked PRs.
            output={"inbox_review": inbox_review, "review_trigger": ReviewTrigger.SELF_DRIVING.value},
        )
    except Exception as e:
        logger.exception("stamphog_inbox_pr_create_run_failed", repository=repository, pr_number=pr_number)
        raise cast(Any, process_inbox_pr_review).retry(exc=e)
    if queued.run is None:
        logger.info("stamphog_inbox_pr_stale_snapshot", repository=repository, pr_number=pr_number)
        return
    if not queued.created:
        logger.info(
            "stamphog_inbox_pr_already_reviewed",
            repository=repository,
            pr_number=pr_number,
            existing_status=queued.run.status,
        )
        return

    logger.info(
        "stamphog_inbox_pr_review_queued",
        repository=repository,
        pr_number=pr_number,
        review_run_id=str(queued.run.id),
        team_id=team_id,
    )


_MANUAL_SKIP_MESSAGES = {
    "draft": "Auto-approval does not review draft pull requests. Mark the pull request as ready for review, then request again.",
    "bot_author": "Auto-approval does not review pull requests opened by bots. This change needs a human reviewer.",
    "untrusted_author_association": "Auto-approval only reviews pull requests from members and collaborators of the repository.",
}

# Transport-level GitHub failures. StamphogGitHubError is caught next to each call instead, because a
# 404 on the PR fetch is a refusal of its own rather than an outage.
_GITHUB_ERRORS = (GitHubRateLimitError, requests.RequestException)


def _github_unavailable(repo: str, pr_number: int) -> ReviewRequestRefusedError:
    logger.warning("stamphog_manual_review_github_failed", repository=repo, pr_number=pr_number, exc_info=True)
    return ReviewRequestRefusedError(
        ReviewRequestRefusal.GITHUB_UNAVAILABLE,
        "Auto-approval could not reach GitHub to check this request. Try again in a minute.",
    )


@frozen
class QueuedReview:
    """The run a manual review request points at, and whether the request created it."""

    run: ReviewRun
    created: bool
    broadcast_request: BroadcastRequest | None = None
    broadcast_request_created: bool = False
    broadcast_request_channel_name: str = ""


def _evidence_after_refusal(repo_config: StamphogRepoConfig, pr: dict[str, Any]) -> str | None:
    """The evidence fingerprint of ``pr`` as it is now, when the run that covers its current head for a
    visible request is a delivered refusal and the head has an evidence re-run left. None otherwise,
    which saves the reads. Raises on a GitHub error.

    ``_queue_review_at_head`` decides again under the row lock, so a run that lands in between is
    handled there."""
    runs_at_head = (
        ReviewRun.objects.for_team(repo_config.team_id)
        .using(router.db_for_write(ReviewRun))
        .filter(pull_request__repo_config=repo_config, pull_request__pr_number=pr["number"], head_sha=pr["head"]["sha"])
    )
    covering = _covering_run(runs_at_head, visible=True)
    if covering is None or not _may_rerun_on_evidence(runs_at_head, covering):
        return None
    repo = repo_config.repository
    # BATCH, because these reads are optional: the egress limiter sheds them before the installation reserve
    # that dismissals and verdicts need, and a shed read falls back to returning the covering run.
    client = StamphogGitHubClient(repo_config.installation_id, lane=Priority.BATCH)
    return evidence_fingerprint(
        pr,
        reviews=client.get_pr_reviews(repo, pr["number"]),
        discussion=client.get_pr_discussion(repo, pr["number"]),
        review_threads=client.get_pr_review_threads(repo, pr["number"]),
    )


def _label_request_notice(repo_config: StamphogRepoConfig, run: ReviewRun, *, evidence_read_failed: bool) -> str:
    """The comment that says why a trigger label added in ALL mode started no review, and what to do next."""
    removed = f"The `{repo_config.trigger_label}` label has been removed."
    push = "Push a new commit to get a fresh review."
    if run.status not in TERMINAL_STATUSES:
        return (
            "**No new review started.** This commit is already being reviewed, and the review appears "
            f"on this pull request when it finishes. {removed}"
        )
    if run.verdict == ReviewVerdict.APPROVED:
        return f"**No new review started.** This commit is already auto-approved. {removed}"
    if run.status != ReviewRunStatus.COMPLETED or run.verdict not in _REUSABLE_WITHHELD_VERDICTS:
        return (
            "**No new review started.** This commit was already reviewed, and a label does not repeat "
            f"that review. {removed} {push}"
        )
    if evidence_read_failed:
        return (
            "**No new review started.** The comments and reviews on this pull request could not be read "
            f"from GitHub, so there is no way to check what changed since the last review. {removed} "
            "Add it again in a few minutes."
        )
    runs_at_head = (
        ReviewRun.objects.for_team(repo_config.team_id)
        .using(router.db_for_write(ReviewRun))
        .filter(pull_request_id=run.pull_request_id, head_sha=run.head_sha)
    )
    if not _may_rerun_on_evidence(runs_at_head, run):
        return (
            f"**No new review started.** The same commit is reviewed again at most "
            f"{_EVIDENCE_RERUNS_PER_HEAD} times, and this commit reached that limit. {removed} {push}"
        )
    return (
        "**No new review started.** There are no new comments, reviews, resolved threads or description "
        f"edits since the last review of this commit. {removed} To request another review, answer the review's "
        "findings, edit the description or resolve review threads, then ask through the PostHog MCP or comment "
        "`@posthog stamp`."
    )


def _reject_label_request(repo_config: StamphogRepoConfig, pr: dict[str, Any], notice: str) -> None:
    """Take the trigger label back off a PR whose label add started no review, and say why.

    The removal lets the next add fire a `labeled` event again, so a failed removal raises and the
    delivery retries: left on the PR, the label could never be added again. The status comment is
    edited in place and is best effort, like the cooldown notice.
    """
    pr_number = pr["number"]
    # BATCH, because nothing here gates an approval. A shed removal raises, so the delivery retries it later.
    client = StamphogGitHubClient(repo_config.installation_id, lane=Priority.BATCH)
    client.remove_pr_label(repo_config.repository, pr_number, repo_config.trigger_label)
    # upsert_sticky_comment reads then creates, so overlapping deliveries of one request could each post a comment.
    notice_key = (
        f"{_label_cooldown_key(repo_config, pr_number)}:request:{hashlib.sha256(notice.encode()).hexdigest()[:16]}"
    )
    if not cache.add(notice_key, True, timeout=60):
        return
    try:
        client.upsert_sticky_comment(
            repo_config.repository, pr_number, neutralize_active_markdown(scrub_credentials(notice))
        )
    except Exception:
        logger.warning(
            "stamphog_pr_event_label_request_notice_failed",
            repo=repo_config.repository,
            pr_number=pr_number,
            exc_info=True,
        )


def _review_label_request_in_all_mode(repo_config: StamphogRepoConfig, pr: dict[str, Any], delivery_id: str) -> None:
    """Review the PR's head because its trigger label was just added in ALL mode, if anything new asks for it.

    This shares the manual request's path: a head with no covering run gets one, and a delivered refusal
    is reviewed again only on new evidence. A failed evidence read re-runs nothing. Every other case
    starts no run, so the label comes off again and a comment says why. The label does not move the
    head, so no approval needs a retraction here: a standing approval covers exactly this head. Errors
    from the run creation propagate, so the caller retries the delivery.
    """
    # A label added after the PR closed asks nothing of stamphog, as a manual request on it is refused.
    if (pr.get("state") or "") != "open":
        logger.info("stamphog_pr_event_label_request_not_open", repo=repo_config.repository, pr_number=pr["number"])
        return
    evidence_read_failed = False
    try:
        evidence = _evidence_after_refusal(repo_config, pr)
    except (StamphogGitHubError, GitHubEgressBudgetExhausted, *_GITHUB_ERRORS):
        logger.warning(
            "stamphog_pr_event_label_evidence_failed",
            repo=repo_config.repository,
            pr_number=pr["number"],
            exc_info=True,
        )
        evidence = None
        evidence_read_failed = True
    queued = _queue_review_at_head(
        repo_config,
        pr,
        pr["head"]["sha"],
        # Stamped as LABEL in either mode: the reviewer is told as fact that a label requested it.
        output={"review_trigger": ReviewTrigger.LABEL.value},
        evidence=evidence,
        delivery_id=delivery_id,
    )
    if queued.run is None:
        logger.info("stamphog_pr_event_stale_payload_locked", repo=repo_config.repository, pr_number=pr["number"])
        return
    if queued.created:
        logger.info(
            "stamphog_pr_event_queued",
            repo=repo_config.repository,
            pr_number=pr["number"],
            action="labeled",
            review_run_id=str(queued.run.id),
            evidence_rerun=EVIDENCE_RERUN_OUTPUT_KEY in (queued.run.output or {}),
        )
        return
    logger.info(
        "stamphog_pr_event_label_request_covered",
        repo=repo_config.repository,
        pr_number=pr["number"],
        existing_status=queued.run.status,
    )
    notice = _label_request_notice(repo_config, queued.run, evidence_read_failed=evidence_read_failed)
    _reject_label_request(repo_config, pr, notice)


def request_manual_review(
    team_id: int,
    user_id: int | None,
    repository: str,
    pr_number: int,
    *,
    allow_broadcast: BroadcastRequestAsk | None = None,
) -> QueuedReview:
    """Queue a review of one PR because a PostHog user asked for it, and return the run that covers it.

    The request stands in for the trigger label, so it bypasses the repo's review mode and nothing
    else. Every other webhook gate still applies: open state, the draft, bot-author and
    author-association pre-filters, and the PR author's own write access. No refusal here touches
    GitHub, and a queued run enters the workflow through its dismiss-first step like every other run.

    Runs synchronously in the API request, so the caller learns right away why a request was
    refused. Raises ``ReviewRequestRefusedError`` with a message written for the requester.

    ``allow_broadcast`` also asks for people to review when stamphog does not approve. The repository must have
    broadcasting turned on.
    """
    repo_config = reviewable_repo_config(team_id, repository)
    if repo_config is None:
        raise ReviewRequestRefusedError(
            ReviewRequestRefusal.NOT_FOUND,
            f"Auto-approval is not connected and enabled for {repository} in this project. "
            "Connect the repository in the auto-approval settings and turn on reviews first.",
        )
    channel = broadcast_channel(repo_config, using=router.db_for_write(StamphogRepoConfig))
    if allow_broadcast is not None and channel is None:
        raise ReviewRequestRefusedError(
            ReviewRequestRefusal.BROADCAST_OFF,
            "Broadcasting isn't turned on for this repository. A manager can turn it on for the whole project "
            "with a Slack channel in the auto-approval project settings. A repository with broadcast_enabled "
            "set to false stays out.",
        )
    repo = repo_config.repository
    try:
        pr = StamphogGitHubClient(repo_config.installation_id).get_pr(repo, pr_number)
    except StamphogGitHubError as e:
        if e.status_code == 404:
            raise ReviewRequestRefusedError(
                ReviewRequestRefusal.NOT_FOUND, f"Pull request #{pr_number} was not found in {repo}."
            )
        raise _github_unavailable(repo, pr_number) from e
    except _GITHUB_ERRORS as e:
        raise _github_unavailable(repo, pr_number) from e
    if (pr.get("state") or "") != "open":
        raise ReviewRequestRefusedError(
            ReviewRequestRefusal.NOT_REVIEWABLE,
            f"Pull request #{pr_number} is closed, so auto-approval will not review it.",
        )
    skip_reason = _review_skip_reason(pr)
    if skip_reason is not None:
        raise ReviewRequestRefusedError(ReviewRequestRefusal.NOT_REVIEWABLE, _MANUAL_SKIP_MESSAGES[skip_reason])
    try:
        author_below_write = _author_lacks_write_permission(repo_config, repo, pr)
    except (StamphogGitHubError, *_GITHUB_ERRORS) as e:
        raise _github_unavailable(repo, pr_number) from e
    if author_below_write:
        raise ReviewRequestRefusedError(
            ReviewRequestRefusal.NOT_REVIEWABLE,
            f"The author of pull request #{pr_number} does not have write access to {repo}, "
            "so auto-approval will not review it.",
        )

    try:
        evidence = _evidence_after_refusal(repo_config, pr)
    except (StamphogGitHubError, GitHubEgressBudgetExhausted, *_GITHUB_ERRORS):
        logger.warning("stamphog_manual_review_evidence_failed", repository=repo, pr_number=pr_number, exc_info=True)
        evidence = None
    queued = _queue_review_at_head(
        repo_config,
        pr,
        pr["head"]["sha"],
        output={"manual_review": {"acting_user_id": user_id}, "review_trigger": ReviewTrigger.MANUAL.value},
        evidence=evidence,
        # A delivered engine WAIT can wait on something that never wakes it, such as a reviewer bot's 👀 that ages
        # out. The Broadcast request opens only on a verdict, so this ask reviews such a head again, at most
        # _BROADCAST_REVISITS_PER_HEAD times. A gate denial already opens the request.
        revisit_engine_wait=allow_broadcast is not None,
        # The review on GitHub tells the author to ask again once the `Migration risk` check passes.
        revisit_migration_gate=True,
        allow_broadcast=allow_broadcast,
    )
    if queued.run is None:
        raise ReviewRequestRefusedError(
            ReviewRequestRefusal.NOT_REVIEWABLE,
            f"Pull request #{pr_number} changed while the request was checked. Request the review again.",
        )
    logger.info(
        "stamphog_manual_review_requested",
        repository=repo,
        pr_number=pr_number,
        review_run_id=str(queued.run.id),
        created=queued.created,
        evidence_rerun=queued.created and EVIDENCE_RERUN_OUTPUT_KEY in (queued.run.output or {}),
        broadcast_request_id=str(queued.allow_broadcast.request.id) if queued.allow_broadcast is not None else None,
        team_id=team_id,
    )
    if queued.allow_broadcast is None:
        return QueuedReview(run=queued.run, created=queued.created)
    return QueuedReview(
        run=queued.run,
        created=queued.created,
        broadcast_request=queued.allow_broadcast.request,
        broadcast_request_created=queued.allow_broadcast.created,
        broadcast_request_channel_name=channel.channel_name if channel is not None else "",
    )


def _waits_on_external_review(run: ReviewRun) -> bool:
    # Only an engine WAIT can change when another reviewer finishes. A GATED WAIT waits on a check.
    # A silent run withheld its WAIT, and only a reported attestation check wakes it.
    if run.is_silent:
        return False
    return run.status == ReviewRunStatus.COMPLETED and run.verdict == ReviewVerdict.WAIT


def _stranded(run: ReviewRun, wake: str) -> bool:
    """Whether ``wake`` queued ``run`` and its workflow start failed, which leaves the run QUEUED."""
    return run.status == ReviewRunStatus.QUEUED and bool((run.output or {}).get(wake))


@frozen
class _CurrentPr:
    """The PR as GitHub reports it now, and why a review of it is refused, if it is."""

    pr: dict[str, Any]
    refusal: str | None


def _check_current_pr(
    repo_config: StamphogRepoConfig, pr_number: int, head_sha: str, *, admitted_bot: bool = False
) -> _CurrentPr:
    """Fetch the PR and run the webhook gates that do not depend on the delivery: open, ``head_sha``
    still the head, the payload pre-filters, and the author's write access. The review mode is the
    caller's own decision.

    ``admitted_bot`` says the repo policy admitted this PR's bot author. Such an author passes the
    bot pre-filter, and a bot has no write access to check."""
    repo = repo_config.repository
    pr = StamphogGitHubClient(repo_config.installation_id).get_pr(repo, pr_number)
    if (pr.get("state") or "") != "open":
        return _CurrentPr(pr=pr, refusal="not_open")
    if ((pr.get("head") or {}).get("sha") or "") != head_sha:
        return _CurrentPr(pr=pr, refusal="head_moved")
    skip_reason = _review_skip_reason(pr)
    if skip_reason is not None and not (admitted_bot and skip_reason == "bot_author"):
        return _CurrentPr(pr=pr, refusal=skip_reason)
    if not admitted_bot and _author_lacks_write_permission(repo_config, repo, pr):
        return _CurrentPr(pr=pr, refusal="author_below_write")
    return _CurrentPr(pr=pr, refusal=None)


def _rereview_waiting_run(
    repo_config: StamphogRepoConfig,
    pr_number: int,
    head_sha: str,
    *,
    wake: str,
    waiting: Callable[[ReviewRun], bool],
) -> None:
    """Queue a new review when this PR's latest run is a WAIT at ``head_sha`` that is still the PR head.

    ``waiting`` says which WAIT the caller's event can change. ``wake`` is the output key that records
    on the new run which event queued it.
    """
    team_id = repo_config.team_id
    latest = _latest_run(repo_config, pr_number)
    if latest is None or latest.head_sha != head_sha:
        return
    previous_output = latest.output or {}
    # A run that an earlier call queued and whose workflow start failed stays QUEUED. Queueing again
    # restarts its workflow, so a retry or a later call recovers it.
    stranded = _stranded(latest, wake)
    if not (waiting(latest) or stranded):
        return
    # Inbox runs carry the self-driving carve-out, which only the inbox trigger paths may grant.
    if previous_output.get("inbox_review"):
        return
    silent = is_silent_output(previous_output)
    # A manager may have turned the switch off since this run started, and the silent trigger checks it too.
    started_by_clean_review = follow_up_origin(previous_output) == ReviewTrigger.REVIEWHOG_CLEAN
    if started_by_clean_review and not repo_config.review_on_clean_external_review:
        return
    # The head is unchanged, so the admission the waiting run was created with still holds. The new
    # run's engine reads the policy again, so a bot the policy no longer names is refused there.
    admitted = bool(previous_output.get("bot_admission"))
    current = _check_current_pr(repo_config, pr_number, head_sha, admitted_bot=admitted)
    if current.refusal is not None:
        return
    pr = current.pr
    # A silent run and a follow-up were created without the review mode gate, so their re-runs skip that gate too.
    bypasses_mode = (
        bool(previous_output.get("manual_review")) or admitted or silent or FOLLOW_UP_OUTPUT_KEY in previous_output
    )
    if repo_config.review_mode == ReviewMode.LABEL and not bypasses_mode and not _pr_has_trigger_label(repo_config, pr):
        return
    output: dict[str, Any] = {wake: True}
    for key in ("manual_review", "review_trigger", "bot_admission", FOLLOW_UP_OUTPUT_KEY):
        if key in previous_output:
            output[key] = previous_output[key]
    queued = _queue_review_at_head(repo_config, pr, head_sha, output=output, revisit_wait=True)
    logger.info(
        "stamphog_rereview_waiting_run",
        wake=wake,
        repository=repo_config.repository,
        pr_number=pr_number,
        review_run_id=str(queued.run.id) if queued.run is not None else None,
        created=queued.created,
        team_id=team_id,
    )


@shared_task(bind=True, ignore_result=True, max_retries=_REREVIEW_MAX_RETRIES)
def rereview_after_external_review(self: Task, repository: str, pr_number: int, head_sha: str) -> None:
    """Re-run a review that ended in WAIT, because an automated reviewer finished with ``head_sha``.

    The caller knows only the repository, so the configs are read across teams. Each config acts on
    its own runs, and every check runs again here, so a stray call never starts a review that the
    webhook path would refuse. A GitHub or Temporal error retries with backoff, because no webhook
    redelivery stands behind this call. A retry is safe: every step checks the state again.
    """
    repo_configs = (
        StamphogRepoConfig.objects.unscoped()
        .using(router.db_for_write(StamphogRepoConfig))
        .filter(provider="github", repository__iexact=repository, enabled=True, connected_by_user_id__isnull=False)
        .exclude(installation_id="")
    )
    try:
        for repo_config in repo_configs:
            _rereview_waiting_run(
                repo_config,
                pr_number,
                head_sha,
                wake="rereview_after_external_review",
                waiting=_waits_on_external_review,
            )
    except GitHubRateLimitError as e:
        logger.warning("stamphog_rereview_rate_limited", repository=repository, pr_number=pr_number)
        raise self.retry(exc=e, countdown=max(e.retry_after or 0, 60))
    except Exception as e:
        logger.exception("stamphog_rereview_failed", repository=repository, pr_number=pr_number, error=str(e))
        raise self.retry(exc=e, countdown=_REREVIEW_RETRY_BASE_SECONDS * 2**self.request.retries)


def request_rereview_after_external_review(*, repository: str, pr_number: int, head_sha: str) -> None:
    """Tell stamphog that an automated review of ``head_sha`` finished, without waiting.

    Called by review_hog when a review turn ends, completed or failed. Stamphog decides whether
    anything happens: it re-reviews only a PR whose latest verdict is a WAIT at that head, while the
    head is still current. Any other call is a no-op, so a caller may call it for every turn.
    """
    rereview_after_external_review.delay(repository=repository, pr_number=pr_number, head_sha=head_sha)


_ATTESTATION_WAKE = "attestation_check_wake"
# A check that keeps reporting on one head starts at most this many reviews there.
_ATTESTATION_WAKES_PER_HEAD = 3


def pending_attestation_checks(run: ReviewRun) -> list[AttestationCheck]:
    """The checks ``run`` recorded as pending, when they are the only reason for its WAIT.

    A gate denial is saved as a GATED WAIT too, so the engine's own verdict decides. A PR that another
    gate also refused stays refused when the check reports.
    """
    gate_result = run.gate_result or {}
    if run.status != ReviewRunStatus.GATED or gate_result.get("final_verdict") != "WAIT":
        return []
    entries = ((gate_result.get("classification") or {}).get("attestations") or {}).get("pending")
    if not isinstance(entries, list):
        return []
    checks = [attestation_check(entry) for entry in entries]
    return [check for check in checks if check is not None]


def waits_on_attestations(run: ReviewRun) -> bool:
    """Whether a check that reports may still queue a new review of ``run``'s head."""
    output = run.output or {}
    # Inbox runs carry the self-driving carve-out, which only the inbox trigger paths may grant.
    if not pending_attestation_checks(run) or output.get("inbox_review"):
        return False
    wakes = (
        ReviewRun.objects.for_team(run.team_id)
        .using(router.db_for_write(ReviewRun))
        .filter(pull_request_id=run.pull_request_id, head_sha=run.head_sha, **{f"output__{_ATTESTATION_WAKE}": True})
        .count()
    )
    return wakes < _ATTESTATION_WAKES_PER_HEAD


def rereview_once_attestations_reported(run: ReviewRun) -> bool:
    """Queue a new review when every check ``run`` waits on has reported. False means poll again.

    The poll is background work, so it reads the checks on the sheddable lane, and a shed or
    rate-limited read means poll again. Any other GitHub or Temporal error propagates, so the calling
    activity retries.
    """
    pull_request = run.pull_request
    repo_config = pull_request.repo_config
    pending = pending_attestation_checks(run)
    latest = _latest_run(repo_config, pull_request.pr_number)
    if not pending or not repo_config.enabled or latest is None:
        return True
    # A retry after a failed workflow start finds the run this poll queued, still QUEUED. The call
    # below starts it again, so that run does not end the poll.
    stranded = latest.head_sha == run.head_sha and _stranded(latest, _ATTESTATION_WAKE)
    if latest.id != run.id and not stranded:
        return True
    client = StamphogGitHubClient(repo_config.installation_id)
    seen = seen_on_head(
        run.team_id, repo_config_id=repo_config.id, pr_number=pull_request.pr_number, head_sha=run.head_sha
    )
    if not all_reported(
        client, repo_config.repository, run.head_sha, pending, pr_number=pull_request.pr_number, seen=seen
    ):
        return False
    _rereview_waiting_run(
        repo_config, pull_request.pr_number, run.head_sha, wake=_ATTESTATION_WAKE, waiting=waits_on_attestations
    )
    return True


_ROUTING_MAX_RETRIES = 4
_ROUTING_RETRY_BASE_SECONDS = 30
# Another task holds the routing claim. It finishes within seconds, so the retry comes soon.
ROUTING_BUSY_RETRY_SECONDS = 60
ROUTING_ATTESTATION_POLL_SECONDS = 2 * 60
_ROUTING_ATTESTATION_MAX_POLLS = ROUTING_SAFETY_NET_SECONDS // ROUTING_ATTESTATION_POLL_SECONDS


def _stamphog_will_review(repo_config: StamphogRepoConfig, pr: dict[str, Any], *, count_silent: bool) -> bool:
    """Whether the review path is expected to give a verdict on this head.

    Payload facts, the same ones the review path checks before its GitHub calls, and for a bot
    author the repo policy that admits it. A review that these facts admit but a later gate refuses
    (author write permission, for example) gives no verdict, and the safety net routes the head
    instead. ``count_silent`` counts the silent review that the clean-review switch can start.
    """
    if not repo_config.enabled:
        return False
    skip_reason = _review_skip_reason(pr)
    if skip_reason == "bot_author":
        return admitted_bot_author(repo_config, pr) is not None
    if skip_reason is not None:
        return False
    if count_silent and repo_config.review_on_clean_external_review:
        # ReviewHog either starts a silent review of this head or tells routing that it will not.
        return True
    return repo_config.review_mode != ReviewMode.LABEL or _pr_has_trigger_label(repo_config, pr)


def _schedule_routing_safety_net(repo_config: StamphogRepoConfig, pr_number: int) -> None:
    route_reviewers_safety_net.apply_async(
        kwargs={"team_id": repo_config.team_id, "repo_config_id": str(repo_config.id), "pr_number": pr_number},
        countdown=ROUTING_SAFETY_NET_SECONDS,
    )


def _schedule_routing_attestation_poll(
    repo_config: StamphogRepoConfig, pr_number: int, head_sha: str, poll: int
) -> None:
    if poll > _ROUTING_ATTESTATION_MAX_POLLS:
        return
    route_reviewers_after_attestation.apply_async(
        kwargs={
            "team_id": repo_config.team_id,
            "repo_config_id": str(repo_config.id),
            "pr_number": pr_number,
            "head_sha": head_sha,
            "poll": poll,
        },
        countdown=ROUTING_ATTESTATION_POLL_SECONDS,
    )


def _live_runs_of_head(repo_config: StamphogRepoConfig, pr_number: int, head_sha: str) -> QuerySet[ReviewRun]:
    """The runs of this head that no newer delivery superseded. Writer-pinned, because routing decides on them."""
    return (
        ReviewRun.objects.for_team(repo_config.team_id)
        .using(router.db_for_write(ReviewRun))
        .filter(pull_request__repo_config=repo_config, pull_request__pr_number=pr_number, head_sha=head_sha)
        .exclude(status=ReviewRunStatus.SUPERSEDED)
    )


def _finished_review(repo_config: StamphogRepoConfig, pr_number: int, head_sha: str) -> FinishedReview | None:
    """Stamphog's latest finished review of this head, or None while it has none.

    A queued or running review counts as none, so the head waits for it.
    """
    run = _live_runs_of_head(repo_config, pr_number, head_sha).order_by("-created_at").first()
    if run is None or run.status not in TERMINAL_STATUSES:
        return None
    return FinishedReview(
        outcome=verdict_outcome(ReviewRunStatus(run.status), ReviewVerdict(run.verdict)), silent=run.is_silent
    )


def _has_review_of_head(repo_config: StamphogRepoConfig, pr_number: int, head_sha: str) -> bool:
    return _live_runs_of_head(repo_config, pr_number, head_sha).exists()


def _approval_stands_over_head(repo_config: StamphogRepoConfig, pr_number: int, head_sha: str) -> bool:
    """Whether a stamphog approval that is still active on GitHub covers this head, as posted or retained.

    A maintainer who dismisses the approval on GitHub updates nothing in the product DB, so the stored run
    alone would keep reporting an approval that the pull request no longer has. Writer-pinned, because
    routing decides on it.
    """
    approving_runs = (
        ReviewRun.objects.for_team(repo_config.team_id)
        .using(router.db_for_write(ReviewRun))
        .filter(
            pull_request__repo_config=repo_config,
            pull_request__pr_number=pr_number,
            verdict=ReviewVerdict.APPROVED,
            posted_review_id__isnull=False,
            approval_dismissed_at__isnull=True,
        )
    )
    covering_ids = set(
        approving_runs.filter(Q(head_sha=head_sha) | Q(output__retained_head_shas__contains=[head_sha])).values_list(
            "posted_review_id", flat=True
        )
    )
    if not covering_ids:
        return False
    client = StamphogGitHubClient(repo_config.installation_id)
    active_ids = {review.get("id") for review in client.list_own_active_approvals(repo_config.repository, pr_number)}
    return not covering_ids.isdisjoint(active_ids)


_ROUTING_REVIEW_PATH = ReviewPath(
    will_review=_stamphog_will_review,
    schedule_safety_net=_schedule_routing_safety_net,
    schedule_attestation_poll=_schedule_routing_attestation_poll,
    finished_review=_finished_review,
    has_review=_has_review_of_head,
    approval_stands=_approval_stands_over_head,
)


def _run_routing_step(task: Task, step: Callable[[], None], **log_fields: Any) -> None:
    """Run one routing step. GitHub and DB errors retry with backoff, a rate limit after its reset.

    A step that finds another task's routing claim retries soon, so its own work is not lost.
    """
    try:
        step()
    except RoutingBusy as e:
        logger.info("stamphog_reviewer_routing_busy", **log_fields)
        raise task.retry(exc=e, countdown=ROUTING_BUSY_RETRY_SECONDS)
    except GitHubRateLimitError as e:
        logger.warning("stamphog_reviewer_routing_rate_limited", **log_fields)
        raise task.retry(exc=e, countdown=max(e.retry_after or 0, 60))
    except Exception as e:
        logger.exception("stamphog_reviewer_routing_failed", error=str(e), **log_fields)
        raise task.retry(exc=e, countdown=_ROUTING_RETRY_BASE_SECONDS * 2**task.request.retries)


def _route_reviewers(payload: dict[str, Any], task_id: str) -> None:
    action = payload.get("action", "")
    head_changed = action == "synchronize" or _is_base_retarget(payload)
    if action not in ROUTING_ACTIONS and not head_changed:
        return
    installation_id = str((payload.get("installation") or {}).get("id", ""))
    repo = (payload.get("repository") or {}).get("full_name", "")
    pr_number = (payload.get("pull_request") or {}).get("number")
    if not installation_id or not repo or not pr_number:
        return
    repo_config = _resolve_repo_config(installation_id, repo)
    if repo_config is None:
        return
    if head_changed:
        route_after_head_change(repo_config, pr_number=pr_number, task_id=task_id, review_path=_ROUTING_REVIEW_PATH)
        return
    route_on_pull_request_event(
        repo_config, action=action, pr_number=pr_number, task_id=task_id, review_path=_ROUTING_REVIEW_PATH
    )


@shared_task(bind=True, ignore_result=True, max_retries=_ROUTING_MAX_RETRIES)
def route_pull_request_reviewers(self: Task, payload: dict[str, Any], delivery_id: str) -> None:
    """Request reviews from the owners of the changed code when a PR opens or becomes ready.

    In FALLBACK mode a head that stamphog will review waits for the verdict instead. A push or a base
    retarget decides an attested ALWAYS pull request again. GitHub and DB errors retry with backoff. The
    stored routing record makes a retry or a redelivery for the same head request nobody twice.
    """
    _run_routing_step(self, lambda: _route_reviewers(payload, self.request.id or ""), delivery_id=delivery_id)


@shared_task(bind=True, ignore_result=True, max_retries=_ROUTING_MAX_RETRIES)
def route_reviewers_after_verdict(
    self: Task, team_id: int, repo_config_id: str, pr_number: int, head_sha: str, outcome: str, silent: bool = False
) -> None:
    """Route a FALLBACK pull request once stamphog's review of ``head_sha`` ended.

    An approval requests only the pinned owners that no earlier routing requested. A WAIT keeps the head
    waiting for the safety net. Any other outcome routes in full, once per pull request. A verdict
    for a head that is no longer the PR head does nothing. On an attested ALWAYS pull request, an
    outcome other than an approval routes the head in full when the pull request has no reviewer left.
    """
    _run_routing_step(
        self,
        lambda: route_after_verdict(
            team_id=team_id,
            repo_config_id=repo_config_id,
            pr_number=pr_number,
            head_sha=head_sha,
            outcome=outcome,
            silent=silent,
            task_id=self.request.id or "",
            review_path=_ROUTING_REVIEW_PATH,
        ),
        pr_number=pr_number,
    )


@shared_task(bind=True, ignore_result=True, max_retries=_ROUTING_MAX_RETRIES)
def route_reviewers_safety_net(self: Task, team_id: int, repo_config_id: str, pr_number: int) -> None:
    """Route a pull request in full on its current head, unless it was already routed.

    In FALLBACK mode, a full routing on any head, or a pinned-only routing after an approval of the
    current head, means nothing is left to do. In ALWAYS mode, only a head that still waits for its
    attestation checks routes.
    """
    _run_routing_step(
        self,
        lambda: route_on_safety_net(
            team_id=team_id,
            repo_config_id=repo_config_id,
            pr_number=pr_number,
            task_id=self.request.id or "",
            review_path=_ROUTING_REVIEW_PATH,
        ),
        pr_number=pr_number,
    )


@shared_task(bind=True, ignore_result=True, max_retries=_ROUTING_MAX_RETRIES)
def route_reviewers_after_attestation(
    self: Task, team_id: int, repo_config_id: str, pr_number: int, head_sha: str, poll: int
) -> None:
    """Poll the attestation checks that an ALWAYS head waits for, and decide the head once they all reported.

    A verified proof of every changed file requests only the pinned owners while the pull request keeps a reviewer.
    Anything else routes in full. ``poll`` counts the polls of the head, so the chain stops at the safety net.
    """
    _run_routing_step(
        self,
        lambda: route_after_attestation_poll(
            team_id=team_id,
            repo_config_id=repo_config_id,
            pr_number=pr_number,
            head_sha=head_sha,
            poll=poll,
            task_id=self.request.id or "",
            review_path=_ROUTING_REVIEW_PATH,
        ),
        pr_number=pr_number,
    )


def _route_after_external_review(team_id: int, repository: str, pr_number: int, head_sha: str, task_id: str) -> None:
    # A disabled repo has no config here. Its heads never wait for a silent review, so nothing is lost.
    repo_config = reviewable_repo_config(resolve_effective_team_id(team_id), repository)
    if repo_config is None:
        return
    route_after_external_review(
        repo_config, pr_number=pr_number, head_sha=head_sha, task_id=task_id, review_path=_ROUTING_REVIEW_PATH
    )


@shared_task(bind=True, ignore_result=True, max_retries=_ROUTING_MAX_RETRIES)
def route_reviewers_after_external_review(
    self: Task, team_id: int, repository: str, pr_number: int, head_sha: str
) -> None:
    """Route a FALLBACK pull request in full when ReviewHog will not start a silent review of ``head_sha``.

    Only a head that waits for that silent review routes, and only while no stamphog review of it exists.
    """
    _run_routing_step(
        self,
        lambda: _route_after_external_review(team_id, repository, pr_number, head_sha, self.request.id or ""),
        pr_number=pr_number,
    )


def queue_routing_after_verdict(
    repo_config: StamphogRepoConfig,
    *,
    pr_number: int,
    head_sha: str,
    status: ReviewRunStatus,
    verdict: ReviewVerdict,
    silent: bool,
) -> None:
    """Queue routing for a finished review. Never raises, because the outcome is already saved."""
    try:
        if not routes_after_review(repo_config, pr_number):
            return
        route_reviewers_after_verdict.delay(
            team_id=repo_config.team_id,
            repo_config_id=str(repo_config.id),
            pr_number=pr_number,
            head_sha=head_sha,
            outcome=verdict_outcome(status, verdict),
            silent=silent,
        )
    except Exception:
        logger.exception("stamphog_reviewer_routing_queue_failed", pr_number=pr_number)


@shared_task(bind=True, ignore_result=True, max_retries=_ROUTING_MAX_RETRIES)
def route_reviewers_after_approval_retracted(self: Task, team_id: int, repo_config_id: str, pr_number: int) -> None:
    """Route a FALLBACK pull request in full when a retraction left it with neither an approval nor its owners.

    Only a pull request whose routing requested just the pinned owners of an approved head routes, or an attested
    ALWAYS one without a reviewer left, and only while no review of the live head exists or comes for the trigger
    label.
    """
    _run_routing_step(
        self,
        lambda: route_after_approval_retracted(
            team_id=team_id,
            repo_config_id=repo_config_id,
            pr_number=pr_number,
            task_id=self.request.id or "",
            review_path=_ROUTING_REVIEW_PATH,
        ),
        pr_number=pr_number,
    )


def queue_routing_after_approval_retracted(repo_config: StamphogRepoConfig, *, pr_number: int) -> None:
    """Queue routing after a skip path retracted an approval. Never raises, because the dismissal is done."""
    try:
        if not routes_after_review(repo_config, pr_number):
            return
        route_reviewers_after_approval_retracted.delay(
            team_id=repo_config.team_id, repo_config_id=str(repo_config.id), pr_number=pr_number
        )
    except Exception:
        logger.exception("stamphog_reviewer_routing_queue_failed", pr_number=pr_number)


def queue_routing_after_external_review(*, team_id: int, repository: str, pr_number: int, head_sha: str) -> None:
    """Tell routing that ReviewHog will not start a silent review of ``head_sha``, without waiting.

    For review_hog, when its review of a head that opened or was marked ready is not clean, failed,
    or never started. Stamphog decides whether anything happens: only a FALLBACK repo with the
    ``review_on_clean_external_review`` switch on, whose routing record waits on this head while no
    stamphog review of it exists, routes in full now. Any other call is a no-op. Never raises.
    ``team_id`` may be an environment.
    """
    try:
        route_reviewers_after_external_review.delay(
            team_id=team_id, repository=repository, pr_number=pr_number, head_sha=head_sha
        )
    except Exception:
        logger.exception("stamphog_reviewer_routing_queue_failed", pr_number=pr_number)


@frozen
class _SilentReviewResult:
    # For the log.
    outcome: str
    # No silent review starts and no run covers the head, so a FALLBACK head that waits for one gets no verdict.
    no_review: bool = False


def _queue_silent_review_at_head(repo_config: StamphogRepoConfig, pr_number: int, head_sha: str) -> _SilentReviewResult:
    """Queue a silent review of ``head_sha``, or say why not.

    Every webhook gate but the review mode runs again here, against the PR as GitHub reports it
    now. A refusal writes nothing to GitHub: no review starts, so no approval is left or removed.
    """
    if not repo_config.review_on_clean_external_review:
        # No head waits for a silent review while the switch is off.
        return _SilentReviewResult(outcome="switch_off")
    current = _check_current_pr(repo_config, pr_number, head_sha)
    if current.refusal is not None:
        return _SilentReviewResult(outcome=current.refusal, no_review=True)
    queued = _queue_review_at_head(
        repo_config, current.pr, head_sha, output={"review_trigger": ReviewTrigger.REVIEWHOG_CLEAN.value}
    )
    if queued.run is None:
        # A newer webhook snapshot of the PR committed first. It can be an edit that starts no review, so this
        # counts as no review. Routing checks the live head and the runs of the head again before it acts.
        return _SilentReviewResult(outcome="stale_snapshot", no_review=True)
    return _SilentReviewResult(outcome="queued" if queued.created else "already_covered")


@shared_task(bind=True, ignore_result=True, max_retries=_REREVIEW_MAX_RETRIES)
def silent_review_after_clean_external_review(
    self: Task, team_id: int, repository: str, pr_number: int, head_sha: str
) -> None:
    """Start a silent review of ``head_sha`` because an external reviewer found nothing on it.

    The repo config is read from the writer, because it gates run creation. A GitHub or Temporal
    error retries with backoff, because no webhook redelivery stands behind this call. A retry is
    safe: every check runs again, and the head dedupe collapses repeats into one run.
    """
    try:
        repo_config = reviewable_repo_config(resolve_effective_team_id(team_id), repository)
        if repo_config is None:
            logger.info(
                "stamphog_silent_review_skipped", repository=repository, pr_number=pr_number, outcome="no_config"
            )
            return
        result = _queue_silent_review_at_head(repo_config, pr_number, head_sha)
    except GitHubRateLimitError as e:
        logger.warning("stamphog_silent_review_rate_limited", repository=repository, pr_number=pr_number)
        raise self.retry(exc=e, countdown=max(e.retry_after or 0, 60))
    except Exception as e:
        logger.exception("stamphog_silent_review_failed", repository=repository, pr_number=pr_number, error=str(e))
        raise self.retry(exc=e, countdown=_REREVIEW_RETRY_BASE_SECONDS * 2**self.request.retries)
    if result.no_review:
        # A separate task, because routing keeps its own claim and retries apart from this review.
        queue_routing_after_external_review(
            team_id=team_id, repository=repository, pr_number=pr_number, head_sha=head_sha
        )
    logger.info(
        "stamphog_silent_review_requested",
        repository=repository,
        pr_number=pr_number,
        head_sha=head_sha,
        outcome=result.outcome,
        team_id=team_id,
    )


def queue_silent_review(*, team_id: int, repository: str, pr_number: int, head_sha: str) -> None:
    """Queue a silent stamphog review of ``head_sha``, without waiting for it.

    For review_hog, when a Standard review of a PR that opened or was marked ready finished clean.
    Stamphog decides whether anything happens: the repo's ``review_on_clean_external_review`` switch
    must be on, and every webhook gate except the review mode must pass for the PR as it is now,
    with ``head_sha`` still its head. A head that already has a review is left alone. The review posts
    an approval as usual and keeps every other verdict off the PR. ``team_id`` may be an environment.
    """
    silent_review_after_clean_external_review.delay(
        team_id=team_id, repository=repository, pr_number=pr_number, head_sha=head_sha
    )
