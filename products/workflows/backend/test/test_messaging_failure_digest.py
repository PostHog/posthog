import html
from datetime import UTC, datetime

import time_machine
from posthog.test.base import BaseTest
from unittest.mock import patch

from django.core import mail
from django.test import override_settings
from django.utils import timezone

import posthoganalytics
from parameterized import parameterized

from posthog.models import OrganizationDomain, OrganizationMembership, User

from products.workflows.backend.facade.api import report_messaging_failure
from products.workflows.backend.facade.contracts import MessagingFailure
from products.workflows.backend.facade.enums import MessagingFailureKind
from products.workflows.backend.models import HogFlow
from products.workflows.backend.services.messaging_failure_digest import send_due_digests
from products.workflows.backend.services.messaging_failure_notices import MESSAGING_FAILURE_NOTICES_FLAG


@override_settings(EMAIL_HOST="localhost", SITE_URL="https://app.example.com")
class TestMessagingFailureDigest(BaseTest):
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
        self.clock = self.enterContext(time_machine.travel("2026-12-03T10:00:00Z", tick=False))
        self.admin = User.objects.create_and_join(
            self.organization, "admin@example.com", "password", level=OrganizationMembership.Level.ADMIN
        )

    def report(self, name: str) -> None:
        flow = HogFlow.objects.create(team=self.team, name=name, actions=[])
        report_messaging_failure(
            MessagingFailure(
                team_id=self.team.id,
                kind=MessagingFailureKind.WORKFLOW_FAILING,
                resource_id=str(flow.id),
                resource_name=name,
                signature="send_email",
                failed=12,
                total=20,
                window_hours=24,
                fix_url=f"https://app.example.com/project/{self.team.id}/workflows/{flow.id}/invocations",
                creator_user_id=None,
            )
        )

    def emails_to_admin(self) -> list[str]:
        return [
            html.unescape(str(message.alternatives[0][0]))
            for message in mail.outbox
            if any(address.startswith("admin@") for address in message.to)
        ]

    def test_one_email_a_day_bundles_the_failures_reported_before_the_cutoff(self) -> None:
        self.report("Welcome")
        self.report("Nurture")
        send_due_digests(timezone.now())
        assert self.emails_to_admin() == []

        self.clock.move_to("2026-12-03T15:07:00Z")
        self.report("Reported after the cutoff")
        send_due_digests(timezone.now())
        send_due_digests(timezone.now())

        [body] = self.emails_to_admin()
        assert "Workflow 'Welcome' is failing" in body
        assert "Workflow 'Nurture' is failing" in body
        assert "Reported after the cutoff" not in body
        assert "utm_content=workflow_failing" in body

    @parameterized.expand(
        ["muted the project", "flag turned off", "left the organization", "moved outside the verified domains"]
    )
    def test_a_failure_the_person_no_longer_wants_is_dropped_when_the_email_goes_out(self, change: str) -> None:
        self.report("Welcome")
        if change == "muted the project":
            self.admin.partial_notification_settings = {"messaging_failures_disabled": {str(self.team.id): True}}
            self.admin.save()
        elif change == "flag turned off":
            self.flag_on = False
        elif change == "left the organization":
            OrganizationMembership.objects.filter(user=self.admin).delete()
        else:
            OrganizationDomain.objects.create(
                organization=self.organization, domain="example.com", verified_at=datetime(2026, 12, 1, tzinfo=UTC)
            )
            self.organization.enforce_verified_domains = True
            self.organization.save()
            User.objects.filter(id=self.admin.id).update(email="admin@elsewhere.org")

        self.clock.move_to("2026-12-03T15:07:00Z")
        send_due_digests(timezone.now())

        assert self.emails_to_admin() == []
