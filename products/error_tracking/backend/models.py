import time
import dataclasses
from collections.abc import Iterable, Sequence
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID, uuid4

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models.fields.json import KeyTransform
from django.db.models.functions import Now
from django.utils import timezone

import structlog
from rest_framework.exceptions import ValidationError

from posthog.dataclasses import frozen
from posthog.kafka_client.client import ClickhouseProducer
from posthog.kafka_client.topics import (
    KAFKA_ERROR_TRACKING_FINGERPRINT_ISSUE_STATE,
    KAFKA_ERROR_TRACKING_ISSUE_FINGERPRINT,
)
from posthog.migration_helpers import deprecate_field
from posthog.models.event.util import format_clickhouse_timestamp
from posthog.models.integration import Integration
from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import UUIDModel, UUIDTModel
from posthog.storage import object_storage

from products.error_tracking.backend.sql import (
    INSERT_ERROR_TRACKING_FINGERPRINT_ISSUE_STATE,
    INSERT_ERROR_TRACKING_ISSUE_FINGERPRINT_OVERRIDES,
)

logger = structlog.get_logger(__name__)


class ErrorTrackingIssueManager(models.Manager):
    def with_first_seen(self):
        first_seen = (
            ErrorTrackingIssueFingerprintV2.objects.filter(issue_id=models.OuterRef("pk"))
            .order_by("first_seen")
            .values("first_seen")[:1]
        )
        return self.annotate(first_seen=models.Subquery(first_seen))


class ErrorTrackingIssueMergeResult(StrEnum):
    # The merge completed and moved source fingerprints onto the target issue.
    MERGED = "merged"
    # The request only referenced the target issue, duplicate source IDs, no source IDs, or every
    # source issue had already disappeared before row locks were acquired (nothing left to merge).
    NO_SOURCE_ISSUES = "no_source_issues"
    # The target issue itself disappeared before row locks were acquired, so there's nothing to merge into.
    STALE_ISSUES = "stale_issues"
    # A guarded fingerprint no longer belongs to the issue observed before the merge transaction.
    STALE_FINGERPRINTS = "stale_fingerprints"


@dataclasses.dataclass(frozen=True)
class ErrorTrackingIssueMergeOutcome:
    """What a merge did, for the callers that report it.

    `merged_issue_ids` holds the sources that were actually merged: requested sources that
    already disappeared are dropped by the lock step, so callers must not report the
    requested list instead.
    """

    result: ErrorTrackingIssueMergeResult
    merged_issue_ids: list[UUID] = dataclasses.field(default_factory=list)
    reopened: bool = False
    # The target's status as the merge locked it, which a concurrent write may have moved
    # since the caller loaded the row.
    previous_status: str | None = None


class ErrorTrackingIssue(UUIDTModel):
    class Status(models.TextChoices):
        ARCHIVED = "archived", "Archived"
        ACTIVE = "active", "Active"
        RESOLVED = "resolved", "Resolved"
        PENDING_RELEASE = "pending_release", "Pending release"
        SUPPRESSED = "suppressed", "Suppressed"

    class ResolvedUntil(models.TextChoices):
        NEXT_OCCURRENCE = "next_occurrence", "Next occurrence"
        NEW_RELEASE = "new_release", "New release"

    class Severity(models.TextChoices):
        LOW = "low", "Low"
        MEDIUM = "medium", "Medium"
        HIGH = "high", "High"
        CRITICAL = "critical", "Critical"

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    state_updated_at = models.DateTimeField(null=True, blank=True)
    last_received_at = models.DateTimeField(null=True, blank=True)
    status = models.TextField(choices=Status, default=Status.ACTIVE, null=False)
    severity = models.TextField(choices=Severity, null=True, default=None)
    name = models.TextField(null=True, blank=True)
    description = models.TextField(null=True, blank=True)
    # When the issue was last resolved. Has meaning only while the status is resolved.
    resolved_at = models.DateTimeField(null=True, blank=True)
    # What reopens the issue while it is resolved. Null while the issue is not resolved, and for issues
    # resolved before it was recorded, which reopen on the next exception.
    resolved_until = models.TextField(choices=ResolvedUntil, null=True, blank=True)
    # The newest release, by creation time, that an exception of this issue came from. An issue resolved until a
    # new release stays resolved for exceptions from this release or older ones.
    latest_release_id = models.UUIDField(null=True, blank=True)
    latest_release_created_at = models.DateTimeField(null=True, blank=True)

    objects = ErrorTrackingIssueManager()

    class Meta:
        db_table = "posthog_errortrackingissue"
        indexes = [
            models.Index(
                fields=["team", "-state_updated_at"],
                name="et_issue_team_state_idx",
                condition=models.Q(state_updated_at__isnull=False),
            ),
            models.Index(
                fields=["team", "-created_at"],
                name="et_issue_active_created_idx",
                condition=models.Q(status="active"),
            ),
        ]

    def merge(
        self, issue_ids: Sequence[str | UUID], expected_fingerprint_issue_ids: dict[str, UUID] | None = None
    ) -> ErrorTrackingIssueMergeOutcome:
        """Merge source issues into this issue."""
        team_id = self.team_id
        target_issue_id = self.id
        source_issue_ids = _normalize_source_issue_ids(issue_ids=issue_ids, target_issue_id=target_issue_id)
        if not source_issue_ids:
            return ErrorTrackingIssueMergeOutcome(ErrorTrackingIssueMergeResult.NO_SOURCE_ISSUES)

        from products.error_tracking.backend.logic.issue_tags.gate import (  # noqa: PLC0415 - logic imports this module
            issue_tags_enabled,
        )
        from products.error_tracking.backend.logic.issue_tags.writer import (  # noqa: PLC0415 - logic imports this module
            carry_issue_tags_on_merge,
        )

        # A flag evaluation can make a network call, so it runs before the merge takes its row locks.
        carry_tags = issue_tags_enabled(team_id)
        with transaction.atomic():
            locked = _lock_merge_issues(
                team_id=team_id, target_issue_id=target_issue_id, source_issue_ids=source_issue_ids
            )
            if locked is None:
                return ErrorTrackingIssueMergeOutcome(ErrorTrackingIssueMergeResult.STALE_ISSUES)
            target, locked_sources = locked
            target_status = target.status
            if not locked_sources:
                return ErrorTrackingIssueMergeOutcome(ErrorTrackingIssueMergeResult.NO_SOURCE_ISSUES)
            if expected_fingerprint_issue_ids is not None and not _lock_expected_fingerprint_issue_ids(
                team_id=team_id, expected_fingerprint_issue_ids=expected_fingerprint_issue_ids
            ):
                return ErrorTrackingIssueMergeOutcome(ErrorTrackingIssueMergeResult.STALE_FINGERPRINTS)

            existing_source_issue_ids = list(locked_sources)
            reopened = _target_reopens_on_merge(target=target, sources=locked_sources.values())
            merged_issues = [target, *locked_sources.values()]
            latest = _latest_release_on_merge(merged_issues)
            last_received_at = max(
                (issue.last_received_at for issue in merged_issues if issue.last_received_at is not None),
                default=None,
            )

            locked_source_fingerprints = list(
                ErrorTrackingIssueFingerprintV2.objects.select_for_update()
                .filter(team_id=team_id, issue_id__in=existing_source_issue_ids)
                .order_by("fingerprint", "id")
            )

            overrides = update_error_tracking_issue_fingerprints(
                team_id=team_id,
                issue_id=target_issue_id,
                fingerprints=[fingerprint.fingerprint for fingerprint in locked_source_fingerprints],
            )

            # Reassign spike events from merged issues before deleting them
            ErrorTrackingSpikeEvent.objects.filter(team_id=team_id, issue_id__in=existing_source_issue_ids).update(
                issue_id=target_issue_id
            )
            # Read source assignees and labels before the delete cascades their rows away
            _adopt_source_assignee_on_merge(
                team_id=team_id, target_issue_id=target_issue_id, source_issue_ids=existing_source_issue_ids
            )
            if carry_tags:
                carry_issue_tags_on_merge(target=self, source_issue_ids=existing_source_issue_ids)
            ErrorTrackingIssue.objects.filter(team_id=team_id, id__in=existing_source_issue_ids).delete()

            # Stamp the surviving row so deleting the latest source cannot move the cache watermark backward.
            target_updates: dict[str, object] = {"state_updated_at": timezone.now()}
            if last_received_at != target.last_received_at:
                target_updates["last_received_at"] = last_received_at
            if reopened:
                target_updates["status"] = ErrorTrackingIssue.Status.ACTIVE
                target_updates["resolved_at"] = None
                target_updates["resolved_until"] = None
            # Like ingestion, only an active issue moves its latest release, which is the cutoff for a resolve until a
            # new release. A target that does not end up active keeps its own.
            ends_active = reopened or target.status == ErrorTrackingIssue.Status.ACTIVE
            if latest is not None and latest is not target and ends_active:
                target_updates["latest_release_id"] = latest.latest_release_id
                target_updates["latest_release_created_at"] = latest.latest_release_created_at
            ErrorTrackingIssue.objects.filter(team_id=team_id, id=target_issue_id).update(**target_updates)
            # Sync the in-memory row to the locked truth, so a caller can snapshot the issue for
            # the reopened notification without reading it back, and never reports a status a
            # concurrent write moved before the lock.
            self.status = ErrorTrackingIssue.Status.ACTIVE if reopened else target_status
            self.last_received_at = last_received_at
            if reopened:
                self.resolved_at = None
                self.resolved_until = None

            _sync_error_tracking_issue_changes_on_commit(
                team_id=team_id, issue_ids=[target_issue_id], overrides=overrides
            )
            return ErrorTrackingIssueMergeOutcome(
                ErrorTrackingIssueMergeResult.MERGED,
                existing_source_issue_ids,
                reopened,
                previous_status=target_status,
            )

    def split(self, fingerprints: list[dict]) -> list["ErrorTrackingIssue"]:
        team_id = self.team_id
        own_fingerprints = set(
            ErrorTrackingIssueFingerprintV2.objects.filter(team_id=team_id, issue_id=self.id).values_list(
                "fingerprint", flat=True
            )
        )

        overrides: list[ErrorTrackingIssueFingerprintV2] = []
        new_issues: list[ErrorTrackingIssue] = []

        with transaction.atomic():
            for entry in fingerprints:
                fp = entry["fingerprint"]
                if fp not in own_fingerprints:
                    continue
                new_issue = ErrorTrackingIssue.objects.create(
                    team_id=team_id,
                    name=entry.get("name") or "Untitled issue",
                    description=entry.get("description"),
                )
                new_issues.append(new_issue)
                overrides.extend(
                    update_error_tracking_issue_fingerprints(team_id=team_id, issue_id=new_issue.id, fingerprints=[fp])
                )
            # Spike events are no longer meaningful after splitting since the issue composition changed
            ErrorTrackingSpikeEvent.objects.filter(team_id=team_id, issue_id=self.id).delete()
            issue_ids_to_sync = [self.id] + [issue.id for issue in new_issues]
            _sync_error_tracking_issue_changes_on_commit(
                team_id=team_id, issue_ids=issue_ids_to_sync, overrides=overrides
            )
        return new_issues


