from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event
from uuid import UUID, uuid4

import pytest
import time_machine
from posthog.test.base import BaseTest, NonAtomicBaseTest
from unittest.mock import patch

from django.db import close_old_connections, connection, transaction
from django.db.utils import IntegrityError

from parameterized import parameterized

from posthog.models import Team, User
from posthog.test.waiting import wait_until

from products.error_tracking.backend.hogql_queries.issue_state_overlay import latest_issue_state_watermark
from products.error_tracking.backend.logic import team_flags
from products.error_tracking.backend.logic.issue_tags import writer
from products.error_tracking.backend.logic.issue_tags.flag import ISSUE_TAGS_FLAG
from products.error_tracking.backend.logic.issue_tags.registry import IssueTagDefinition, JevTaggerConfig
from products.error_tracking.backend.logic.issue_tags.taggers.base import TagAnswer
from products.error_tracking.backend.models import (
    ErrorTrackingIssue,
    ErrorTrackingIssueAssignment,
    ErrorTrackingIssueFingerprintV2,
    ErrorTrackingIssueMergeResult,
    ErrorTrackingIssueTag,
    ErrorTrackingSpikeEvent,
    ErrorTrackingSymbolSet,
)

OLDER_RELEASE = datetime(2025, 1, 1, tzinfo=UTC)
NEWER_RELEASE = datetime(2025, 2, 1, tzinfo=UTC)

JEV_TAG = IssueTagDefinition(
    key="cause_in_trace",
    label="Cause in trace",
    description="",
    question_version=1,
    enabled_flag=ISSUE_TAGS_FLAG,
    taggers=(JevTaggerConfig(instructions="Is the cause in the trace?", yes_at=0.7, no_at=0.3),),
)


class ErrorTrackingIssueTestMixin:
    team: Team

    def create_issue(self, fingerprints: list[str]) -> ErrorTrackingIssue:
        issue = ErrorTrackingIssue.objects.create(team=self.team)
        for fingerprint in fingerprints:
            ErrorTrackingIssueFingerprintV2.objects.create(team=self.team, issue=issue, fingerprint=fingerprint)
        return issue


