"""Weak (outbound-only) PostHog user -> Slack member resolution per project integration.

PostHog has two distinct tiers of PostHog <-> Slack identity resolution:

1. **Strong resolution** (`slack_user_oauth.py`, backed by `UserIntegration(kind="slack")`):
   Proven via Slack OpenID Connect (`openid.connect.userInfo`). Safe for inbound Slack -> PostHog
   authentication, authorization, and running actions on behalf of a user.

2. **Weak resolution** (this module, backed by `SlackWeakMemberLink`):
   Maps a PostHog `User` to a Slack member ID within a single project `Integration`, preferring an
   OIDC-linked account first and falling back to a best-effort `SlackIntegration.get_member_by_email`
   lookup (which rejects guests, bots, deactivated users, and accounts from other workspaces).
   Nothing fuzzy is ever matched, and unmatched users are cached with an empty `slack_member_id`.

When to use weak resolution:
- Outbound notifications, direct messages, and @-mentions where the caller has ALREADY verified
  that the PostHog user is authorized to read the resource in `team` and wants a best-effort
  destination in a Slack workspace the project admin connected.

When NEVER to use weak resolution:
- Inbound authentication or authorization (resolving a Slack actor to a PostHog user).
- Granting access to data or executing actions on a user's behalf.
- Cross-tenant or cross-integration lookups (rows are strictly scoped per `(team, integration, user)`).

This module deliberately provides no reverse lookup (`slack_member_id -> User`).
"""

from __future__ import annotations

import time
import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Literal

from django.utils import timezone

from slack_sdk.errors import SlackApiError

from posthog.dataclasses import frozen
from posthog.event_usage import groups
from posthog.integrations import IntegrationManager, IntegrationRecord
from posthog.models import Team, User
from posthog.models.integration import SlackIntegration
from posthog.ph_client import ph_scoped_capture

from products.slack_app.backend.facade.types import WeakSlackMemberCounts
from products.slack_app.backend.models import SlackWeakMemberLink
from products.slack_app.backend.services.slack_user_oauth import linked_slack_user_id, linked_slack_user_ids_by_user

logger = logging.getLogger(__name__)

SLACK_WEAK_MEMBER_SYNC_EGRESS_SOURCE = "slack_app_weak_member_sync"
SLACK_WEAK_MEMBER_SYNC_BATCH_SIZE = 50
# Stay below Slack's Tier 3 users.lookupByEmail rate (~50/min per workspace) without competing with
# interactive lookup callers.
SLACK_WEAK_MEMBER_SYNC_PACE_SECONDS = 1.2
_DEFAULT_RATE_LIMIT_WAIT_SECONDS = 60
_MAX_RATE_LIMIT_WAIT_SECONDS = 3600
_NEGATIVE_CACHE_TTL = timedelta(days=7)

WeakSlackMemberSyncTrigger = Literal["connect", "weekly", "manual"]
WeakSlackMemberSyncStatus = Literal["completed", "more", "rate_limited", "unchanged", "skipped", "error"]


@frozen
class WeakSlackMemberPick:
    slack_member_id: str
    source: str


@frozen
class WeakSlackMemberSyncBatchResult:
    status: WeakSlackMemberSyncStatus
    candidates: int
    matched: int
    processed: int
    next_after_user_id: int | None = None
    retry_after_seconds: int | None = None
    is_first_sync: bool = False


@frozen
class _SyncCounts:
    candidates: int
    matched: int


def pick_weak_slack_member(
    *,
    linked_member_id: str | None,
    email_member_id: str | None,
) -> WeakSlackMemberPick:
    """Pick a Slack member ID for one PostHog user: linked Slack account wins, then email match."""
    linked = (linked_member_id or "").strip()
    if linked:
        return WeakSlackMemberPick(slack_member_id=linked, source=SlackWeakMemberLink.Source.LINKED)
    matched = (email_member_id or "").strip()
    return WeakSlackMemberPick(slack_member_id=matched, source=SlackWeakMemberLink.Source.EMAIL)