class ErrorTrackingExternalReference(UUIDTModel):
    issue = models.ForeignKey(
        ErrorTrackingIssue,
        on_delete=models.CASCADE,
        related_name="external_issues",
        related_query_name="external_issue",
    )
    integration = models.ForeignKey(Integration, on_delete=models.CASCADE, related_name="+")
    # DEPRECATED: provider can be fetched through the integration model
    provider = deprecate_field(models.TextField(null=True, blank=False))
    # DEPRECATED: ids should be placed inside the external_context json field
    external_id = deprecate_field(models.TextField(null=True, blank=False))
    external_context = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "posthog_errortrackingexternalreference"
        indexes = [
            # The Linear status sync looks up a workspace's references by ticket identifier on every
            # state change in that workspace, also for tickets that no reference links.
            models.Index(
                models.F("integration_id"),
                KeyTransform("id", "external_context"),
                name="et_extref_integration_ctx_id",
            ),
        ]


class ErrorTrackingIssueCohort(UUIDTModel):
    issue = models.ForeignKey(
        ErrorTrackingIssue,
        on_delete=models.CASCADE,
        related_name="cohorts",
    )
    cohort = models.ForeignKey("cohorts.Cohort", on_delete=models.CASCADE, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        # Create a virtual one-to-one relationship constraint we can release later if needed
        constraints = [models.UniqueConstraint(fields=["issue"], name="unique_cohort_for_issue")]
        db_table = "posthog_errortrackingissuecohort"


class ErrorTrackingIssueAssignment(UUIDTModel):
    issue = models.OneToOneField(ErrorTrackingIssue, on_delete=models.CASCADE, related_name="assignment")
    team = models.ForeignKey("posthog.Team", null=True, on_delete=models.CASCADE, db_index=False, related_name="+")
    user = models.ForeignKey("posthog.User", null=True, on_delete=models.CASCADE, related_name="+")
    # DEPRECATED: issues can only be assigned to users or roles
    role = models.ForeignKey("ee.Role", null=True, on_delete=models.CASCADE, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "posthog_errortrackingissueassignment"
        indexes = [
            models.Index(fields=["team_id"], name="posthog_et_assignment_team_idx"),
        ]


class ErrorTrackingIssueFingerprintV2(UUIDTModel):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    issue = models.ForeignKey(ErrorTrackingIssue, on_delete=models.CASCADE, related_name="fingerprints")
    fingerprint = models.TextField(null=False, blank=False)
    # current version of the id, used to sync with ClickHouse and collapse rows correctly for overrides ClickHouse table
    version = models.BigIntegerField(blank=True, default=0)
    first_seen = models.DateTimeField(null=True, auto_now_add=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            # The included columns are what the ingestion fingerprint lookup selects, so it
            # reads the index alone and never fetches from the heap.
            models.UniqueConstraint(
                fields=["team", "fingerprint"],
                include=["id", "issue", "version"],
                name="unique_fingerprint_for_team_covering",
            ),
        ]
        db_table = "posthog_errortrackingissuefingerprintv2"


def _normalize_source_issue_ids(*, issue_ids: Sequence[str | UUID], target_issue_id: UUID) -> list[UUID]:
    source_issue_ids: set[UUID] = set()
    for issue_id in issue_ids:
        normalized_issue_id = UUID(str(issue_id))
        if normalized_issue_id != target_issue_id:
            source_issue_ids.add(normalized_issue_id)
    return sorted(source_issue_ids, key=lambda issue_id: issue_id.hex)


@frozen
class _LockedMergeIssue:
    status: str
    resolved_until: str | None
    latest_release_id: UUID | None
    latest_release_created_at: datetime | None
    last_received_at: datetime | None


def _lock_merge_issues(
    *, team_id: int, target_issue_id: UUID, source_issue_ids: list[UUID]
) -> tuple[_LockedMergeIssue, dict[UUID, _LockedMergeIssue]] | None:
    """Row-lock the target and the sources that still exist, tolerating a partially stale selection.

    Returns None when the target issue itself is gone (nothing to merge into). Otherwise returns the
    target's locked state, and the subset of source ids that still exist mapped to their locked
    state — sources that disappeared before the lock (already merged, deleted, or lost to a
    concurrent merge) are dropped so the merge proceeds with what remains, instead of rejecting the
    whole request. Every state comes from the locked row, so a write that landed between the
    caller's read and the lock cannot be read as stale.
    """
    locked = {
        issue.id: _LockedMergeIssue(
            status=issue.status,
            resolved_until=issue.resolved_until,
            latest_release_id=issue.latest_release_id,
            latest_release_created_at=issue.latest_release_created_at,
            last_received_at=issue.last_received_at,
        )
        for issue in ErrorTrackingIssue.objects.select_for_update()
        .filter(team_id=team_id, id__in=[target_issue_id, *source_issue_ids])
        .order_by("id")
    }
    target = locked.get(target_issue_id)
    if target is None:
        return None

    return target, {issue_id: locked[issue_id] for issue_id in source_issue_ids if issue_id in locked}


def _target_reopens_on_merge(*, target: _LockedMergeIssue, sources: Iterable[_LockedMergeIssue]) -> bool:
    """Decide whether the merge target must go back to active.

    An active source carries a recurrence of the error, so a dormant target is not resolved
    any more. Suppressed targets stay suppressed, which is the same rule ingestion applies
    when a fingerprint links straight to an existing issue. A target resolved until a new
    release, with a latest release, also keeps ingestion's release rule: a source seen only in
    that release or older ones carries no recurrence. A source with no release history reopens
    it, as an exception without a release would.
    """
    if target.status in (ErrorTrackingIssue.Status.ACTIVE, ErrorTrackingIssue.Status.SUPPRESSED):
        return False
    active_sources = [source for source in sources if source.status == ErrorTrackingIssue.Status.ACTIVE]
    if (
        target.status != ErrorTrackingIssue.Status.RESOLVED
        or target.resolved_until != ErrorTrackingIssue.ResolvedUntil.NEW_RELEASE
        or target.latest_release_created_at is None
    ):
        return bool(active_sources)
    return any(
        source.latest_release_created_at is None or source.latest_release_created_at > target.latest_release_created_at
        for source in active_sources
    )


def _latest_release_on_merge(issues: Iterable[_LockedMergeIssue]) -> _LockedMergeIssue | None:
    """The merged issue's latest release is the newest that any of the merged issues was seen in."""
    with_release = [
        (issue.latest_release_created_at, issue) for issue in issues if issue.latest_release_created_at is not None
    ]
    if not with_release:
        return None
    return max(with_release, key=lambda dated: dated[0])[1]


def _adopt_source_assignee_on_merge(*, team_id: int, target_issue_id: UUID, source_issue_ids: list[UUID]) -> None:
    """Carry a single shared assignee from merged issues onto an unassigned target.

    Only fires when the target has no assignee and the sources resolve to exactly one
    distinct assignee — ambiguous (2+) or empty assignee sets leave the target untouched.
    Source issue ids are already team-scoped and row-locked by the caller.
    """
    if ErrorTrackingIssueAssignment.objects.filter(issue_id=target_issue_id).exists():
        return

    # Lock the source assignments so a concurrent assign can't commit a new assignee that we then
    # read as stale and delete via cascade — matches the fingerprint locking in merge().
    distinct_assignees = {
        (assignment.user_id, assignment.role_id)
        for assignment in ErrorTrackingIssueAssignment.objects.select_for_update().filter(issue_id__in=source_issue_ids)
    }
    if len(distinct_assignees) != 1:
        return

    user_id, role_id = next(iter(distinct_assignees))
    if user_id is None and role_id is None:
        return

    ErrorTrackingIssueAssignment.objects.create(
        team_id=team_id, issue_id=target_issue_id, user_id=user_id, role_id=role_id
    )


def _lock_expected_fingerprint_issue_ids(*, team_id: int, expected_fingerprint_issue_ids: dict[str, UUID]) -> bool:
    current_fingerprint_issue_ids = {
        row.fingerprint: row.issue_id
        for row in ErrorTrackingIssueFingerprintV2.objects.select_for_update()
        .filter(team_id=team_id, fingerprint__in=list(expected_fingerprint_issue_ids))
        .order_by("fingerprint", "id")
    }
    return current_fingerprint_issue_ids == expected_fingerprint_issue_ids


def _sync_error_tracking_issue_changes_on_commit(
    *, team_id: int, issue_ids: list[UUID], overrides: list[ErrorTrackingIssueFingerprintV2]
) -> None:
    """Queue the ClickHouse writes that mirror a committed merge or split.

    Both hooks are robust and swallow their own failure. The Postgres write has already
    committed when they run, and no caller can repair the sync by retrying: a second merge
    finds the sources gone and a second split finds the fingerprints moved. So a Kafka
    outage here must not raise. If it did, it would stop the hooks queued after it, which
    carry the merge activity entry and the reopened alert, and would turn a merge that did
    happen into an error for the caller.
    """

    def sync_fingerprint_overrides() -> None:
        try:
            update_error_tracking_issue_fingerprint_overrides(team_id=team_id, overrides=overrides)
        except Exception:
            logger.exception(
                "error_tracking_fingerprint_override_sync_failed",
                team_id=team_id,
                issue_ids=[str(issue_id) for issue_id in issue_ids],
            )

    def sync_issues() -> None:
        try:
            sync_issues_to_clickhouse(issue_ids=issue_ids, team_id=team_id)
        except Exception:
            logger.exception(
                "error_tracking_issue_sync_failed",
                team_id=team_id,
                issue_ids=[str(issue_id) for issue_id in issue_ids],
            )

    transaction.on_commit(sync_fingerprint_overrides, robust=True)
    transaction.on_commit(sync_issues, robust=True)


class ErrorTrackingRelease(UUIDTModel):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    # On upload, users can provide a hash of some key identifiers, e.g. "git repo, commit, branch"
    # or similar, which we guarantee to be unique. If a user doesn't provide a hash_id, we use the
    # id of the model - TODO - should this instead by a hash of the project and version?
    # Note - the "hash" here can be misleading - it's not a hash of the "contents" of the release, but
    # of some arbitrary set of identifiers. The set of symbol sets associated with a release is
    # allowed to change over time, without needing to modify this hash_id (this is to support e.g.
    # retrying uploads that failed in a bad CI job or something). It's purpose is
    # to provide clients with the ability to fetch a release object based on information they
    # have locally (like project name and version).
    hash_id = models.TextField(null=False, blank=False)
    created_at = models.DateTimeField(auto_now_add=True)
    version = models.TextField(null=False, blank=False)
    project = models.TextField(null=False, blank=False)  # For now, we may spin this out to a dedicated model later

    # Releases can have some metadata attached to them (like id, name, version,
    # commit, whatever), which we put onto exceptions if they're
    metadata = models.JSONField(null=True, blank=False)

    class Meta:
        indexes = [
            models.Index(fields=["team_id", "hash_id"]),
        ]

        constraints = [
            models.UniqueConstraint(fields=["team_id", "hash_id"], name="unique_release_hash_id_per_team"),
        ]
        db_table = "posthog_errortrackingrelease"


def symbol_set_cleanup_bucket_expression() -> models.Func:
    return models.Func(
        models.Func(models.F("id"), function="uuid_send", output_field=models.BinaryField()),
        models.Value(15),
        function="get_byte",
        output_field=models.IntegerField(),
    )


class ErrorTrackingSymbolSet(UUIDTModel):
    # Derived from the symbol set reference
    ref = models.TextField(null=False, blank=False)
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    # How we stored this symbol set, and where to look for it
    # These are null if we failed to find a symbol set for a given reference. We store a
    # row anyway, so if someone comes along later and uploads a symbol set for this reference,
    # we can know which frame resolution results below to drop.
    storage_ptr = models.TextField(null=True, blank=False)

    # If we failed to resolve this symbol set, we store the reason here, so
    # we can return the language-relevant error in the future.
    failure_reason = models.TextField(null=True, blank=True)
    content_hash = models.TextField(null=True, blank=False)

    # Symbol sets can have an associated release, if they were uploaded
    # with one
    release = models.ForeignKey(ErrorTrackingRelease, null=True, on_delete=models.CASCADE)

    # Retention deletes a symbol set once last_used falls outside its window. Two paths write it:
    # symbolication, when it loads the set, and a bulk upload, for every chunk id in the request.
    # The upload must write it because event release mode derives chunk ids from content, so one
    # row can serve many releases without symbolication ever touching it.
    last_used = models.DateTimeField(null=True, blank=True)

    def delete(self, *args, **kwargs):
        storage_ptr = self.storage_ptr
        with transaction.atomic():
            # We always keep resolved frames, as they're used in the UI
            self.errortrackingstackframe_set.filter(resolved=False).delete()
            super().delete(*args, **kwargs)

        # We'd rather have orphan objects in s3 than records in postgres that don't actually point
        # to anything, so we delete the rows and /then/ clean up the s3 object
        if storage_ptr:
            delete_symbol_set_contents(storage_ptr)

    class Meta:
        # No (team_id, ref) index here on purpose: `unique_ref_per_team` below already
        # provides one on the same columns, so a second is pure write and storage cost.
        indexes = [
            models.Index(
                symbol_set_cleanup_bucket_expression(),
                models.F("last_used"),
                models.F("created_at"),
                models.F("id"),
                name="et_symset_bucket_cleanup_idx",
            ),
        ]

        constraints = [
            models.UniqueConstraint(fields=["team_id", "ref"], name="unique_ref_per_team"),
        ]
        db_table = "posthog_errortrackingsymbolset"


class ErrorTrackingAssignmentRule(UUIDTModel):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    user = models.ForeignKey("posthog.User", null=True, on_delete=models.CASCADE, related_name="+")
    # DEPRECATED: issues can only be assigned to users or roles
    role = models.ForeignKey("ee.Role", null=True, on_delete=models.CASCADE, related_name="+")
    order_key = models.IntegerField(null=False, blank=False)
    bytecode = models.JSONField(null=False, blank=False)  # The bytecode of the rule
    filters = models.JSONField(null=False, blank=False)  # The json object describing the filter rule
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # If not null, the rule is disabled, for the reason listed
    # Structure is {"message": str, "issue": {}, properties: {}}. Everything except message is mostly for debugging purposes.
    disabled_data = models.JSONField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["team_id"]),
        ]
        db_table = "posthog_errortrackingassignmentrule"

        # TODO - I think this is strictly necessary, but I'm not gonna enforce it right now while we're iterating
        # constraints = [
        #     models.UniqueConstraint(fields=["team_id", "order_key"], name="unique_order_key_per_team"),
        # ]


