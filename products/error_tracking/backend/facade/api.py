"""Facade API for error tracking.

This is the ONLY module other apps are allowed to import.
"""

from collections.abc import Callable
from datetime import datetime
from typing import Any
from uuid import UUID

from django.db.models import QuerySet

import posthoganalytics

from posthog.hogql.property_access_types import RestrictedProperty

from posthog.event_usage import AnalyticsProps, groups
from posthog.ingress.contracts import DeliveryOwnership
from posthog.integrations import IntegrationManager, IntegrationRecord
from posthog.models.user import User
from posthog.paging import Page, PageRequest
from posthog.queryset_paging import select_page

from products.access_control.backend.facade.api import valid_role_member_user_ids

from .. import logic, weekly_digest, weekly_digest_delivery
from ..indexed_embedding import DOCUMENT_EMBEDDINGS_BUFFER_SHARDED_TABLE, EMBEDDING_TABLES
from ..logic import (
    built_in_filters,
    external_references,
    github_external_references,
    linear_external_references,
    rules,
    sentry_migration,
    team_flags,
)
from ..logic.issue_summary_config import ISSUE_SUMMARY_FLAG
from ..logic.issue_tags import (
    enabled as issue_tag_enabled,
    gate as issue_tag_gate,
    reader as issue_tag_reader,
    rules as issue_tag_rules,
)
from ..logic.sentry_migration import (
    client as sentry_client,
    errors as sentry_migration_errors,
)
from ..logic.team_purge import delete_stack_frames_and_symbol_sets_for_team as _delete_frames_and_symbol_sets
from ..models import (
    ErrorTrackingIssue,
    ErrorTrackingIssueTagRule,
    ErrorTrackingSettings,
    override_error_tracking_issue_fingerprint as override_error_tracking_issue_fingerprint,
    resolve_fingerprints_for_issues,
    sync_issues_to_clickhouse as sync_issues_to_clickhouse,
)
from ..remote_config import build_error_tracking_config as build_error_tracking_config
from . import contracts
from .contracts import (
    CrashFreeSummary as CrashFreeSummary,
    DocumentEmbeddingTable as DocumentEmbeddingTable,
    ExceptionSummary as ExceptionSummary,
)

IssueNotFoundError = logic.ErrorTrackingIssueNotFoundError
ExternalReferenceValidationError = external_references.ErrorTrackingExternalReferenceValidationError
ReleaseHashInUseError = logic.ErrorTrackingReleaseHashInUseError
InvalidBytecodeError = rules.ErrorTrackingInvalidBytecodeError
SeverityRuleLimitError = rules.ErrorTrackingSeverityRuleLimitError
IssueTagRuleFiltersError = issue_tag_rules.IssueTagRuleFiltersError
IssueTagRuleQuestionError = issue_tag_rules.IssueTagRuleQuestionError
IssueTagRuleLimitError = issue_tag_rules.IssueTagRuleLimitError
DecisionModelRulesUnavailableError = issue_tag_rules.DecisionModelRulesUnavailableError
AIDataProcessingNotApprovedError = issue_tag_rules.AIDataProcessingNotApprovedError
MAX_ISSUE_TAG_RULE_QUESTION_LENGTH = issue_tag_rules.MAX_ISSUE_TAG_RULE_QUESTION_LENGTH
UNCHANGED = issue_tag_rules.UNCHANGED
IssueTagsDisabledError = issue_tag_gate.IssueTagsDisabledError
UnknownBuiltInFilterError = built_in_filters.UnknownBuiltInFilterError
SentryApiError = sentry_client.SentryApiError
SentryMigrationSelectionError = sentry_migration_errors.SentryMigrationSelectionError

SOURCE_MAPS_DOCS_URL = contracts.SOURCE_MAPS_DOCS_URL


def _to_issue_assignee(assignment) -> contracts.ErrorTrackingIssueAssignee | None:
    if assignment is None:
        return None

    assignee_id = assignment.user_id if assignment.user_id else str(assignment.role_id) if assignment.role_id else None
    assignee_type = "role" if assignment.role_id else "user"

    return contracts.ErrorTrackingIssueAssignee(id=assignee_id, type=assignee_type)


def _to_external_reference(reference, integration: IntegrationRecord) -> contracts.ErrorTrackingExternalReference:
    return contracts.ErrorTrackingExternalReference(
        id=reference.id,
        integration=contracts.ErrorTrackingExternalReferenceIntegration(
            id=integration.id,
            kind=integration.kind,
            display_name=integration.display_name,
        ),
        external_url=external_references.build_external_issue_url(reference, integration),
        external_id=external_references.external_issue_id(reference, integration),
        title=external_references.external_issue_title(reference),
    )


def _to_external_references(team_id: int, references) -> list[contracts.ErrorTrackingExternalReference]:
    references = list(references)
    if not references:
        return []
    integrations = external_references.get_reference_integrations(team_id, references)
    return [
        _to_external_reference(reference, integrations[reference.integration_id])
        for reference in references
        if reference.integration_id in integrations
    ]


def _to_fingerprint(fingerprint) -> contracts.ErrorTrackingFingerprint:
    return contracts.ErrorTrackingFingerprint(
        id=fingerprint.id,
        fingerprint=fingerprint.fingerprint,
        issue_id=fingerprint.issue_id,
        created_at=fingerprint.created_at,
    )


def _to_issue_cohort(issue) -> contracts.ErrorTrackingIssueCohort | None:
    for issue_cohort in issue.cohorts.all():
        cohort = issue_cohort.cohort
        if not cohort.deleted:
            return contracts.ErrorTrackingIssueCohort(id=issue_cohort.cohort_id, name=cohort.name)
    return None


