import re
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import time_machine
from posthog.test.base import BaseTest
from unittest.mock import patch

from django.core import mail
from django.db import IntegrityError, connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import posthoganalytics
from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.dataclasses import frozen
from posthog.models import OrganizationDomain, OrganizationMembership, Team, User

from products.access_control.backend.facade.testing import add_role_member, create_access_control, create_role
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
from products.workflows.backend.models import (
    HogFlow,
    MessagingFailureDigest,
    MessagingFailureDigestEntry,
    MessagingNotice,
    MessagingNoticeEpisode,
)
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
            resource_name=changes.get("resource_name", "Welcome"),
            signature=changes.get("signature", "step_a"),
            failed=12,
            total=20,
            window_hours=24,
            fix_url=f"https://app.example.com/project/{self.team.id}/workflows/{self.workflow.id}/logs",
            creator_user_id=changes.get("creator_user_id", self.creator.id),
        )

    def sender_notice(self) -> SenderNotice:
        return SenderNotice(
            team_id=self.team.id,
            kind=SenderNoticeKind.EMAIL_SENDING_SUSPENDED,
            campaign_key=f"email_sending_suspended_{self.team.id}_{NOW}",
            template_name="email_sending_suspended",
            subject="Email sending has been suspended",
            template_context=SuspendedContext(reason="Spam complaints", reputation_path="/workflows/reputation"),
            bell=SenderNoticeBell(title="Email sending suspended", body="", source_url="/workflows/reputation"),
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
        assert bell.body == "12 of 20 runs failed in the last 24 hours."
        assert bell.source_url == f"/project/{self.team.id}/workflows/{self.workflow.id}/logs"
        assert set(bell.resolved_user_ids) == self.recipients()
        assert self.queued_for() == sorted(self.recipients())
        assert self.bystander.id not in bell.resolved_user_ids
        assert list(MessagingNotice.objects.for_team(self.team.id).values_list("kind", "resource_id")) == [
            ("workflow_failing", str(self.workflow.id))
        ]

    @parameterized.expand([("latin", "W" * 400), ("letters_with_combining_marks", "\u05d0\u05b7" * 200)])
    def test_a_long_workflow_name_still_fits_the_bell(self, _name: str, name: str) -> None:
        outcome = report_messaging_failure(self.failure(resource_name=name))

        [bell] = stored_notifications_for_team(self.team.id)
        assert outcome.notified
        assert bell.title.startswith(f"Workflow '{name[:3]}") and len(bell.title) <= 255

    def test_a_failed_delivery_rolls_back_the_bell_and_leaves_the_notice_due(self) -> None:
        # Postgres rejects the negative count in the digest entry, after the bell row is written.
        with self.assertRaises(IntegrityError):
            report_messaging_failure(replace(self.failure(), failed=-1))

        assert stored_notifications_for_team(self.team.id) == []
        assert report_messaging_failure(self.failure()).notified
        assert len(stored_notifications_for_team(self.team.id)) == 1
        assert self.queued_for() == sorted(self.recipients())

    def test_digest_rows_are_locked_in_user_id_order(self) -> None:
        OrganizationMembership.objects.filter(user=self.bystander).update(level=OrganizationMembership.Level.ADMIN)

        with CaptureQueriesContext(connection) as queries:
            report_messaging_failure(self.failure())

        digest_owners = dict(MessagingFailureDigest.objects.values_list("id", "user_id"))
        locked = [
            digest_owners[UUID(match)]
            for query in queries
            if "FOR UPDATE" in query["sql"] and 'messagingfailuredigest"' in query["sql"]
            for match in re.findall(r"[0-9a-f]{32}", query["sql"])
            if UUID(match) in digest_owners
        ]
        assert locked == sorted(self.recipients() | {self.bystander.id})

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

    def test_an_admin_who_takes_over_mid_failure_is_told_once(self) -> None:
        report_messaging_failure(self.failure())
        successor = self.member("successor@example.com", OrganizationMembership.Level.ADMIN)
        OrganizationMembership.objects.filter(user=self.admin).delete()

        handover = report_messaging_failure(self.failure())
        repeat = report_messaging_failure(self.failure())

        assert (handover.bell_recipient_ids, handover.email_recipient_ids) == ((successor.id,), (successor.id,))
        assert repeat.reason == NoticeSkipReason.DEDUPED
        assert self.queued_for() == sorted([self.admin.id, self.creator.id, successor.id])

    def test_an_admin_who_missed_the_latest_notice_gets_it_on_return(self) -> None:
        report_messaging_failure(self.failure())
        OrganizationMembership.objects.filter(user=self.admin).update(level=OrganizationMembership.Level.MEMBER)
        report_messaging_failure(self.failure(signature="step_b"))
        OrganizationMembership.objects.filter(user=self.admin).update(level=OrganizationMembership.Level.ADMIN)

        outcome = report_messaging_failure(self.failure(signature="step_b"))

        assert outcome.bell_recipient_ids == (self.admin.id,)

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
        assert MessagingNotice.objects.for_team(self.team.id).count() == 2

    def test_a_relapse_after_recovery_notifies_again_with_the_same_signature(self) -> None:
        report_messaging_failure(self.failure())
        report_messaging_recovered(self.team.id, MessagingFailureKind.WORKFLOW_FAILING, str(self.workflow.id))

        outcome = report_messaging_failure(self.failure())

        assert outcome.notified
        assert len(stored_notifications_for_team(self.team.id)) == 2

    @parameterized.expand([("before_the_recovery", timedelta(minutes=-1), True), ("after_it", timedelta(0), False)])
    def test_a_failure_observed_before_a_recovery_does_not_reopen_it(
        self, _name: str, observed: timedelta, stale: bool
    ) -> None:
        report_messaging_failure(self.failure())
        report_messaging_recovered(self.team.id, MessagingFailureKind.WORKFLOW_FAILING, str(self.workflow.id))

        outcome = report_messaging_failure(replace(self.failure(), observed_at=timezone.now() + observed))

        assert outcome.reason == (NoticeSkipReason.STALE if stale else None)
        assert len(stored_notifications_for_team(self.team.id)) == (1 if stale else 2)
        assert MessagingNoticeEpisode.objects.for_team(self.team.id).filter(closed_at=None).count() == (
            0 if stale else 1
        )

    def test_a_claim_that_recoveries_keep_beating_reports_contention_not_a_repeat(self) -> None:
        with patch("products.workflows.backend.services.messaging_failure_notices._CLAIM_ATTEMPTS", 0):
            outcome = report_messaging_failure(self.failure())

        assert (outcome.notified, outcome.reason) == (False, NoticeSkipReason.CONTENDED)
        assert stored_notifications_for_team(self.team.id) == []
        assert report_messaging_failure(self.failure()).notified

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
        assert MessagingNotice.objects.for_team(self.team.id).count() == 0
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
    @override_settings(EMAIL_HOST="localhost", SITE_URL="https://app.example.com")
    def test_a_member_a_project_rule_makes_admin_gets_sender_notices(self, rule: str) -> None:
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

        outcome = send_sender_notice(self.sender_notice())

        assert self.bystander.id in outcome.bell_recipient_ids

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

    def test_two_failures_on_one_day_share_one_digest_per_person(self) -> None:
        other = HogFlow.objects.create(team=self.team, name="Nurture", actions=[], created_by=self.creator)
        report_messaging_failure(self.failure())

        report_messaging_failure(replace(self.failure(), resource_id=str(other.id), resource_name="Nurture"))

        entries = MessagingFailureDigestEntry.objects.for_team(self.team.id).filter(digest__user=self.admin)
        assert entries.count() == 2
        assert entries.values("digest_id").distinct().count() == 1

    def test_a_failure_after_the_days_digest_went_out_waits_for_the_next_one(self) -> None:
        other = HogFlow.objects.create(team=self.team, name="Nurture", actions=[], created_by=self.creator)
        report_messaging_failure(self.failure())
        MessagingFailureDigest.objects.filter(user=self.admin).update(sent_at=timezone.now())

        report_messaging_failure(replace(self.failure(), resource_id=str(other.id), resource_name="Nurture"))

        late_entry = MessagingFailureDigestEntry.objects.for_team(self.team.id).get(
            digest__user=self.admin, resource_name="Nurture"
        )
        assert late_entry.digest.sent_at is None
        assert late_entry.digest.digest_date == date(2026, 12, 4)

    @override_settings(EMAIL_HOST="localhost", SITE_URL="https://app.example.com")
    def test_a_sender_notice_reaches_muted_admins_by_email_and_bell(self) -> None:
        self.admin.partial_notification_settings = {
            "messaging_failures_disabled": {str(self.team.id): True},
            "realtime_notifications_disabled": {"email_reputation": {str(self.team.id): True}},
        }
        self.admin.save()

        outcome = send_sender_notice(self.sender_notice())

        emailed = {address for message in mail.outbox for address in message.to}
        assert self.admin.id in outcome.bell_recipient_ids
        assert self.bystander.id not in outcome.bell_recipient_ids
        assert any("admin@example.com" in address for address in emailed)
        assert not any("bystander@example.com" in address for address in emailed)

    @override_settings(EMAIL_HOST="localhost", SITE_URL="https://app.example.com")
    def test_a_repeated_sender_notice_is_recorded_once(self) -> None:
        send_sender_notice(self.sender_notice())

        send_sender_notice(self.sender_notice())

        assert MessagingNotice.objects.for_team(self.team.id).count() == 1

    @parameterized.expand([("empty", ""), ("blank", "  ")])
    def test_a_sender_notice_without_a_campaign_key_sends_nothing(self, _name: str, key: str) -> None:
        with self.assertRaises(ValueError):
            send_sender_notice(replace(self.sender_notice(), campaign_key=key))

        assert stored_notifications_for_team(self.team.id) == []
        assert mail.outbox == []
        self.flag_on = False
        assert send_sender_notice(replace(self.sender_notice(), campaign_key=key)).reason == NoticeSkipReason.FLAG_OFF