class ErrorTrackingSeverityRule(TeamScopedRootMixin, UUIDTModel):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    filters = models.JSONField(null=False, blank=False)
    bytecode = models.JSONField(null=False, blank=False)
    severity = models.TextField(choices=ErrorTrackingIssue.Severity)
    order_key = models.IntegerField(null=False, blank=False)
    disabled_data = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posthog_errortrackingseverityrule"


def _issue_tag_rule_key() -> str:
    return f"rule_{uuid4().hex}"


class ErrorTrackingIssueTagRule(TeamScopedRootMixin, UUIDModel):
    """A team's issue tag, and the rule that applies its label.

    A property rule applies the label to a new issue when `bytecode` matches the issue's first event, and to another
    issue when the daily sweep finds a matching event of the past day. A decision model rule applies it to a new issue
    when the decision model answers yes to `question` about the issue's first event.
    """

    class Kind(models.TextChoices):
        PROPERTY = "property", "Property"
        DECISION_MODEL = "decision_model", "Decision model"

    # The unique constraint leads with team, so it serves the per-team rules read without a separate team index.
    team = models.ForeignKey(
        "posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+", db_index=False
    )
    key = models.CharField(max_length=64, default=_issue_tag_rule_key)
    label = models.CharField(max_length=128)
    description = models.TextField(blank=True, default="")
    # A name from contracts.IssueTagColor, which the API validates. Null shows the tag in a color that the frontend picks from its label.
    color = models.CharField(max_length=16, null=True, blank=True)
    kind = models.CharField(max_length=32, choices=Kind, default=Kind.PROPERTY, db_default=Kind.PROPERTY)
    # The yes/no question of a decision model rule. Empty for a property rule.
    question = models.TextField(blank=True, default="", db_default="")
    # A decision model rule stores an empty filter group and `[]` as bytecode. An empty filter group matches every
    # event, so code that runs a rule's filters or bytecode must select property rules only. The rule tagger disables
    # a rule whose bytecode is `[]`, so a decision model rule that reaches it labels no issue.
    filters = models.JSONField(null=False, blank=False)
    bytecode = models.JSONField(null=False, blank=False)
    # Stored on each answer as question_version, so an edit can tell old answers from new ones.
    version = models.PositiveSmallIntegerField(default=1)
    # The order of the rules in settings. A rule applies its own label, so the order never decides between rules.
    order_key = models.IntegerField(null=False, blank=False)
    disabled_data = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posthog_errortrackingissuetagrule"
        constraints = [
            models.UniqueConstraint(fields=["team", "key"], name="et_issue_tag_rule_team_key_unique"),
        ]