def _to_issue_preview(issue) -> contracts.ErrorTrackingIssuePreview:
    return contracts.ErrorTrackingIssuePreview(
        id=issue.id,
        status=issue.status,
        severity=issue.severity,
        name=issue.name,
        description=issue.description,
        first_seen=getattr(issue, "first_seen", None),
        assignee=_to_issue_assignee(getattr(issue, "assignment", None)),
    )


def _to_issue_release(release) -> contracts.ErrorTrackingIssueRelease:
    return contracts.ErrorTrackingIssueRelease(
        id=release.id, version=release.version, project=release.project, created_at=release.created_at
    )


def _to_issue(
    issue,
    integrations: dict[int, IntegrationRecord] | None = None,
    tags: list[contracts.ErrorTrackingIssueTag] | None = None,
    releases: dict[UUID, Any] | None = None,
) -> contracts.ErrorTrackingIssue:
    references = list(issue.external_issues.all())
    if integrations is None:
        integrations = external_references.get_reference_integrations(issue.team_id, references) if references else {}
    if releases is None:
        releases = logic.get_releases_by_id(issue.team_id, [issue.latest_release_id] if issue.latest_release_id else [])
    latest_release = releases.get(issue.latest_release_id) if issue.latest_release_id else None
    return contracts.ErrorTrackingIssue(
        id=issue.id,
        status=issue.status,
        severity=issue.severity,
        name=issue.name,
        description=issue.description,
        first_seen=getattr(issue, "first_seen", None),
        assignee=_to_issue_assignee(getattr(issue, "assignment", None)),
        external_issues=[
            _to_external_reference(reference, integrations[reference.integration_id])
            for reference in references
            if reference.integration_id in integrations
        ],
        cohort=_to_issue_cohort(issue),
        tags=tags,
        resolved_at=issue.resolved_at if issue.status == ErrorTrackingIssue.Status.RESOLVED else None,
        resolved_until=issue.resolved_until if issue.status == ErrorTrackingIssue.Status.RESOLVED else None,
        latest_release=_to_issue_release(latest_release) if latest_release else None,
    )


def _to_issue_assignment_notification(assignment) -> contracts.ErrorTrackingIssueAssignmentNotification:
    role_member_user_ids: list[int] = []
    if assignment.role_id:
        role_member_user_ids = valid_role_member_user_ids(role_id=assignment.role_id)

    issue = assignment.issue
    return contracts.ErrorTrackingIssueAssignmentNotification(
        id=assignment.id,
        created_at=assignment.created_at,
        issue=contracts.ErrorTrackingIssueForAssignmentNotification(
            id=issue.id,
            team_id=issue.team_id,
            status=issue.status,
            name=issue.name,
            description=issue.description,
        ),
        assigned_user_id=assignment.user_id,
        role_id=assignment.role_id,
        role_member_user_ids=role_member_user_ids,
    )


def list_issues(team_id: int, limit: int = logic.MAX_LISTED_ISSUES) -> list[contracts.ErrorTrackingIssuePreview]:
    issues = logic.list_issues(team_id, limit=limit)
    return [_to_issue_preview(issue) for issue in issues]


def list_issues_created_since(team_id: int, since: datetime, limit: int) -> list[contracts.ErrorTrackingIssuePreview]:
    issues = logic.list_issues_created_since(team_id=team_id, since=since, limit=limit)
    return [_to_issue_preview(issue) for issue in issues]


def list_active_issue_impact(team_id: int, days: int, limit: int) -> list[contracts.ErrorTrackingIssueImpact]:
    """Active issues seen in the last `days` days with their user, session and daily occurrence counts.

    Ordered by first seen, newest first. Runs one ClickHouse query.
    """
    from ..logic.issue_impact import (  # noqa: PLC0415 - keeps the HogQL query runners off the django.setup() path
        list_active_issue_impact as _list_active_issue_impact,
    )

    return _list_active_issue_impact(team_id=team_id, days=days, limit=limit)


def query_new_error_issues(period_start: datetime, period_end: datetime) -> QuerySet:
    # "New this week" = issue first created within the digest window. Only active issues
    # (not archived/resolved/suppressed) are worth surfacing as a new production error.
    # Cross-team batch query for the weekly digest — callers execute it off the request path.
    # Issue names are attacker-controlled (created from exception ingestion), so callers must
    # cap how many they surface per team; newest-first ordering makes a per-team slice safe.
    return (
        ErrorTrackingIssue.objects.filter(
            created_at__gt=period_start,
            created_at__lte=period_end,
            status=ErrorTrackingIssue.Status.ACTIVE,
        )
        .order_by("-created_at")
        .values("team_id", "name", "description", "id")
    )


def get_issue(issue_id: UUID, team_id: int, *, with_tags_for: User | None = None) -> contracts.ErrorTrackingIssue:
    """The issue, with the tags that `with_tags_for` can see when it is given."""
    issue = logic.get_issue(issue_id=issue_id, team_id=team_id)
    definitions = (
        issue_tag_enabled.enabled_issue_tag_definitions(team_id, with_tags_for) if with_tags_for is not None else ()
    )
    if not definitions:
        return _to_issue(issue)
    tags = issue_tag_reader.tags_by_issue(team_id, [issue.id], definitions).get(str(issue.id), [])
    return _to_issue(issue, tags=tags)


def list_issue_tag_definitions(team_id: int, user: User) -> list[contracts.ErrorTrackingIssueTagDefinition]:
    return [
        contracts.ErrorTrackingIssueTagDefinition(
            key=definition.key,
            label=definition.label,
            description=definition.description,
            color=contracts.IssueTagColor(definition.color) if definition.color else None,
        )
        for definition in issue_tag_enabled.enabled_issue_tag_definitions(team_id, user)
    ]