def _slack_rate_limit_wait(error: SlackApiError) -> int | None:
    response = getattr(error, "response", None)
    if response is None:
        return None
    if getattr(response, "status_code", None) != 429 and response.get("error") != "ratelimited":
        return None
    headers = getattr(response, "headers", None) or {}
    raw = str(headers.get("Retry-After") or headers.get("retry-after") or "").strip()
    seconds = int(raw) if raw.isdigit() else _DEFAULT_RATE_LIMIT_WAIT_SECONDS
    return max(1, min(seconds, _MAX_RATE_LIMIT_WAIT_SECONDS))


def _sync_counts(team: Team, integration_id: int) -> _SyncCounts:
    candidates = team.all_users_with_access().filter(is_active=True).count()
    matched = (
        SlackWeakMemberLink.objects.for_team(team.id)
        .filter(integration_id=integration_id)
        .exclude(slack_member_id="")
        .count()
    )
    return _SyncCounts(candidates=candidates, matched=matched)


def project_weak_slack_members_changed(team: Team, integration_id: int) -> bool:
    """Whether the project's active member set differs from the weak link rows stored for this integration."""
    active_user_ids = set(team.all_users_with_access().filter(is_active=True).values_list("id", flat=True))
    stored_user_ids = set(
        SlackWeakMemberLink.objects.for_team(team.id)
        .filter(integration_id=integration_id)
        .values_list("user_id", flat=True)
    )
    return active_user_ids != stored_user_ids


