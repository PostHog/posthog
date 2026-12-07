from collections.abc import Collection
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import urlsplit
from uuid import UUID

from django.db import transaction
from django.utils import timezone

import posthoganalytics

from posthog.dataclasses import frozen
from posthog.models import OrganizationMembership, Team, User
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.ph_client import feature_enabled_or_false
from posthog.utils import get_instance_region

from products.access_control.backend.facade import api as access_control
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action
from products.notifications.backend.facade.api import (
    NotificationData,
    NotificationResourceType,
    NotificationType,
    RecipientsResolver,
    TargetType,
    create_notification,
)
from products.workflows.backend.facade.contracts import MessagingFailure, ReportOutcome
from products.workflows.backend.facade.enums import MessagingFailureKind, NoticeSkipReason
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.messaging_notices import MessagingFailureDigestEntry, MessagingNoticeEpisode
from products.workflows.backend.services.workflow_viewers import users_who_can_view_workflow, workflows_user_can_view

MESSAGING_FAILURE_NOTICES_FLAG = "messaging-failure-notices"
MESSAGING_FAILURE_SWEEP_FLAG = "messaging-failure-sweep"
REMINDER_INTERVAL = timedelta(days=7)
DIGEST_CUTOFF = time(15, 0)

_BELL_TYPES = {
    MessagingFailureKind.WORKFLOW_FAILING: NotificationType.MESSAGING_WORKFLOW_FAILING,
}
_NAME_LIMIT = 200


@frozen
class NoticeText:
    title: str
    summary: str


@frozen
class _ResolvedResource:
    resource_id: str
    resource_name: str
    creator_id: int | None
    workflow_id: str
    bell_resource_type: NotificationResourceType | None


_TITLES = {
    MessagingFailureKind.WORKFLOW_FAILING: "Workflow '{name}' is failing",
}
_COUNTS = {
    MessagingFailureKind.WORKFLOW_FAILING: "{failed} of {total} runs failed in the last {hours} hours.",
}


class _Recipients(RecipientsResolver):
    def __init__(self, user_ids: list[int]) -> None:
        self.user_ids = user_ids

    def resolve(self, target_type: TargetType, target_id: str, team_id: int | None) -> list[int]:
        return list(self.user_ids)


def _shorten(name: str) -> str:
    return name if len(name) <= _NAME_LIMIT else f"{name[: _NAME_LIMIT - 1]}…"


def _path(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.path}?{parts.query}" if parts.query else parts.path


def _skipped(reason: NoticeSkipReason) -> ReportOutcome:
    return ReportOutcome(notified=False, reason=reason, bell_recipient_ids=(), email_recipient_ids=())


def _normalize_resource_id(kind: MessagingFailureKind, resource_id: str) -> str:
    match kind:
        case MessagingFailureKind.WORKFLOW_FAILING:
            try:
                return str(UUID(resource_id))
            except ValueError:
                return resource_id


def _resolve_resource(team: Team, failure: MessagingFailure) -> _ResolvedResource | None:
    match failure.kind:
        case MessagingFailureKind.WORKFLOW_FAILING:
            try:
                workflow_id = str(UUID(failure.resource_id))
            except ValueError:
                return None
            row = HogFlow.objects.filter(team_id=team.id, id=workflow_id).values("name", "created_by_id").first()
            if row is None:
                return None
            return _ResolvedResource(
                resource_id=workflow_id,
                resource_name=row["name"] or "",
                creator_id=row["created_by_id"],
                workflow_id=workflow_id,
                bell_resource_type="hog_flow",
            )


def _is_due(episode: MessagingNoticeEpisode, signature: str, now: datetime) -> bool:
    return (
        episode.last_notified_at is None
        or episode.signature != signature
        or episode.last_notified_at <= now - REMINDER_INTERVAL
    )


def _recently_notified(
    scope_id: int, kind: MessagingFailureKind, resource_id: str, signature: str, now: datetime
) -> bool:
    episode = (
        MessagingNoticeEpisode.objects.for_team(scope_id, canonical=True)
        .filter(kind=kind, resource_id=resource_id, closed_at=None)
        .first()
    )
    return episode is not None and not _is_due(episode, signature, now)


