import re
import html
import contextlib
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import time_machine
from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import requests
import posthoganalytics
from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.email import _send_email_now
from posthog.models import OrganizationDomain, OrganizationMembership, Team, User

from products.access_control.backend.facade.testing import create_access_control
from products.workflows.backend.facade.api import report_messaging_failure
from products.workflows.backend.facade.contracts import MessagingFailure
from products.workflows.backend.facade.enums import MessagingFailureKind
from products.workflows.backend.models import HogFlow
from products.workflows.backend.services.messaging_failure_digest import send_due_digests
from products.workflows.backend.services.messaging_failure_notices import (
    MESSAGING_FAILURE_NOTICES_FLAG,
    MESSAGING_FAILURE_SWEEP_FLAG,
)


@override_settings(EMAIL_HOST="localhost", SITE_URL="https://app.example.com")
class TestMessagingFailureDigest(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.flag_on = True
        self.flag_only_for: str | None = None
        evaluate = posthoganalytics.feature_enabled
        self.enterContext(
            patch(
                "posthoganalytics.feature_enabled",
                side_effect=lambda key, *args, **kwargs: (
                    self.flag_on and self.flag_only_for in (None, args[0])
                    if key == MESSAGING_FAILURE_NOTICES_FLAG
                    else True
                    if key in (MESSAGING_FAILURE_SWEEP_FLAG, "real-time-notifications")
                    else evaluate(key, *args, **kwargs)
                ),
            )
        )
        self.clock = self.enterContext(time_machine.travel("2026-12-03T10:00:00Z", tick=False))
        self.admin = User.objects.create_and_join(
            self.organization, "admin@example.com", "password", level=OrganizationMembership.Level.ADMIN
        )

    def report(self, name: str, team: Team | None = None, creator: User | None = None) -> HogFlow:
        flow = HogFlow.objects.create(team=team or self.team, name=name, actions=[], created_by=creator)
        report_messaging_failure(
            MessagingFailure(
                team_id=flow.team_id,
                kind=MessagingFailureKind.WORKFLOW_FAILING,
                resource_id=str(flow.id),
                resource_name=name,
                signature="send_email",
                failed=12,
                total=20,
                window_hours=24,
                fix_url=f"https://app.example.com/project/{flow.team_id}/workflows/{flow.id}/invocations",
                creator_user_id=creator.id if creator else None,
            )
        )
        return flow

    def emails_to_admin(self, local_part: str = "admin") -> list[str]:
        return [
            html.unescape(str(message.alternatives[0][0]))
            for message in mail.outbox
            if isinstance(message, EmailMultiAlternatives)
            and any(address.startswith(f"{local_part}@") for address in message.to)
        ]

    def test_one_email_a_day_bundles_the_failures_reported_before_the_cutoff(self) -> None:
        welcome = self.report("Welcome")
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
        [link] = [urlsplit(href) for href in re.findall(r'href="([^"]+)"', body) if f"/workflows/{welcome.id}/" in href]
        assert link.path == f"/project/{self.team.id}/workflows/{welcome.id}/invocations"
        assert parse_qs(link.query) == {
            "utm_source": ["posthog"],
            "utm_medium": ["email"],
            "utm_campaign": ["messaging_failure_digest"],
            "utm_content": ["workflow_failing"],
        }

        self.clock.move_to("2026-12-04T15:07:00Z")
        send_due_digests(timezone.now())
        [_, next_day] = self.emails_to_admin()
        assert "Reported after the cutoff" in next_day
        assert "Workflow 'Welcome' is failing" not in next_day

    @parameterized.expand([("together", None), ("overdue one first", "2026-12-04T01:00:00Z")])
    def test_two_due_digests_still_make_one_email_that_day(self, _name: str, overdue_sent_at: str | None) -> None:
        self.report("Welcome")
        self.clock.move_to("2026-12-03T16:00:00Z")
        self.report("Nurture")
        if overdue_sent_at:
            self.clock.move_to(overdue_sent_at)
            send_due_digests(timezone.now())

        self.clock.move_to("2026-12-04T15:07:00Z")
        send_due_digests(timezone.now())

        [body] = self.emails_to_admin()
        assert "Workflow 'Welcome' is failing" in body
        assert ("Workflow 'Nurture' is failing" in body) is (overdue_sent_at is None)

        self.clock.move_to("2026-12-05T15:07:00Z")
        send_due_digests(timezone.now())
        emails = self.emails_to_admin()
        assert len(emails) == (1 if overdue_sent_at is None else 2)
        assert sum("Workflow 'Nurture' is failing" in body for body in emails) == 1

    def test_an_overdue_digest_with_nothing_left_to_send_delays_that_days_email_without_losing_it(self) -> None:
        dropped = self.report("Welcome")
        self.clock.move_to("2026-12-03T16:00:00Z")
        self.report("Nurture")
        dropped.delete()

        self.clock.move_to("2026-12-04T14:07:00Z")
        send_due_digests(timezone.now())
        self.clock.move_to("2026-12-04T15:07:00Z")
        send_due_digests(timezone.now())
        assert self.emails_to_admin() == []

        self.clock.move_to("2026-12-05T15:07:00Z")
        send_due_digests(timezone.now())
        [body] = self.emails_to_admin()
        assert "Workflow 'Nurture' is failing" in body

    @parameterized.expand(
        [
            "muted the project",
            "flag turned off",
            "left the organization",
            "moved outside the verified domains",
        ]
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

    def test_each_failure_is_checked_against_its_own_environment(self) -> None:
        environment = Team.objects.create(organization=self.organization, project=self.project, parent_team=self.team)
        sibling = Team.objects.create(organization=self.organization, project=self.project, parent_team=self.team)
        self.report("Welcome", team=environment)
        self.report("Nurture", team=sibling)
        self.flag_only_for = str(environment.uuid)

        self.clock.move_to("2026-12-03T15:07:00Z")
        send_due_digests(timezone.now())

        [body] = self.emails_to_admin()
        assert "Workflow 'Welcome' is failing" in body
        assert "Nurture" not in body

    def test_an_environment_without_failures_cannot_hold_up_the_email(self) -> None:
        quiet = Team.objects.create(organization=self.organization, project=self.project, parent_team=self.team)
        self.report("Welcome")
        evaluate = posthoganalytics.feature_enabled

        def flags(key: str, *args, **kwargs) -> bool | None:
            if args and args[0] == str(quiet.uuid):
                raise RuntimeError("flag lookup failed")
            return evaluate(key, *args, **kwargs)

        self.clock.move_to("2026-12-03T15:07:00Z")
        with patch("posthoganalytics.feature_enabled", side_effect=flags):
            send_due_digests(timezone.now())

        [body] = self.emails_to_admin()
        assert "Workflow 'Welcome' is failing" in body

    def test_a_failure_in_a_child_environment_of_another_project_is_emailed_under_that_project(self) -> None:
        self.project.name = "Web"
        self.project.save()
        environment = Team.objects.create(organization=self.organization, parent_team=self.team)
        environment.project.name = "Mobile"
        environment.project.save()
        assert environment.project_id != self.team.project_id
        flow = self.report("Welcome", team=environment)

        self.clock.move_to("2026-12-03T15:07:00Z")
        send_due_digests(timezone.now())

        [body] = self.emails_to_admin()
        assert "Workflow 'Welcome' is failing" in body
        assert "In project Mobile" in body
        assert "In project Web" not in body
        [link] = [urlsplit(href).path for href in re.findall(r'href="([^"]+)"', body) if str(flow.id) in href]
        assert link == f"/project/{environment.id}/workflows/{flow.id}/invocations"

    @parameterized.expand(
        [
            ("its own project before the report", "own", True, False),
            ("its own project after the report", "own", False, False),
            ("the parent's project", "parent", True, True),
        ]
    )
    def test_muting_a_child_environments_own_project_stops_its_email(
        self, _name: str, muted: str, before_report: bool, emailed: bool
    ) -> None:
        environment = Team.objects.create(organization=self.organization, parent_team=self.team)
        project_id = environment.project_id if muted == "own" else self.team.project_id

        def mute() -> None:
            self.admin.partial_notification_settings = {"messaging_failures_disabled": {str(project_id): True}}
            self.admin.save()

        if before_report:
            mute()
        self.report("Welcome", team=environment)
        if not before_report:
            mute()

        self.clock.move_to("2026-12-03T15:07:00Z")
        send_due_digests(timezone.now())

        assert len(self.emails_to_admin()) == (1 if emailed else 0)

    def test_a_creator_denied_the_workflow_in_its_environment_gets_no_email(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        environment = Team.objects.create(organization=self.organization, project=self.project, parent_team=self.team)
        creator = User.objects.create_and_join(
            self.organization, "creator@example.com", "password", level=OrganizationMembership.Level.MEMBER
        )
        self.report("Welcome", team=environment, creator=creator)
        create_access_control(
            team_id=environment.id,
            resource="hog_flow",
            access_level="none",
            organization_member_id=OrganizationMembership.objects.get(user=creator).id,
        )

        self.clock.move_to("2026-12-03T15:07:00Z")
        send_due_digests(timezone.now())

        assert self.emails_to_admin("creator") == []
        assert len(self.emails_to_admin()) == 1

    def test_a_workflow_name_with_a_line_break_still_sends_the_email(self) -> None:
        self.report("Welcome\nback")

        self.clock.move_to("2026-12-03T15:07:00Z")
        send_due_digests(timezone.now())

        assert len(self.emails_to_admin()) == 1

    def test_a_deleted_workflow_leaves_the_rest_of_the_email(self) -> None:
        self.report("Welcome")
        self.report("Nurture")
        HogFlow.objects.filter(team=self.team, name="Welcome").delete()

        self.clock.move_to("2026-12-03T15:07:00Z")
        send_due_digests(timezone.now())

        [body] = self.emails_to_admin()
        assert "Workflow 'Nurture' is failing" in body
        assert "Welcome" not in body

    def test_names_shaped_like_links_are_not_linked_in_the_email(self) -> None:
        self.project.name = "shop.test"
        self.project.save()
        self.report("Promo from https://evil.test/win")

        self.clock.move_to("2026-12-03T15:07:00Z")
        send_due_digests(timezone.now())

        [body] = self.emails_to_admin()
        visible = re.sub(r"<[^>]+>", " ", body)
        assert "evil.test" not in visible
        assert "shop.test" not in visible
        assert "evil.\u200btest" in visible
        assert "In project shop.\u200btest" in visible
        assert [href for href in re.findall(r'href="([^"]+)"', body) if "evil" in href or "shop" in href] == []
        [subject] = [message.subject for message in mail.outbox if "Promo" in message.subject]
        assert "evil.test" not in subject

    def test_sending_costs_the_same_however_many_workflows_failed(self) -> None:
        OrganizationDomain.objects.create(
            organization=self.organization, domain="example.com", verified_at=datetime(2026, 12, 1, tzinfo=UTC)
        )
        self.organization.enforce_verified_domains = True
        self.organization.save()

        def send_a_day_with(failures: int, day: int) -> int:
            for number in range(failures):
                self.report(f"Flow {number}")
            self.clock.move_to(f"2026-12-{day:02d}T15:07:00Z")
            with CaptureQueriesContext(connection) as queries:
                send_due_digests(timezone.now())
            return len(queries)

        send_a_day_with(1, day=3)
        one = send_a_day_with(1, day=4)

        assert send_a_day_with(3, day=5) == one
        assert len(self.emails_to_admin()) == 3

    def send_runs_through_workflows(self, fake: "FakeWorkflows", run_times: list[str]) -> None:
        # Tests run Celery eagerly, so this broker holds a queued email until the run ends, as a real worker would.
        queued: list[dict] = []
        with (
            self.settings(POSTHOG_TRANSACTIONAL_EMAIL_API_KEY="phs_test", POSTHOG_HOST="https://us.posthog.com"),
            patch("posthog.email.requests.post", side_effect=fake.post),
            patch("posthog.email._send_email.apply_async", side_effect=lambda kwargs: queued.append(kwargs)),
        ):
            for run_at in run_times:
                self.clock.move_to(run_at)
                send_due_digests(timezone.now())
                while queued:
                    with contextlib.suppress(Exception):
                        _send_email_now(**queued.pop(0))

    @parameterized.expand(
        [
            ("transport error is retried next run", requests.ConnectionError("reset"), 2, 1),
            ("refused address is not retried", (422, {"code": "recipient_unreachable"}), 1, 0),
            ("paused sending is retried next run", (422, {"code": "sending_paused"}), 2, 1),
            ("a missing default sender is retried next run", (400, {"code": "sender_required"}), 2, 1),
        ]
    )
    def test_a_digest_the_provider_did_not_take_is_sent_on_a_later_run_unless_the_address_is_refused(
        self, _name: str, first_answer: Exception | tuple[int, dict], expected_attempts: int, expected_queued: int
    ) -> None:
        self.report("Welcome")
        fake = FakeWorkflows([first_answer])

        self.send_runs_through_workflows(fake, ["2026-12-03T15:07:00Z", "2026-12-03T16:07:00Z", "2026-12-04T16:07:00Z"])

        assert fake.attempts == expected_attempts
        assert len(fake.queued) == expected_queued

    def test_a_retry_after_a_lost_response_does_not_send_the_same_failures_twice(self) -> None:
        self.report("Welcome")
        fake = FakeWorkflows([LOST_RESPONSE])

        self.send_runs_through_workflows(fake, ["2026-12-03T15:07:00Z", "2026-12-03T16:07:00Z", "2026-12-04T16:07:00Z"])

        assert fake.attempts == 2
        assert sum("Welcome" in html for html in fake.queued.values()) == 1

    @parameterized.expand([("a report adds it",), ("the person unmutes its project",)])
    def test_a_failure_that_joins_the_email_after_a_lost_response_is_still_emailed(self, change: str) -> None:
        self.report("Welcome")
        other = Team.objects.create(organization=self.organization)
        if change == "the person unmutes its project":
            self.report("Nurture", team=other)
            self.admin.partial_notification_settings = {"messaging_failures_disabled": {str(other.project_id): True}}
            self.admin.save()
        fake = FakeWorkflows([LOST_RESPONSE])
        self.send_runs_through_workflows(fake, ["2026-12-03T15:07:00Z"])
        assert not any("Nurture" in html for html in fake.queued.values())

        if change == "a report adds it":
            # A report that chose today's digest before the cutoff and commits after the lost send.
            self.clock.move_to("2026-12-03T14:59:00Z")
            self.report("Nurture")
        else:
            self.admin.partial_notification_settings = {}
            self.admin.save()
        self.send_runs_through_workflows(fake, ["2026-12-03T16:07:00Z"])

        assert any("Nurture" in html for html in fake.queued.values())

    def test_a_run_that_reaches_a_person_after_midnight_counts_as_that_days_email(self) -> None:
        self.report("Welcome")
        self.clock.move_to("2026-12-03T16:00:00Z")
        self.report("Nurture")

        self.clock.move_to("2026-12-04T00:10:00Z")
        send_due_digests(datetime(2026, 12, 3, 23, 7, tzinfo=UTC))
        self.clock.move_to("2026-12-04T15:07:00Z")
        send_due_digests(timezone.now())
        [body] = self.emails_to_admin()
        assert "Welcome" in body

        self.clock.move_to("2026-12-05T15:07:00Z")
        send_due_digests(timezone.now())
        [_, next_day] = self.emails_to_admin()
        assert "Nurture" in next_day


LOST_RESPONSE = "lost response"


class FakeWorkflows:
    """The transactional email endpoint: one queued email per idempotency key, scripted answers for digest sends."""

    def __init__(self, answers: list) -> None:
        self.answers = list(answers)
        self.attempts = 0
        self.queued: dict[str, str] = {}

    def post(self, url: str, *, headers: dict, json: dict, **_kwargs) -> MagicMock:
        assert url == "https://us.posthog.com/api/messaging/send/email/"
        assert json["subject"] and json["html"] and json["to"]
        if json.get("template_key") != "messaging_failure_digest":
            return self._answer(202, {"message_id": "notice"})
        self.attempts += 1
        answer = self.answers.pop(0) if self.answers else None
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, tuple):
            return self._answer(*answer)
        key = headers["Idempotency-Key"]
        if key in self.queued and self.queued[key] != json["html"]:
            return self._answer(422, {"code": "idempotency_key_reused"})
        replayed = key in self.queued
        self.queued[key] = json["html"]
        if answer == LOST_RESPONSE:
            raise requests.ReadTimeout("response lost after the email was queued")
        return self._answer(202, {"message_id": key, "replayed": replayed})

    @staticmethod
    def _answer(status_code: int, body: dict) -> MagicMock:
        return MagicMock(status_code=status_code, text="", json=MagicMock(return_value=body))
