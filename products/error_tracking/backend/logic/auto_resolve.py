from datetime import datetime, timedelta
from uuid import UUID

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone

import structlog

from posthog.dataclasses import frozen
from posthog.models.activity_logging.activity_log import ActivityContextBase, Detail, bulk_log_activity

from products.error_tracking.backend.logic import is_exception_ingestion_enabled
from products.error_tracking.backend.logic.issue_changes import (
    ChangeOperation,
    IssueChange,
    StatusChanged,
    record_issue_changes,
)
from products.error_tracking.backend.logic.team_flags import AUTO_RESOLVE_FLAG, team_flag_enabled
from products.error_tracking.backend.models import (
    ErrorTrackingIssue,
    ErrorTrackingIssueFingerprintV2,
    ErrorTrackingSettings,
    sync_issues_to_clickhouse,
)

logger = structlog.get_logger(__name__)

# A Cymbal receipt can predate the most recent exception by up to one receipt interval.
RECEIPT_SAFETY_BUFFER = timedelta(hours=12)
ISSUES_PER_SWEEP = 500
_AUTO_RESOLVE_AUTOMATION_ID = UUID("324751da-fa5a-402d-81df-467bf4bbd865")


@frozen(slots=False)
class AutoResolveActivityContext(ActivityContextBase):
    after_days: int


def auto_resolve_team_ids() -> list[int]:
    return list(
        ErrorTrackingSettings.objects.filter(auto_resolve_after_days__isnull=False)
        .order_by("team_id")
        .values_list("team_id", flat=True)
    )


def _quiet_issue_candidates(team_id: int, cutoff: datetime) -> QuerySet[ErrorTrackingIssue]:
    return (
        ErrorTrackingIssue.objects.filter(
            team_id=team_id,
            status=ErrorTrackingIssue.Status.ACTIVE,
            created_at__lt=cutoff,
            last_received_at__lt=cutoff - RECEIPT_SAFETY_BUFFER,
        )
        .filter(Q(state_updated_at__isnull=True) | Q(state_updated_at__lt=cutoff))
        .filter(Exists(ErrorTrackingIssueFingerprintV2.objects.filter(team_id=team_id, issue_id=OuterRef("pk"))))
        .order_by("pk")
    )


def auto_resolve_issues(team_id: int, *, dry_run: bool = False) -> int:
    if not team_flag_enabled(AUTO_RESOLVE_FLAG, team_id, only_evaluate_locally=True):
        return 0

    operation = None if dry_run else ChangeOperation.for_automation(team_id, _AUTO_RESOLVE_AUTOMATION_ID, bulk=True)
    with transaction.atomic():
        settings = ErrorTrackingSettings.objects.select_related("team").filter(
            team_id=team_id, auto_resolve_after_days__isnull=False
        )
        if not dry_run:
            settings = settings.select_for_update(of=("self",))
        config = settings.first()
        if config is None or config.auto_resolve_after_days is None or not is_exception_ingestion_enabled(team_id):
            return 0

        days = config.auto_resolve_after_days
        cutoff = timezone.now() - timedelta(days=days)
        candidates = _quiet_issue_candidates(team_id, cutoff)
        if dry_run:
            return candidates[:ISSUES_PER_SWEEP].count()

        # Cymbal updates receipts under the same row lock. Leave in-flight issues for a later sweep.
        issues = list(candidates.select_for_update(skip_locked=True, of=("self",))[:ISSUES_PER_SWEEP])
        resolved_ids = [issue.pk for issue in issues]
        if not resolved_ids:
            return 0

        resolved_at = timezone.now()
        ErrorTrackingIssue.objects.filter(team_id=team_id, pk__in=resolved_ids).update(
            status=ErrorTrackingIssue.Status.RESOLVED,
            state_updated_at=resolved_at,
            resolved_at=resolved_at,
            resolved_until=ErrorTrackingIssue.ResolvedUntil.NEXT_OCCURRENCE,
        )
        if operation is not None:
            for issue in issues:
                issue.status = ErrorTrackingIssue.Status.RESOLVED
            record_issue_changes(
                operation,
                [
                    IssueChange(issue=issue, data=StatusChanged(previous=ErrorTrackingIssue.Status.ACTIVE))
                    for issue in issues
                ],
            )

        bulk_log_activity(
            [
                {
                    "organization_id": config.team.organization_id,
                    "team_id": team_id,
                    "user": None,
                    "item_id": str(issue.pk),
                    "scope": "ErrorTrackingIssue",
                    "activity": "auto_resolved",
                    "detail": Detail(name=issue.name, context=AutoResolveActivityContext(after_days=days)),
                    "was_impersonated": False,
                }
                for issue in issues
            ],
            notify=False,
            strict=True,
        )

    try:
        sync_issues_to_clickhouse(issue_ids=resolved_ids, team_id=team_id)
    except Exception:
        logger.exception("error_tracking.auto_resolve.status_sync_failed", team_id=team_id, count=len(resolved_ids))
    return len(resolved_ids)
