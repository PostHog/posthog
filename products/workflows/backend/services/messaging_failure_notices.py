from dataclasses import fields
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import urlsplit

from django.db import transaction
from django.utils import timezone

import posthoganalytics

from posthog.dataclasses import frozen
from posthog.email import EmailMessage, is_email_available
from posthog.models import OrganizationMembership, Team, User
from posthog.user_permissions import UserPermissions

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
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

MESSAGING_FAILURE_NOTICES_FLAG = "messaging-failure-notices"
REMINDER_INTERVAL = timedelta(days=7)
DIGEST_CUTOFF = time(15, 0)
MUTE_SETTING = "messaging_failures_disabled"

_BELL_TYPES = {
    MessagingFailureKind.WORKFLOW_FAILING: NotificationType.MESSAGING_WORKFLOW_FAILING,
    MessagingFailureKind.BROADCAST_FAILED: NotificationType.MESSAGING_BROADCAST_FAILED,
    MessagingFailureKind.TRANSACTIONAL_REJECTIONS: NotificationType.MESSAGING_TRANSACTIONAL_REJECTED,
}
_HOG_FLOW_KINDS = frozenset({MessagingFailureKind.WORKFLOW_FAILING, MessagingFailureKind.BROADCAST_FAILED})


@frozen
class NoticeText:
    title: str
    summary: str


_TITLES = {
    MessagingFailureKind.WORKFLOW_FAILING: "Workflow '{name}' is failing",
    MessagingFailureKind.BROADCAST_FAILED: "Broadcast '{name}' failed",
    MessagingFailureKind.TRANSACTIONAL_REJECTIONS: "Emails from '{name}' are being rejected",
}
_COUNTS = {
    MessagingFailureKind.WORKFLOW_FAILING: "{failed} of {total} runs failed in the last {hours} hours.",
    MessagingFailureKind.BROADCAST_FAILED: "{failed} of {total} recipients were not sent.",
    MessagingFailureKind.TRANSACTIONAL_REJECTIONS: "{failed} of {total} send requests were rejected in the last {hours} hours.",
}


def notice_text(
    *, kind: MessagingFailureKind, resource_name: str, failed: int | None, total: int | None, window_hours: int
) -> NoticeText:
    counted = failed is not None and total is not None
    return NoticeText(
        title=_TITLES[kind].format(name=resource_name or "Untitled"),
        summary=_COUNTS[kind].format(failed=failed, total=total, hours=window_hours) if counted else "",
    )


def notices_enabled(team: Team) -> bool:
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
            send_feature_flag_events=False,
        )
    )


def is_muted(user: User, team_id: int) -> bool:
    return bool((user.notification_settings.get(MUTE_SETTING) or {}).get(str(team_id), False))


def digest_date_for(moment: datetime) -> date:
    utc = moment.astimezone(UTC)
    return utc.date() if utc.time() < DIGEST_CUTOFF else utc.date() + timedelta(days=1)


def report_failure(failure: MessagingFailure) -> ReportOutcome:
    team = Team.objects.select_related("organization").get(id=failure.team_id)
    if not notices_enabled(team):
        return _skipped(NoticeSkipReason.FLAG_OFF)
    episode = _claim_notice(failure, timezone.now())
    if episode is None:
        return _skipped(NoticeSkipReason.DEDUPED)
    recipients = _failure_recipients(team, failure)
    if not recipients:
        return _skipped(NoticeSkipReason.NO_RECIPIENTS)
    bell_recipient_ids = _ring_bell(team, failure, episode, recipients)
    email_recipients = [user for user in recipients if not is_muted(user, team.id)]
    for user in email_recipients:
        _queue_digest_entry(user, failure, episode)
    return ReportOutcome(
        notified=True,
        reason=None,
        bell_recipient_ids=bell_recipient_ids,
        email_recipient_ids=tuple(user.id for user in email_recipients),
    )


def report_recovered(team_id: int, kind: MessagingFailureKind, resource_id: str) -> None:
    MessagingNoticeEpisode.objects.for_team(team_id).filter(
        kind=kind, resource_id=resource_id, closed_at__isnull=True
    ).update(closed_at=timezone.now())


def send_sender_notice(notice: SenderNotice) -> ReportOutcome:
    team = Team.objects.select_related("organization").get(id=notice.team_id)
    if not notices_enabled(team):
        return _skipped(NoticeSkipReason.FLAG_OFF)
    MessagingNotice.objects.for_team(team.id).create(
        team_id=team.id, kind=notice.kind, resource_id=notice.workflow_id or ""
    )
    bell_recipient_ids = _ring_sender_bell(team, notice.bell, notice.campaign_key) if notice.bell else ()
    recipients = _sender_notice_recipients(team, notice.workflow_id)
    if recipients and is_email_available(with_absolute_urls=True):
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
    return ReportOutcome(
        notified=bool(recipients or bell_recipient_ids),
        reason=None if recipients or bell_recipient_ids else NoticeSkipReason.NO_RECIPIENTS,
        bell_recipient_ids=bell_recipient_ids,
        email_recipient_ids=tuple(user.id for user in recipients),
    )