def readable_issue_tag_keys(team_id: int, restrictions: set[RestrictedProperty]) -> frozenset[str] | None:
    """The issue tag keys whose rows a member with these property restrictions may read, or None for every key."""
    return issue_tag_enabled.readable_issue_tag_keys(team_id, restrictions)


def list_issues_detailed(team_id: int, *, page: PageRequest) -> Page[contracts.ErrorTrackingIssue]:
    issues_page = select_page(logic.get_issue_detail_queryset(team_id).order_by("-id"), page)
    references = [reference for issue in issues_page.results for reference in issue.external_issues.all()]
    integrations = external_references.get_reference_integrations(team_id, references) if references else {}
    releases = logic.get_releases_by_id(
        team_id,
        (issue.latest_release_id for issue in issues_page.results if issue.latest_release_id is not None),
    )
    return issues_page.map(lambda issue: _to_issue(issue, integrations, releases=releases))


def issue_exists(team_id: int) -> bool:
    return logic.issue_exists(team_id=team_id)


def issue_exists_by_id(team_id: int, issue_id: UUID | str) -> bool:
    return logic.issue_exists_by_id(team_id=team_id, issue_id=issue_id)


def get_issue_basics(team_id: int, issue_id: UUID | str) -> contracts.ErrorTrackingIssueBasics | None:
    issue = logic.get_issue_basics(team_id=team_id, issue_id=issue_id)
    if issue is None:
        return None
    return contracts.ErrorTrackingIssueBasics(
        id=issue.id,
        name=issue.name,
        description=issue.description,
        status=issue.status,
        severity=issue.severity,
        created_at=issue.created_at,
        first_seen=getattr(issue, "first_seen", None),
    )


def resolve_fingerprints(team_id: int, issue_ids: list[str]) -> list[str]:
    return resolve_fingerprints_for_issues(team_id=team_id, issue_ids=issue_ids)


def _to_settings(settings: ErrorTrackingSettings, ingestion_enabled: bool) -> contracts.ErrorTrackingSettings:
    return contracts.ErrorTrackingSettings(
        adaptive_ingestion_enabled=settings.adaptive_ingestion_enabled,
        project_rate_limit_value=settings.project_rate_limit_value,
        project_rate_limit_bucket_size_minutes=settings.project_rate_limit_bucket_size_minutes,
        per_issue_rate_limit_value=settings.per_issue_rate_limit_value,
        per_issue_rate_limit_bucket_size_minutes=settings.per_issue_rate_limit_bucket_size_minutes,
        ai_issue_summaries_enabled=settings.ai_issue_summaries_enabled,
        ingestion_enabled=ingestion_enabled,
        auto_resolve_after_days=settings.auto_resolve_after_days,
    )


def get_settings(team_id: int) -> contracts.ErrorTrackingSettings:
    return _to_settings(logic.get_or_create_settings(team_id), logic.is_exception_ingestion_enabled(team_id))


_AI_FEATURE_FLAGS = {contracts.ErrorTrackingAIFeature.ISSUE_SUMMARIES: ISSUE_SUMMARY_FLAG}


def available_ai_features(team_id: int) -> list[contracts.ErrorTrackingAIFeature]:
    """The AI features whose flag is on for the project. The project's settings show only these.

    This is the flag check of the backend gate, but it never falls back to a remote call, because the team serializer
    runs it on every page load. A feature that local evaluation cannot decide is left out.
    """
    return [
        feature
        for feature, flag in _AI_FEATURE_FLAGS.items()
        if team_flags.team_flag_enabled(flag, team_id, only_evaluate_locally=True)
    ]


def auto_resolve_available(team_id: int) -> bool:
    return team_flags.team_flag_enabled(team_flags.AUTO_RESOLVE_FLAG, team_id)


def update_settings(team_id: int, fields: dict[str, int | bool | None]) -> contracts.ErrorTrackingSettings:
    settings = logic.update_settings(team_id=team_id, fields=fields)
    return _to_settings(settings, logic.is_exception_ingestion_enabled(team_id))


def _to_spike_detection_config(config) -> contracts.ErrorTrackingSpikeDetectionConfig:
    return contracts.ErrorTrackingSpikeDetectionConfig(
        snooze_duration_minutes=config.snooze_duration_minutes,
        multiplier=config.multiplier,
        threshold=config.threshold,
    )


def get_spike_detection_config(team_id: int) -> contracts.ErrorTrackingSpikeDetectionConfig:
    return _to_spike_detection_config(logic.get_or_create_spike_detection_config(team_id))


def update_spike_detection_config(team_id: int, fields: dict[str, int]) -> contracts.ErrorTrackingSpikeDetectionConfig:
    return _to_spike_detection_config(logic.update_spike_detection_config(team_id=team_id, fields=fields))


def _to_spike_event(event) -> contracts.ErrorTrackingSpikeEvent:
    issue = event.issue
    return contracts.ErrorTrackingSpikeEvent(
        id=event.id,
        issue=contracts.ErrorTrackingSpikeEventIssue(id=issue.id, name=issue.name, description=issue.description),
        detected_at=event.detected_at,
        computed_baseline=event.computed_baseline,
        current_bucket_value=event.current_bucket_value,
    )


def list_spike_events(
    *,
    team_id: int,
    issue_ids: list[UUID] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    order_by: str | None = None,
    page: PageRequest,
) -> Page[contracts.ErrorTrackingSpikeEvent]:
    qs = logic.list_spike_events(
        team_id=team_id, issue_ids=issue_ids, date_from=date_from, date_to=date_to, order_by=order_by
    )
    return select_page(qs, page).map(_to_spike_event)