class TestErrorTracking(ErrorTrackingIssueTestMixin, BaseTest):
    def test_defaults(self):
        issue = ErrorTrackingIssue.objects.create(team=self.team)

        assert issue.status == "active"
        assert issue.name is None

    def test_basic_merge(self):
        issue_one = self.create_issue(["fingerprint_one"])
        issue_two = self.create_issue(["fingerprint_two"])

        issue_two.merge(issue_ids=[issue_one.id])

        # remaps the first fingerprint to the second issue
        assert ErrorTrackingIssueFingerprintV2.objects.filter(issue_id=issue_two.id).count() == 2
        # bumps the version
        override = ErrorTrackingIssueFingerprintV2.objects.filter(fingerprint="fingerprint_one").first()
        assert override
        assert override.version == 1

        # deletes issue one
        assert ErrorTrackingIssue.objects.count() == 1

    def test_merge_keeps_state_watermark_monotonic(self):
        target = self.create_issue(["fingerprint_target"])
        source = self.create_issue(["fingerprint_source"])

        source_stamp = datetime(2022, 1, 10, 12, 0, tzinfo=UTC)
        ErrorTrackingIssue.objects.filter(id=source.id).update(state_updated_at=source_stamp)
        assert latest_issue_state_watermark(self.team.id) == source_stamp

        with time_machine.travel("2022-01-10T12:05:00", tick=False):
            assert target.merge(issue_ids=[source.id]).result == ErrorTrackingIssueMergeResult.MERGED

        target.refresh_from_db()
        assert target.state_updated_at == datetime(2022, 1, 10, 12, 5, tzinfo=UTC)
        watermark = latest_issue_state_watermark(self.team.id)
        assert watermark is not None and watermark >= source_stamp

    def test_merge_multiple_times(self):
        issue_one = self.create_issue(["fingerprint_one"])
        issue_two = self.create_issue(["fingerprint_two"])
        issue_three = self.create_issue(["fingerprint_three"])

        issue_two.merge(issue_ids=[issue_one.id])
        issue_three.merge(issue_ids=[issue_two.id])

        # only the third issue remains
        assert ErrorTrackingIssue.objects.count() == 1
        # all fingerprints point to the third issue
        assert ErrorTrackingIssueFingerprintV2.objects.filter(issue_id=issue_three.id).count() == 3

        # bumps versions of the merged issues correct number of times
        override = ErrorTrackingIssueFingerprintV2.objects.filter(fingerprint="fingerprint_one").first()
        assert override
        assert override.version == 2
        override = ErrorTrackingIssueFingerprintV2.objects.filter(fingerprint="fingerprint_two").first()
        assert override
        assert override.version == 1

    @parameterized.expand(
        [
            ("resolved", "active", "active"),
            ("pending_release", "active", "active"),
            ("archived", "active", "active"),
            # A suppressed issue stays suppressed, which is what ingestion does on a direct link.
            ("suppressed", "active", "suppressed"),
            ("active", "active", "active"),
            # No source is seeing the error any more, so the target has no recurrence to report.
            ("resolved", "resolved", "resolved"),
        ]
    )
    def test_merge_reopens_a_dormant_target(self, target_status: str, source_status: str, expected_status: str):
        source = self.create_issue(["fingerprint_one"])
        target = self.create_issue(["fingerprint_two"])
        ErrorTrackingIssue.objects.filter(id=source.id).update(status=source_status)
        target.status = target_status
        target.resolved_at = datetime(2025, 1, 1, tzinfo=UTC)
        target.save(update_fields=["status", "resolved_at"])
        reopened = expected_status != target_status

        target.merge(issue_ids=[source.id])

        assert (target.status, target.resolved_at is None) == (expected_status, reopened)
        target.refresh_from_db()
        assert (target.status, target.resolved_at is None) == (expected_status, reopened)

    @parameterized.expand(
        [
            ("source_from_an_older_release", "new_release", NEWER_RELEASE, "active", OLDER_RELEASE, "resolved"),
            ("source_from_the_same_release", "new_release", NEWER_RELEASE, "active", NEWER_RELEASE, "resolved"),
            ("source_from_a_newer_release", "new_release", OLDER_RELEASE, "active", NEWER_RELEASE, "active"),
            ("source_without_release_history", "new_release", NEWER_RELEASE, "active", None, "active"),
            ("target_without_release_history", "new_release", None, "active", OLDER_RELEASE, "active"),
            ("resolved_until_next_occurrence", "next_occurrence", NEWER_RELEASE, "active", OLDER_RELEASE, "active"),
            ("resolved_before_modes_were_recorded", None, NEWER_RELEASE, "active", OLDER_RELEASE, "active"),
            (
                "resolved_source_from_a_newer_release",
                "new_release",
                OLDER_RELEASE,
                "resolved",
                NEWER_RELEASE,
                "resolved",
            ),
        ]
    )
    def test_merge_into_a_resolved_issue_follows_its_resolve_mode(
        self,
        _name: str,
        resolved_until: str | None,
        target_release: datetime | None,
        source_status: str,
        source_release: datetime | None,
        expected_status: str,
    ) -> None:
        source = self.create_issue(["fingerprint_one"])
        target = self.create_issue(["fingerprint_two"])
        ErrorTrackingIssue.objects.filter(id=source.id).update(
            status=source_status,
            latest_release_id=uuid4() if source_release else None,
            latest_release_created_at=source_release,
        )
        ErrorTrackingIssue.objects.filter(id=target.id).update(
            status="resolved",
            resolved_at=datetime(2025, 3, 1, tzinfo=UTC),
            resolved_until=resolved_until,
            latest_release_id=uuid4() if target_release else None,
            latest_release_created_at=target_release,
        )
        target.refresh_from_db()

        target.merge(issue_ids=[source.id])

        target.refresh_from_db()
        reopened = expected_status == "active"
        assert (target.status, target.resolved_at is None, target.resolved_until is None) == (
            expected_status,
            reopened,
            reopened or resolved_until is None,
        )
        expected_release = (
            max((release for release in (target_release, source_release) if release is not None), default=None)
            if reopened
            else target_release
        )
        assert target.latest_release_created_at == expected_release

    def test_merging_multiple_issues_at_once(self):
        issue_one = self.create_issue(["fingerprint_one"])
        issue_two = self.create_issue(["fingerprint_two"])
        issue_three = self.create_issue(["fingerprint_three"])

        issue_three.merge(issue_ids=[issue_one.id, issue_two.id])

        assert ErrorTrackingIssueFingerprintV2.objects.filter(issue_id=issue_three.id).count() == 3

    def test_merge_drops_stale_source_and_merges_the_rest(self):
        issue_one = self.create_issue(["fingerprint_one"])
        issue_two = self.create_issue(["fingerprint_two"])
        stale_issue_id = self.create_issue(["fingerprint_three"]).id
        ErrorTrackingIssue.objects.filter(id=stale_issue_id).delete()

        outcome = issue_two.merge(issue_ids=[issue_one.id, stale_issue_id])
        assert outcome.result == ErrorTrackingIssueMergeResult.MERGED
        assert outcome.merged_issue_ids == [issue_one.id]

        # The still-present source is merged into the target even though a sibling source was stale
        assert not ErrorTrackingIssue.objects.filter(id=issue_one.id).exists()
        assert ErrorTrackingIssueFingerprintV2.objects.get(fingerprint="fingerprint_one").issue_id == issue_two.id
        assert ErrorTrackingIssueFingerprintV2.objects.filter(issue_id=issue_two.id).count() == 2

    def test_merge_all_sources_stale_is_noop(self):
        issue_two = self.create_issue(["fingerprint_two"])
        stale_issue_id = self.create_issue(["fingerprint_three"]).id
        ErrorTrackingIssue.objects.filter(id=stale_issue_id).delete()

        assert issue_two.merge(issue_ids=[stale_issue_id]).result == ErrorTrackingIssueMergeResult.NO_SOURCE_ISSUES

        assert ErrorTrackingIssueFingerprintV2.objects.filter(issue_id=issue_two.id).count() == 1

    def test_merge_missing_target_issue_is_stale(self):
        issue_one = self.create_issue(["fingerprint_one"])
        issue_two = self.create_issue(["fingerprint_two"])
        ErrorTrackingIssue.objects.filter(id=issue_two.id).delete()

        assert issue_two.merge(issue_ids=[issue_one.id]).result == ErrorTrackingIssueMergeResult.STALE_ISSUES

        # The source is left untouched when the target the frontend picked is gone
        assert ErrorTrackingIssue.objects.filter(id=issue_one.id).exists()
        assert ErrorTrackingIssueFingerprintV2.objects.get(fingerprint="fingerprint_one").issue_id == issue_one.id

    def test_merge_stale_expected_fingerprint_issue_is_noop(self):
        issue_one = self.create_issue(["fingerprint_one"])
        issue_two = self.create_issue(["fingerprint_two"])
        issue_three = self.create_issue(["fingerprint_three"])

        assert (
            issue_two.merge(
                issue_ids=[issue_one.id],
                expected_fingerprint_issue_ids={
                    "fingerprint_one": issue_three.id,
                    "fingerprint_two": issue_two.id,
                },
            ).result
            == ErrorTrackingIssueMergeResult.STALE_FINGERPRINTS
        )

        assert ErrorTrackingIssue.objects.filter(id=issue_one.id).exists()
        assert ErrorTrackingIssueFingerprintV2.objects.get(fingerprint="fingerprint_one").issue_id == issue_one.id
        assert ErrorTrackingIssueFingerprintV2.objects.filter(issue_id=issue_two.id).count() == 1

    def test_merge_syncs_target_issue_to_clickhouse(self):
        issue_one = self.create_issue(["fingerprint_one"])
        issue_two = self.create_issue(["fingerprint_two"])

        with (
            patch("products.error_tracking.backend.models.update_error_tracking_issue_fingerprint_overrides"),
            patch("products.error_tracking.backend.models.sync_issues_to_clickhouse") as sync_issues_to_clickhouse,
            self.captureOnCommitCallbacks(execute=True),
        ):
            assert issue_two.merge(issue_ids=[issue_one.id]).result == ErrorTrackingIssueMergeResult.MERGED

        sync_issues_to_clickhouse.assert_called_once_with(issue_ids=[issue_two.id], team_id=self.team.id)

    def test_merge_skips_clickhouse_side_effects_after_rollback(self):
        issue_one = self.create_issue(["fingerprint_one"])
        issue_two = self.create_issue(["fingerprint_two"])

        with (
            patch(
                "products.error_tracking.backend.models.update_error_tracking_issue_fingerprint_overrides"
            ) as update_overrides,
            patch("products.error_tracking.backend.models.sync_issues_to_clickhouse") as sync_issues_to_clickhouse,
            self.captureOnCommitCallbacks(execute=True) as callbacks,
            pytest.raises(RuntimeError),
        ):
            with transaction.atomic():
                issue_two.merge(issue_ids=[issue_one.id])
                raise RuntimeError("roll back merge")

        assert callbacks == []
        update_overrides.assert_not_called()
        sync_issues_to_clickhouse.assert_not_called()
        assert ErrorTrackingIssue.objects.filter(id=issue_one.id).exists()
        assert ErrorTrackingIssueFingerprintV2.objects.get(fingerprint="fingerprint_one").issue_id == issue_one.id

    def test_splitting_fingerprints(self):
        issue = self.create_issue(["fingerprint_one", "fingerprint_two", "fingerprint_three"])

        issue.split(
            fingerprints=[
                {"fingerprint": "fingerprint_one", "name": "Issue One", "description": "First issue"},
                {"fingerprint": "fingerprint_two"},
            ]
        )

        # creates two new issues
        assert ErrorTrackingIssue.objects.count() == 3

        # bumps the version but no longer points to the old issue
        override_one = ErrorTrackingIssueFingerprintV2.objects.filter(fingerprint="fingerprint_one").first()
        assert override_one
        assert override_one.issue_id != issue.id
        assert override_one.version == 1

        override_two = ErrorTrackingIssueFingerprintV2.objects.filter(fingerprint="fingerprint_two").first()
        assert override_two
        # the overrides point to different issues
        assert override_one.issue_id != override_two.issue_id

        # new issues have the provided name and description
        new_issue_one = ErrorTrackingIssue.objects.get(id=override_one.issue_id)
        assert new_issue_one.name == "Issue One"
        assert new_issue_one.description == "First issue"

        new_issue_two = ErrorTrackingIssue.objects.get(id=override_two.issue_id)
        assert new_issue_two.name == "Untitled issue"
        assert new_issue_two.description is None

    def test_split_syncs_original_and_new_issues_to_clickhouse(self):
        issue = self.create_issue(["fingerprint_one", "fingerprint_two"])

        with (
            patch("products.error_tracking.backend.models.update_error_tracking_issue_fingerprint_overrides"),
            patch("products.error_tracking.backend.models.sync_issues_to_clickhouse") as sync_issues_to_clickhouse,
            self.captureOnCommitCallbacks(execute=True),
        ):
            new_issues = issue.split(fingerprints=[{"fingerprint": "fingerprint_one"}])

        sync_issues_to_clickhouse.assert_called_once_with(
            issue_ids=[issue.id] + [new_issue.id for new_issue in new_issues], team_id=self.team.id
        )

    def test_merge_reassigns_spike_events(self):
        issue_one = self.create_issue(["fingerprint_one"])
        issue_two = self.create_issue(["fingerprint_two"])

        spike_one = ErrorTrackingSpikeEvent.objects.create(
            team=self.team,
            issue=issue_one,
            detected_at=datetime.now(),
            computed_baseline=5.0,
            current_bucket_value=100,
        )
        spike_two = ErrorTrackingSpikeEvent.objects.create(
            team=self.team,
            issue=issue_two,
            detected_at=datetime.now(),
            computed_baseline=10.0,
            current_bucket_value=200,
        )

        issue_two.merge(issue_ids=[issue_one.id])

        # Both spike events now belong to issue_two
        assert ErrorTrackingSpikeEvent.objects.filter(issue=issue_two).count() == 2
        spike_one.refresh_from_db()
        assert spike_one.issue_id == issue_two.id
        spike_two.refresh_from_db()
        assert spike_two.issue_id == issue_two.id

    def test_split_deletes_spike_events(self):
        issue = self.create_issue(["fingerprint_one", "fingerprint_two"])

        ErrorTrackingSpikeEvent.objects.create(
            team=self.team, issue=issue, detected_at=datetime.now(), computed_baseline=5.0, current_bucket_value=100
        )
        ErrorTrackingSpikeEvent.objects.create(
            team=self.team, issue=issue, detected_at=datetime.now(), computed_baseline=10.0, current_bucket_value=200
        )

        assert ErrorTrackingSpikeEvent.objects.filter(issue=issue).count() == 2

        issue.split(fingerprints=[{"fingerprint": "fingerprint_one"}])

        # Spike events on the original issue are deleted
        assert ErrorTrackingSpikeEvent.objects.filter(issue=issue).count() == 0

    def test_error_tracking_issue_assignment_cascade_deletes(self):
        issue = ErrorTrackingIssue.objects.create(team=self.team)
        ErrorTrackingIssueAssignment.objects.create(issue=issue, user=self.user)

        assert ErrorTrackingIssueAssignment.objects.count() == 1
        issue.delete()
        assert ErrorTrackingIssueAssignment.objects.count() == 0

    def test_error_tracking_issue_assignment_uniqueness(self):
        issue = ErrorTrackingIssue.objects.create(team=self.team)
        with pytest.raises(IntegrityError):
            ErrorTrackingIssueAssignment.objects.create(issue=issue, user=self.user)
            ErrorTrackingIssueAssignment.objects.create(issue=issue, user=self.user)

    @parameterized.expand(
        [
            # (source assignees, target assignee, expected target assignee after merge)
            ("single_source_assignee_adopted", ["a"], None, "a"),
            ("repeated_same_source_assignee_adopted", ["a", "a"], None, "a"),
            ("single_assignee_with_unassigned_sources_adopted", ["a", None, None], None, "a"),
            ("ambiguous_distinct_assignees_left_unassigned", ["a", "b"], None, None),
            ("ambiguous_distinct_assignees_with_unassigned_left_unassigned", ["a", "b", None], None, None),
            ("no_source_assignees_left_unassigned", [None, None], None, None),
            ("target_assignee_takes_precedence", ["a"], "b", "b"),
        ]
    )
    def test_merge_adopts_single_source_assignee(self, _name, source_keys, target_key, expected_key):
        users = {"a": self.user, "b": User.objects.create(email="merge_assignee_b@posthog.com")}

        def assign(issue: ErrorTrackingIssue, key: str | None) -> None:
            if key is not None:
                ErrorTrackingIssueAssignment.objects.create(issue=issue, team=self.team, user=users[key])

        target = self.create_issue(["target_fingerprint"])
        assign(target, target_key)

        source_ids = []
        for index, key in enumerate(source_keys):
            source = self.create_issue([f"source_fingerprint_{index}"])
            assign(source, key)
            source_ids.append(source.id)

        target.merge(issue_ids=source_ids)

        assignment = ErrorTrackingIssueAssignment.objects.filter(issue_id=target.id).first()
        if expected_key is None:
            assert assignment is None
        else:
            assert assignment is not None
            assert assignment.user_id == users[expected_key].id

    @time_machine.travel("2025-01-01", tick=False)
    def test_error_tracking_issue_first_seen_earliest_fingerprint(self):
        issue = self.create_issue(["fingerprint_one"])

        ten_minutes_ago = datetime.now() - timedelta(minutes=10)
        fingerprint = ErrorTrackingIssueFingerprintV2.objects.create(
            team=self.team, issue=issue, fingerprint="fingerprint_two", first_seen=ten_minutes_ago
        )

        # first_seen not accessible by default
        assert not hasattr(issue, "first_seen")

        issue = ErrorTrackingIssue.objects.with_first_seen().get(id=issue.id)
        assert issue.first_seen == fingerprint.first_seen

    def test_list_issues_created_since_filters_and_orders(self):
        from products.error_tracking.backend.facade import api

        with time_machine.travel("2020-01-01T00:00:00Z", tick=False):
            ErrorTrackingIssue.objects.create(team=self.team, name="old")
        with time_machine.travel("2026-01-02T00:00:00Z", tick=False):
            recent_a = ErrorTrackingIssue.objects.create(team=self.team, name="a")
        with time_machine.travel("2026-01-03T00:00:00Z", tick=False):
            recent_b = ErrorTrackingIssue.objects.create(team=self.team, name="b")

        previews = api.list_issues_created_since(team_id=self.team.id, since=datetime(2026, 1, 1, tzinfo=UTC), limit=10)

        # newest first, the 2020 issue excluded
        assert [p.id for p in previews] == [recent_b.id, recent_a.id]

    def test_list_issues_created_since_respects_limit(self):
        from products.error_tracking.backend.facade import api

        with time_machine.travel("2026-01-02T00:00:00Z", tick=False):
            for index in range(3):
                ErrorTrackingIssue.objects.create(team=self.team, name=f"issue_{index}")

        previews = api.list_issues_created_since(team_id=self.team.id, since=datetime(2026, 1, 1, tzinfo=UTC), limit=2)
        assert len(previews) == 2

    def test_list_first_fingerprints_returns_earliest_per_issue(self):
        from products.error_tracking.backend.facade import api

        with time_machine.travel("2026-01-02T00:00:00Z", tick=False):
            issue_one = self.create_issue(["fp_one_later"])
        with time_machine.travel("2026-01-01T00:00:00Z", tick=False):
            ErrorTrackingIssueFingerprintV2.objects.create(team=self.team, issue=issue_one, fingerprint="fp_one_early")
        issue_two = self.create_issue(["fp_two"])
        self.create_issue(["fp_other"])

        fingerprints = api.list_first_fingerprints(team_id=self.team.id, issue_ids=[issue_one.id, issue_two.id])

        assert {f.issue_id: f.fingerprint for f in fingerprints} == {
            issue_one.id: "fp_one_early",
            issue_two.id: "fp_two",
        }

    def test_symbol_set_delete_calls_object_storage_delete(self):
        # Create a symbol set with a storage pointer
        symbol_set = ErrorTrackingSymbolSet.objects.create(
            team=self.team, ref="test-ref", storage_ptr="test-storage-path"
        )

        # Test that delete method calls object_storage.delete
        with self.settings(OBJECT_STORAGE_ENABLED=True):
            with patch("posthog.storage.object_storage.delete") as mock_delete:
                symbol_set.delete()

                # Verify object storage delete was called with correct path
                mock_delete.assert_called_once_with(file_name="test-storage-path")