# A custom grouping rule works as follows:
# - Events are run against the filter code
# - If an event matches, the fingerprint of the event is set as "custom-rule:<rule_id>"
# - The rest of the issue processing happens as per usual, except that if the rule had an
#   associated assignment, that assignment is used, and the assignment rules are skipped.
#
# This means "custom issues" can still be merged and otherwise handled as you'd expect, just that
# the set of events that end up in them will be different from the default grouping rules.
class ErrorTrackingGroupingRule(UUIDTModel):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    bytecode = models.JSONField(null=False, blank=False)  # The bytecode of the rule
    filters = models.JSONField(null=False, blank=False)  # The json object describing the filter rule
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # If not null, the rule is disabled, for the reason listed
    # Structure is {"message": str, properties: {}}. Everything except message is mostly for debugging purposes.
    disabled_data = models.JSONField(null=True, blank=True)
    # Grouping rules are ordered, and greedily evaluated
    order_key = models.IntegerField(null=False, blank=False)

    # We allow grouping rules to also auto-assign, and if they do, assignment rules are ignored
    # in favour of the assignment of the grouping rule. Notably this differs from assignment rules
    # in so far as we permit all of these to be null
    user = models.ForeignKey("posthog.User", null=True, on_delete=models.CASCADE, related_name="+")
    # DEPRECATED: issues can only be assigned to users or roles
    role = models.ForeignKey("ee.Role", null=True, on_delete=models.CASCADE, related_name="+")

    # Users will probably find it convenient to be able to add a short description to grouping rules
    description = models.TextField(null=True)

    class Meta:
        indexes = [
            models.Index(fields=["team_id"]),
        ]
        db_table = "posthog_errortrackinggroupingrule"

        # TODO - I think this is strictly necessary, but I'm not gonna enforce it right now while we're iterating
        # constraints = [
        #     models.UniqueConstraint(fields=["team_id", "order_key"], name="unique_order_key_per_team"),
        # ]


