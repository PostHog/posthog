from collections.abc import Collection
from dataclasses import fields, replace
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import urlsplit
from uuid import UUID

from django.db import transaction
from django.utils import timezone

import posthoganalytics

from posthog.dataclasses import frozen
from posthog.email import EmailMessage, is_email_available
from posthog.models import OrganizationDomain, OrganizationMembership, Team, User
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.ph_client import feature_enabled_or_false
from posthog.utils import get_instance_region

from products.access_control.backend.facade import api as access_control
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.notifications.backend.facade.api import (
    DeliveryPolicy,
    NotificationData,
    NotificationType,
    RecipientsResolver,
    TargetType,
    create_notification,
)
from products.workflows.backend.facade.contracts import MessagingFailure, ReportOutcome, SenderNotice, SenderNoticeBell
from products.workflows.backend.facade.enums import MessagingFailureKind, NoticeSkipReason
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.messaging_notices import (
    MessagingFailureDigest,
    MessagingFailureDigestEntry,
    MessagingNotice,
    MessagingNoticeEpisode,
)
from products.workflows.backend.services.workflow_viewers import users_who_can_view_workflow, workflows_user_can_view

MESSAGING_FAILURE_NOTICES_FLAG = "messaging-failure-notices"
MESSAGING_FAILURE_SWEEP_FLAG = "messaging-failure-sweep"
REMINDER_INTERVAL = timedelta(days=7)
DIGEST_CUTOFF = time(15, 0)

_BELL_TYPES = {
    MessagingFailureKind.WORKFLOW_FAILING: NotificationType.MESSAGING_WORKFLOW_FAILING,
}
# Keeps every title inside the bell's 255-character column.
_NAME_LIMIT = 200
# Recoveries that keep closing the episode leave the notice to the next check.
_CLAIM_ATTEMPTS = 3


@frozen
class NoticeText:
    title: str
    summary: str


_TITLES = {
    MessagingFailureKind.WORKFLOW_FAILING: "Workflow '{name}' is failing",
}
_COUNTS = {
    MessagingFailureKind.WORKFLOW_FAILING: "{failed} of {total} runs failed in the last {hours} hours.",
}


def notice_text(
    *, kind: MessagingFailureKind, resource_name: str, failed: int | None, total: int | None, window_hours: int
) -> NoticeText:
    counted = failed is not None and total is not None
    return NoticeText(
        title=_TITLES[kind].format(name=_shorten(resource_name or "Untitled")),
        summary=_COUNTS[kind].format(failed=failed, total=total, hours=window_hours) if counted else "",
    )


def _shorten(name: str) -> str:
    # Counts code points like Postgres does; `Truncator.chars` skips combining marks.
    return name if len(name) <= _NAME_LIMIT else f"{name[: _NAME_LIMIT - 1]}…"


def sweep_enabled() -> bool:
    """The kill switch for the hourly sweep and the digest sender, which read every team's rows before any team's flag.

    Read from the flags the worker holds, so the check never waits on a request, and a flag the worker has not loaded
    counts as off.
    """
    return feature_enabled_or_false(
        MESSAGING_FAILURE_SWEEP_FLAG,
        "internal_messaging_failure_sweep",
        person_properties={"region": get_instance_region()},
        only_evaluate_locally=True,
        send_feature_flag_events=False,
    )


def notices_enabled(team: Team, *, only_evaluate_locally: bool = False) -> bool:
    organization_id = str(team.organization_id)
    return bool(
        posthoganalytics.feature_enabled(
            MESSAGING_FAILURE_NOTICES_FLAG,
            str(team.uuid),
            groups={"organization": organization_id, "project": str(team.uuid)},
            group_properties={
                "organization": {"id": organization_id},
                "project": {"id": team.id, "uuid": str(team.uuid)},
            },
            only_evaluate_locally=only_evaluate_locally,
            send_feature_flag_events=False,
        )
    )


def is_muted(user: User, environment: Team) -> bool:
    # The settings list the organization's projects, so the mute keys on the project the environment belongs to.
    return bool(
        user.notification_settings.get("messaging_failures_disabled", {}).get(str(environment.project_id), False)
    )