def _claim_notice(
    scope_id: int, kind: MessagingFailureKind, resource_id: str, signature: str, now: datetime
) -> MessagingNoticeEpisode | None:
    episodes = MessagingNoticeEpisode.objects.for_team(scope_id, canonical=True)
    opened, _ = episodes.get_or_create(team_id=scope_id, kind=kind, resource_id=resource_id, closed_at=None)
    episode = episodes.select_for_update().filter(pk=opened.pk, closed_at=None).first()
    if episode is None or not _is_due(episode, signature, now):
        return None
    episode.signature = signature
    episode.notices_sent += 1
    episode.last_notified_at = now
    episode.save(update_fields=["signature", "notices_sent", "last_notified_at"])
    return episode


def _possible_admin_ids(team: Team) -> set[int] | None:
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


def _project_admins(team: Team) -> list[User]:
    with_access = team.all_users_with_access().filter(is_active=True)
    possible_admin_ids = _possible_admin_ids(team)
    if possible_admin_ids is not None:
        with_access = with_access.filter(id__in=possible_admin_ids)
    users = list(with_access)
    project = Resource.project(team.id)
    allowed = authorization.check(
        [CheckRequest(resource=project, action=Action.EDIT, subject=Subject(user_id=user.pk)) for user in users]
    )
    return [user for user, ok in zip(users, allowed) if ok]


def _audience(team: Team, workflow_id: str, creator_id: int | None) -> list[User]:
    organization = team.organization
    if organization.is_pending_deletion or organization.is_active is False:
        return []
    with authorization.authorization_session():
        candidates = {user.id: user for user in _project_admins(team)}
        creator = User.objects.filter(id=creator_id, is_active=True).first() if creator_id else None
        if creator:
            candidates[creator.id] = creator
        return users_who_can_view_workflow(team, workflow_id, creator_id, candidates.values())


def notice_text(
    *, kind: MessagingFailureKind, resource_name: str, failed: int | None, total: int | None, window_hours: int
) -> NoticeText:
    counted = failed is not None and total is not None
    return NoticeText(
        title=_TITLES[kind].format(name=_shorten(resource_name or "Untitled")),
        summary=_COUNTS[kind].format(failed=failed, total=total, hours=window_hours) if counted else "",
    )


def sweep_enabled() -> bool:
    return feature_enabled_or_false(
        MESSAGING_FAILURE_SWEEP_FLAG,
        "internal_messaging_failure_sweep",
        person_properties={"region": get_instance_region()},
        only_evaluate_locally=True,
        send_feature_flag_events=False,
    )


class FlagEvaluationUnavailable(Exception):
    pass