class ErrorTrackingSuppressionRule(UUIDTModel):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    filters = models.JSONField(null=False, blank=False)  # The json object describing the filter rule
    bytecode = models.JSONField(null=True, blank=True)
    disabled_data = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # Suppression rules are ordered, and greedily evaluated
    order_key = models.IntegerField(null=False, blank=False)
    # Fraction of matching events to suppress (1.0 = all, 0.5 = half, etc.)
    sampling_rate = models.FloatField(null=False, default=1.0)
    # Set only on rows that a built-in filter switch manages. Users cannot edit these rows directly.
    built_in_key = models.CharField(max_length=64, null=True, blank=True)
    # Hash of the definition filters behind this row, so the refresh workflow finds rows whose definition changed.
    built_in_hash = models.CharField(max_length=64, null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["team_id"]),
        ]
        constraints = [
            # built_in_key leads so the cross-team refresh of stale rows can use this index too.
            models.UniqueConstraint(
                fields=["built_in_key", "team"],
                condition=models.Q(built_in_key__isnull=False),
                name="et_supp_rule_built_in_key_uniq",
            ),
        ]
        db_table = "posthog_errortrackingsuppressionrule"

        # TODO - I think this is strictly necessary, but I'm not gonna enforce it right now while we're iterating
        # constraints = [
        #     models.UniqueConstraint(fields=["team_id", "order_key"], name="unique_order_key_per_team"),
        # ]


class ErrorTrackingBypassRule(UUIDTModel):
    # Bypass rules exempt matching exception events from rate limiting. When an incoming event
    # matches an enabled rule, Cymbal keeps it and charges no rate-limit tokens (neither the
    # per-issue nor the project bucket), recording a "bypassed" status instead of
    # "allowed"/"rate_limited". They are evaluated only inside the rate-limiting stage and never
    # affect suppression, which runs earlier.
    # db_constraint=False keeps the create lock-free on posthog_team (a hot table); team scoping
    # is enforced at the ORM layer and Cymbal reads by team_id via raw SQL.
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    filters = models.JSONField(null=False, blank=False)  # The json object describing the filter rule
    bytecode = models.JSONField(null=True, blank=True)
    disabled_data = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # Bypass rules are ordered, and greedily evaluated
    order_key = models.IntegerField(null=False, blank=False)

    class Meta:
        indexes = [
            models.Index(fields=["team_id"]),
        ]
        db_table = "posthog_errortrackingbypassrule"


class ErrorTrackingAutoCaptureControls(UUIDTModel):
    """
    Controls for error tracking autocapture behavior.
    Defines sample rates, feature flag linkage, and URL/event-based triggers.
    Each team can have one set of controls per library (SDK).
    """

    class MatchType(models.TextChoices):
        ALL = "all"
        ANY = "any"

    class Library(models.TextChoices):
        WEB = "web"

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    library = models.CharField(max_length=24, choices=Library, null=False, blank=False, default=Library.WEB)

    match_type = models.CharField(max_length=24, choices=MatchType, null=False, blank=False, default=MatchType.ALL)

    sample_rate = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        null=False,
        blank=False,
        default=Decimal(1),
        validators=[MinValueValidator(Decimal(0)), MaxValueValidator(Decimal(1))],
    )

    linked_feature_flag = models.JSONField(null=True, blank=True)
    event_triggers = ArrayField(models.TextField(null=True, blank=True), default=list, blank=True, null=True)
    url_triggers = ArrayField(models.JSONField(null=True, blank=True), default=list, blank=True, null=True)
    url_blocklist = ArrayField(models.JSONField(null=True, blank=True), default=list, blank=True, null=True)

    class Meta:
        db_table = "posthog_errortrackingautocapturecontrols"
        indexes = [
            models.Index(fields=["team_id"]),
        ]
        constraints = [
            models.UniqueConstraint(fields=["team", "library"], name="unique_controls_per_team_library"),
        ]


class ErrorTrackingStackFrame(UUIDTModel):
    # Produced by a raw frame
    raw_id = models.TextField(null=False, blank=False)
    # Raw frames could be resolved into multiple frames after demangling because of compilation process
    part = models.IntegerField(null=False, default=0)
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    symbol_set = models.ForeignKey("ErrorTrackingSymbolSet", on_delete=models.SET_NULL, null=True)
    contents = models.JSONField(null=False, blank=False)
    resolved = models.BooleanField(null=False, blank=False)
    # The context around the frame, +/- a few lines, if we can get it
    context = models.JSONField(null=True, blank=True)

    class Meta:
        indexes = [
            # Recent-frames-per-team scans, such as the source maps recommendation. Without
            # created_at in the index, a 24h window has to visit every frame the team ever stored.
            models.Index(fields=["team", "created_at"], name="et_frame_team_created_at_idx"),
        ]

        constraints = [
            models.UniqueConstraint(fields=["team_id", "raw_id", "part"], name="unique_team_id_raw_id_part"),
        ]

        db_table = "posthog_errortrackingstackframe"