def list_latest_spike_events(
    *, team_id: int, date_from: str, date_to: str, limit: int
) -> list[contracts.ErrorTrackingSpikeEvent]:
    """Return at most `limit` spike events of a time window, newest first, without a total count."""
    qs = logic.list_spike_events(team_id=team_id, date_from=date_from, date_to=date_to)
    return [_to_spike_event(event) for event in qs[:limit]]


def _to_release(release) -> contracts.ErrorTrackingRelease:
    return contracts.ErrorTrackingRelease(
        id=release.id,
        hash_id=release.hash_id,
        team_id=release.team_id,
        created_at=release.created_at,
        metadata=release.metadata,
        version=release.version,
        project=release.project,
    )


def _to_stack_frame(frame) -> contracts.ErrorTrackingStackFrame:
    symbol_set = frame.symbol_set
    release = symbol_set.release if symbol_set else None
    return contracts.ErrorTrackingStackFrame(
        id=frame.id,
        raw_id=f"{frame.raw_id}/{frame.part}",
        created_at=frame.created_at,
        contents=frame.contents,
        resolved=frame.resolved,
        context=frame.context,
        symbol_set_ref=symbol_set.ref if symbol_set else None,
        release=_to_release(release) if release else None,
    )


def list_stack_frames(team_id: int, *, page: PageRequest) -> Page[contracts.ErrorTrackingStackFrame]:
    # Order by created_at so et_frame_team_created_at_idx serves the page. No (team_id, id) index exists.
    queryset = logic.stack_frame_queryset(team_id).order_by("created_at")
    return select_page(queryset, page).map(_to_stack_frame)


def get_stack_frame(team_id: int, frame_id: str) -> contracts.ErrorTrackingStackFrame | None:
    frame = logic.get_stack_frame(team_id, frame_id)
    return _to_stack_frame(frame) if frame is not None else None


def batch_get_stack_frames(
    team_id: int, raw_ids: list[str] | None = None, symbol_set: str | None = None
) -> list[contracts.ErrorTrackingStackFrame]:
    return [_to_stack_frame(frame) for frame in logic.batch_get_stack_frames(team_id, raw_ids, symbol_set)]


def list_releases(
    team_id: int, *, page: PageRequest, project: str | None = None, version: str | None = None
) -> Page[contracts.ErrorTrackingRelease]:
    releases = logic.list_releases(team_id)
    if project is not None:
        releases = releases.filter(project=project)
    if version is not None:
        releases = releases.filter(version=version)
    return select_page(releases, page).map(_to_release)


def list_releases_created_between(
    team_id: int, *, start: datetime, end: datetime, limit: int
) -> list[contracts.ErrorTrackingRelease]:
    rows = logic.list_releases(team_id).filter(created_at__gte=start, created_at__lte=end)[:limit]
    return [_to_release(release) for release in rows]


def get_release(team_id: int, release_id: str) -> contracts.ErrorTrackingRelease | None:
    release = logic.get_release(team_id, release_id)
    return _to_release(release) if release is not None else None


def get_release_by_hash(team_id: int, hash_id: str) -> contracts.ErrorTrackingRelease | None:
    release = logic.get_release_by_hash(team_id, hash_id)
    return _to_release(release) if release is not None else None


def create_release(
    team_id: int,
    *,
    version: str,
    project: str,
    hash_id: str | None = None,
    metadata: dict | None = None,
) -> contracts.ErrorTrackingRelease:
    release = logic.create_release(team_id, version=version, project=project, hash_id=hash_id, metadata=metadata)
    return _to_release(release)


def update_release(
    team_id: int,
    release_id: str,
    *,
    metadata: dict | None = None,
    hash_id: str | None = None,
    version: str | None = None,
    project: str | None = None,
) -> contracts.ErrorTrackingRelease | None:
    release = logic.update_release(
        team_id, release_id, metadata=metadata, hash_id=hash_id, version=version, project=project
    )
    return _to_release(release) if release is not None else None


def delete_release(team_id: int, release_id: str) -> bool:
    return logic.delete_release(team_id, release_id)


def has_filter_values(filters: dict) -> bool:
    return rules.has_filter_values(filters)


def _to_rule_assignee(rule) -> contracts.ErrorTrackingRuleAssignee | None:
    if rule.user_id:
        return contracts.ErrorTrackingRuleAssignee(type="user", id=rule.user_id)
    if rule.role_id:
        return contracts.ErrorTrackingRuleAssignee(type="role", id=rule.role_id)
    return None


def _to_assignment_rule(rule) -> contracts.ErrorTrackingAssignmentRule:
    return contracts.ErrorTrackingAssignmentRule(
        id=rule.id,
        filters=rule.filters,
        assignee=_to_rule_assignee(rule),
        order_key=rule.order_key,
        disabled_data=rule.disabled_data,
        created_at=rule.created_at,
        updated_at=rule.updated_at,
    )


def list_assignment_rules(team_id: int) -> list[contracts.ErrorTrackingAssignmentRule]:
    return [_to_assignment_rule(rule) for rule in rules.list_assignment_rules(team_id)]


def get_assignment_rule(team_id: int, rule_id: str) -> contracts.ErrorTrackingAssignmentRule | None:
    rule = rules.get_assignment_rule(team_id, rule_id)
    return _to_assignment_rule(rule) if rule is not None else None