def sync_weak_slack_member_links(
    team_id: int,
    integration_id: int,
    trigger: WeakSlackMemberSyncTrigger,
    *,
    after_user_id: int | None = None,
    batch_size: int = SLACK_WEAK_MEMBER_SYNC_BATCH_SIZE,
    pace_seconds: float = SLACK_WEAK_MEMBER_SYNC_PACE_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
    is_first_sync: bool | None = None,
    resumed: bool = False,
) -> WeakSlackMemberSyncBatchResult:
    """Sync one cursor-paginated batch of active project members into `SlackWeakMemberLink`.

    For weekly sweeps, skips completely when the project's active member set already matches the
    stored rows. When it differs, removes departed users and only looks up new or previously
    unmatched users. Stops immediately on Slack 429 and returns the cursor + `Retry-After` wait
    so the calling workflow can sleep durably and resume cleanly.
    """
    team = Team.objects.select_related("organization").filter(id=team_id).first()
    if team is None:
        return WeakSlackMemberSyncBatchResult(status="skipped", candidates=0, matched=0, processed=0)

    integration = IntegrationManager.slack.any.get_many(team_id, [integration_id]).get(integration_id)
    if integration is None:
        return WeakSlackMemberSyncBatchResult(status="skipped", candidates=0, matched=0, processed=0)

    existing_qs = SlackWeakMemberLink.objects.for_team(team_id).filter(integration_id=integration_id)
    first_sync = is_first_sync if is_first_sync is not None else (after_user_id is None and not existing_qs.exists())

    active_qs = team.all_users_with_access().filter(is_active=True).order_by("id")
    if after_user_id is None and not resumed:
        active_ids = set(active_qs.values_list("id", flat=True))
        stored_ids = set(existing_qs.values_list("user_id", flat=True))
        if trigger == "weekly" and active_ids == stored_ids:
            counts = _sync_counts(team, integration_id)
            return WeakSlackMemberSyncBatchResult(
                status="unchanged",
                candidates=counts.candidates,
                matched=counts.matched,
                processed=0,
                is_first_sync=False,
            )
        departed_ids = stored_ids - active_ids
        if departed_ids:
            existing_qs.filter(user_id__in=departed_ids).delete()

    target_qs = active_qs
    if trigger == "weekly":
        already_matched_ids = set(existing_qs.exclude(slack_member_id="").values_list("user_id", flat=True))
        if already_matched_ids:
            target_qs = target_qs.exclude(id__in=already_matched_ids)
    if after_user_id is not None:
        target_qs = target_qs.filter(id__gt=after_user_id)

    fetched = list(target_qs[: batch_size + 1])
    has_more = len(fetched) > batch_size
    batch = fetched[:batch_size]

    workspace_id = integration.integration_id or ""
    linked_by_user = (
        linked_slack_user_ids_by_user(user_ids=[user.id for user in batch], slack_team_id=workspace_id)
        if workspace_id and batch
        else {}
    )
    slack = SlackIntegration(integration, source=SLACK_WEAK_MEMBER_SYNC_EGRESS_SOURCE)

    processed = 0
    api_calls = 0
    last_completed_user_id = after_user_id
    for user in batch:
        linked_id = linked_by_user.get(user.id)
        email_id: str | None = None
        if not linked_id and user.email:
            if api_calls > 0 and pace_seconds > 0:
                sleep_fn(pace_seconds)
            api_calls += 1
            try:
                member = slack.get_member_by_email(user.email.strip())
            except SlackApiError as error:
                wait = _slack_rate_limit_wait(error)
                counts = _sync_counts(team, integration_id)
                if wait is not None:
                    return WeakSlackMemberSyncBatchResult(
                        status="rate_limited",
                        candidates=counts.candidates,
                        matched=counts.matched,
                        processed=processed,
                        next_after_user_id=last_completed_user_id,
                        retry_after_seconds=wait,
                        is_first_sync=first_sync,
                    )
                error_code = error.response.get("error") if error.response else None
                logger.warning(
                    "slack_weak_member_sync_api_error",
                    extra={"team_id": team_id, "integration_id": integration_id, "error": error_code},
                )
                return WeakSlackMemberSyncBatchResult(
                    status="error",
                    candidates=counts.candidates,
                    matched=counts.matched,
                    processed=processed,
                    is_first_sync=first_sync,
                )
            email_id = str(member["id"]) if member and member.get("id") else None

        pick = pick_weak_slack_member(linked_member_id=linked_id, email_member_id=email_id)
        SlackWeakMemberLink.objects.for_team(team_id).update_or_create(
            integration_id=integration_id,
            user_id=user.id,
            defaults={
                "team_id": team_id,
                "slack_member_id": pick.slack_member_id,
                "source": pick.source,
                "checked_at": timezone.now(),
            },
        )
        last_completed_user_id = user.id
        processed += 1

    if has_more and batch:
        return WeakSlackMemberSyncBatchResult(
            status="more",
            candidates=0,
            matched=0,
            processed=processed,
            next_after_user_id=batch[-1].id,
            is_first_sync=first_sync,
        )

    counts = _sync_counts(team, integration_id)
    return WeakSlackMemberSyncBatchResult(
        status="completed",
        candidates=counts.candidates,
        matched=counts.matched,
        processed=processed,
        is_first_sync=first_sync,
    )


