import re
import html
import json
from typing import Any

from unittest.mock import patch

from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.test import override_settings
from django.utils import timezone

import posthoganalytics
from parameterized import parameterized
from structlog.testing import capture_logs

from posthog.constants import AvailableFeature
from posthog.models.organization import OrganizationMembership
from posthog.models.organization_domain import OrganizationDomain
from posthog.models.team import Team
from posthog.models.user import User

from products.access_control.backend.models.access_control import AccessControl
from products.workflows.backend.facade.transactional_emails import create_code_email_workflow
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.services import workflow_email_senders
from products.workflows.backend.services.workflow_email_senders import SENDER_UNUSABLE_NOTICE_FLAG
from products.workflows.backend.tasks.workflow_email_health import (
    notify_unusable_workflow_email_senders,
    send_workflow_email_sender_unusable_project_notice,
)
from products.workflows.backend.test.email_domain_api_test_case import DOMAIN, EmailDomainApiTestCase


def email_step(step_id: str, name: str, sender_id: int, *rotation: int) -> dict[str, Any]:
    sender: dict[str, Any] = {
        "integrationId": sender_id,
        **({"integrationIds": [sender_id, *rotation]} if rotation else {}),
    }
    return step_sending_as(step_id, name, {"from": sender})


def listed_workflows(message: mail.EmailMessage) -> list[str]:
    assert isinstance(message, EmailMultiAlternatives)
    return re.findall(r"/workflows/([0-9a-f-]{36})/workflow", str(message.alternatives[0][0]))


def step_sending_as(step_id: str, name: str, email: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": step_id,
        "name": name,
        "type": "function_email",
        "config": {"template_id": "template-email", "inputs": {"email": {"value": email}}},
    }