def still_wanted(user: User, teams: Collection[Team], workflow_ids: Collection[str]) -> dict[tuple[int, str], str]:
    """Maps each (entry team id, workflow id) pair whose failure still passes the report's checks for `user` at send
    time to the name of the project the workflow lives in."""
    live = {
        team.id: team
        for team in teams
        if not (team.organization.is_pending_deletion or team.organization.is_active is False)
    }
    if not live or not workflow_ids:
        return {}
    # Entries live on the team `resolve_effective_team_id` gives, but the report checked the workflow's own environment.
    environments = [
        environment
        for environment in [
            *live.values(),
            *Team.objects.filter(parent_team_id__in=live).select_related("organization", "project"),
        ]
        if not is_muted(user, environment)
    ]
    wanted: dict[tuple[int, str], str] = {}
    with authorization.authorization_session():
        for environment in environments:
            workflows = [
                (str(workflow_id), created_by_id)
                for workflow_id, created_by_id in HogFlow.objects.filter(
                    team_id=environment.id, id__in=workflow_ids
                ).values_list("id", "created_by_id")
            ]
            if not workflows or not notices_enabled(environment):
                continue
            readable = workflows_user_can_view(environment, user, workflows)
            entry_team_id = environment.parent_team_id or environment.id
            wanted.update(((entry_team_id, workflow_id), environment.project.name) for workflow_id in readable)
    return wanted


def digest_date_for(moment: datetime) -> date:
    utc = moment.astimezone(UTC)
    return utc.date() if utc.time() < DIGEST_CUTOFF else utc.date() + timedelta(days=1)


def report_failure(failure: MessagingFailure) -> ReportOutcome:
    team = Team.objects.select_related("organization").get(id=failure.team_id)
    if not notices_enabled(team):
        return _skipped(NoticeSkipReason.FLAG_OFF)
    # One spelling per workflow, so episodes and access rules match the stored id.
    failure = replace(failure, resource_id=str(UUID(failure.resource_id)))
    scope_id = resolve_effective_team_id(team.id)
    recipients = _audience(team, failure.resource_id, failure.creator_user_id)
    if not recipients:
        return _skipped(NoticeSkipReason.NO_RECIPIENTS)
    # The claim commits with the bell and the digest entries, so a failed delivery leaves the notice due.
    with transaction.atomic():
        claim = _claim_notice(scope_id, failure, timezone.now(), recipients)
        if isinstance(claim, NoticeSkipReason):
            # A stale report must not keep the episode it opened.
            transaction.set_rollback(True)
            return _skipped(claim)
        episode, targets = claim
        # Digest rows are locked in user id order, so two reports that share recipients cannot deadlock.
        email_recipients = sorted((user for user in targets if not is_muted(user, team)), key=lambda user: user.id)
        bell_recipient_ids = _ring_bell(team, failure, episode, targets)
        if not bell_recipient_ids and not email_recipients:
            # Nothing went out, so the claim must not start the reminder interval or mark anyone reached.
            transaction.set_rollback(True)
            return _skipped(NoticeSkipReason.NO_RECIPIENTS)
        for user in email_recipients:
            _queue_digest_entry(scope_id, user, failure, episode)
        reached = set(bell_recipient_ids) | {user.id for user in email_recipients}
        episode.notified_user_ids = sorted(set(episode.notified_user_ids) | reached)
        episode.save(update_fields=["notified_user_ids"])
    return ReportOutcome(
        notified=True,
        reason=None,
        bell_recipient_ids=bell_recipient_ids,
        email_recipient_ids=tuple(user.id for user in email_recipients),
    )


def report_recovered(team_id: int, kind: MessagingFailureKind, resource_id: str) -> None:
    MessagingNoticeEpisode.objects.for_team(team_id).filter(
        kind=kind, resource_id=str(UUID(resource_id)), closed_at__isnull=True
    ).update(closed_at=timezone.now())


def send_sender_notice(notice: SenderNotice) -> ReportOutcome:
    team = Team.objects.select_related("organization").get(id=notice.team_id)
    if not notices_enabled(team):
        return _skipped(NoticeSkipReason.FLAG_OFF)
    if not notice.campaign_key.strip():
        raise ValueError("A sender notice needs a campaign key, which deduplicates its bell and email.")
    creator_id = (
        HogFlow.objects.filter(team_id=team.id, id=notice.workflow_id).values_list("created_by_id", flat=True).first()
        if notice.workflow_id
        else None
    )
    recipients = _audience(team, notice.workflow_id, creator_id)
    if not recipients:
        return _skipped(NoticeSkipReason.NO_RECIPIENTS)
    bell_recipient_ids = _ring_sender_bell(team, notice.bell, notice.campaign_key, recipients) if notice.bell else ()
    emailed = is_email_available(with_absolute_urls=True)
    if emailed:
        message = EmailMessage(
            campaign_key=notice.campaign_key,
            subject=notice.subject,
            template_name=notice.template_name,
            template_context={
                field.name: getattr(notice.template_context, field.name) for field in fields(notice.template_context)
            },
            track_clicks=True,
        )
        for user in recipients:
            message.add_user_recipient(user)
        message.send()
    email_recipient_ids = tuple(user.id for user in recipients) if emailed else ()
    delivered = bool(bell_recipient_ids or email_recipient_ids)
    if delivered:
        scope_id = resolve_effective_team_id(team.id)
        MessagingNotice.objects.for_team(scope_id, canonical=True).get_or_create(
            team_id=scope_id,
            campaign_key=notice.campaign_key,
            defaults={"kind": notice.kind, "resource_id": notice.workflow_id or ""},
        )
    return ReportOutcome(
        notified=delivered,
        reason=None if delivered else NoticeSkipReason.NO_RECIPIENTS,
        bell_recipient_ids=bell_recipient_ids,
        email_recipient_ids=email_recipient_ids,
    )