def resolve_weak_slack_member_id(integration: IntegrationRecord, user: User) -> str | None:
    """Resolve one PostHog user to a Slack member ID for outbound delivery (weak resolution).

    Reads the cached `SlackWeakMemberLink` row for `(integration, user)` and, on a cache miss,
    checks OIDC-linked `UserIntegration` first and then runs one `get_member_by_email` lookup and
    persists the outcome. Errors are logged and not cached.

    Outbound-only: callers must verify that `user` is authorized to read the resource before
    delivering any message. Never use this for inbound authentication or permission checks.
    """
    if not user.is_active:
        return None
    workspace_id = integration.integration_id or ""
    existing = (
        SlackWeakMemberLink.objects.for_team(integration.team_id)
        .filter(integration_id=integration.id, user_id=user.id)
        .only("slack_member_id", "source", "checked_at")
        .first()
    )
    linked_id = linked_slack_user_id(user=user, slack_team_id=workspace_id) if workspace_id else None
    if linked_id:
        if (
            existing is None
            or existing.slack_member_id != linked_id
            or existing.source != SlackWeakMemberLink.Source.LINKED
        ):
            SlackWeakMemberLink.objects.for_team(integration.team_id).update_or_create(
                integration_id=integration.id,
                user_id=user.id,
                defaults={
                    "team_id": integration.team_id,
                    "slack_member_id": linked_id,
                    "source": SlackWeakMemberLink.Source.LINKED,
                    "checked_at": timezone.now(),
                },
            )
        return linked_id

    now = timezone.now()
    if existing is not None:
        if existing.source == SlackWeakMemberLink.Source.LINKED:
            # The OIDC link that produced this row is gone; fall through to re-resolve by email.
            pass
        elif existing.slack_member_id:
            return existing.slack_member_id
        elif existing.checked_at >= now - _NEGATIVE_CACHE_TTL:
            return None

    email_id: str | None = None
    if user.email:
        try:
            member = SlackIntegration(integration, source=SLACK_WEAK_MEMBER_SYNC_EGRESS_SOURCE).get_member_by_email(
                user.email.strip()
            )
        except Exception:
            if existing is not None and existing.source == SlackWeakMemberLink.Source.LINKED:
                SlackWeakMemberLink.objects.for_team(integration.team_id).filter(
                    integration_id=integration.id, user_id=user.id, source=SlackWeakMemberLink.Source.LINKED
                ).delete()
            logger.warning(
                "slack_weak_member_on_demand_lookup_failed",
                extra={"team_id": integration.team_id, "integration_id": integration.id},
                exc_info=True,
            )
            return None
        email_id = str(member["id"]) if member and member.get("id") else None

    pick = pick_weak_slack_member(linked_member_id=None, email_member_id=email_id)
    SlackWeakMemberLink.objects.for_team(integration.team_id).update_or_create(
        integration_id=integration.id,
        user_id=user.id,
        defaults={
            "team_id": integration.team_id,
            "slack_member_id": pick.slack_member_id,
            "source": pick.source,
            "checked_at": now,
        },
    )
    return pick.slack_member_id or None


def weak_slack_member_link_status(*, team_id: int, integration_id: int, user_id: int) -> bool | None:
    """Whether `user_id` matched a Slack member on `integration_id`, or `None` if not yet checked."""
    link = (
        SlackWeakMemberLink.objects.for_team(team_id)
        .filter(integration_id=integration_id, user_id=user_id)
        .only("slack_member_id")
        .first()
    )
    if link is None:
        return None
    return bool(link.slack_member_id)


def weak_slack_member_counts(team: Team, integration_id: int) -> WeakSlackMemberCounts | None:
    """Matched and active candidate counts once a weak-resolution sync has run, else `None`."""
    links = SlackWeakMemberLink.objects.for_team(team.id).filter(integration_id=integration_id)
    if not links.exists():
        return None
    active_users = team.all_users_with_access().filter(is_active=True)
    return WeakSlackMemberCounts(
        matched=links.filter(user_id__in=active_users).exclude(slack_member_id="").count(),
        candidates=active_users.count(),
    )


def capture_weak_slack_member_sync_finished(
    team_id: int,
    *,
    integration_id: int,
    trigger: WeakSlackMemberSyncTrigger,
    status: WeakSlackMemberSyncStatus,
    candidates: int,
    matched: int,
) -> None:
    """Emit `slack_weak_member_sync_finished` with counts only (never emails or member IDs)."""
    team = Team.objects.select_related("organization").filter(id=team_id).first()
    if team is None:
        return
    try:
        with ph_scoped_capture() as capture:
            capture(
                distinct_id=str(team.uuid),
                event="slack_weak_member_sync_finished",
                properties={
                    "team_id": team_id,
                    "integration_id": integration_id,
                    "trigger": trigger,
                    "status": status,
                    "candidates": candidates,
                    "matched": matched,
                },
                groups=groups(team.organization, team),
            )
    except Exception:
        logger.exception("Failed to capture slack_weak_member_sync_finished for team %s", team_id)