def _skipped(reason: NoticeSkipReason) -> ReportOutcome:
    return ReportOutcome(notified=False, reason=reason, bell_recipient_ids=(), email_recipient_ids=())


def _claim_notice(failure: MessagingFailure, now: datetime) -> MessagingNoticeEpisode | None:
    episodes = MessagingNoticeEpisode.objects.for_team(failure.team_id)
    with transaction.atomic():
        opened, _ = episodes.get_or_create(
            team_id=failure.team_id, kind=failure.kind, resource_id=failure.resource_id, closed_at=None
        )
        episode = episodes.select_for_update().get(pk=opened.pk)
        due = (
            episode.last_notified_at is None
            or episode.signature != failure.signature
            or episode.last_notified_at <= now - REMINDER_INTERVAL
        )
        if not due:
            return None
        episode.signature = failure.signature
        episode.notices_sent += 1
        episode.last_notified_at = now
        episode.save(update_fields=["signature", "notices_sent", "last_notified_at"])
        MessagingNotice.objects.for_team(failure.team_id).create(
            team_id=failure.team_id, episode=episode, kind=failure.kind, resource_id=failure.resource_id
        )
        return episode


def _failure_recipients(team: Team, failure: MessagingFailure) -> list[User]:
    with_access = team.all_users_with_access().filter(is_active=True)
    admins = with_access.filter(
        organization_membership__organization_id=team.organization_id,
        organization_membership__level__gte=OrganizationMembership.Level.ADMIN,
    )
    recipients = {user.id: user for user in admins}
    creator = with_access.filter(id=failure.creator_user_id).first() if failure.creator_user_id else None
    resource_id = failure.resource_id if failure.kind in _HOG_FLOW_KINDS else None
    if creator and _can_view(creator, team, resource_id, failure.creator_user_id):
        recipients[creator.id] = creator
    return list(recipients.values())


def _can_view(user: User, team: Team, resource_id: str | None, creator_id: int | None) -> bool:
    resource = Resource(type=ResourceType.HOG_FLOW, id=resource_id, project_id=team.id, created_by_id=creator_id)
    return authorization.check(resource=resource, action=Action.VIEW, subject=Subject(user_id=user.pk))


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
            body=" ".join(part for part in (text.summary, _error_line(failure.top_error)) if part),
            target_type=TargetType.TEAM,
            target_id=str(team.id),
            resolver=_Recipients([user.id for user in recipients]),
            resource_type="hog_flow" if failure.kind in _HOG_FLOW_KINDS else None,
            resource_id=failure.resource_id,
            source_url=_path(failure.fix_url),
            idempotency_key=f"messaging_failure:{episode.id}:{episode.notices_sent}",
        )
    )
    return tuple(event.resolved_user_ids) if event else ()


def _ring_sender_bell(team: Team, bell: SenderNoticeBell, campaign_key: str) -> tuple[int, ...]:
    event = create_notification(
        NotificationData(
            team_id=team.id,
            notification_type=NotificationType.EMAIL_REPUTATION,
            title=bell.title,
            body=bell.body,
            target_type=TargetType.TEAM,
            target_id=str(team.id),
            source_url=bell.source_url,
            idempotency_key=campaign_key,
            delivery_policy=DeliveryPolicy.MANDATORY,
        )
    )
    return tuple(event.resolved_user_ids) if event else ()


def _sender_notice_recipients(team: Team, workflow_id: str | None) -> list[User]:
    recipients = {user.id: user for user in _project_admins(team)}
    creator_id = (
        HogFlow.objects.filter(team_id=team.id, id=workflow_id).values_list("created_by_id", flat=True).first()
        if workflow_id
        else None
    )
    creator = team.all_users_with_access().filter(id=creator_id, is_active=True).first() if creator_id else None
    if creator and _can_view(creator, team, workflow_id, creator_id):
        recipients[creator.id] = creator
    return list(recipients.values())


def _project_admins(team: Team) -> list[User]:
    memberships = OrganizationMembership.objects.select_related("user", "organization").filter(
        organization_id=team.organization_id, user__is_active=True
    )
    admins = []
    for membership in memberships:
        level = (
            UserPermissions(membership.user)
            .team(team)
            .effective_membership_level_for_parent_membership(membership.organization, membership)
        )
        if level is not None and level >= OrganizationMembership.Level.ADMIN:
            admins.append(membership.user)
    return admins


def _queue_digest_entry(user: User, failure: MessagingFailure, episode: MessagingNoticeEpisode) -> None:
    with transaction.atomic():
        digest = _open_digest(user, timezone.now())
        MessagingFailureDigestEntry.objects.for_team(failure.team_id).get_or_create(
            team_id=failure.team_id,
            digest=digest,
            episode=episode,
            notice_number=episode.notices_sent,
            defaults={
                "kind": failure.kind,
                "resource_name": failure.resource_name[:400],
                "failed": failure.failed,
                "total": failure.total,
                "window_hours": failure.window_hours,
                "top_error": failure.top_error,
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


def _error_line(top_error: str | None) -> str:
    return f"Error: {top_error}" if top_error else ""


def _path(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.path}?{parts.query}" if parts.query else parts.path