def _skipped(reason: NoticeSkipReason) -> ReportOutcome:
    return ReportOutcome(notified=False, reason=reason, bell_recipient_ids=(), email_recipient_ids=())


def _is_due(episode: MessagingNoticeEpisode, signature: str, now: datetime) -> bool:
    return (
        episode.last_notified_at is None
        or episode.signature != signature
        or episode.last_notified_at <= now - REMINDER_INTERVAL
    )


def _claim_notice(
    scope_id: int, failure: MessagingFailure, now: datetime, recipients: list[User]
) -> tuple[MessagingNoticeEpisode, list[User]] | NoticeSkipReason:
    episodes = MessagingNoticeEpisode.objects.for_team(scope_id, canonical=True)
    episode = None
    for _ in range(_CLAIM_ATTEMPTS):
        opened, _ = episodes.get_or_create(
            team_id=scope_id, kind=failure.kind, resource_id=failure.resource_id, closed_at=None
        )
        # A recovery can close the episode before the lock; then a new one opens.
        episode = episodes.select_for_update().filter(pk=opened.pk, closed_at=None).first()
        if episode is not None:
            break
    if episode is None:
        return NoticeSkipReason.CONTENDED
    # Checked under the lock, so a recovery that committed first is visible here.
    if (
        failure.observed_at is not None
        and episodes.filter(
            kind=failure.kind, resource_id=failure.resource_id, closed_at__gt=failure.observed_at
        ).exists()
    ):
        return NoticeSkipReason.STALE
    if not _is_due(episode, failure.signature, now):
        reached = set(episode.notified_user_ids)
        newly_eligible = [user for user in recipients if user.id not in reached]
        return (episode, newly_eligible) if newly_eligible else NoticeSkipReason.DEDUPED
    episode.signature = failure.signature
    episode.notices_sent += 1
    episode.last_notified_at = now
    episode.notified_user_ids = []
    episode.save(update_fields=["signature", "notices_sent", "last_notified_at", "notified_user_ids"])
    MessagingNotice.objects.for_team(scope_id, canonical=True).create(
        team_id=scope_id, episode=episode, kind=failure.kind, resource_id=episode.resource_id
    )
    return episode, recipients


def _audience(team: Team, workflow_id: str | None, creator_id: int | None) -> list[User]:
    """Project admins and the workflow's creator, kept only when the workflow detail route would let them in."""
    organization = team.organization
    if organization.is_pending_deletion or organization.is_active is False:
        return []
    with authorization.authorization_session():
        candidates = {user.id: user for user in _project_admins(team)}
        creator = User.objects.filter(id=creator_id, is_active=True).first() if creator_id else None
        if creator:
            candidates[creator.id] = creator
        if workflow_id:
            return users_who_can_view_workflow(team, workflow_id, creator_id, candidates.values())
        return [
            user
            for user in candidates.values()
            if not OrganizationDomain.objects.is_user_blocked_by_domain_enforcement(user, organization)
            and _can_view_workflows(Subject(user_id=user.pk), team)
        ]


def _can_view_workflows(subject: Subject, team: Team) -> bool:
    workflows = Resource(type=ResourceType.HOG_FLOW, project_id=team.id)
    return all(
        authorization.check(
            [
                CheckRequest(resource=resource, action=Action.VIEW, subject=subject)
                for resource in (Resource.project(team.id), workflows)
            ]
        )
    )


def _project_admins(team: Team) -> list[User]:
    with_access = team.all_users_with_access().filter(is_active=True)
    possible_admin_ids = _possible_admin_ids(team)
    if possible_admin_ids is not None:
        with_access = with_access.filter(id__in=possible_admin_ids)
    users = list(with_access)
    project = Resource.project(team.id)
    # Editing a project takes an effective project level of admin or above.
    allowed = authorization.check(
        [CheckRequest(resource=project, action=Action.EDIT, subject=Subject(user_id=user.pk)) for user in users]
    )
    return [user for user, ok in zip(users, allowed) if ok]