# DEPRECATED: Use ErrorTrackingIssue instead
class ErrorTrackingGroup(UUIDTModel):
    class Status(models.TextChoices):
        ARCHIVED = "archived", "Archived"
        ACTIVE = "active", "Active"
        RESOLVED = "resolved", "Resolved"
        PENDING_RELEASE = "pending_release", "Pending release"

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True, blank=True)
    fingerprint: ArrayField = ArrayField(models.TextField(null=False, blank=False), null=False, blank=False)
    merged_fingerprints: ArrayField = ArrayField(
        ArrayField(models.TextField(null=False, blank=False), null=False, blank=False),
        null=False,
        blank=False,
        default=list,
    )
    status = models.CharField(max_length=40, choices=Status, default=Status.ACTIVE, null=False)
    assignee = models.ForeignKey("posthog.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        db_table = "posthog_errortrackinggroup"


# DEPRECATED: Use ErrorTrackingIssueFingerprintV2 instead
class ErrorTrackingIssueFingerprint(models.Model):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_index=False, related_name="+")
    issue = models.ForeignKey(ErrorTrackingGroup, on_delete=models.CASCADE)
    fingerprint = models.TextField(null=False, blank=False)
    # current version of the id, used to sync with ClickHouse and collapse rows correctly for overrides ClickHouse table
    version = models.BigIntegerField(blank=True, default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["team", "fingerprint"], name="unique fingerprint for team")]
        db_table = "posthog_errortrackingissuefingerprint"


def resolve_fingerprints_for_issues(team_id: int, issue_ids: list[str]) -> list[str]:
    return list(
        ErrorTrackingIssueFingerprintV2.objects.filter(team_id=team_id, issue_id__in=issue_ids).values_list(
            "fingerprint", flat=True
        )
    )


def update_error_tracking_issue_fingerprints(
    team_id: int, issue_id: str | UUID, fingerprints: list[str]
) -> list[ErrorTrackingIssueFingerprintV2]:
    if not fingerprints:
        return []

    return list(
        # nosemgrep: python.django.security.audit.raw-query.avoid-raw-sql (parameterized via params list)
        ErrorTrackingIssueFingerprintV2.objects.raw(
            """
                UPDATE posthog_errortrackingissuefingerprintv2
                SET version = version + 1, issue_id = %s
                WHERE team_id = %s AND fingerprint = ANY(%s)
                RETURNING fingerprint, version, issue_id, id
            """,
            [issue_id, team_id, fingerprints],
        )
    )


def update_error_tracking_issue_fingerprint_overrides(
    team_id: int, overrides: list[ErrorTrackingIssueFingerprintV2]
) -> None:
    for override in overrides:
        override_error_tracking_issue_fingerprint(
            team_id=team_id, fingerprint=override.fingerprint, issue_id=override.issue_id, version=override.version
        )


def override_error_tracking_issue_fingerprint(
    team_id: int,
    fingerprint: str,
    issue_id: UUID,
    version=0,
    is_deleted: bool = False,
) -> None:
    p = ClickhouseProducer()
    p.produce(
        topic=KAFKA_ERROR_TRACKING_ISSUE_FINGERPRINT,
        sql=INSERT_ERROR_TRACKING_ISSUE_FINGERPRINT_OVERRIDES,
        data={
            "team_id": team_id,
            "fingerprint": fingerprint,
            "issue_id": str(issue_id),
            "version": version,
            "is_deleted": int(is_deleted),
        },
    )


DEPRECATED_CLICKHOUSE_STATUSES = frozenset(
    {ErrorTrackingIssue.Status.ARCHIVED, ErrorTrackingIssue.Status.PENDING_RELEASE}
)


def _clickhouse_status(issue_status: str) -> str:
    if issue_status in DEPRECATED_CLICKHOUSE_STATUSES:
        return ErrorTrackingIssue.Status.RESOLVED
    return issue_status


def sync_issues_to_clickhouse(*, issue_ids: list, team_id: int) -> None:
    if not issue_ids:
        return

    issues = {
        i.id: i
        for i in ErrorTrackingIssue.objects.filter(id__in=issue_ids, team_id=team_id).select_related("assignment")
    }
    fingerprints = ErrorTrackingIssueFingerprintV2.objects.filter(issue_id__in=issue_ids, team_id=team_id)

    producer = ClickhouseProducer()
    version = int(
        time.time() * 1000
    )  # ReplacingMergeTree version — match rust/cymbal FingerprintIssueState::new (Utc::now().timestamp_millis())

    for fp in fingerprints:
        issue = issues.get(fp.issue_id)
        if issue is None:
            continue

        assignment = getattr(issue, "assignment", None)
        assigned_user_id: int | None = None
        assigned_role_id: str | None = None
        if assignment is not None:
            if assignment.user_id:
                assigned_user_id = assignment.user_id
            elif assignment.role_id:
                assigned_role_id = str(assignment.role_id)

        first_seen_raw = fp.first_seen or issue.created_at
        first_seen = format_clickhouse_timestamp(first_seen_raw) if first_seen_raw else None
        producer.produce(
            sql=INSERT_ERROR_TRACKING_FINGERPRINT_ISSUE_STATE,
            topic=KAFKA_ERROR_TRACKING_FINGERPRINT_ISSUE_STATE,
            data={
                "fingerprint": fp.fingerprint,
                "issue_id": str(issue.id),
                "team_id": team_id,
                "issue_name": issue.name,
                "issue_description": issue.description,
                "issue_status": _clickhouse_status(issue.status),
                "issue_severity": issue.severity,
                "assigned_user_id": assigned_user_id,
                "assigned_role_id": assigned_role_id,
                "first_seen": first_seen,
                "is_deleted": 0,
                "version": version,
            },
        )


def delete_symbol_set_contents(upload_path: str) -> None:
    if settings.OBJECT_STORAGE_ENABLED:
        object_storage.delete(file_name=upload_path)
    else:
        raise ValidationError(
            code="object_storage_required",
            detail="Object storage must be available to delete source maps.",
        )


def delete_symbol_set_contents_many(upload_paths: list[str]) -> list[str]:
    if settings.OBJECT_STORAGE_ENABLED:
        return object_storage.delete_objects(file_names=upload_paths)
    else:
        raise ValidationError(
            code="object_storage_required",
            detail="Object storage must be available to delete source maps.",
        )


class ErrorTrackingSpikeDetectionConfig(models.Model):
    team = models.OneToOneField(
        "posthog.Team",
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="error_tracking_spike_detection_config",
    )
    snooze_duration_minutes = models.IntegerField(default=10)
    multiplier = models.IntegerField(default=10)
    threshold = models.IntegerField(default=500)

    class Meta:
        db_table = "posthog_errortrackingspikedetectionconfig"