def create_assignment_rule(
    team_id: int, *, filters: dict, assignee: dict, order_key: int = 0
) -> contracts.ErrorTrackingAssignmentRule:
    rule = rules.create_assignment_rule(
        team_id,
        filters=filters,
        assignee_type=assignee["type"],
        assignee_id=assignee["id"],
        order_key=order_key,
    )
    return _to_assignment_rule(rule)


def update_assignment_rule(
    team_id: int, rule_id: str, *, filters: dict | None = None, assignee: dict | None = None
) -> contracts.ErrorTrackingAssignmentRule | None:
    rule = rules.update_assignment_rule(team_id, rule_id, filters=filters, assignee=assignee)
    return _to_assignment_rule(rule) if rule is not None else None


def delete_assignment_rule(team_id: int, rule_id: str) -> bool:
    return rules.delete_assignment_rule(team_id, rule_id)


def reorder_assignment_rules(team_id: int, orders: dict[str, int]) -> None:
    rules.reorder_assignment_rules(team_id, orders)


def _to_severity_rule(rule) -> contracts.ErrorTrackingSeverityRule:
    return contracts.ErrorTrackingSeverityRule(
        id=rule.id,
        filters=rule.filters,
        severity=rule.severity,
        order_key=rule.order_key,
        disabled_data=rule.disabled_data,
        created_at=rule.created_at,
        updated_at=rule.updated_at,
    )


def list_severity_rules(team_id: int) -> list[contracts.ErrorTrackingSeverityRule]:
    return [_to_severity_rule(rule) for rule in rules.list_severity_rules(team_id)]


def get_severity_rule(team_id: int, rule_id: str) -> contracts.ErrorTrackingSeverityRule | None:
    rule = rules.get_severity_rule(team_id, rule_id)
    return _to_severity_rule(rule) if rule is not None else None


def create_severity_rule(
    team_id: int, *, filters: dict, severity: str, order_key: int = 0
) -> contracts.ErrorTrackingSeverityRule:
    rule = rules.create_severity_rule(team_id, filters=filters, severity=severity, order_key=order_key)
    return _to_severity_rule(rule)


def update_severity_rule(
    team_id: int,
    rule_id: str,
    *,
    filters: dict | None = None,
    severity: str | None = None,
) -> contracts.ErrorTrackingSeverityRule | None:
    rule = rules.update_severity_rule(team_id, rule_id, filters=filters, severity=severity)
    return _to_severity_rule(rule) if rule is not None else None


def delete_severity_rule(team_id: int, rule_id: str) -> bool:
    return rules.delete_severity_rule(team_id, rule_id)


def reorder_severity_rules(team_id: int, orders: dict[str, int]) -> None:
    rules.reorder_severity_rules(team_id, orders)


def _to_issue_tag_rule(rule: ErrorTrackingIssueTagRule) -> contracts.ErrorTrackingIssueTagRule:
    return contracts.ErrorTrackingIssueTagRule(
        id=rule.id,
        key=rule.key,
        label=rule.label,
        description=rule.description,
        color=contracts.IssueTagColor(rule.color) if rule.color else None,
        kind=contracts.IssueTagRuleKind(rule.kind),
        question=rule.question,
        # A decision model rule stores filters that only a release without rule kinds reads, and none of them is
        # the rule's own.
        filters=rule.filters if rule.kind == ErrorTrackingIssueTagRule.Kind.PROPERTY else {"type": "AND", "values": []},
        version=rule.version,
        order_key=rule.order_key,
        disabled_data=rule.disabled_data,
        created_at=rule.created_at,
        updated_at=rule.updated_at,
    )


def list_issue_tag_rules(team_id: int, user: User) -> contracts.ErrorTrackingIssueTagRuleList:
    # The rules read raises while issue tags are off, so the availability check runs only for a team with tags.
    rules = issue_tag_rules.list_issue_tag_rules(team_id, user)
    availability = issue_tag_rules.decision_model_rule_availability(team_id)
    return contracts.ErrorTrackingIssueTagRuleList(
        results=[_to_issue_tag_rule(rule) for rule in rules],
        decision_model_rule_availability=contracts.DecisionModelRuleAvailability(availability),
    )


def get_issue_tag_rule(team_id: int, rule_id: str, user: User) -> contracts.ErrorTrackingIssueTagRule | None:
    rule = issue_tag_rules.get_issue_tag_rule(team_id, rule_id, user)
    return _to_issue_tag_rule(rule) if rule is not None else None


def create_issue_tag_rule(
    team_id: int,
    user: User,
    *,
    label: str,
    description: str,
    kind: contracts.IssueTagRuleKind,
    filters: dict | None = None,
    question: str | None = None,
    order_key: int = 0,
    color: contracts.IssueTagColor | None = None,
) -> contracts.ErrorTrackingIssueTagRule:
    rule = issue_tag_rules.create_issue_tag_rule(
        team_id,
        user,
        label=label,
        description=description,
        kind=ErrorTrackingIssueTagRule.Kind(kind),
        filters=filters,
        question=question,
        order_key=order_key,
        color=color,
    )
    return _to_issue_tag_rule(rule)


def update_issue_tag_rule(
    team_id: int,
    rule_id: str,
    user: User,
    *,
    label: str | None = None,
    description: str | None = None,
    filters: dict | None = None,
    question: str | None = None,
    color: contracts.IssueTagColor | None | issue_tag_rules.Unchanged = UNCHANGED,
) -> contracts.ErrorTrackingIssueTagRule | None:
    rule = issue_tag_rules.update_issue_tag_rule(
        team_id, rule_id, user, label=label, description=description, filters=filters, question=question, color=color
    )
    return _to_issue_tag_rule(rule) if rule is not None else None


