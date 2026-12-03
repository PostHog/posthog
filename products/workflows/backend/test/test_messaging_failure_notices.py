from dataclasses import replace
from datetime import timedelta

import time_machine
from posthog.test.base import BaseTest
from unittest.mock import patch

from django.core import mail
from django.test import override_settings
from django.utils import timezone

import posthoganalytics
from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.dataclasses import frozen
from posthog.models import OrganizationMembership, User

from products.access_control.backend.facade.testing import create_access_control
from products.notifications.backend.facade.testing import stored_notifications_for_team
from products.workflows.backend.facade.api import (
    report_messaging_failure,
    report_messaging_recovered,
    send_sender_notice,
)
from products.workflows.backend.facade.contracts import (
    MessagingFailure,
    SenderNotice,
    SenderNoticeBell,
    SenderNoticeContext,
)
from products.workflows.backend.facade.enums import MessagingFailureKind, NoticeSkipReason, SenderNoticeKind
from products.workflows.backend.models import HogFlow, MessagingFailureDigestEntry, MessagingNotice
from products.workflows.backend.services.messaging_failure_notices import MESSAGING_FAILURE_NOTICES_FLAG

NOW = "2026-12-03T10:00:00Z"


@frozen
class SuspendedContext(SenderNoticeContext):
    reason: str
    reputation_path: str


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
            team_id=self.team.id,
            kind=changes.get("kind", MessagingFailureKind.WORKFLOW_FAILING),
            resource_id=str(self.workflow.id),
            resource_name="Welcome",
            signature=changes.get("signature", "step_a"),
            failed=12,
            total=20,
            window_hours=24,
            top_error="Template variable missing",
            fix_url=f"https://app.example.com/project/{self.team.id}/workflows/{self.workflow.id}/logs",
            creator_user_id=changes.get("creator_user_id", self.creator.id),
        )

    def recipients(self) -> set[int]:
        admins = set(
            OrganizationMembership.objects.filter(
                organization=self.organization, level__gte=OrganizationMembership.Level.ADMIN
            ).values_list("user_id", flat=True)
        )
        return admins | {self.creator.id}

    def queued_for(self) -> list[int]:
        return sorted(
            MessagingFailureDigestEntry.objects.for_team(self.team.id).values_list("digest__user_id", flat=True)
        )

    def test_first_failure_rings_the_bell_and_queues_one_digest_entry_per_recipient(self) -> None:
        outcome = report_messaging_failure(self.failure())

        assert outcome.notified
        [bell] = stored_notifications_for_team(self.team.id)
        assert bell.notification_type == "messaging_workflow_failing"
        assert bell.title == "Workflow 'Welcome' is failing"
        assert bell.body == "12 of 20 runs failed in the last 24 hours. Error: Template variable missing"
        assert bell.source_url == f"/project/{self.team.id}/workflows/{self.workflow.id}/logs"
        assert set(bell.resolved_user_ids) == self.recipients()
        assert self.queued_for() == sorted(self.recipients())
        assert self.bystander.id not in bell.resolved_user_ids
        assert list(MessagingNotice.objects.for_team(self.team.id).values_list("kind", "resource_id")) == [
            ("workflow_failing", str(self.workflow.id))
        ]

    def test_a_repeat_with_the_same_signature_notifies_nobody(self) -> None:
        report_messaging_failure(self.failure())

        outcome = report_messaging_failure(self.failure())

        assert (outcome.notified, outcome.reason) == (False, NoticeSkipReason.DEDUPED)
        assert len(stored_notifications_for_team(self.team.id)) == 1
        assert len(self.queued_for()) == len(self.recipients())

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
        assert MessagingNotice.objects.for_team(self.team.id).count() == 2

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
        assert len(stored_notifications_for_team(self.team.id)) == 1
        self.flag_on = True
        assert report_messaging_failure(self.failure()).notified

    def test_a_muted_recipient_gets_the_bell_but_no_email(self) -> None:
        self.admin.partial_notification_settings = {"messaging_failures_disabled": {str(self.team.id): True}}
        self.admin.save()

        outcome = report_messaging_failure(self.failure())

        assert self.admin.id in outcome.bell_recipient_ids
        assert self.admin.id not in self.queued_for()
        assert self.creator.id in self.queued_for()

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
        creator_id: int | None = self.creator.id
        if departure == "left_the_organization":
            OrganizationMembership.objects.filter(user=self.creator).delete()
        elif departure == "deactivated":
            User.objects.filter(id=self.creator.id).update(is_active=False)
        else:
            creator_id = None

        outcome = report_messaging_failure(self.failure(creator_user_id=creator_id))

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

    def test_two_failures_on_one_day_share_one_digest_per_person(self) -> None:
        other = HogFlow.objects.create(team=self.team, name="Nurture", actions=[], created_by=self.creator)
        report_messaging_failure(self.failure())

        report_messaging_failure(replace(self.failure(), resource_id=str(other.id), resource_name="Nurture"))

        entries = MessagingFailureDigestEntry.objects.for_team(self.team.id).filter(digest__user=self.admin)
        assert entries.count() == 2
        assert entries.values("digest_id").distinct().count() == 1

    @override_settings(EMAIL_HOST="localhost", SITE_URL="https://app.example.com")
    def test_a_sender_notice_reaches_muted_admins_by_email_and_bell(self) -> None:
        self.admin.partial_notification_settings = {
            "messaging_failures_disabled": {str(self.team.id): True},
            "realtime_notifications_disabled": {"email_reputation": {str(self.team.id): True}},
        }
        self.admin.save()

        outcome = send_sender_notice(
            SenderNotice(
                team_id=self.team.id,
                kind=SenderNoticeKind.EMAIL_SENDING_SUSPENDED,
                campaign_key=f"email_sending_suspended_{self.team.id}_{NOW}",
                template_name="email_sending_suspended",
                subject="Email sending has been suspended",
                template_context=SuspendedContext(reason="Spam complaints", reputation_path="/workflows/reputation"),
                bell=SenderNoticeBell(title="Email sending suspended", body="", source_url="/workflows/reputation"),
            )
        )

        emailed = {address for message in mail.outbox for address in message.to}
        assert self.admin.id in outcome.bell_recipient_ids
        assert any("admin@example.com" in address for address in emailed)
        assert not any("bystander@example.com" in address for address in emailed)