class ErrorTrackingSettings(models.Model):
    team = models.OneToOneField(
        "posthog.Team",
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="error_tracking_settings",
    )
    adaptive_ingestion_enabled = models.BooleanField(default=False, db_default=False)
    project_rate_limit_value = models.IntegerField(null=True, blank=True)
    project_rate_limit_bucket_size_minutes = models.IntegerField(null=True, blank=True)
    per_issue_rate_limit_value = models.IntegerField(null=True, blank=True)
    per_issue_rate_limit_bucket_size_minutes = models.IntegerField(null=True, blank=True)
    ai_issue_summaries_enabled = models.BooleanField(default=False, db_default=False)
    auto_resolve_after_days = models.PositiveSmallIntegerField(null=True, blank=True)

    class Meta:
        db_table = "posthog_errortrackingsettings"


class ErrorTrackingSpikeEvent(UUIDModel):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    issue = models.ForeignKey(ErrorTrackingIssue, on_delete=models.CASCADE, related_name="spike_events")
    detected_at = models.DateTimeField()
    computed_baseline = models.FloatField()
    current_bucket_value = models.IntegerField()

    class Meta:
        db_table = "posthog_errortrackingspikeevent"
        indexes = [
            models.Index(fields=["team", "-detected_at"]),
            models.Index(fields=["issue", "-detected_at"]),
            models.Index(fields=["-detected_at"]),
        ]


class ErrorTrackingRecommendation(UUIDTModel):
    """Materialized recommendation for a team, computed asynchronously via Celery."""

    class Status(models.TextChoices):
        READY = "ready", "Ready"
        COMPUTING = "computing", "Computing"

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="error_tracking_recommendations")
    # Recommendation type identifier — kept as a free-form CharField rather than a TextChoices enum
    # so adding new recommendations doesn't require a Django migration each time
    type = models.CharField(max_length=64)
    meta = models.JSONField(default=dict, blank=True)
    computed_at = models.DateTimeField(null=True, blank=True)
    dismissed_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=16, choices=Status, default=Status.READY)
    status_changed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posthog_errortrackingrecommendation"
        constraints = [
            models.UniqueConstraint(fields=["team", "type"], name="unique_error_tracking_recommendation_per_team_type"),
        ]


class ErrorTrackingAlert(TeamScopedRootMixin, UUIDTModel):
    """Alert configuration for issue lifecycle notifications.

    Triggers are opt-in thread openers: they decide which lifecycle transitions start
    a notification thread for an issue. Once a thread exists, every later lifecycle
    update for that issue is delivered into it as a reply without further trigger or
    filter evaluation, so new reply kinds are enabled for existing alerts with no
    migration (see ErrorTrackingAlertThread).
    """

    class Trigger(models.TextChoices):
        ISSUE_CREATED = "issue_created", "Issue created"
        ISSUE_REOPENED = "issue_reopened", "Issue reopened"
        ISSUE_SPIKING = "issue_spiking", "Issue spiking"
        ISSUE_ASSIGNED = "issue_assigned", "Issue assigned"

    # db_constraint=False keeps creates lock-free on hot tables (posthog_team / posthog_user);
    # team scoping is enforced at the ORM layer via TeamScopedRootMixin.
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    name = models.TextField()
    enabled = models.BooleanField(default=True)
    triggers = models.JSONField(default=list)  # list of Trigger values
    # Same property-filter shape hog functions store, with the compiled HogQL bytecode
    # embedded under "bytecode" (see products.cdp.backend.filters.compile_filters_bytecode).
    filters = models.JSONField(default=dict, blank=True)
    # Minimum seconds between thread-opening notifications per (alert, issue).
    # Replies into an existing thread are never throttled. 0 disables the throttle.
    throttle_seconds = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="+",
        null=True,
        blank=True,
        db_constraint=False,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posthog_errortrackingalert"
        indexes = [
            models.Index(fields=["team", "enabled"], name="idx_et_alert_team_enabled"),
        ]


# nosemgrep: tuple-return-prefer-dataclass -- Django's `choices` contract is (value, label) pairs.
def error_tracking_alert_channel_type_choices() -> list[tuple[str, str]]:
    # Callable choices: adding a channel later must not generate an AlterField migration.
    return [(str(value), str(label)) for value, label in ErrorTrackingAlertDestination.ChannelType.choices]