def delete_issue_tag_rule(team_id: int, rule_id: str, user: User) -> contracts.IssueTagRuleKind | None:
    """Delete the rule. Return its kind, or None when the team has no such rule that `user` can see."""
    kind = issue_tag_rules.delete_issue_tag_rule(team_id, rule_id, user)
    return contracts.IssueTagRuleKind(kind) if kind is not None else None


def reorder_issue_tag_rules(team_id: int, orders: dict[str, int], user: User) -> None:
    issue_tag_rules.reorder_issue_tag_rules(team_id, orders, user)


def _to_grouping_rule(rule, issue: tuple[UUID, str | None] | None = None) -> contracts.ErrorTrackingGroupingRule:
    return contracts.ErrorTrackingGroupingRule(
        id=rule.id,
        filters=rule.filters,
        assignee=_to_rule_assignee(rule),
        description=rule.description,
        issue=contracts.ErrorTrackingGroupingRuleIssue(id=issue[0], name=issue[1]) if issue else None,
        order_key=rule.order_key,
        disabled_data=rule.disabled_data,
        created_at=rule.created_at,
        updated_at=rule.updated_at,
    )


def list_grouping_rules(team_id: int) -> list[contracts.ErrorTrackingGroupingRule]:
    grouping_rules = list(rules.list_grouping_rules(team_id))
    issue_map = rules.grouping_rule_issue_map(team_id, [str(rule.id) for rule in grouping_rules])
    return [_to_grouping_rule(rule, issue_map.get(str(rule.id))) for rule in grouping_rules]


def get_grouping_rule(team_id: int, rule_id: str) -> contracts.ErrorTrackingGroupingRule | None:
    rule = rules.get_grouping_rule(team_id, rule_id)
    return _to_grouping_rule(rule) if rule is not None else None


def create_grouping_rule(
    team_id: int, *, filters: dict, assignee: dict | None = None, description: str | None = None
) -> contracts.ErrorTrackingGroupingRule:
    rule = rules.create_grouping_rule(team_id, filters=filters, assignee=assignee, description=description)
    return _to_grouping_rule(rule)


def update_grouping_rule(
    team_id: int, rule_id: str, *, filters: dict | None = None
) -> contracts.ErrorTrackingGroupingRule | None:
    rule = rules.update_grouping_rule(team_id, rule_id, filters=filters)
    return _to_grouping_rule(rule) if rule is not None else None


def delete_grouping_rule(team_id: int, rule_id: str) -> bool:
    return rules.delete_grouping_rule(team_id, rule_id)


def reorder_grouping_rules(team_id: int, orders: dict[str, int]) -> None:
    rules.reorder_grouping_rules(team_id, orders)


def _to_suppression_rule(rule) -> contracts.ErrorTrackingSuppressionRule:
    return contracts.ErrorTrackingSuppressionRule(
        id=rule.id,
        filters=rule.filters,
        order_key=rule.order_key,
        disabled_data=rule.disabled_data,
        sampling_rate=rule.sampling_rate,
        created_at=rule.created_at,
        updated_at=rule.updated_at,
    )


def list_suppression_rules(team_id: int) -> list[contracts.ErrorTrackingSuppressionRule]:
    return [_to_suppression_rule(rule) for rule in rules.list_suppression_rules(team_id)]


def get_suppression_rule(team_id: int, rule_id: str) -> contracts.ErrorTrackingSuppressionRule | None:
    rule = rules.get_suppression_rule(team_id, rule_id)
    return _to_suppression_rule(rule) if rule is not None else None


def create_suppression_rule(
    team_id: int, *, filters: dict, sampling_rate: float
) -> contracts.ErrorTrackingSuppressionRule:
    rule = rules.create_suppression_rule(team_id, filters=filters, sampling_rate=sampling_rate)
    return _to_suppression_rule(rule)


def update_suppression_rule(
    team_id: int, rule_id: str, *, filters: dict | None = None, sampling_rate: float | None = None
) -> contracts.ErrorTrackingSuppressionRule | None:
    rule = rules.update_suppression_rule(team_id, rule_id, filters=filters, sampling_rate=sampling_rate)
    return _to_suppression_rule(rule) if rule is not None else None


def delete_suppression_rule(team_id: int, rule_id: str) -> bool:
    return rules.delete_suppression_rule(team_id, rule_id)


def reorder_suppression_rules(team_id: int, orders: dict[str, int]) -> None:
    rules.reorder_suppression_rules(team_id, orders)


def get_client_safe_suppression_rules(team_id: int) -> list[dict]:
    return rules.get_client_safe_suppression_rules(team_id)


def _to_built_in_filter(state: built_in_filters.BuiltInFilterState) -> contracts.ErrorTrackingBuiltInFilter:
    return contracts.ErrorTrackingBuiltInFilter(
        key=state.definition.key,
        name=state.definition.name,
        description=state.definition.description,
        evaluation=contracts.BuiltInFilterEvaluation(built_in_filters.built_in_filter_evaluation(state.definition)),
        enabled=state.enabled,
        disabled_reason=state.disabled_reason,
    )


def list_built_in_filters(team_id: int) -> list[contracts.ErrorTrackingBuiltInFilter]:
    return [_to_built_in_filter(state) for state in built_in_filters.list_built_in_filters(team_id)]


def set_built_in_filter_enabled(team_id: int, key: str, *, enabled: bool) -> contracts.ErrorTrackingBuiltInFilter:
    return _to_built_in_filter(built_in_filters.set_built_in_filter_enabled(team_id, key, enabled=enabled))


def list_sentry_projects(connection: contracts.SentryConnection) -> list[contracts.SentryProject]:
    return sentry_migration.list_sentry_projects(connection)