def notices_enabled(team: Team, *, only_evaluate_locally: bool = False, raise_when_unknown: bool = False) -> bool:
    if only_evaluate_locally and posthoganalytics.feature_flag_definitions() is None:
        if raise_when_unknown:
            raise FlagEvaluationUnavailable(f"Local flag definitions are not loaded for team {team.id}")
        return False
    organization_id = str(team.organization_id)
    enabled = posthoganalytics.feature_enabled(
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
    if enabled is None and raise_when_unknown:
        raise FlagEvaluationUnavailable(f"Could not evaluate {MESSAGING_FAILURE_NOTICES_FLAG} for team {team.id}")
    return bool(enabled)


def is_muted(user: User, team: Team) -> bool:
    disabled = user.notification_settings.get("messaging_failures_disabled", {})
    return bool(disabled.get(str(team.project_id), False) or disabled.get(str(team.id), False))


def still_wanted(user: User, entries: Collection[MessagingFailureDigestEntry]) -> dict[tuple[int, str], str]:
    source_team_ids = {entry.source_team_id for entry in entries}
    if not source_team_ids:
        return {}
    teams = Team.objects.select_related("organization", "project").in_bulk(source_team_ids)
    workflow_ids_by_team: dict[int, set[str]] = {}
    for entry in entries:
        workflow_ids_by_team.setdefault(entry.source_team_id, set()).add(entry.episode.resource_id)
    wanted: dict[tuple[int, str], str] = {}
    with authorization.authorization_session():
        for source_team_id, workflow_ids in workflow_ids_by_team.items():
            team = teams.get(source_team_id)
            if (
                team is None
                or team.organization.is_pending_deletion
                or team.organization.is_active is False
                or is_muted(user, team)
                or not notices_enabled(team, raise_when_unknown=True)
            ):
                continue
            workflows = [
                (str(workflow_id), created_by_id)
                for workflow_id, created_by_id in HogFlow.objects.filter(
                    team_id=team.id, id__in=workflow_ids
                ).values_list("id", "created_by_id")
            ]
            if not workflows:
                continue
            readable = workflows_user_can_view(team, user, workflows)
            wanted.update(((team.id, workflow_id), team.project.name) for workflow_id in readable)
    return wanted


def digest_date_for(moment: datetime) -> date:
    utc = moment.astimezone(UTC)
    return utc.date() if utc.time() < DIGEST_CUTOFF else utc.date() + timedelta(days=1)


def _ring_bell(
    team: Team,
    failure: MessagingFailure,
    resource: _ResolvedResource,
    episode: MessagingNoticeEpisode,
    recipients: list[User],
) -> tuple[int, ...]:
    text = notice_text(
        kind=failure.kind,
        resource_name=resource.resource_name,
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
            resource_type=resource.bell_resource_type,
            resource_id=resource.resource_id,
            source_url=_path(failure.fix_url),
            idempotency_key=f"messaging_failure:{episode.id}:{episode.notices_sent}",
        )
    )
    return tuple(event.resolved_user_ids) if event else ()


def report_failure(failure: MessagingFailure) -> ReportOutcome:
    team = Team.objects.select_related("organization").get(id=failure.team_id)
    if not notices_enabled(team):
        return _skipped(NoticeSkipReason.FLAG_OFF)
    resource = _resolve_resource(team, failure)
    if resource is None:
        return _skipped(NoticeSkipReason.NO_RECIPIENTS)
    scope_id = resolve_effective_team_id(team.id)
    now = timezone.now()
    if _recently_notified(scope_id, failure.kind, resource.resource_id, failure.signature, now):
        return _skipped(NoticeSkipReason.DEDUPED)
    recipients = _audience(team, resource.workflow_id, resource.creator_id)
    if not recipients:
        return _skipped(NoticeSkipReason.NO_RECIPIENTS)
    with transaction.atomic():
        episode = _claim_notice(scope_id, failure.kind, resource.resource_id, failure.signature, now)
        if episode is None:
            return _skipped(NoticeSkipReason.DEDUPED)
        email_recipients = [user for user in recipients if not is_muted(user, team)]
        bell_recipient_ids = _ring_bell(team, failure, resource, episode, recipients)
        if not bell_recipient_ids and not email_recipients:
            transaction.set_rollback(True)
            return _skipped(NoticeSkipReason.NO_RECIPIENTS)
        if email_recipients:
            digest_date = digest_date_for(now)
            MessagingFailureDigestEntry.objects.for_team(scope_id, canonical=True).bulk_create(
                [
                    MessagingFailureDigestEntry(
                        team_id=scope_id,
                        source_team_id=team.id,
                        user=user,
                        episode=episode,
                        notice_number=episode.notices_sent,
                        kind=failure.kind,
                        resource_name=resource.resource_name[:400],
                        failed=failure.failed,
                        total=failure.total,
                        window_hours=failure.window_hours,
                        fix_url=failure.fix_url,
                        digest_date=digest_date,
                    )
                    for user in email_recipients
                ],
                ignore_conflicts=True,
            )
    return ReportOutcome(
        notified=True,
        reason=None,
        bell_recipient_ids=bell_recipient_ids,
        email_recipient_ids=tuple(user.id for user in email_recipients),
    )


def report_recovered(team_id: int, kind: MessagingFailureKind, resource_id: str) -> None:
    MessagingNoticeEpisode.objects.for_team(team_id).filter(
        kind=kind,
        resource_id=_normalize_resource_id(kind, resource_id),
        closed_at__isnull=True,
    ).update(closed_at=timezone.now())