def _possible_admin_ids(team: Team) -> set[int] | None:
    """Organization admins and the members a project admin rule names, or None when a default rule makes everyone admin."""
    project_ids = {str(team.id), str(resolve_effective_team_id(team.id))}
    rules = [
        rule
        for team_id in {int(project_id) for project_id in project_ids}
        for rule in access_control.access_rules(team_id=team_id, resources=["project"])
        if rule.applies and rule.access_level == "admin" and rule.resource_id in project_ids
    ]
    if any(rule.organization_member_id is None and rule.role_id is None for rule in rules):
        return None
    member_ids = {rule.organization_member_id for rule in rules if rule.organization_member_id is not None}
    named = set(
        OrganizationMembership.objects.filter(organization_id=team.organization_id, id__in=member_ids).values_list(
            "user_id", flat=True
        )
    )
    for rule in rules:
        if rule.role_id is not None:
            named.update(access_control.valid_role_member_user_ids(role_id=rule.role_id))
    organization_admins = set(
        OrganizationMembership.objects.filter(
            organization_id=team.organization_id, level__gte=OrganizationMembership.Level.ADMIN
        ).values_list("user_id", flat=True)
    )
    return organization_admins | named


class _Recipients(RecipientsResolver):
    def __init__(self, user_ids: list[int]) -> None:
        self.user_ids = user_ids

    def resolve(self, target_type: TargetType, target_id: str, team_id: int | None) -> list[int]:
        return list(self.user_ids)


def _ring_bell(
    team: Team, failure: MessagingFailure, episode: MessagingNoticeEpisode, recipients: list[User]
) -> tuple[int, ...]:
    text = notice_text(
        kind=failure.kind,
        resource_name=failure.resource_name,
        failed=failure.failed,
        total=failure.total,
        window_hours=failure.window_hours,
    )
    event = create_notification(
        NotificationData(
            team_id=team.id,
            notification_type=_BELL_TYPES[failure.kind],
            title=text.title,
            body=text.summary,
            target_type=TargetType.TEAM,
            target_id=str(team.id),
            resolver=_Recipients([user.id for user in recipients]),
            resource_type="hog_flow",
            resource_id=failure.resource_id,
            source_url=_path(failure.fix_url),
            # A later bell for a newly eligible person in the same notice needs its own key.
            idempotency_key=f"messaging_failure:{episode.id}:{episode.notices_sent}:{len(episode.notified_user_ids)}",
        )
    )
    return tuple(event.resolved_user_ids) if event else ()


def _ring_sender_bell(team: Team, bell: SenderNoticeBell, campaign_key: str, recipients: list[User]) -> tuple[int, ...]:
    event = create_notification(
        NotificationData(
            team_id=team.id,
            notification_type=NotificationType.EMAIL_REPUTATION,
            title=bell.title,
            body=bell.body,
            target_type=TargetType.TEAM,
            target_id=str(team.id),
            resolver=_Recipients([user.id for user in recipients]),
            source_url=bell.source_url,
            idempotency_key=campaign_key,
            delivery_policy=DeliveryPolicy.MANDATORY,
        )
    )
    return tuple(event.resolved_user_ids) if event else ()


def _queue_digest_entry(scope_id: int, user: User, failure: MessagingFailure, episode: MessagingNoticeEpisode) -> None:
    digest = _open_digest(user, timezone.now())
    MessagingFailureDigestEntry.objects.for_team(scope_id, canonical=True).get_or_create(
        team_id=scope_id,
        digest=digest,
        episode=episode,
        notice_number=episode.notices_sent,
        defaults={
            "kind": failure.kind,
            "resource_name": failure.resource_name[:400],
            "failed": failure.failed,
            "total": failure.total,
            "window_hours": failure.window_hours,
            "fix_url": failure.fix_url,
        },
    )


def _open_digest(user: User, now: datetime) -> MessagingFailureDigest:
    digest_date = digest_date_for(now)
    while True:
        created, _ = MessagingFailureDigest.objects.get_or_create(user=user, digest_date=digest_date)
        digest = MessagingFailureDigest.objects.select_for_update().get(pk=created.pk)
        if digest.sent_at is None:
            return digest
        digest_date += timedelta(days=1)


def _path(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.path}?{parts.query}" if parts.query else parts.path