def preview_sentry_migration(
    team_id: int, connection: contracts.SentryConnection, project: contracts.SentryProjectRef
) -> list[contracts.SentryMigrationItem]:
    return sentry_migration.preview_sentry_migration(team_id, connection, project)


def apply_sentry_migration(
    team_id: int,
    connection: contracts.SentryConnection,
    project: contracts.SentryProjectRef,
    item_ids: list[str],
) -> contracts.SentryMigrationResult:
    return sentry_migration.apply_sentry_migration(team_id, connection, project, item_ids)


def _to_bypass_rule(rule) -> contracts.ErrorTrackingBypassRule:
    return contracts.ErrorTrackingBypassRule(
        id=rule.id,
        filters=rule.filters,
        order_key=rule.order_key,
        disabled_data=rule.disabled_data,
        created_at=rule.created_at,
        updated_at=rule.updated_at,
    )


def list_bypass_rules(team_id: int) -> list[contracts.ErrorTrackingBypassRule]:
    return [_to_bypass_rule(rule) for rule in rules.list_bypass_rules(team_id)]


def get_bypass_rule(team_id: int, rule_id: str) -> contracts.ErrorTrackingBypassRule | None:
    rule = rules.get_bypass_rule(team_id, rule_id)
    return _to_bypass_rule(rule) if rule is not None else None


def create_bypass_rule(team_id: int, *, filters: dict) -> contracts.ErrorTrackingBypassRule:
    rule = rules.create_bypass_rule(team_id, filters=filters)
    return _to_bypass_rule(rule)


def update_bypass_rule(
    team_id: int, rule_id: str, *, filters: dict | None = None
) -> contracts.ErrorTrackingBypassRule | None:
    rule = rules.update_bypass_rule(team_id, rule_id, filters=filters)
    return _to_bypass_rule(rule) if rule is not None else None


def delete_bypass_rule(team_id: int, rule_id: str) -> bool:
    return rules.delete_bypass_rule(team_id, rule_id)


def reorder_bypass_rules(team_id: int, orders: dict[str, int]) -> None:
    rules.reorder_bypass_rules(team_id, orders)


def get_issue_id_for_fingerprint(team_id: int, fingerprint: str) -> UUID | None:
    return logic.get_issue_id_for_fingerprint(team_id=team_id, fingerprint=fingerprint)


def list_fingerprints(
    team_id: int, *, issue_id: UUID | None = None, page: PageRequest
) -> Page[contracts.ErrorTrackingFingerprint]:
    return select_page(logic.list_fingerprints(team_id=team_id, issue_id=issue_id), page).map(_to_fingerprint)


def list_first_fingerprints(team_id: int, issue_ids: list[UUID]) -> list[contracts.ErrorTrackingFingerprint]:
    """Earliest-created fingerprint per issue, one entry per issue."""
    fingerprints = logic.list_first_fingerprints(team_id=team_id, issue_ids=issue_ids)
    return [_to_fingerprint(fingerprint) for fingerprint in fingerprints]


def get_fingerprint(team_id: int, fingerprint_id: UUID) -> contracts.ErrorTrackingFingerprint | None:
    fingerprint = logic.get_fingerprint(team_id=team_id, fingerprint_id=fingerprint_id)
    if fingerprint is None:
        return None
    return _to_fingerprint(fingerprint)


def get_fingerprint_by_value(team_id: int, fingerprint: str) -> contracts.ErrorTrackingFingerprint | None:
    resolved = logic.get_fingerprint_by_value(team_id=team_id, fingerprint=fingerprint)
    if resolved is None:
        return None
    return _to_fingerprint(resolved)


def get_issue_permalink(team_id: int, issue_id: UUID) -> str:
    """Absolute, merge-stable link to an issue for durable surfaces (emails, external tools)."""
    return logic.get_issue_permalink_by_fingerprint(team_id=team_id, issue_id=issue_id)


def list_external_references(team_id: int) -> list[contracts.ErrorTrackingExternalReference]:
    return _to_external_references(team_id, external_references.list_external_references(team_id=team_id))


def list_issue_external_references(team_id: int, issue_id: UUID) -> list[contracts.ErrorTrackingExternalReference]:
    return _to_external_references(
        team_id,
        external_references.list_external_references(team_id=team_id).filter(issue_id=issue_id).order_by("created_at"),
    )


def get_external_reference(reference_id: UUID, team_id: int) -> contracts.ErrorTrackingExternalReference | None:
    reference = external_references.get_external_reference(reference_id=reference_id, team_id=team_id)
    if reference is None:
        return None
    return next(iter(_to_external_references(team_id, [reference])), None)


def create_external_reference(
    *,
    team_id: int,
    issue_id: UUID,
    integration_id: int,
    config: dict[str, Any] | None = None,
    external_context: dict[str, Any] | None = None,
    distinct_id: int | str,
    analytics_props: AnalyticsProps | None = None,
) -> contracts.ErrorTrackingExternalReference:
    reference, created = external_references.create_external_reference(
        team_id=team_id,
        issue_id=issue_id,
        integration_id=integration_id,
        config=config,
        external_context=external_context,
    )

    integration = IntegrationManager.any.get(team_id, reference.integration_id)

    # Idempotent re-links return an existing reference; counting those would inflate the metric.
    if created:
        posthoganalytics.capture(
            "error_tracking_external_issue_created",
            distinct_id=distinct_id,
            groups=groups(reference.issue.team.organization, reference.issue.team),
            properties={
                **(analytics_props or {}),
                "issue_id": reference.issue_id,
                "integration_kind": integration.kind,
                # Distinguish linking an existing issue from creating a brand-new one.
                "linked_existing": external_context is not None,
            },
        )

    return _to_external_reference(reference, integration)