class TestWorkflowEmailSenderNotices(EmailDomainApiTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.rolled_out: bool | None = True
        self.targeted_project: str | None = None
        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        evaluate = posthoganalytics.feature_enabled
        self.enterContext(
            patch(
                "posthoganalytics.feature_enabled",
                side_effect=lambda key, *args, **kwargs: (
                    self.flag_decision(kwargs["groups"])
                    if key == SENDER_UNUSABLE_NOTICE_FLAG
                    else evaluate(key, *args, **kwargs)
                ),
            )
        )
        self.verified = self.verified_sender(f"hello@{DOMAIN}")
        self.unverified = self.create_sender(f"news@{DOMAIN}")
        self.deleted = self.create_sender(f"old@{DOMAIN}")
        assert self.client.delete(f"/api/projects/{self.team.id}/integrations/{self.deleted}").status_code == 204
        mail.outbox.clear()

    def flag_decision(self, groups: dict[str, str]) -> bool | None:
        if self.targeted_project is not None:
            return groups["project"] == self.targeted_project
        return self.rolled_out

    def workflow(
        self, name: str, *steps: dict[str, Any], state: str = HogFlow.State.ACTIVE, creator: User | None = None
    ) -> HogFlow:
        trigger = {
            "id": "trigger_node",
            "name": "Trigger",
            "type": "trigger",
            "config": {"type": "event", "filters": {}},
        }
        return HogFlow.objects.create(
            team=self.team, name=name, status=state, actions=[trigger, *steps], created_by=creator or self.user
        )

    def test_emails_the_admins_once_about_live_workflow_steps_whose_sender_cannot_send(self) -> None:
        self.team.name = "Shop at evil.com"
        self.team.save()
        broken = self.workflow(
            "Onboarding at evil.com",
            email_step("welcome", "Welcome email", self.verified, self.deleted, self.unverified),
            email_step("hello", "Hello email", self.verified),
            email_step("reminder", "Reminder email", self.deleted),
            email_step("tips", "Tips from evil.com", self.unverified),
            step_sending_as("follow_up", "Follow-up email", {"from": {"integrationId": None, "integrationIds": []}}),
            step_sending_as("last_call", "Last call email", {"subject": "Last call"}),
            step_sending_as("rotation", "Rotation email", {"from": {"integrationIds": [self.verified]}}),
            step_sending_as(
                "boolean_id",
                "Boolean rotation email",
                {"from": {"integrationId": True, "integrationIds": [self.verified]}},
            ),
            step_sending_as(
                "fraction_id",
                "Fraction rotation email",
                {"from": {"integrationId": 1.5, "integrationIds": [self.verified]}},
            ),
            step_sending_as(
                "null_rotation",
                "Null rotation email",
                {"from": {"integrationId": self.verified, "integrationIds": None}},
            ),
            email_step("long_rotation", "Long rotation email", self.verified, *[self.verified] * 10),
            step_sending_as(
                "null_name", "Null sender name email", {"from": {"integrationId": self.verified, "name": None}}
            ),
            step_sending_as(
                "runtime_email", "Runtime email", {"$$_extend_object": "{event.properties.email}", "subject": "Hi"}
            ),
            step_sending_as(
                "runtime_from", "Runtime sender email", {"from": {"$$_extend_object": "{event.properties.sender}"}}
            ),
            {
                **step_sending_as("templated_from", "Templated sender email", {}),
                "config": {
                    "template_id": "template-email",
                    "inputs": {"email": {"value": {"from": "{event.properties.sender}"}}},
                },
            },
            step_sending_as(
                "templated_id",
                "Templated sender id email",
                {"from": {"integrationId": "{42}", "integrationIds": [self.verified]}},
            ),
            step_sending_as("literal_from", "Literal sender email", {"from": "Sales"}),
            step_sending_as(
                "null_next_to_extend",
                "Null sender next to merged email",
                {"from": {"$$_extend_object": "{event.properties.sender}", "integrationId": None}},
            ),
            step_sending_as(
                "null_rotation_next_to_extend",
                "Null rotation next to merged email",
                {"from": {"$$_extend_object": "{event.properties.sender}", "integrationIds": None}},
            ),
            step_sending_as(
                "stored_from",
                "Stored sender email",
                {"$$_extend_object": "{event.properties.email}", "from": {"integrationId": None}},
            ),
            {
                **step_sending_as("liquid", "Liquid email", {"from": {"$$_extend_object": "{{ event.properties }}"}}),
                "config": {
                    "template_id": "template-email",
                    "inputs": {
                        "email": {
                            "templating": "liquid",
                            "value": {"from": {"$$_extend_object": "{{ event.properties }}"}},
                        }
                    },
                },
            },
        )
        broken.actions.append(
            {"id": "wait", "name": "Wait a day", "type": "delay", "config": {"template_id": "template-email"}}
        )
        broken.save()
        create_code_email_workflow(team_id=self.team.id, key="receipt")
        renewals = self.workflow("Renewals", email_step("renew", "Renewal email", self.unverified))
        self.workflow("Healthy", email_step("hello", "Hello email", self.verified))
        self.workflow("Draft", email_step("welcome", "Welcome email", self.deleted), state=HogFlow.State.DRAFT)
        self.workflow("Archived", email_step("welcome", "Welcome email", self.deleted), state=HogFlow.State.ARCHIVED)

        notify_unusable_workflow_email_senders()
        notify_unusable_workflow_email_senders()

        [message] = mail.outbox
        assert message.to == [self.user.email]
        assert "2 workflows" in message.subject
        assert isinstance(message, EmailMultiAlternatives)
        body = str(message.alternatives[0][0])
        text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", body)).split())
        assert (
            "Welcome email : A sender can't be found. A sender's domain isn't verified yet. "
            "Reminder email : A sender can't be found. "
            "Tips from evil.\u200bcom : A sender's domain isn't verified yet. "
            "Follow-up email : It has no sender. Choose a verified sender. "
            "Last call email : It has no sender. Choose a verified sender. "
            "Rotation email : A sender can't be found. "
            "Boolean rotation email : A sender can't be found. "
            "Null rotation email : A sender can't be found. "
            "Long rotation email : A sender can't be found. "
            "Null sender name email : A sender can't be found. "
            "Literal sender email : It has no sender. Choose a verified sender. "
            "Null sender next to merged email : It has no sender. Choose a verified sender. "
            "Null rotation next to merged email : It has no sender. Choose a verified sender. "
            "Stored sender email : It has no sender. Choose a verified sender. "
            "Liquid email : It has no sender. Choose a verified sender. "
            "Renewals Open workflow Renewal email : A sender's domain isn't verified yet. How to fix it"
        ) in text
        assert "Hello email" not in text
        assert "Fraction rotation email" not in text
        assert "Runtime email" not in text
        assert "Runtime sender email" not in text
        assert "Templated sender email" not in text
        assert "Templated sender id email" not in text
        assert "Wait a day" not in text
        assert "evil.com" not in body + message.subject
        assert listed_workflows(message) == [str(broken.id), str(renewals.id)]
        assert f"/project/{self.team.id}/workflows/{broken.id}/workflow" in body

    def test_reads_a_projects_workflows_past_the_first_page(self) -> None:
        for number in range(50):
            self.workflow(f"Healthy {number}", email_step("hello", "Hello email", self.verified))
        self.workflow("Onboarding", email_step("welcome", "Welcome email", self.deleted))

        notify_unusable_workflow_email_senders()

        assert ["Onboarding" in message.subject for message in mail.outbox] == [True]

    @parameterized.expand(
        [
            ("another_workflow_breaks", "deleted"),
            ("another_workflow_recovers", "deleted"),
            ("the_sender_becomes_unverified", "deleted"),
            ("a_step_without_a_sender_joins", "deleted"),
            ("a_second_step_without_a_sender_joins", "none"),
            ("two_steps_without_a_sender_replace_one", "none"),
            ("a_second_step_the_queue_refuses_joins", "text_id"),
            ("two_broken_steps_swap_their_failures", "none"),
        ]
    )
    def test_emails_again_when_the_steps_senders_break_differently(self, change: str, first_sender: str) -> None:
        first_id = "a|no_sender:b" if change == "two_steps_without_a_sender_replace_one" else "welcome"
        first_emails: dict[str, dict[str, Any]] = {
            "deleted": {"from": {"integrationId": self.deleted}},
            "none": {},
            "text_id": {"from": {"integrationId": str(self.verified)}},
        }
        first = step_sending_as(first_id, "Welcome email", first_emails[first_sender])
        refused = step_sending_as("follow_up", "Follow-up email", {"from": {"integrationId": str(self.unverified)}})
        swap = change == "two_broken_steps_swap_their_failures"
        flow = self.workflow("Onboarding", first, *([refused] if swap else []))
        renewals = self.workflow("Renewals", email_step("renew", "Renewal email", self.deleted))
        if change != "another_workflow_recovers":
            renewals.status = HogFlow.State.DRAFT
            renewals.save()
        notify_unusable_workflow_email_senders()
        trigger, welcome = flow.actions[:2]
        senderless = step_sending_as("follow_up", "Follow-up email", {})
        if change == "another_workflow_breaks":
            renewals.status = HogFlow.State.ACTIVE
            renewals.save()
        elif change == "another_workflow_recovers":
            renewals.actions = [renewals.actions[0], email_step("renew", "Renewal email", self.verified)]
            renewals.save()
        flow.actions = {
            "another_workflow_breaks": flow.actions,
            "another_workflow_recovers": flow.actions,
            "the_sender_becomes_unverified": [trigger, email_step("welcome", "Welcome email", self.unverified)],
            "a_step_without_a_sender_joins": [trigger, welcome, senderless],
            "a_second_step_without_a_sender_joins": [trigger, welcome, senderless],
            "two_broken_steps_swap_their_failures": [
                trigger,
                step_sending_as("welcome", "Welcome email", {"from": {"integrationId": str(self.verified)}}),
                step_sending_as("follow_up", "Follow-up email", {}),
            ],
            "a_second_step_the_queue_refuses_joins": [trigger, welcome, refused],
            "two_steps_without_a_sender_replace_one": [
                trigger,
                step_sending_as("a", "Welcome email", {}),
                step_sending_as("b", "Follow-up email", {}),
            ],
        }[change]
        flow.save()

        notify_unusable_workflow_email_senders()

        assert len(mail.outbox) == 2
        both = change == "another_workflow_breaks"
        assert listed_workflows(mail.outbox[1]) == [str(flow.id), *([str(renewals.id)] if both else [])]
        assert ("2 workflows" in mail.outbox[1].subject) is both

    @parameterized.expand(
        [
            (
                "too_many_workflows",
                26,
                1,
                25,
                25,
                "found. And 1 more workflow. Open it from Workflows , Broadcasts or Transactional .",
            ),
            (
                "too_many_steps",
                3,
                60,
                2,
                100,
                "found. And 20 more steps. Open the workflow to see them. And 1 more workflow. Open it from Workflows , Broadcasts or Transactional .",
            ),
            (
                "one_workflow_with_too_many_steps",
                1,
                120,
                1,
                100,
                "found. And 20 more steps. Open the workflow to see them. How",
            ),
        ]
    )
    def test_one_email_lists_a_bounded_part_of_many_broken_workflows(
        self, _name: str, workflow_count: int, step_count: int, shown: int, shown_steps: int, more: str
    ) -> None:
        flows = [
            self.workflow(
                f"Flow {n}", *[email_step(f"step_{step}", "Welcome email", self.deleted) for step in range(step_count)]
            )
            for n in range(workflow_count)
        ]

        notify_unusable_workflow_email_senders()

        [message] = mail.outbox
        assert isinstance(message, EmailMultiAlternatives)
        body = str(message.alternatives[0][0])
        text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", body)).split())
        assert listed_workflows(message) == [str(flow.id) for flow in flows[:shown]]
        assert text.count("A sender can't be found.") == shown_steps
        assert more in text
        for unlisted_path in ("workflows", "broadcasts", "transactional"):
            assert (f'/project/{self.team.id}/{unlisted_path}"' in body) is (shown < workflow_count)

        last = flows[-1]
        last.actions = [*last.actions[:-1], email_step(f"step_{step_count - 1}", "Welcome email", self.unverified)]
        last.save()
        notify_unusable_workflow_email_senders()
        if shown < workflow_count:
            last.status = HogFlow.State.DRAFT
            last.save()
            self.workflow(
                "Replacement",
                *[email_step(f"step_{step}", "Welcome email", self.deleted) for step in range(step_count)],
            )
            notify_unusable_workflow_email_senders()
        assert len(mail.outbox) == 1

        if shown < workflow_count:
            self.workflow("Another", email_step("step_0", "Welcome email", self.deleted))
        else:
            last.actions = [*last.actions, email_step(f"step_{step_count}", "Welcome email", self.deleted)]
            last.save()
        notify_unusable_workflow_email_senders()

        assert len(mail.outbox) == 2

    def test_one_email_fits_the_workflows_transport_however_its_names_grow(self) -> None:
        # NFKC turns this one character into 18, so a name within its limit can grow after sanitizing.
        grows = "\ufdfa"
        for _ in range(25):
            self.workflow(grows * 400, *[email_step(f"step_{step}", grows * 1000, self.deleted) for step in range(4)])

        notify_unusable_workflow_email_senders()

        [message] = mail.outbox
        assert isinstance(message, EmailMultiAlternatives)
        content = {"subject": message.subject, "html": message.alternatives[0][0], "text": message.body}
        # The Workflows intake refuses a job over 1.5 MiB (INTAKE_MESSAGE_MAX_BYTES in nodejs/src/cdp/intake), and the
        # job carries more fields than the content, so the content keeps well under it.
        assert len(json.dumps(content, ensure_ascii=False).encode()) < 1024 * 1024

    @parameterized.expand(
        [
            ("still_broken", 1),
            ("rollout_targets_this_project_by_its_key", 1),
            ("rollout_switched_off", 0),
            ("sender_fixed", 0),
            ("workflow_archived", 0),
            ("workflow_deleted", 0),
        ]
    )
    def test_a_queued_notice_sends_only_while_the_workflow_still_cannot_send(self, change: str, sent: int) -> None:
        flow = self.workflow("Onboarding", email_step("welcome", "Welcome email", self.deleted))
        if change == "rollout_targets_this_project_by_its_key":
            self.rolled_out = False
            self.targeted_project = str(self.team.uuid)
        elif change == "rollout_switched_off":
            self.rolled_out = False
        elif change == "sender_fixed":
            flow.actions = [flow.actions[0], email_step("welcome", "Welcome email", self.verified)]
            flow.save()
        elif change == "workflow_archived":
            flow.status = HogFlow.State.ARCHIVED
            flow.save()
        elif change == "workflow_deleted":
            HogFlow.objects.filter(id=flow.id).delete()

        send_workflow_email_sender_unusable_project_notice(team_id=self.team.id)

        assert len(mail.outbox) == sent

    @parameterized.expand(
        [
            ("held_back", False, 1, 0),
            ("undecided", None, 0, 1),
        ]
    )
    def test_projects_outside_the_rollout_are_only_logged(
        self, _name: str, rollout: bool | None, held_back: int, undecided: int
    ) -> None:
        self.rolled_out = rollout
        flow = self.workflow("Onboarding", email_step("welcome", "Welcome email", self.deleted))

        with capture_logs() as logs:
            notify_unusable_workflow_email_senders()

        assert mail.outbox == []
        [summary] = [log for log in logs if log["event"] == "workflow_email_sender_unusable_shadow"]
        assert (summary["held_back"], summary["undecided"]) == (held_back, undecided)
        listed = [log for log in logs if log["event"] == "workflow_email_sender_unusable_held_back"]
        expected = {
            "team_id": self.team.id,
            "workflows": [
                {"workflow_id": str(flow.id), "sender_ids": [str(self.deleted)], "has_step_without_sender": False}
            ],
        }
        assert [{key: log[key] for key in expected} for log in listed] == [expected][:held_back]

    def test_a_notice_that_cannot_be_queued_names_its_workflows(self) -> None:
        onboarding = self.workflow("Onboarding", email_step("welcome", "Welcome email", self.deleted))
        renewals = self.workflow("Renewals", email_step("renew", "Renewal email", self.deleted))
        self.enterContext(
            patch.object(
                send_workflow_email_sender_unusable_project_notice, "delay", side_effect=ConnectionError("broker down")
            )
        )

        with capture_logs() as logs:
            notify_unusable_workflow_email_senders()

        [failure] = [log for log in logs if log["event"] == "workflow_email_sender_unusable_dispatch_failed"]
        assert (failure["team_id"], failure["workflow_ids"]) == (self.team.id, [str(onboarding.id), str(renewals.id)])

    @parameterized.expand([("still_a_member", True), ("left_the_organization", False)])
    def test_includes_each_workflow_creator_while_they_can_open_the_project(self, _name: str, member: bool) -> None:
        creator = User.objects.create_and_join(self.organization, "creator@example.com", None)
        if not member:
            OrganizationMembership.objects.filter(user=creator).delete()
        onboarding = self.workflow("Onboarding", email_step("welcome", "Welcome email", self.deleted), creator=creator)
        renewals = self.workflow("Renewals", email_step("renew", "Renewal email", self.deleted))

        notify_unusable_workflow_email_senders()

        listed = {address: listed_workflows(message) for message in mail.outbox for address in message.to}
        assert listed == {
            self.user.email: [str(onboarding.id), str(renewals.id)],
            **({"creator@example.com": [str(onboarding.id)]} if member else {}),
        }

    def test_emails_again_only_the_people_who_can_see_what_changed(self) -> None:
        creator = User.objects.create_and_join(self.organization, "creator@example.com", None)
        self.workflow("Onboarding", email_step("welcome", "Welcome email", self.deleted), creator=creator)
        renewals = self.workflow("Renewals", email_step("renew", "Renewal email", self.deleted))
        notify_unusable_workflow_email_senders()
        renewals.actions = [renewals.actions[0], email_step("renew", "Renewal email", self.unverified)]
        renewals.save()

        notify_unusable_workflow_email_senders()

        assert sorted(address for message in mail.outbox for address in message.to) == sorted(
            [self.user.email, self.user.email, "creator@example.com"]
        )

    @parameterized.expand(
        [
            ("workflow_private_creator_left", True, [("everyone", "this_workflow", "none")], ["org_admin"]),
            ("others_outside_the_verified_domain", False, [("everyone", "verified_domain", "enforced")], ["org_admin"]),
            ("organization_deactivated", False, [("everyone", "organization", "deactivated")], []),
            (
                "creator_lost_workflows_access",
                False,
                [("creator", "workflows", "none")],
                ["org_admin", "project_admin"],
            ),
            (
                "creator_kept_a_grant_on_this_workflow",
                False,
                [("creator", "workflows", "none"), ("creator", "this_workflow", "viewer")],
                ["org_admin", "project_admin", "creator"],
            ),
            ("creator_lost_project_access", False, [("creator", "project", "none")], ["org_admin", "project_admin"]),
            (
                "creator_kept_a_grant_on_another_workflow",
                False,
                [("creator", "workflows", "none"), ("creator", "another_workflow", "viewer")],
                ["org_admin", "project_admin", "creator"],
            ),
        ]
    )
    def test_emails_exactly_the_people_who_can_open_the_workflow(
        self, _name: str, creator_leaves: bool, rules: list[tuple[str, str, str]], emailed: list[str]
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        people = {
            "org_admin": self.user,
            "project_admin": User.objects.create_and_join(self.organization, "project-admin@example.com", None),
            "creator": User.objects.create_and_join(self.organization, "creator@example.com", None),
        }
        members = {name: OrganizationMembership.objects.get(user=user) for name, user in people.items()}
        flow = self.workflow(
            "Onboarding", email_step("welcome", "Welcome email", self.deleted), creator=people["creator"]
        )
        AccessControl.objects.create(
            team=self.team,
            resource="project",
            resource_id=str(self.team.id),
            access_level="admin",
            organization_member=members["project_admin"],
        )
        another = self.workflow("Renewals", email_step("renew", "Renewal email", self.deleted))
        for who, scope, level in rules:
            if scope == "verified_domain":
                OrganizationDomain.objects.create(
                    organization=self.organization, domain=self.user.email.split("@")[1], verified_at=timezone.now()
                )
                self.organization.enforce_verified_domains = True
                self.organization.save()
                continue
            if scope == "organization":
                self.organization.is_active = False
                self.organization.save()
                continue
            AccessControl.objects.create(
                team=self.team,
                resource="project" if scope == "project" else "hog_flow",
                resource_id={
                    "project": str(self.team.id),
                    "this_workflow": str(flow.id),
                    "another_workflow": str(another.id),
                }.get(scope),
                access_level=level,
                organization_member=members.get(who),
            )
        if creator_leaves:
            members["creator"].delete()

        notify_unusable_workflow_email_senders()

        listed: dict[str, list[str]] = {}
        for message in mail.outbox:
            for address in message.to:
                listed.setdefault(address, []).extend(listed_workflows(message))
        assert {address for address, flows in listed.items() if str(flow.id) in flows} == {
            people[name].email for name in emailed
        }
        for name, user in people.items():
            self.client.force_login(user)
            can_open = [
                str(workflow.id)
                for workflow in (flow, another)
                if self.client.get(f"/api/projects/{self.team.id}/hog_flows/{workflow.id}").status_code == 200
            ]
            assert sorted(listed.get(user.email, [])) == sorted(can_open), name

    def test_a_malformed_workflow_does_not_hide_the_projects_other_notices(self) -> None:
        malformed = email_step("welcome", "Welcome email", self.deleted)
        malformed["config"]["inputs"] = ["not an input map"]
        malformed_flow = HogFlow.objects.create(
            team=self.team, name="Malformed", status=HogFlow.State.ACTIVE, actions=[malformed]
        )
        onboarding = self.workflow("Onboarding", email_step("welcome", "Welcome email", self.deleted))

        notify_unusable_workflow_email_senders()

        [message] = mail.outbox
        assert listed_workflows(message) == [str(malformed_flow.id), str(onboarding.id)]

    def test_a_project_that_fails_does_not_stop_the_others(self) -> None:
        other = Team.objects.create(organization=self.organization, name="Other project")
        verify = workflow_email_senders.own_sender_verification
        self.enterContext(
            patch(
                f"{workflow_email_senders.__name__}.own_sender_verification",
                side_effect=lambda team_id: verify(team_id) if team_id == other.id else 1 / 0,
            )
        )
        self.workflow("Onboarding", email_step("welcome", "Welcome email", self.deleted))
        HogFlow.objects.create(
            team=other,
            name="Renewals",
            status=HogFlow.State.ACTIVE,
            actions=[email_step("renew", "Renewal email", self.deleted)],
        )

        notify_unusable_workflow_email_senders()

        assert ["Renewals" in message.subject for message in mail.outbox] == [True]
