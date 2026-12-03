from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from posthog.test.base import BaseTest, NonAtomicBaseTest
from unittest.mock import patch

from django.db import connection, transaction

from parameterized import parameterized

from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.team.team import Team

from products.error_tracking.backend.logic import auto_resolve, issue_changes
from products.error_tracking.backend.models import (
    ErrorTrackingIssue,
    ErrorTrackingIssueChange,
    ErrorTrackingIssueFingerprintV2,
    ErrorTrackingSettings,
)

NOW = datetime(2026, 10, 20, tzinfo=UTC)
CUTOFF = NOW - timedelta(days=1)


def _create_issue(team: Team, *, created_at: datetime = CUTOFF - timedelta(days=1), **fields) -> ErrorTrackingIssue:
    issue = ErrorTrackingIssue.objects.create(team=team, name="Synthetic error", **fields)
    ErrorTrackingIssue.objects.filter(team=team, pk=issue.pk).update(created_at=created_at)
    ErrorTrackingIssueFingerprintV2.objects.create(team=team, issue=issue, fingerprint=str(issue.pk))
    return issue


class TestAutoResolve(BaseTest):
    @parameterized.expand(
        [
            ("old_receipt", -721, None, -1, "active", False, 1),
            ("receipt_at_safety_boundary", -720, None, -1, "active", False, 0),
            ("receipt_within_safety_buffer", -719, None, -1, "active", False, 0),
            ("fresh_receipt", 60, None, -1, "active", False, 0),
            ("no_receipt", None, None, -1, "active", False, 0),
            ("new_issue", -721, None, 1, "active", False, 0),
            ("recently_changed_issue", -721, 1, -1, "active", False, 0),
            ("suppressed_issue", -721, None, -1, "suppressed", False, 0),
            ("dry_run", -721, None, -1, "active", True, 1),
        ]
    )
    def test_sweep_requires_a_quiet_receipt(
        self,
        _name: str,
        receipt_minutes: int | None,
        state_minutes: int | None,
        created_minutes: int,
        initial_status: str,
        dry_run: bool,
        count: int,
    ) -> None:
        ErrorTrackingSettings.objects.create(team=self.team, auto_resolve_after_days=1)
        issue = _create_issue(
            self.team,
            created_at=CUTOFF + timedelta(minutes=created_minutes),
            last_received_at=CUTOFF + timedelta(minutes=receipt_minutes) if receipt_minutes is not None else None,
            state_updated_at=CUTOFF + timedelta(minutes=state_minutes) if state_minutes is not None else None,
            status=initial_status,
        )

        with (
            patch.object(auto_resolve, "team_flag_enabled", return_value=True),
            patch.object(auto_resolve.timezone, "now", return_value=NOW),
            patch.object(auto_resolve, "sync_issues_to_clickhouse"),
        ):
            assert auto_resolve.auto_resolve_issues(self.team.id, dry_run=dry_run) == count

        issue.refresh_from_db()
        assert issue.status == ("resolved" if count and not dry_run else initial_status)

    def test_first_sweep_uses_pre_opt_in_receipts_and_records_resolution(self) -> None:
        issue = _create_issue(
            self.team,
            last_received_at=NOW - timedelta(days=2),
            resolved_at=NOW - timedelta(days=3),
            resolved_until=ErrorTrackingIssue.ResolvedUntil.NEW_RELEASE,
        )
        other_issue = _create_issue(self.team, last_received_at=NOW - timedelta(days=2))
        ErrorTrackingSettings.objects.create(team=self.team, auto_resolve_after_days=1)

        with (
            patch.object(auto_resolve, "team_flag_enabled", return_value=True),
            patch.object(issue_changes, "issue_change_log_enabled", return_value=True),
            patch.object(auto_resolve.timezone, "now", return_value=NOW),
            patch.object(auto_resolve, "sync_issues_to_clickhouse"),
        ):
            assert auto_resolve.auto_resolve_issues(self.team.id) == 2
            assert auto_resolve.auto_resolve_issues(self.team.id) == 0

        issue.refresh_from_db()
        assert issue.status == "resolved"
        assert issue.resolved_at == NOW
        assert issue.resolved_until == ErrorTrackingIssue.ResolvedUntil.NEXT_OCCURRENCE
        entry = ActivityLog.objects.get(team_id=self.team.id, item_id=str(issue.pk), activity="auto_resolved")
        assert entry.is_system
        assert entry.detail is not None
        assert entry.detail["context"] == {"after_days": 1}

        changes = list(ErrorTrackingIssueChange.objects.for_team(self.team.id))
        assert len(changes) == 2
        assert {change.issue_id for change in changes} == {issue.id, other_issue.id}
        assert changes[0].operation_id == changes[1].operation_id
        for change in changes:
            assert change.kind == "status_changed"
            assert change.data == {"previous": "active"}
            assert change.snapshot["status"] == "resolved"
            assert change.actor_type == "automation"
            assert change.bulk


class TestAutoResolveReceiptRace(NonAtomicBaseTest):
    def test_sweep_skips_an_issue_with_an_in_flight_receipt(self) -> None:
        ErrorTrackingSettings.objects.create(team=self.team, auto_resolve_after_days=1)
        issue = _create_issue(self.team, last_received_at=NOW - timedelta(days=2))
        issues = ErrorTrackingIssue.objects.filter(team=self.team, pk=issue.pk)
        team_id = self.team.id

        def sweep() -> int:
            try:
                return auto_resolve.auto_resolve_issues(team_id)
            finally:
                connection.close()

        with (
            patch.object(auto_resolve, "team_flag_enabled", return_value=True),
            patch.object(auto_resolve.timezone, "now", return_value=NOW),
            patch.object(auto_resolve, "sync_issues_to_clickhouse"),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            with transaction.atomic():
                issues.update(last_received_at=NOW)
                assert executor.submit(sweep).result(timeout=10) == 0
            assert auto_resolve.auto_resolve_issues(team_id) == 0

        issue.refresh_from_db()
        assert issue.status == "active"