def search_external_issues(
    *,
    team_id: int,
    integration_id: int,
    search: str,
    repository: str | None = None,
) -> list[dict[str, Any]]:
    return external_references.search_external_issues(
        team_id=team_id,
        integration_id=integration_id,
        search=search,
        repository=repository,
    )


def is_supported_external_issue_provider(kind: str) -> bool:
    return external_references.is_supported_external_issue_provider(kind=kind)


def prepare_github_external_reference_jobs(
    event_type: str, payload: dict[str, Any]
) -> list[contracts.GitHubExternalReferenceJob]:
    return github_external_references.prepare_jobs(event_type, payload)


def link_github_external_reference(job: contracts.GitHubExternalReferenceJob) -> bool:
    return github_external_references.link_reference(job)


def prepare_linear_external_reference_jobs(payload: dict[str, Any]) -> list[contracts.LinearExternalReferenceJob]:
    return linear_external_references.prepare_jobs(payload)


def link_linear_external_reference(job: contracts.LinearExternalReferenceJob) -> bool:
    return linear_external_references.link_reference(job)


def link_linear_external_references(jobs: list[contracts.LinearExternalReferenceJob]) -> list[bool]:
    return linear_external_references.link_references(jobs)


def linear_external_reference_delivery_ownership(payload: dict[str, Any]) -> DeliveryOwnership:
    return linear_external_references.delivery_ownership(payload)


def get_issue_values(team_id: int, key: str | None, value: str | None) -> list[str]:
    return logic.get_issue_values(team_id=team_id, key=key, value=value)


def count_issues_created_since(team_id: int, since: datetime) -> int:
    return logic.count_issues_created_since(team_id=team_id, since=since)


def get_issue_counts_by_team() -> list[tuple[int, int]]:
    return logic.get_issue_counts_by_team()


def get_symbol_set_counts_by_team(*, resolved_only: bool = False) -> list[tuple[int, int]]:
    return logic.get_symbol_set_counts_by_team(resolved_only=resolved_only)


def get_issue_assignment_for_notification(
    assignment_id: UUID | str,
) -> contracts.ErrorTrackingIssueAssignmentNotification:
    assignment = logic.get_issue_assignment(assignment_id=assignment_id)
    return _to_issue_assignment_notification(assignment)


def get_org_ids_with_exceptions() -> list[str]:
    return weekly_digest.get_org_ids_with_exceptions()


def get_exception_counts(team_ids: list[int] | None = None) -> list[Any]:
    return weekly_digest.get_exception_counts(team_ids=team_ids)


def get_exception_summary_for_team(team: Any) -> ExceptionSummary | None:
    return weekly_digest.get_exception_summary_for_team(team)


def get_top_issues_for_team(team: Any) -> list[dict[str, Any]]:
    return weekly_digest.get_top_issues_for_team(team)


def get_new_issues_for_team(team: Any) -> list[dict[str, Any]]:
    return weekly_digest.get_new_issues_for_team(team)


def get_daily_exception_counts(team: Any) -> list[dict[str, Any]]:
    return weekly_digest.get_daily_exception_counts(team)


def get_crash_free_sessions(team: Any) -> CrashFreeSummary | None:
    return weekly_digest.get_crash_free_sessions(team)


def auto_select_project_for_user(user: Any, org_id: int, team_exception_counts: dict[int, ExceptionSummary]) -> bool:
    return weekly_digest.auto_select_project_for_user(
        user=user,
        org_id=org_id,
        team_exception_counts=team_exception_counts,
    )


def get_source_maps_recommendation_for_team(team: Any) -> dict[str, Any] | None:
    return weekly_digest.get_source_maps_recommendation_for_team(team)


def build_ingestion_failures_url(team_id: int) -> str:
    return weekly_digest.build_ingestion_failures_url(team_id)


def has_resolved_issues(team_id: int) -> bool:
    return ErrorTrackingIssue.objects.filter(team_id=team_id, status=ErrorTrackingIssue.Status.RESOLVED).exists()


def build_team_digest_data(team: Any) -> dict[str, Any] | None:
    return weekly_digest.build_team_digest_data(team)


def build_team_section_payload(data: dict[str, Any]) -> dict[str, Any]:
    return weekly_digest_delivery.build_team_section_payload(data)


def send_digest_to_workflow(digest: dict[str, Any], distinct_id: str) -> None:
    weekly_digest_delivery.send_digest_to_workflow(digest, distinct_id)


def document_embedding_tables() -> list[DocumentEmbeddingTable]:
    """Every per-model embeddings table.

    Other products embed their documents into these tables too, so a sweep that removes a
    product's rows needs the full list rather than the one model it writes with.
    """
    return [
        DocumentEmbeddingTable(
            sharded_table=table.sharded_table_name(), distributed_table=table.distributed_table_name()
        )
        for table in EMBEDDING_TABLES
    ]


def document_embeddings_buffer_table() -> str:
    """The sharded buffer that holds every new document, in each model, until its TTL drops it."""
    return DOCUMENT_EMBEDDINGS_BUFFER_SHARDED_TABLE


def delete_stack_frames_and_symbol_sets_for_team(team_id: int, should_stop: Callable[[], bool] | None = None) -> bool:
    """Batch-delete the team's stack frames and symbol sets. Called from team deletion, before the Team cascade.

    Return False when ``should_stop`` ended the purge before it finished.
    """
    return _delete_frames_and_symbol_sets(team_id, should_stop=should_stop)
