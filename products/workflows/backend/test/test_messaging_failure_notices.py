from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import time_machine
from posthog.test.base import BaseTest
from unittest.mock import patch

from django.db import IntegrityError, connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import posthoganalytics
from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.models import Organization, OrganizationDomain, OrganizationMembership, Team, User

from products.access_control.backend.facade.testing import add_role_member, create_access_control, create_role
from products.notifications.backend.facade.testing import stored_notifications_for_team
from products.workflows.backend.facade.api import report_messaging_failure, report_messaging_recovered
from products.workflows.backend.facade.contracts import MessagingFailure
from products.workflows.backend.facade.enums import MessagingFailureKind, NoticeSkipReason
from products.workflows.backend.models import HogFlow, MessagingFailureDigestEntry, MessagingNoticeEpisode
from products.workflows.backend.services.messaging_failure_notices import MESSAGING_FAILURE_NOTICES_FLAG

NOW = "2026-12-03T10:00:00Z"


class TestMessagingFailureNotices(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.flag_on = True
        evaluate = posthoganalytics.feature_enabled
        self.enterContext(
            patch(
                "posthoganalytics.feature_enabled",
                side_effect=lambda key, *args, **kwargs: (
                    self.flag_on
                    if key == MESSAGING_FAILURE_NOTICES_FLAG
                    else True
                    if key == "real-time-notifications"
                    else evaluate(key, *args, **kwargs)
                ),
            )
        )
        self.enterContext(time_machine.travel(NOW, tick=False))
        self.admin = self.member("admin@example.com", OrganizationMembership.Level.ADMIN)
        self.creator = self.member("creator@example.com", OrganizationMembership.Level.MEMBER)
        self.bystander = self.member("bystander@example.com", OrganizationMembership.Level.MEMBER)
        self.workflow = HogFlow.objects.create(team=self.team, name="Welcome", actions=[], created_by=self.creator)

    def member(self, email: str, level: OrganizationMembership.Level) -> User:
        return User.objects.create_and_join(self.organization, email, "password", level=level)

    def failure(self, **changes) -> MessagingFailure:
        return MessagingFailure(
            team_id=changes.get("team_id", self.team.id),
            kind=changes.get("kind", MessagingFailureKind.WORKFLOW_FAILING),
            resource_id=changes.get("resource_id", str(self.workflow.id)),
            signature=changes.get("signature", "step_a"),
            failed=changes.get("failed", 12),
            total=changes.get("total", 20),
            window_hours=24,
            fix_url=f"https://app.example.com/project/{self.team.id}/workflows/{self.workflow.id}/invocations",
        )

    def recipients(self) -> set[int]:
        admins = set(
            OrganizationMembership.objects.filter(
                organization=self.organization, level__gte=OrganizationMembership.Level.ADMIN
            ).values_list("user_id", flat=True)
        )
        return admins | {self.creator.id}

    def queued_for(self) -> list[int]:
        return sorted(MessagingFailureDigestEntry.objects.for_team(self.team.id).values_list("user_id", flat=True))

    def test_first_failure_rings_the_bell_and_queues_one_digest_entry_per_recipient(self) -> None:
        outcome = report_messaging_failure(self.failure())

        assert outcome.notified
        [bell] = stored_notifications_for_team(self.team.id)
        assert bell.notification_type == "messaging_workflow_failing"
        assert bell.title == "Workflow 'Welcome' is failing"
        assert bell.body == "12 of 20 runs failed in the last 24 hours."
        assert bell.source_url == f"/project/{self.team.id}/workflows/{self.workflow.id}/invocations"
        assert set(bell.resolved_user_ids) == self.recipients()
        assert self.queued_for() == sorted(self.recipients())
        assert self.bystander.id not in bell.resolved_user_ids
        assert list(
            MessagingFailureDigestEntry.objects.for_team(self.team.id).values_list("source_team_id", "digest_date")
        ) == [(self.team.id, date(2026, 12, 3))] * len(self.recipients())

    @parameterized.expand([("latin", "W" * 400), ("letters_with_combining_marks", "\u05d0\u05b7" * 200)])
    def test_a_long_workflow_name_still_fits_the_bell(self, _name: str, name: str) -> None:
        self.workflow.name = name
        self.workflow.save(update_fields=["name"])

        outcome = report_messaging_failure(self.failure())

        [bell] = stored_notifications_for_team(self.team.id)
        assert outcome.notified
        assert bell.title.startswith(f"Workflow '{name[:3]}") and len(bell.title) <= 255

    def test_a_failed_delivery_rolls_back_the_bell_and_leaves_the_notice_due(self) -> None:
        with self.assertRaises(IntegrityError):
            report_messaging_failure(self.failure(failed=-1))

        assert stored_notifications_for_team(self.team.id) == []
        assert report_messaging_failure(self.failure()).notified
        assert len(stored_notifications_for_team(self.team.id)) == 1
        assert self.queued_for() == sorted(self.recipients())

    @parameterized.expand([("other_team",), ("deleted",), ("malformed_uuid",)])
    def test_a_workflow_that_does_not_belong_to_the_team_is_ignored(self, case: str) -> None:
        if case == "other_team":
            other_org = Organization.objects.create(name="Other")
            other_team = Team.objects.create(organization=other_org, name="Other")
            other_flow = HogFlow.objects.create(team=other_team, name="Secret", actions=[])
            resource_id = str(other_flow.id)
        elif case == "deleted":
            resource_id = str(self.workflow.id)
            self.workflow.delete()
        else:
            resource_id = "not-a-uuid"

        outcome = report_messaging_failure(self.failure(resource_id=resource_id))

        assert (outcome.notified, outcome.reason) == (False, NoticeSkipReason.NO_RECIPIENTS)
        assert stored_notifications_for_team(self.team.id) == []
        assert self.queued_for() == []

    @parameterized.expand([("pending_deletion",), ("deactivated",)])
    def test_a_closed_organization_gets_nothing(self, state: str) -> None:
        if state == "pending_deletion":
            self.organization.is_pending_deletion = True
        else:
            self.organization.is_active = False
        self.organization.save()

        outcome = report_messaging_failure(self.failure())

        assert (outcome.notified, outcome.reason) == (False, NoticeSkipReason.NO_RECIPIENTS)

    def test_a_repeat_with_the_same_signature_notifies_nobody(self) -> None:
        report_messaging_failure(self.failure())

        outcome = report_messaging_failure(self.failure())

        assert (outcome.notified, outcome.reason) == (False, NoticeSkipReason.DEDUPED)
        assert len(stored_notifications_for_team(self.team.id)) == 1
        assert len(self.queued_for()) == len(self.recipients())

    def test_another_spelling_of_the_workflow_id_is_the_same_workflow(self) -> None:
        report_messaging_failure(self.failure())

        outcome = report_messaging_failure(replace(self.failure(), resource_id=str(self.workflow.id).upper()))

        assert outcome.reason == NoticeSkipReason.DEDUPED

    @parameterized.expand(
        [
            ("signature_changed", {"signature": "step_b"}, timedelta(hours=1)),
            ("still_failing_a_week_later", {}, timedelta(days=7)),
        ]
    )
    def test_a_reminder_notifies_again(self, _name: str, changes: dict, later: timedelta) -> None:
        report_messaging_failure(self.failure())

        with time_machine.travel(timezone.now() + later, tick=False):
            outcome = report_messaging_failure(self.failure(**changes))

        assert outcome.notified
        assert len(stored_notifications_for_team(self.team.id)) == 2
        episode = MessagingNoticeEpisode.objects.for_team(self.team.id).get(resource_id=str(self.workflow.id))
        assert episode.notices_sent == 2

    def test_a_relapse_after_recovery_notifies_again_with_the_same_signature(self) -> None:
        report_messaging_failure(self.failure())
        report_messaging_recovered(self.team.id, MessagingFailureKind.WORKFLOW_FAILING, str(self.workflow.id))

        outcome = report_messaging_failure(self.failure())

        assert outcome.notified
        assert len(stored_notifications_for_team(self.team.id)) == 2

    def test_with_the_flag_off_nothing_is_sent_and_recovery_still_closes_the_episode(self) -> None:
        report_messaging_failure(self.failure())
        self.flag_on = False

        outcome = report_messaging_failure(self.failure(signature="step_b"))
        report_messaging_recovered(self.team.id, MessagingFailureKind.WORKFLOW_FAILING, str(self.workflow.id))

        assert (outcome.notified, outcome.reason) == (False, NoticeSkipReason.FLAG_OFF)
        assert (
            report_messaging_failure(replace(self.failure(), resource_id="not-a-uuid")).reason
            == NoticeSkipReason.FLAG_OFF
        )
        assert len(stored_notifications_for_team(self.team.id)) == 1
        self.flag_on = True
        assert report_messaging_failure(self.failure()).notified

    @parameterized.expand([("project",), ("child_environment",)])
    def test_a_muted_recipient_gets_the_bell_but_no_email(self, where: str) -> None:
        self.admin.partial_notification_settings = {"messaging_failures_disabled": {str(self.team.id): True}}
        self.admin.save()
        failure = self.failure()
        if where == "child_environment":
            environment = Team.objects.create(
                organization=self.organization, project=self.project, parent_team=self.team
            )
            flow = HogFlow.objects.create(team=environment, name="Welcome", actions=[], created_by=self.creator)
            failure = replace(failure, team_id=environment.id, resource_id=str(flow.id))

        outcome = report_messaging_failure(failure)

        assert self.admin.id in outcome.bell_recipient_ids
        assert self.admin.id not in self.queued_for()
        assert self.creator.id in self.queued_for()

    def test_a_failure_nobody_received_is_still_due_once_someone_unmutes(self) -> None:
        muted = {
            "messaging_failures_disabled": {str(self.team.id): True},
            "realtime_notifications_disabled": {"messaging_workflow_failing": {str(self.team.id): True}},
        }
        for user in User.objects.filter(id__in=self.recipients()):
            user.partial_notification_settings = muted
            user.save()

        unheard = report_messaging_failure(self.failure())
        self.admin.partial_notification_settings = {"messaging_failures_disabled": {}}
        self.admin.save()

        assert unheard.reason == NoticeSkipReason.NO_RECIPIENTS
        assert MessagingNoticeEpisode.objects.for_team(self.team.id).count() == 0
        assert report_messaging_failure(self.failure()).notified

    def test_a_muted_bell_type_drops_only_the_bell(self) -> None:
        self.admin.partial_notification_settings = {
            "realtime_notifications_disabled": {"messaging_workflow_failing": {str(self.team.id): True}}
        }
        self.admin.save()

        report_messaging_failure(self.failure())

        [bell] = stored_notifications_for_team(self.team.id)
        assert self.admin.id not in bell.resolved_user_ids
        assert self.admin.id in self.queued_for()

    @parameterized.expand([("left_the_organization",), ("deactivated",), ("unknown",)])
    def test_a_departed_creator_gets_nothing(self, departure: str) -> None:
        if departure == "left_the_organization":
            OrganizationMembership.objects.filter(user=self.creator).delete()
        elif departure == "deactivated":
            User.objects.filter(id=self.creator.id).update(is_active=False)
        else:
            self.workflow.created_by = None
            self.workflow.save(update_fields=["created_by"])

        outcome = report_messaging_failure(self.failure())

        assert self.creator.id not in outcome.bell_recipient_ids
        assert self.creator.id not in self.queued_for()
        assert self.admin.id in outcome.email_recipient_ids

    def test_a_creator_without_project_access_gets_nothing(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        create_access_control(
            team_id=self.team.id, resource="project", resource_id=str(self.team.id), access_level="none"
        )

        outcome = report_messaging_failure(self.failure())

        assert self.creator.id not in outcome.bell_recipient_ids
        assert self.creator.id not in self.queued_for()
        assert self.admin.id in outcome.email_recipient_ids

    @parameterized.expand(
        [
            ("creator_denied_workflows", "creator", "denied_workflows"),
            ("creator_outside_the_verified_domains", "creator", "outside_the_verified_domains"),
            ("admin_outside_the_verified_domains", "admin", "outside_the_verified_domains"),
        ]
    )
    def test_a_recipient_the_workflow_page_would_refuse_gets_nothing(self, _name: str, who: str, reason: str) -> None:
        refused, kept = (self.creator, self.admin) if who == "creator" else (self.admin, self.creator)
        if reason == "denied_workflows":
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save()
            create_access_control(
                team_id=self.team.id,
                resource="hog_flow",
                access_level="none",
                organization_member_id=OrganizationMembership.objects.get(user=refused).id,
            )
        else:
            OrganizationDomain.objects.create(
                organization=self.organization, domain="example.com", verified_at=datetime(2026, 12, 1, tzinfo=UTC)
            )
            self.organization.enforce_verified_domains = True
            self.organization.save()
            User.objects.filter(id=refused.id).update(email=f"{who}@elsewhere.org")

        outcome = report_messaging_failure(self.failure())

        assert refused.id not in outcome.bell_recipient_ids
        assert refused.id not in self.queued_for()
        assert kept.id in outcome.email_recipient_ids

    @parameterized.expand([("member_rule",), ("role_rule",), ("default_rule",)])
    def test_a_member_a_project_rule_makes_admin_gets_failure_notices(self, rule: str) -> None:
        self.organization.available_product_features = [
            {"key": feature, "name": feature}
            for feature in (AvailableFeature.ACCESS_CONTROL, AvailableFeature.ROLE_BASED_ACCESS)
        ]
        self.organization.save()
        member_id: UUID | None = None
        role_id: UUID | None = None
        if rule == "member_rule":
            member_id = OrganizationMembership.objects.get(user=self.bystander).id
        elif rule == "role_rule":
            role_id = create_role(organization_id=self.organization.id, name="Messaging owners")
            add_role_member(role_id=role_id, user_id=self.bystander.id)
        create_access_control(
            team_id=self.team.id,
            resource="project",
            resource_id=str(self.team.id),
            access_level="admin",
            organization_member_id=member_id,
            role_id=role_id,
        )

        outcome = report_messaging_failure(self.failure())

        assert self.bystander.id in outcome.bell_recipient_ids
        assert self.bystander.id in outcome.email_recipient_ids

    def test_finding_recipients_costs_the_same_however_many_members_join(self) -> None:
        def report_on_a_new_workflow() -> int:
            flow = HogFlow.objects.create(team=self.team, name="Nurture", actions=[], created_by=self.creator)
            with CaptureQueriesContext(connection) as queries:
                report_messaging_failure(replace(self.failure(), resource_id=str(flow.id)))
            return len(queries)

        report_on_a_new_workflow()
        before = report_on_a_new_workflow()
        for number in range(3):
            self.member(f"member{number}@example.com", OrganizationMembership.Level.MEMBER)

        assert report_on_a_new_workflow() == before

    @parameterized.expand(
        [
            ("before_cutoff", "2026-12-03T14:59:00Z", date(2026, 12, 3)),
            ("at_cutoff", "2026-12-03T15:00:00Z", date(2026, 12, 4)),
        ]
    )
    def test_digest_date_follows_the_daily_cutoff(self, _name: str, when: str, expected_date: date) -> None:
        with time_machine.travel(when, tick=False):
            report_messaging_failure(self.failure())

        entry = MessagingFailureDigestEntry.objects.for_team(self.team.id).get(user=self.admin)
        assert entry.digest_date == expected_date
        assert entry.sent_at is None

    def test_muting_an_environment_id_directly_stops_its_email_and_keeps_the_bell(self) -> None:
        environment = Team.objects.create(
            organization=self.organization, project=self.project, parent_team=self.team, name="Staging"
        )
        flow = HogFlow.objects.create(team=environment, name="Staging flow", actions=[], created_by=self.creator)
        self.admin.partial_notification_settings = {"messaging_failures_disabled": {str(environment.id): True}}
        self.admin.save()

        outcome = report_messaging_failure(replace(self.failure(), team_id=environment.id, resource_id=str(flow.id)))

        assert self.admin.id in outcome.bell_recipient_ids
        assert self.admin.id not in outcome.email_recipient_ids