class ErrorTrackingAlertDestination(TeamScopedRootMixin, UUIDTModel):
    """One delivery target of an alert.

    The alert's triggers and filters are evaluated once per lifecycle transition and
    the outcome fans out to every destination, so per-destination state (threads,
    delivery results) hangs off this row rather than the alert.
    """

    class ChannelType(models.TextChoices):
        # Additional channels (email, in-app, webhook) are planned; only rows with
        # currently supported channel types are ever created through the API.
        SLACK = "slack", "Slack"

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    alert = models.ForeignKey(ErrorTrackingAlert, on_delete=models.CASCADE, related_name="destinations")
    channel_type = models.TextField(choices=error_tracking_alert_channel_type_choices)
    integration = models.ForeignKey(Integration, on_delete=models.SET_NULL, related_name="+", null=True, blank=True)
    # Channel-specific delivery settings, e.g. {"channel": "C0123", "channel_name": "#alerts"} for Slack
    config = models.JSONField(default=dict, blank=True)
    # Delivery outcome record: visibility only, nothing auto-disables a failing
    # destination (per the alerting RFC that stays an open question).
    last_delivered_at = models.DateTimeField(null=True, blank=True)
    last_failure_at = models.DateTimeField(null=True, blank=True)
    # db_default keeps inserts from pods that predate these columns valid during a
    # rolling deploy; Django would otherwise drop the database default after backfill.
    last_error = models.TextField(blank=True, default="", db_default="")
    consecutive_failures = models.PositiveIntegerField(default=0, db_default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posthog_errortrackingalertdestination"


class ErrorTrackingAlertThread(TeamScopedRootMixin, UUIDTModel):
    """Delivery state for one (alert, issue, destination) conversation.

    Maps an issue to the externally posted notification (e.g. a Slack message) so
    lifecycle updates can be delivered as replies to the original message instead
    of new fire-and-forget notifications. The unique constraint dedupes the row;
    `pending_notification_id` is the send claim: concurrent deliveries serialize on
    it so only one posts at a time, and the loser retries into the winner's thread.
    """

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    alert = models.ForeignKey(ErrorTrackingAlert, on_delete=models.CASCADE, related_name="threads")
    issue = models.ForeignKey(ErrorTrackingIssue, on_delete=models.CASCADE, related_name="alert_threads")
    destination = models.ForeignKey(ErrorTrackingAlertDestination, on_delete=models.CASCADE, related_name="threads")
    # External message reference, e.g. {"channel": "C0123", "ts": "1234.5678"} for Slack
    external_ref = models.JSONField(default=dict, blank=True)
    # The root message's headline. It is the thread's identity: status transitions
    # edit the root in place but never change the headline.
    root_headline = models.TextField(blank=True, default="")
    # UUIDs of recently delivered lifecycle notifications (newest last, capped by the
    # delivery activity) so Temporal retries don't duplicate notifications.
    delivered_notification_ids = models.JSONField(default=list, blank=True)
    # Notification currently posting to this thread, with the claim time so a holder
    # that died before saving is treated as stale instead of wedging the thread.
    pending_notification_id = models.CharField(max_length=64, null=True, blank=True)
    pending_claimed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posthog_errortrackingalertthread"
        constraints = [
            models.UniqueConstraint(
                fields=["alert", "issue", "destination"], name="unique_error_tracking_alert_thread"
            ),
        ]


class ErrorTrackingIssueChange(TeamScopedRootMixin, UUIDModel):
    """One change to an issue, written in the same transaction as the change itself.

    Rows are an outbox: a dispatcher claims rows where `dispatched_at` is null and
    fans them out to alerts and automations, so a change that commits is never lost.
    The row id is also the notification id, so delivery retries stay idempotent per change.

    `snapshot` holds the watched issue fields after the change, so consumers never read
    the issue row, which can change again or be merged away before dispatch. `data`
    holds only what the snapshot cannot: its shape depends on `kind` and is defined by
    the payload types in logic/issue_changes.py.
    """

    class Kind(models.TextChoices):
        CREATED = "created", "Created"
        STATUS_CHANGED = "status_changed", "Status changed"
        ASSIGNEE_CHANGED = "assignee_changed", "Assignee changed"
        SEVERITY_CHANGED = "severity_changed", "Severity changed"
        NAME_CHANGED = "name_changed", "Name changed"
        MERGED = "merged", "Merged"
        SPLIT = "split", "Split"
        # An observation, not a change: nothing on the issue changes. It is here because
        # spike alerts open notification threads like the changes above.
        SPIKING = "spiking", "Spiking"

    class ActorType(models.TextChoices):
        INGESTION = "ingestion", "Ingestion"
        USER = "user", "User"
        AUTOMATION = "automation", "Automation"

    # db_constraint=False keeps inserts lock-free on posthog_team (a hot table);
    # team scoping is enforced at the ORM layer via TeamScopedRootMixin.
    # idx_et_issue_change_issue leads with team, so the default foreign key index is redundant.
    team = models.ForeignKey(
        "posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False, db_index=False
    )
    # Not a foreign key: the history of a merged issue must outlive the issue row.
    issue_id = models.UUIDField()
    kind = models.TextField(choices=Kind)
    data = models.JSONField(default=dict, db_default={})
    snapshot = models.JSONField(default=dict, db_default={})
    # One id per user action, ingestion transaction or automation run. Rows of one
    # operation are delivered together, e.g. a resolve and an assign in one request.
    operation_id = models.UUIDField()
    bulk = models.BooleanField(default=False, db_default=False)
    actor_type = models.TextField(choices=ActorType)
    # Plain ids, not foreign keys: the history must outlive deleted users and automations.
    actor_user_id = models.IntegerField(null=True, blank=True)
    actor_automation_id = models.UUIDField(null=True, blank=True)
    # The change that caused this one, when an automation reacts to an earlier change.
    causation_id = models.UUIDField(null=True, blank=True)
    # Length of the automation chain that led here. Dispatch stops chains past a limit.
    depth = models.PositiveSmallIntegerField(default=0, db_default=0)
    # Reference to the exception that caused an ingestion change. The event itself stays in ClickHouse.
    event_uuid = models.UUIDField(null=True, blank=True)
    event_timestamp = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_default=Now())
    dispatched_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "posthog_errortrackingissuechange"
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(actor_type="ingestion", actor_user_id__isnull=True, actor_automation_id__isnull=True)
                    | models.Q(actor_type="user", actor_user_id__isnull=False, actor_automation_id__isnull=True)
                    | models.Q(actor_type="automation", actor_user_id__isnull=True, actor_automation_id__isnull=False)
                ),
                name="et_issue_change_actor_matches_type",
            ),
        ]
        indexes = [
            # Outbox claim. Stays small because rows are dispatched within seconds.
            models.Index(
                fields=["created_at"],
                name="idx_et_issue_change_pending",
                condition=models.Q(dispatched_at__isnull=True),
            ),
            models.Index(fields=["team", "issue_id", "created_at"], name="idx_et_issue_change_issue"),
            # A team's recent changes, which each platform alert check reads every minute.
            models.Index(fields=["team", "created_at"], name="idx_et_issue_change_team_time"),
            # Retention cleanup.
            models.Index(fields=["created_at"], name="idx_et_issue_change_created"),
        ]


class ErrorTrackingIssueSummary(TeamScopedRootMixin, UUIDModel):
    """The model-written summary of one issue, written only when the issue is created and never regenerated.

    `input_hash` identifies the inputs the summary was written from. Nothing compares it with current inputs.
    """

    # db_constraint=False keeps inserts lock-free on posthog_team (a hot table);
    # team scoping is enforced at the ORM layer via TeamScopedRootMixin.
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    issue = models.OneToOneField(ErrorTrackingIssue, on_delete=models.CASCADE, related_name="summary")
    content = models.JSONField()
    input_hash = models.CharField(max_length=64)
    model = models.CharField(max_length=128)
    generated_at = models.DateTimeField()
    # Set to `generated_at` when the summary is written, because nothing checks a stored summary against its inputs.
    checked_at = models.DateTimeField()

    class Meta:
        db_table = "posthog_errortrackingissuesummary"


class ErrorTrackingIssueTag(TeamScopedRootMixin, UUIDModel):
    """The answer to one tag question about an issue.

    A row holds only the answer of the highest-ranked tagger that answered, so write it through
    logic/issue_tags/writer.py. Only a true `value` applies the label. A missing row, a false `value` and a null
    `value` all mean no label.
    """

    class Source(models.TextChoices):
        MANUAL = "manual", "Manual"
        RULE = "rule", "Rule"
        JEV = "jev", "Jev"

    # db_constraint=False keeps inserts lock-free on hot tables (posthog_team / posthog_user);
    # team scoping is enforced at the ORM layer via TeamScopedRootMixin.
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    # The unique constraint leads with issue, so the default foreign key index is redundant.
    issue = models.ForeignKey(ErrorTrackingIssue, on_delete=models.CASCADE, related_name="tags", db_index=False)
    key = models.CharField(max_length=64)
    value = models.BooleanField(null=True)
    probability = models.FloatField(null=True)
    source = models.CharField(max_length=32, choices=Source)
    # The model or rule that made the answer, so a change to it can trigger a re-run.
    model = models.CharField(max_length=128, null=True)
    question_version = models.PositiveSmallIntegerField()
    set_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="+",
        null=True,
        db_constraint=False,
        db_index=False,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posthog_errortrackingissuetag"
        constraints = [
            models.UniqueConstraint(fields=["issue", "key"], name="et_issue_tag_issue_key_unique"),
        ]
        indexes = [
            # Serves the SET_NULL update when a user is deleted. Answers from automated taggers have no
            # person, so the index leaves them out.
            models.Index(fields=["set_by"], name="et_issue_tag_set_by", condition=models.Q(set_by__isnull=False)),
        ]