class TestErrorTrackingMergeConcurrency(ErrorTrackingIssueTestMixin, NonAtomicBaseTest):
    def _run_merge(
        self, *, start_barrier: Barrier, target_issue_id: UUID, source_issue_ids: list[UUID]
    ) -> ErrorTrackingIssueMergeResult:
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '10s'")
                cursor.execute("SET statement_timeout = '15s'")
            start_barrier.wait(timeout=5)
            return ErrorTrackingIssue.objects.get(id=target_issue_id).merge(issue_ids=source_issue_ids).result
        finally:
            close_old_connections()

    def test_concurrent_overlapping_merges_do_not_deadlock(self):
        source_issue_one = self.create_issue(["source_fingerprint_one"])
        source_issue_two = self.create_issue(["source_fingerprint_two"])
        target_issue_one = self.create_issue(["target_fingerprint_one"])
        target_issue_two = self.create_issue(["target_fingerprint_two"])
        start_barrier = Barrier(2)

        with (
            patch("products.error_tracking.backend.models.update_error_tracking_issue_fingerprint_overrides"),
            patch("products.error_tracking.backend.models.sync_issues_to_clickhouse"),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            merge_to_target_one = executor.submit(
                self._run_merge,
                start_barrier=start_barrier,
                target_issue_id=target_issue_one.id,
                source_issue_ids=[source_issue_one.id, source_issue_two.id],
            )
            merge_to_target_two = executor.submit(
                self._run_merge,
                start_barrier=start_barrier,
                target_issue_id=target_issue_two.id,
                source_issue_ids=[source_issue_two.id, source_issue_one.id],
            )

            merge_results = [merge_to_target_one.result(timeout=20), merge_to_target_two.result(timeout=20)]

        # The loser races in after its shared sources were already merged away, so it finds nothing
        # left to merge rather than failing outright.
        assert merge_results.count(ErrorTrackingIssueMergeResult.MERGED) == 1
        assert merge_results.count(ErrorTrackingIssueMergeResult.NO_SOURCE_ISSUES) == 1
        assert not ErrorTrackingIssue.objects.filter(id__in=[source_issue_one.id, source_issue_two.id]).exists()
        assert ErrorTrackingIssue.objects.filter(id__in=[target_issue_one.id, target_issue_two.id]).count() == 2

        source_fingerprint_issue_ids = list(
            ErrorTrackingIssueFingerprintV2.objects.filter(
                fingerprint__in=["source_fingerprint_one", "source_fingerprint_two"]
            ).values_list("issue_id", flat=True)
        )
        assert len(source_fingerprint_issue_ids) == 2
        assert len(set(source_fingerprint_issue_ids)) == 1


class TestErrorTrackingTagWriteDuringMerge(ErrorTrackingIssueTestMixin, NonAtomicBaseTest):
    def _run_merge_once_tag_writer_waits(
        self, *, merge_locked: Event, writer_pids: list[int], target_issue_id: UUID, source_issue_id: UUID
    ) -> ErrorTrackingIssueMergeResult:
        close_old_connections()
        carry_issue_tags_on_merge = writer.carry_issue_tags_on_merge

        def writer_waits_on_a_lock() -> bool:
            if not writer_pids:
                return False
            with connection.cursor() as cursor:
                cursor.execute("SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", [writer_pids[0]])
                return cursor.fetchone() == ("Lock",)

        def carry_once_tag_writer_waits(target: ErrorTrackingIssue, source_issue_ids: list[UUID]) -> None:
            merge_locked.set()
            wait_until(writer_waits_on_a_lock, message="the tag writer never waited on a lock")
            carry_issue_tags_on_merge(target=target, source_issue_ids=source_issue_ids)

        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '10s'")
                cursor.execute("SET statement_timeout = '15s'")
            with patch.object(writer, "carry_issue_tags_on_merge", side_effect=carry_once_tag_writer_waits):
                return ErrorTrackingIssue.objects.get(id=target_issue_id).merge(issue_ids=[source_issue_id]).result
        finally:
            close_old_connections()

    def _run_tag_write_once_merge_locks(self, *, merge_locked: Event, writer_pids: list[int], issue_id: UUID) -> bool:
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '10s'")
                cursor.execute("SET statement_timeout = '15s'")
                cursor.execute("SELECT pg_backend_pid()")
                writer_pids.append(cursor.fetchone()[0])
            assert merge_locked.wait(timeout=5)
            answer = TagAnswer(value=False, probability=None, model=None, question_version=1, set_by=self.user)
            return writer.set_issue_tag(self.team.id, issue_id, JEV_TAG, answer, ErrorTrackingIssueTag.Source.MANUAL)
        finally:
            close_old_connections()

    @patch.object(team_flags, "feature_enabled_or_false", new=lambda *args, **kwargs: True)
    def test_first_tag_write_on_the_target_during_a_merge_does_not_deadlock(self):
        target_issue = self.create_issue(["target_fingerprint"])
        source_issue = self.create_issue(["source_fingerprint"])
        ErrorTrackingIssueTag.objects.for_team(self.team.id).create(
            team=self.team,
            issue=source_issue,
            key="cause_in_trace",
            value=True,
            source=ErrorTrackingIssueTag.Source.JEV,
            question_version=1,
        )
        merge_locked = Event()
        writer_pids: list[int] = []

        with (
            patch("products.error_tracking.backend.models.update_error_tracking_issue_fingerprint_overrides"),
            patch("products.error_tracking.backend.models.sync_issues_to_clickhouse"),
            patch.object(writer, "sync_issue_tag_to_clickhouse"),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            tag_write = executor.submit(
                self._run_tag_write_once_merge_locks,
                merge_locked=merge_locked,
                writer_pids=writer_pids,
                issue_id=target_issue.id,
            )
            merge = executor.submit(
                self._run_merge_once_tag_writer_waits,
                merge_locked=merge_locked,
                writer_pids=writer_pids,
                target_issue_id=target_issue.id,
                source_issue_id=source_issue.id,
            )

            assert merge.result(timeout=20) == ErrorTrackingIssueMergeResult.MERGED
            assert tag_write.result(timeout=20) is True

        # The person's removal waits for the merge, so it replaces the label the merge carried.
        assert list(
            ErrorTrackingIssueTag.objects.for_team(self.team.id)
            .filter(issue=target_issue, key="cause_in_trace")
            .values_list("source", "value")
        ) == [(ErrorTrackingIssueTag.Source.MANUAL, False)]
