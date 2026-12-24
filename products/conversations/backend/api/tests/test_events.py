import uuid
from datetime import datetime, timedelta

import time_machine
from posthog.test.base import APIBaseTest, BaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events
from unittest.mock import Mock, patch

from django.core.cache import cache
from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.user import User
from posthog.settings import SITE_URL

from products.access_control.backend.models.role import Role
from products.conversations.backend.events import (
    EVENT_SOURCE,
    MAX_CUSTOMER_TRAIT_LENGTH,
    _get_customer_properties,
    _resolve_groups_from_analytics,
    build_ticket_tag_added_event,
    capture_message_received,
    capture_message_sent,
    capture_private_message_sent,
    capture_ticket_assigned,
    capture_ticket_created,
    capture_ticket_priority_changed,
    capture_ticket_status_changed,
    capture_ticket_tag_added,
)
from products.conversations.backend.models import Ticket, TicketAssignment
from products.conversations.backend.models.constants import OrganizationIdSource
from products.customer_analytics.backend.facade import contracts as ca_contracts


def _capture_ticket_tag_added(ticket: Ticket, tag_id: str, tag_name: str) -> None:
    event = build_ticket_tag_added_event(ticket, tag_id, tag_name)
    capture_ticket_tag_added(event, event_uuid=str(uuid.uuid4()), timestamp="2026-11-09T12:00:00+00:00")


class TestCustomerProperties(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "text_over_the_cap",
                dict.fromkeys(("name", "email"), "n" * (MAX_CUSTOMER_TRAIT_LENGTH + 1)),
                "n" * MAX_CUSTOMER_TRAIT_LENGTH,
            ),
            ("non_text_traits", {"name": {"first": "Ada"}, "email": 42}, ""),
            ("non_object_traits", ["Ada"], ""),
        ]
    )
    def test_name_and_email_are_capped_text(self, _name: str, traits: object, expected: str) -> None:
        properties = _get_customer_properties(Ticket(anonymous_traits=traits))

        assert (properties["customer_name"], properties["customer_email"]) == (expected, expected)


class TestConversationEvents(BaseTest):
    def setUp(self):
        super().setUp()
        # The resolved-groups cache is keyed by (team_id, distinct_ids), both reused across tests here.
        cache.clear()
        self.widget_session_id = str(uuid.uuid4())
        self.ticket = Ticket.objects.create_with_number(
            team=self.team,
            widget_session_id=self.widget_session_id,
            distinct_id="customer-123",
            channel_source="widget",
            status="new",
            priority="high",
            anonymous_traits={"name": "Test Customer", "email": "test@example.com"},
        )

    @parameterized.expand([("with_session", "session-abc"), ("without_session", None)])
    @patch("products.conversations.backend.events.capture_internal")
    def test_capture_ticket_created_uses_team_token(self, _name, session_id, mock_capture):
        self.ticket.session_id = session_id
        self.ticket.save(update_fields=["session_id"])
        capture_ticket_created(self.ticket)

        mock_capture.assert_called_once()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["token"] == self.team.api_token
        assert call_kwargs["event_name"] == "$conversation_ticket_created"
        assert call_kwargs["event_source"] == EVENT_SOURCE
        assert call_kwargs["distinct_id"] == self.ticket.distinct_id
        assert call_kwargs["properties"]["ticket_id"] == str(self.ticket.id)
        assert call_kwargs["properties"]["customer_name"] == "Test Customer"
        assert call_kwargs["properties"]["customer_email"] == "test@example.com"
        assert call_kwargs["properties"].get("$session_id") == session_id

    @patch("products.conversations.backend.events.capture_internal")
    def test_capture_ticket_status_changed_uses_team_token(self, mock_capture):
        self.ticket.session_id = "session-abc"
        self.ticket.save(update_fields=["session_id"])
        capture_ticket_status_changed(self.ticket, "new", "pending", actor=self.user, actor_type="user")

        mock_capture.assert_called_once()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["token"] == self.team.api_token
        assert call_kwargs["event_name"] == "$conversation_ticket_status_changed"
        assert call_kwargs["event_source"] == EVENT_SOURCE
        assert call_kwargs["distinct_id"] == self.user.distinct_id
        assert call_kwargs["properties"]["old_status"] == "new"
        assert call_kwargs["properties"]["new_status"] == "pending"
        assert call_kwargs["properties"]["actor_type"] == "user"
        assert call_kwargs["properties"]["actor_id"] == self.user.id
        assert call_kwargs["properties"]["actor_email"] == self.user.email
        # Customer identity travels alongside the actor so workflows can email the customer,
        # not the team member the event's distinct_id is attributed to.
        assert call_kwargs["properties"]["customer_name"] == "Test Customer"
        assert call_kwargs["properties"]["customer_email"] == "test@example.com"
        assert call_kwargs["properties"]["customer_distinct_id"] == self.ticket.distinct_id
        assert "$session_id" not in call_kwargs["properties"]

    @patch("products.conversations.backend.events.capture_internal")
    def test_capture_ticket_priority_changed_uses_team_token(self, mock_capture):
        capture_ticket_priority_changed(self.ticket, None, "high", actor=self.user, actor_type="user")

        mock_capture.assert_called_once()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["token"] == self.team.api_token
        assert call_kwargs["event_name"] == "$conversation_ticket_priority_changed"
        assert call_kwargs["event_source"] == EVENT_SOURCE
        assert call_kwargs["distinct_id"] == self.user.distinct_id
        assert call_kwargs["properties"]["old_priority"] is None
        assert call_kwargs["properties"]["new_priority"] == "high"
        assert call_kwargs["properties"]["actor_type"] == "user"
        assert call_kwargs["properties"]["actor_id"] == self.user.id
        assert call_kwargs["properties"]["actor_email"] == self.user.email
        assert call_kwargs["properties"]["customer_email"] == "test@example.com"
        assert call_kwargs["properties"]["customer_distinct_id"] == self.ticket.distinct_id

    @patch("products.conversations.backend.events.capture_internal")
    def test_capture_ticket_assigned_uses_team_token(self, mock_capture):
        capture_ticket_assigned(self.ticket, "user", "123", actor=self.user, actor_type="user")

        mock_capture.assert_called_once()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["token"] == self.team.api_token
        assert call_kwargs["event_name"] == "$conversation_ticket_assigned"
        assert call_kwargs["event_source"] == EVENT_SOURCE
        assert call_kwargs["distinct_id"] == self.user.distinct_id
        assert call_kwargs["properties"]["assignee_type"] == "user"
        assert call_kwargs["properties"]["assignee_id"] == "123"
        assert call_kwargs["properties"]["actor_type"] == "user"
        assert call_kwargs["properties"]["actor_id"] == self.user.id
        assert call_kwargs["properties"]["actor_email"] == self.user.email
        assert call_kwargs["properties"]["customer_email"] == "test@example.com"
        assert call_kwargs["properties"]["customer_distinct_id"] == self.ticket.distinct_id

    @patch("products.conversations.backend.events.capture_internal")
    def test_capture_ticket_assigned_stamps_role_name(self, mock_capture):
        role = Role.objects.create(name="Data Warehouse", organization=self.organization)
        capture_ticket_assigned(self.ticket, "role", str(role.id), actor=self.user, actor_type="user")

        properties = mock_capture.call_args.kwargs["properties"]
        assert properties["assignee_type"] == "role"
        assert properties["assignee_id"] == str(role.id)
        assert properties["assignee_role_name"] == "Data Warehouse"

    @parameterized.expand([("without_organization", None), ("with_organization", "org-123")])
    @patch("products.conversations.backend.events.capture_internal")
    def test_capture_ticket_tag_added(self, _name, organization_id, mock_capture):
        self.ticket.organization_id = organization_id
        tag_id, event_uuid = str(uuid.uuid4()), str(uuid.uuid4())

        event = build_ticket_tag_added_event(self.ticket, tag_id, "sf-lead", actor=self.user, actor_type="user")
        capture_ticket_tag_added(event, event_uuid=event_uuid, timestamp="2026-11-09T12:00:00+00:00")

        mock_capture.assert_called_once()
        call_kwargs = mock_capture.call_args.kwargs
        assert (call_kwargs["event_uuid"], call_kwargs["timestamp"]) == (event_uuid, "2026-11-09T12:00:00+00:00")
        assert call_kwargs["token"] == self.team.api_token
        assert call_kwargs["event_name"] == "$conversation_ticket_tag_added"
        assert call_kwargs["distinct_id"] == self.user.distinct_id
        properties = call_kwargs["properties"]
        assert properties["tag"] == "sf-lead"
        assert properties["tag_id"] == tag_id
        assert properties["customer_distinct_id"] == self.ticket.distinct_id
        assert properties.get("organization_id") == organization_id
        assert "$groups" not in properties

    @parameterized.expand(
        [
            ("unassigned", None, None, None),
            ("user", "user", None, None),
            ("role", "role", "Support Escalations", "Support Escalations"),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    def test_message_events_stamp_current_assignment(
        self, _name, assignment_kind, role_name, expected_role_name, mock_capture
    ):
        if assignment_kind == "user":
            TicketAssignment.objects.create(ticket=self.ticket, user=self.user)
            expected_type, expected_id = "user", str(self.user.id)
        elif assignment_kind == "role":
            role = Role.objects.create(name=role_name, organization=self.organization)
            TicketAssignment.objects.create(ticket=self.ticket, role=role)
            expected_type, expected_id = "role", str(role.id)
        else:
            expected_type, expected_id = None, None

        capture_message_received(self.ticket, "msg-1", "hi")
        received = mock_capture.call_args.kwargs["properties"]
        capture_message_sent(self.ticket, "msg-2", "hello", author=self.user)
        sent = mock_capture.call_args.kwargs["properties"]

        for properties in (received, sent):
            assert properties["assignee_type"] == expected_type
            assert properties["assignee_id"] == expected_id
            assert properties["assignee_role_name"] == expected_role_name

    @patch("products.conversations.backend.events.produce_internal_event")
    @patch("products.conversations.backend.events.capture_internal")
    def test_capture_message_sent_uses_team_token(self, mock_capture, mock_produce_internal_event):
        capture_message_sent(self.ticket, "msg-123", "Hello customer", author=self.user)

        mock_capture.assert_called_once()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["token"] == self.team.api_token
        assert call_kwargs["event_name"] == "$conversation_message_sent"
        assert call_kwargs["event_source"] == EVENT_SOURCE
        assert call_kwargs["distinct_id"] == self.user.distinct_id
        assert call_kwargs["properties"]["message_id"] == "msg-123"
        assert call_kwargs["properties"]["message_content"] == "Hello customer"
        assert call_kwargs["properties"]["author_type"] == "team"
        assert call_kwargs["properties"]["actor_type"] == "user"
        assert call_kwargs["properties"]["actor_id"] == self.user.id
        assert call_kwargs["properties"]["actor_email"] == self.user.email
        assert call_kwargs["properties"]["customer_name"] == "Test Customer"
        assert call_kwargs["properties"]["customer_email"] == "test@example.com"
        assert call_kwargs["properties"]["customer_distinct_id"] == self.ticket.distinct_id

        mock_produce_internal_event.assert_called_once()
        team_id, internal_event = mock_produce_internal_event.call_args.args
        assert team_id == self.team.id
        assert internal_event.event == "$conversation_message_sent"
        assert internal_event.properties["message_id"] == "msg-123"
        assert internal_event.properties["customer_email"] == "test@example.com"
        assert "message_content" not in internal_event.properties

    @patch("products.conversations.backend.events.produce_internal_event")
    @patch("products.conversations.backend.events.capture_internal")
    def test_capture_private_message_sent_emits_no_internal_event(self, mock_capture, mock_produce_internal_event):
        capture_private_message_sent(self.ticket, "msg-123", author=self.user)

        assert mock_capture.call_args.kwargs["event_name"] == "$conversation_private_message_sent"
        mock_produce_internal_event.assert_not_called()

    @parameterized.expand(
        [
            (
                "no_sla",
                None,
                {"sla_due_at": None, "sla_active": False, "sla_breached": False, "sla_delta_seconds": None},
            ),
            (
                "on_track",
                "2026-01-01T13:00:00+00:00",
                {
                    "sla_due_at": "2026-01-01T13:00:00+00:00",
                    "sla_active": True,
                    "sla_breached": False,
                    "sla_delta_seconds": -3600,
                },
            ),
            (
                "breached",
                "2026-01-01T11:00:00+00:00",
                {
                    "sla_due_at": "2026-01-01T11:00:00+00:00",
                    "sla_active": True,
                    "sla_breached": True,
                    "sla_delta_seconds": 3600,
                },
            ),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    def test_capture_message_sent_stamps_sla_state(self, _name, sla_due_at, expected, mock_capture):
        self.ticket.sla_due_at = datetime.fromisoformat(sla_due_at) if sla_due_at else None

        with time_machine.travel("2026-01-01T12:00:00Z", tick=False):
            capture_message_sent(self.ticket, "msg-123", "Hello customer", author=self.user)

        properties = mock_capture.call_args.kwargs["properties"]
        assert {key: properties[key] for key in expected} == expected

    @parameterized.expand(
        [
            ("capture_ticket_created", capture_ticket_created, []),
            ("capture_message_received", capture_message_received, ["msg-id", "content"]),
            ("capture_message_sent", capture_message_sent, ["msg-id", "content"]),
            ("capture_ticket_status_changed", capture_ticket_status_changed, ["new", "pending"]),
            ("capture_ticket_priority_changed", capture_ticket_priority_changed, [None, "high"]),
            ("capture_ticket_assigned", capture_ticket_assigned, ["user", "123"]),
            ("capture_ticket_tag_added", _capture_ticket_tag_added, ["tag-id", "sf-lead"]),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    def test_customer_email_falls_back_to_email_from(self, _name, capture_fn, extra_args, mock_capture):
        self.ticket.anonymous_traits = {}
        self.ticket.email_from = "customer@example.com"

        if capture_fn is capture_message_sent:
            capture_message_sent(self.ticket, "msg-id", "content", author=self.user)
        else:
            capture_fn(self.ticket, *extra_args)

        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["properties"]["customer_email"] == "customer@example.com"

    @parameterized.expand(
        [
            ("authenticated_email", "email", True, "customer@example.com", "customer@example.com", True),
            ("outbound_email_verified_by_reply", "email", True, "recipient-analytics-id", "customer@example.com", True),
            ("non_string_trait_email", "email", True, "customer@example.com", 42, True),
            ("widget_form_email", "widget", True, "customer-123", "customer@example.com", False),
            ("unauthenticated_email", "email", False, "customer@example.com", "customer@example.com", False),
        ]
    )
    def test_customer_email_verified_requires_attested_email(
        self, _name, channel_source, identity_verified, distinct_id, trait_email, expected
    ):
        ticket = Ticket(
            team=self.team,
            channel_source=channel_source,
            identity_verified=identity_verified,
            distinct_id=distinct_id,
            anonymous_traits={"email": trait_email},
            email_from="customer@example.com",
        )

        assert _get_customer_properties(ticket)["customer_email_verified"] is expected

    @parameterized.expand(
        [
            (
                "email_authenticated_customer",
                "email",
                {"email_from": "customer@example.com", "email_sender_authenticated": True},
                True,
            ),
            (
                "email_unauthenticated_customer_address",
                "email",
                {"email_from": "customer@example.com", "email_sender_authenticated": False},
                False,
            ),
            (
                "email_other_participant",
                "email",
                {"email_from": "colleague@example.com", "email_sender_authenticated": True},
                False,
            ),
            ("slack_ticket_customer", "slack", {"slack_author_email": "Customer@example.com"}, True),
            ("slack_other_thread_member", "slack", {"slack_author_email": "other@example.com"}, False),
            ("teams_other_thread_member", "teams", {"teams_author_email": "other@example.com"}, False),
            (
                "widget_signed_customer",
                "widget",
                {"distinct_id": "customer@example.com", "distinct_id_verified": True},
                True,
            ),
            ("widget_unsigned_customer_id", "widget", {"distinct_id": "customer@example.com"}, False),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    def test_message_received_verifies_email_only_for_the_ticket_customer(
        self, _name, channel_source, item_context, expected, mock_capture
    ):
        self.ticket.channel_source = channel_source
        self.ticket.identity_verified = True
        self.ticket.distinct_id = "customer@example.com"
        self.ticket.email_from = "customer@example.com"
        self.ticket.anonymous_traits = {"email": "customer@example.com"}

        capture_message_received(
            self.ticket, "msg-id", "content", item_context={"author_type": "customer", **item_context}
        )

        assert mock_capture.call_args.kwargs["properties"]["customer_email_verified"] is expected

    @patch("products.conversations.backend.events.capture_internal")
    def test_capture_message_received_uses_team_token(self, mock_capture):
        capture_message_received(self.ticket, "msg-456", "Hello support")

        mock_capture.assert_called_once()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["token"] == self.team.api_token
        assert call_kwargs["event_name"] == "$conversation_message_received"
        assert call_kwargs["event_source"] == EVENT_SOURCE
        assert call_kwargs["distinct_id"] == self.ticket.distinct_id
        assert call_kwargs["properties"]["message_id"] == "msg-456"
        assert call_kwargs["properties"]["message_content"] == "Hello support"
        assert call_kwargs["properties"]["author_type"] == "customer"
        assert call_kwargs["properties"]["customer_name"] == "Test Customer"
        assert call_kwargs["properties"]["customer_email"] == "test@example.com"

    @parameterized.expand(
        [
            ("capture_ticket_created", capture_ticket_created, "$conversation_ticket_created", []),
            (
                "capture_ticket_status_changed",
                capture_ticket_status_changed,
                "$conversation_ticket_status_changed",
                ["old", "new"],
            ),
            (
                "capture_ticket_priority_changed",
                capture_ticket_priority_changed,
                "$conversation_ticket_priority_changed",
                [None, "high"],
            ),
            ("capture_ticket_assigned", capture_ticket_assigned, "$conversation_ticket_assigned", ["user", "123"]),
            (
                "capture_ticket_tag_added",
                _capture_ticket_tag_added,
                "$conversation_ticket_tag_added",
                ["tag-id", "sf-lead"],
            ),
            ("capture_message_sent", capture_message_sent, "$conversation_message_sent", ["msg-id", "content"]),
            (
                "capture_message_received",
                capture_message_received,
                "$conversation_message_received",
                ["msg-id", "content"],
            ),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    def test_all_events_include_base_properties(self, _name, capture_fn, expected_event, extra_args, mock_capture):
        capture_fn(self.ticket, *extra_args)

        mock_capture.assert_called_once()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["event_name"] == expected_event
        props = call_kwargs["properties"]
        assert props["ticket_id"] == str(self.ticket.id)
        assert props["ticket_number"] == self.ticket.ticket_number
        assert props["channel_source"] == self.ticket.channel_source
        assert props["status"] == self.ticket.status
        assert props["priority"] == self.ticket.priority

    @patch("products.conversations.backend.events.capture_internal")
    def test_message_content_truncated_to_1000_chars(self, mock_capture):
        long_content = "x" * 1500
        capture_message_sent(self.ticket, "msg-id", long_content, author=self.user)

        call_kwargs = mock_capture.call_args.kwargs
        assert len(call_kwargs["properties"]["message_content"]) == 1000

    @patch("products.conversations.backend.events.capture_internal")
    def test_event_uses_ticket_team_token_not_other_team(self, mock_capture):
        """Verify events route to the ticket's team, not any other team."""
        from posthog.models import Organization, Team

        other_org = Organization.objects.create(name="Other Org")
        other_team = Team.objects.create(organization=other_org, name="Other Team")

        # Ticket belongs to self.team, not other_team
        capture_ticket_created(self.ticket)

        call_kwargs = mock_capture.call_args.kwargs
        # Must use self.team's token (ticket owner), not other_team's
        assert call_kwargs["token"] == self.team.api_token
        assert call_kwargs["token"] != other_team.api_token

    @patch("products.conversations.backend.events.capture_internal")
    def test_two_teams_events_routed_to_respective_projects(self, mock_capture):
        """Events from Team 1 ticket use Team 1 token, Team 2 ticket uses Team 2 token."""
        from posthog.models import Organization, Team

        # Create second team
        other_org = Organization.objects.create(name="Other Org")
        other_team = Team.objects.create(organization=other_org, name="Other Team")

        # Create ticket for other_team
        other_ticket = Ticket.objects.create_with_number(
            team=other_team,
            widget_session_id=str(uuid.uuid4()),
            distinct_id="other-customer",
            channel_source="widget",
        )

        # Fire events for both tickets
        capture_ticket_created(self.ticket)  # Team 1
        capture_ticket_created(other_ticket)  # Team 2

        # Verify two calls were made
        assert mock_capture.call_count == 2

        # First call should use self.team's token
        first_call = mock_capture.call_args_list[0].kwargs
        assert first_call["token"] == self.team.api_token

        # Second call should use other_team's token
        second_call = mock_capture.call_args_list[1].kwargs
        assert second_call["token"] == other_team.api_token

        # Tokens must be different (proves isolation)
        assert first_call["token"] != second_call["token"]

    @parameterized.expand(
        [
            ("anonymous_person", True, False, False),
            ("no_person", False, False, False),
            ("empty_distinct_id", False, False, False),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_person_processing(
        self, _name, has_person, is_identified, expect_groups, mock_get_persons, mock_capture
    ):
        from posthog.models.person.person import Person

        is_empty_distinct_id = _name == "empty_distinct_id"
        ticket = self.ticket
        if is_empty_distinct_id:
            ticket = Ticket.objects.create_with_number(
                team=self.team,
                widget_session_id=str(uuid.uuid4()),
                distinct_id="",
                channel_source="github",
            )

        if has_person:
            mock_get_persons.return_value = [Person(team_id=self.team.id, is_identified=is_identified)]
        else:
            mock_get_persons.return_value = []

        capture_ticket_created(ticket)

        if is_empty_distinct_id:
            mock_get_persons.assert_not_called()
        else:
            mock_get_persons.assert_called_once_with(self.team.id, [ticket.distinct_id], distinct_id_limit=0)

        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is expect_groups
        assert "$groups" not in call_kwargs["properties"]

    @parameterized.expand(
        [
            # A project outside the resolved organization would contradict the organization group.
            ("no_current_project", None),
            ("current_project_in_org", "same_org"),
            ("current_project_in_another_org", "other_org"),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_groups_from_person_org(
        self, _name, current_project, mock_get_persons, mock_capture
    ):
        from posthog.models import Team
        from posthog.models.person.person import Person

        person_org = Organization.objects.create(name="Person Org")
        person_user = User.objects.create(email="customer@example.com", distinct_id="customer-123")
        OrganizationMembership.objects.create(user=person_user, organization=person_org)
        person_team = None
        if current_project == "same_org":
            person_team = Team.objects.create(organization=person_org, name="Customer project")
        elif current_project == "other_org":
            person_team = Team.objects.create(
                organization=Organization.objects.create(name="Another Org"), name="Other project"
            )
        if person_team is not None:
            person_user.current_team = person_team
            person_user.save(update_fields=["current_team"])

        mock_get_persons.return_value = [Person(team_id=self.team.id, is_identified=True)]

        capture_ticket_created(self.ticket)

        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is True
        groups = call_kwargs["properties"]["$groups"]
        assert groups["organization"] == str(person_org.id)
        assert "instance" in groups
        if current_project == "same_org":
            assert person_team is not None
            assert groups["project"] == str(person_team.uuid)
        else:
            assert "project" not in groups

    @parameterized.expand(
        [
            ("current_org_is_the_newer_membership", "newer", None, "newer"),
            ("no_current_org", None, None, "older"),
            ("current_org_is_not_a_membership", "elsewhere", None, "older"),
            # The current project's organization wins, so the organization and project groups match.
            ("current_project_is_in_another_membership", "older", "newer", "newer"),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_multi_org_requester_gets_current_org(
        self, _name, current_org, current_project_org, expected_org, mock_get_persons, mock_capture
    ):
        from posthog.models import Team
        from posthog.models.person.person import Person

        orgs = {
            "older": Organization.objects.create(name="Older Org"),
            "newer": Organization.objects.create(name="Newer Org"),
            "elsewhere": Organization.objects.create(name="Org They Left"),
        }
        person_user = User.objects.create(email="customer@example.com", distinct_id="customer-123")
        # The older membership is created second, so only `joined_at` makes it the oldest.
        OrganizationMembership.objects.create(user=person_user, organization=orgs["newer"])
        older = OrganizationMembership.objects.create(user=person_user, organization=orgs["older"])
        OrganizationMembership.objects.filter(pk=older.pk).update(joined_at=older.joined_at - timedelta(days=365))
        current_project = (
            Team.objects.create(organization=orgs[current_project_org], name="Customer project")
            if current_project_org
            else None
        )
        person_user.current_organization = orgs[current_org] if current_org else None
        person_user.current_team = current_project
        person_user.save(update_fields=["current_organization", "current_team"])

        mock_get_persons.return_value = [Person(team_id=self.team.id, is_identified=True)]

        capture_ticket_created(self.ticket)

        groups = mock_capture.call_args.kwargs["properties"]["$groups"]
        assert groups["organization"] == str(orgs[expected_org].id)
        assert groups.get("project") == (str(current_project.uuid) if current_project else None)
        self.ticket.refresh_from_db()
        assert self.ticket.organization_id == str(orgs[expected_org].id)

    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_message_received_groups_from_person_org(self, mock_get_persons, mock_capture):
        from posthog.models.person.person import Person

        person_org = Organization.objects.create(name="Person Org")
        person_user = User.objects.create(email="customer@example.com", distinct_id="customer-123")
        OrganizationMembership.objects.create(user=person_user, organization=person_org)

        mock_get_persons.return_value = [Person(team_id=self.team.id, is_identified=True)]

        capture_message_received(self.ticket, "msg-456", "Hello support")

        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is True
        groups = call_kwargs["properties"]["$groups"]
        assert groups["organization"] == str(person_org.id)
        assert "project" not in groups
        assert "instance" in groups

    @parameterized.expand(
        [
            ("anonymous_person", True, False),
            ("no_person", False, False),
            ("empty_distinct_id", False, False),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_message_received_person_processing(
        self, _name, has_person, is_identified, mock_get_persons, mock_capture
    ):
        from posthog.models.person.person import Person

        is_empty_distinct_id = _name == "empty_distinct_id"
        ticket = self.ticket
        if is_empty_distinct_id:
            ticket = Ticket.objects.create_with_number(
                team=self.team,
                widget_session_id=str(uuid.uuid4()),
                distinct_id="",
                channel_source="github",
            )

        if has_person:
            mock_get_persons.return_value = [Person(team_id=self.team.id, is_identified=is_identified)]
        else:
            mock_get_persons.return_value = []

        capture_message_received(ticket, "msg-456", "Hello support")

        if is_empty_distinct_id:
            mock_get_persons.assert_not_called()
        else:
            mock_get_persons.assert_called_once_with(self.team.id, [ticket.distinct_id], distinct_id_limit=0)

        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is False
        assert "$groups" not in call_kwargs["properties"]

    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids", side_effect=Exception("db timeout"))
    def test_capture_message_received_still_fires_on_person_lookup_failure(self, mock_get_persons, mock_capture):
        capture_message_received(self.ticket, "msg-456", "Hello support")

        mock_capture.assert_called_once()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is False
        assert "$groups" not in call_kwargs["properties"]

    @parameterized.expand(
        [
            ("user_not_found", False, False),
            ("user_has_no_membership", True, False),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_no_groups_when(
        self, _name, create_user, create_membership, mock_get_persons, mock_capture
    ):
        from posthog.models.person.person import Person

        if create_user:
            User.objects.create(email="lonely@example.com", distinct_id="customer-123")

        mock_get_persons.return_value = [Person(team_id=self.team.id, is_identified=True)]

        capture_ticket_created(self.ticket)

        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is False
        assert "$groups" not in call_kwargs["properties"]

    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids", side_effect=Exception("db timeout"))
    def test_capture_ticket_created_still_fires_on_person_lookup_failure(self, mock_get_persons, mock_capture):
        capture_ticket_created(self.ticket)

        mock_capture.assert_called_once()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is False
        assert "$groups" not in call_kwargs["properties"]

    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.person_lookup._get_persons_by_email")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids", side_effect=Exception("personhog down"))
    def test_capture_ticket_created_person_lookup_failure_falls_through_to_email_fallback(
        self, mock_get_persons, mock_get_by_email, mock_capture
    ):
        # A transient personhog failure must degrade to the email fallback, not lose attribution.
        from posthog.models.person.person import Person

        person_org = Organization.objects.create(name="Acme")
        person_user = User.objects.create(email="login@acme.com", distinct_id="real-did-1")
        OrganizationMembership.objects.create(user=person_user, organization=person_org)
        person = Person(team_id=self.team.id, is_identified=True)
        person._distinct_ids = ["real-did-1"]
        mock_get_by_email.return_value = {"biz@acme.com": person}

        ticket = Ticket.objects.create_with_number(
            team=self.team,
            widget_session_id="",
            distinct_id="biz@acme.com",
            channel_source="slack",
            anonymous_traits={"name": "Biz", "email": "biz@acme.com"},
        )

        capture_ticket_created(ticket)

        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is True
        assert call_kwargs["properties"]["$groups"]["organization"] == str(person_org.id)

    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_groups_by_identifiers")
    @patch("products.conversations.backend.events.get_group_types_for_project")
    @patch(
        "products.conversations.backend.events._resolve_groups_from_analytics",
        side_effect=Exception("clickhouse unavailable"),
    )
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_analytics_failure_falls_through_to_person_property(
        self, mock_get_persons, _mock_analytics, mock_group_types, mock_get_groups, mock_capture
    ):
        # A transient ClickHouse failure in the analytics fallback must degrade to the profile fallback.
        from posthog.models.person.person import Person

        mock_get_persons.return_value = [
            Person(team_id=self.team.id, is_identified=True, properties={"organization_id": "org-uuid-1"})
        ]
        mock_group_types.return_value = [{"group_type": "organization", "group_type_index": 0}]
        mock_get_groups.return_value = [Mock()]

        capture_ticket_created(self.ticket)

        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is True
        assert call_kwargs["properties"]["$groups"]["organization"] == "org-uuid-1"

    @parameterized.expand(
        [
            # name, channel, traits_email, email_from -- exercises both the traits.email and the email_from source
            ("slack_traits_email", "slack", "biz@acme.com", None),
            ("teams_traits_email", "teams", "biz@acme.com", None),
            ("email_traits_email", "email", "biz@acme.com", None),
            ("email_from_only", "email", None, "biz@acme.com"),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.person_lookup._get_persons_by_email")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_email_fallback_groups(
        self, _name, channel, traits_email, email_from, mock_get_persons, mock_get_by_email, mock_capture
    ):
        """Non-web channels stuff the email into distinct_id; org is resolved via the email->ClickHouse fallback."""
        from posthog.models.person.person import Person

        customer_email = traits_email or email_from
        person_org = Organization.objects.create(name="Acme")
        person_user = User.objects.create(email="login@acme.com", distinct_id="real-did-1")
        OrganizationMembership.objects.create(user=person_user, organization=person_org)

        # distinct_id (the email) resolves no identified person...
        mock_get_persons.return_value = []
        # ...but the ClickHouse email lookup returns the person with their real distinct_id
        person = Person(team_id=self.team.id, is_identified=True)
        person._distinct_ids = ["real-did-1"]
        mock_get_by_email.return_value = {customer_email: person}

        traits = {"name": "Biz"}
        if traits_email:
            traits["email"] = traits_email

        ticket = Ticket.objects.create_with_number(
            team=self.team,
            widget_session_id="",
            distinct_id=customer_email,
            channel_source=channel,
            anonymous_traits=traits,
            email_from=email_from,
        )

        capture_ticket_created(ticket)

        mock_get_by_email.assert_called_once_with(self.team, [customer_email])
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is True
        groups = call_kwargs["properties"]["$groups"]
        assert groups["organization"] == str(person_org.id)
        assert "project" not in groups

    @parameterized.expand(
        [
            ("no_person_for_email", False),
            ("person_without_membership", True),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.person_lookup._get_persons_by_email")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_email_fallback_no_groups(
        self, _name, person_found, mock_get_persons, mock_get_by_email, mock_capture
    ):
        from posthog.models.person.person import Person

        customer_email = "biz@acme.com"
        mock_get_persons.return_value = []

        if person_found:
            person = Person(team_id=self.team.id, is_identified=True)
            person._distinct_ids = ["real-did-1"]
            mock_get_by_email.return_value = {customer_email: person}
            # User exists but has no organization membership
            User.objects.create(email="login@acme.com", distinct_id="real-did-1")
        else:
            mock_get_by_email.return_value = {}

        ticket = Ticket.objects.create_with_number(
            team=self.team,
            widget_session_id="",
            distinct_id=customer_email,
            channel_source="email",
            anonymous_traits={"name": "Biz", "email": customer_email},
        )

        capture_ticket_created(ticket)

        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is False
        assert "$groups" not in call_kwargs["properties"]

    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.person_lookup._get_persons_by_email")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_identified_person_without_membership_skips_email_fallback(
        self, mock_get_persons, mock_get_by_email, mock_capture
    ):
        """An identified person resolved via distinct_id is authoritative: no email fallback even if traits.email could match another org."""
        from posthog.models.person.person import Person

        # The widget distinct_id resolves to an identified person, but they have no org membership.
        mock_get_persons.return_value = [Person(team_id=self.team.id, is_identified=True)]

        capture_ticket_created(self.ticket)

        mock_get_by_email.assert_not_called()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is False
        assert "$groups" not in call_kwargs["properties"]

    @parameterized.expand(
        [
            ("group_exists", True),
            ("group_missing", False),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_groups_by_identifiers")
    @patch("products.conversations.backend.events.get_group_types_for_project")
    @patch("products.conversations.backend.events._resolve_groups_from_analytics", return_value=None)
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_person_property_org_fallback(
        self, _name, group_exists, mock_get_persons, _mock_analytics, mock_group_types, mock_get_groups, mock_capture
    ):
        # No membership and events aged out of the analytics window: the org id on the person's
        # own profile resolves $groups — but only when that org group exists in this project.
        from posthog.models.person.person import Person

        mock_get_persons.return_value = [
            Person(team_id=self.team.id, is_identified=True, properties={"organization_id": "org-uuid-1"})
        ]
        mock_group_types.return_value = [{"group_type": "organization", "group_type_index": 0}]
        mock_get_groups.return_value = [Mock()] if group_exists else []

        capture_ticket_created(self.ticket)

        mock_get_groups.assert_called_once_with(self.team.id, 0, ["org-uuid-1"])
        call_kwargs = mock_capture.call_args.kwargs
        if group_exists:
            assert call_kwargs["process_person_profile"] is True
            groups = call_kwargs["properties"]["$groups"]
            assert groups["organization"] == "org-uuid-1"
            assert "project" not in groups
            assert groups["instance"] == SITE_URL
            self.ticket.refresh_from_db()
            assert self.ticket.organization_id == "org-uuid-1"
        else:
            assert call_kwargs["process_person_profile"] is False
            assert "$groups" not in call_kwargs["properties"]
            self.ticket.refresh_from_db()
            assert self.ticket.organization_id is None

    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_groups_by_identifiers")
    @patch("products.conversations.backend.events._resolve_groups_from_analytics")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_analytics_groups_win_over_person_property(
        self, mock_get_persons, mock_analytics, mock_get_groups, mock_capture
    ):
        # The analytics fallback is strictly ahead of the person-property fallback.
        from posthog.models.person.person import Person

        mock_get_persons.return_value = [
            Person(team_id=self.team.id, is_identified=True, properties={"organization_id": "profile-org"})
        ]
        mock_analytics.return_value = {"instance": SITE_URL, "organization": "analytics-org"}

        capture_ticket_created(self.ticket)

        mock_get_groups.assert_not_called()
        assert mock_capture.call_args.kwargs["properties"]["$groups"]["organization"] == "analytics-org"

    @parameterized.expand(
        [
            ("integer", 123),
            ("list", ["org-uuid-1"]),
            ("empty_string", ""),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_groups_by_identifiers")
    @patch("products.conversations.backend.events._resolve_groups_from_analytics", return_value=None)
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_person_property_org_fallback_rejects_non_string(
        self, _name, org_id_value, mock_get_persons, _mock_analytics, mock_get_groups, mock_capture
    ):
        from posthog.models.person.person import Person

        mock_get_persons.return_value = [
            Person(team_id=self.team.id, is_identified=True, properties={"organization_id": org_id_value})
        ]

        capture_ticket_created(self.ticket)

        mock_get_groups.assert_not_called()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is False
        assert "$groups" not in call_kwargs["properties"]

    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_groups_by_identifiers", side_effect=Exception("personhog down"))
    @patch("products.conversations.backend.events.get_group_types_for_project")
    @patch("products.conversations.backend.events._resolve_groups_from_analytics", return_value=None)
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_still_fires_on_group_lookup_failure(
        self, mock_get_persons, _mock_analytics, mock_group_types, _mock_get_groups, mock_capture
    ):
        from posthog.models.person.person import Person

        mock_get_persons.return_value = [
            Person(team_id=self.team.id, is_identified=True, properties={"organization_id": "org-uuid-1"})
        ]
        mock_group_types.return_value = [{"group_type": "organization", "group_type_index": 0}]

        capture_ticket_created(self.ticket)

        mock_capture.assert_called_once()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is False
        assert "$groups" not in call_kwargs["properties"]

    @parameterized.expand(
        [
            # The person found by email resolves via their profile whether or not any
            # distinct_ids came back for them (no-distinct_ids skips membership/analytics).
            ("with_distinct_ids", True),
            ("without_distinct_ids", False),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_groups_by_identifiers")
    @patch("products.conversations.backend.events.get_group_types_for_project")
    @patch("products.conversations.backend.events._resolve_groups_from_analytics", return_value=None)
    @patch("products.conversations.backend.person_lookup._get_persons_by_email")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_email_fallback_person_property_org(
        self,
        _name,
        has_distinct_ids,
        mock_get_persons,
        mock_get_by_email,
        mock_analytics,
        mock_group_types,
        mock_get_groups,
        mock_capture,
    ):
        # Email leg: the person found by email has no membership and no recent group-stamped
        # events, but their profile's organization_id resolves the org.
        from posthog.models.person.person import Person

        customer_email = "biz@acme.com"
        # distinct_id (the email) resolves no identified person...
        mock_get_persons.return_value = []
        # ...the ClickHouse email lookup finds the person, whose real distinct_id has no membership
        person = Person(team_id=self.team.id, is_identified=True, properties={"organization_id": "org-uuid-2"})
        person._distinct_ids = ["real-did-1"] if has_distinct_ids else []
        mock_get_by_email.return_value = {customer_email: person}
        mock_group_types.return_value = [{"group_type": "organization", "group_type_index": 0}]
        mock_get_groups.return_value = [Mock()]

        ticket = Ticket.objects.create_with_number(
            team=self.team,
            widget_session_id="",
            distinct_id=customer_email,
            channel_source="email",
            anonymous_traits={"name": "Biz", "email": customer_email},
        )

        capture_ticket_created(ticket)

        if not has_distinct_ids:
            mock_analytics.assert_not_called()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is True
        groups = call_kwargs["properties"]["$groups"]
        assert groups["organization"] == "org-uuid-2"
        assert "project" not in groups

    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_groups_by_identifiers")
    @patch("products.conversations.backend.events.get_group_types_for_project", return_value=[])
    @patch("products.conversations.backend.events._resolve_groups_from_analytics", return_value=None)
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_person_property_org_fallback_requires_org_group_type(
        self, mock_get_persons, _mock_analytics, _mock_group_types, mock_get_groups, mock_capture
    ):
        # Projects without an organization group type never attribute via person properties.
        from posthog.models.person.person import Person

        mock_get_persons.return_value = [
            Person(team_id=self.team.id, is_identified=True, properties={"organization_id": "org-uuid-1"})
        ]

        capture_ticket_created(self.ticket)

        mock_get_groups.assert_not_called()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is False
        assert "$groups" not in call_kwargs["properties"]

    @parameterized.expand(
        [
            # Channels NOT in the email-fallback allowlist must never run the email lookup.
            ("widget_anonymous_spoofed_email", "widget"),
            ("github_no_email", "github"),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.person_lookup._get_persons_by_email")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_non_verified_channels_skip_email_fallback(
        self, _name, channel, mock_get_persons, mock_get_by_email, mock_capture
    ):
        """anonymous_traits.email is attacker-controlled on the public widget, so it must never resolve an org.

        Even when an anonymous distinct_id resolves to no identified person and a victim org exists for the
        supplied email, non-allowlisted channels (widget, github) skip the email lookup entirely.
        """
        # A victim org/person that the spoofed email would resolve to if the lookup ran.
        victim_org = Organization.objects.create(name="Victim Corp")
        victim_user = User.objects.create(email="victim@bigcorp.com", distinct_id="victim-did")
        OrganizationMembership.objects.create(user=victim_user, organization=victim_org)

        # Anonymous distinct_id resolves to no identified person -> step 1 does not early-return.
        mock_get_persons.return_value = []

        ticket = Ticket.objects.create_with_number(
            team=self.team,
            widget_session_id="",
            distinct_id="anon-attacker",
            channel_source=channel,
            anonymous_traits={"name": "Attacker", "email": "victim@bigcorp.com"},
        )

        capture_ticket_created(ticket)

        mock_get_by_email.assert_not_called()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is False
        assert "$groups" not in call_kwargs["properties"]

    @parameterized.expand(
        [
            ("with_customer", "cus_456"),
            ("without_customer", ""),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    @patch("posthog.hogql.query.execute_hogql_query")
    @patch("products.conversations.backend.events.get_group_types_for_project")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_analytics_fallback_groups(
        self, _name, customer_key, mock_get_persons, mock_group_types, mock_hogql, mock_capture
    ):
        """Cross-region account: no membership row in this region's Postgres, org resolved from event $groups."""
        from posthog.models.person.person import Person

        mock_get_persons.return_value = [Person(team_id=self.team.id, is_identified=True)]
        mock_group_types.return_value = [
            {"group_type": "project", "group_type_index": 0},
            {"group_type": "organization", "group_type_index": 1},
            {"group_type": "customer", "group_type_index": 2},
        ]
        mock_hogql.return_value.results = [[("org-eu-123", "customer-project-uuid"), customer_key]]

        capture_ticket_created(self.ticket)

        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is True
        groups = call_kwargs["properties"]["$groups"]
        assert groups["organization"] == "org-eu-123"
        # instance is rebuilt server-side; project is the customer's own, read from the event row
        assert groups["project"] == "customer-project-uuid"
        assert "instance" in groups
        if customer_key:
            assert groups["customer"] == customer_key
        else:
            assert "customer" not in groups

    @parameterized.expand(
        [
            ("no_events", []),
            ("empty_org_key", [[("", ""), ""]]),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    @patch("posthog.hogql.query.execute_hogql_query")
    @patch("products.conversations.backend.events.get_group_types_for_project")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_analytics_fallback_no_groups(
        self, _name, results, mock_get_persons, mock_group_types, mock_hogql, mock_capture
    ):
        from posthog.models.person.person import Person

        mock_get_persons.return_value = [Person(team_id=self.team.id, is_identified=True)]
        mock_group_types.return_value = [{"group_type": "organization", "group_type_index": 1}]
        mock_hogql.return_value.results = results

        capture_ticket_created(self.ticket)

        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is False
        assert "$groups" not in call_kwargs["properties"]

    @patch("products.conversations.backend.events.capture_internal")
    @patch("posthog.hogql.query.execute_hogql_query")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_membership_hit_skips_analytics_fallback(
        self, mock_get_persons, mock_hogql, mock_capture
    ):
        from posthog.models.person.person import Person

        person_org = Organization.objects.create(name="Person Org")
        person_user = User.objects.create(email="customer@example.com", distinct_id="customer-123")
        OrganizationMembership.objects.create(user=person_user, organization=person_org)

        mock_get_persons.return_value = [Person(team_id=self.team.id, is_identified=True)]

        capture_ticket_created(self.ticket)

        mock_hogql.assert_not_called()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["properties"]["$groups"]["organization"] == str(person_org.id)

    @patch("products.conversations.backend.events.capture_internal")
    @patch("posthog.hogql.query.execute_hogql_query")
    @patch("products.conversations.backend.events.get_group_types_for_project")
    @patch("products.conversations.backend.person_lookup._get_persons_by_email")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_email_channel_analytics_fallback_groups(
        self, mock_get_persons, mock_get_by_email, mock_group_types, mock_hogql, mock_capture
    ):
        """Email channel, person found by email, no membership in this region -> org from event $groups."""
        from posthog.models.person.person import Person

        customer_email = "biz@acme.com"
        mock_get_persons.return_value = []
        person = Person(team_id=self.team.id, is_identified=True)
        person._distinct_ids = ["real-did-1"]
        mock_get_by_email.return_value = {customer_email: person}

        mock_group_types.return_value = [{"group_type": "organization", "group_type_index": 0}]
        mock_hogql.return_value.results = [[("org-eu-123", ""), ""]]

        ticket = Ticket.objects.create_with_number(
            team=self.team,
            widget_session_id="",
            distinct_id=customer_email,
            channel_source="email",
            anonymous_traits={"name": "Biz", "email": customer_email},
        )

        capture_ticket_created(ticket)

        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is True
        assert call_kwargs["properties"]["$groups"]["organization"] == "org-eu-123"

    @parameterized.expand(
        [
            ("positive", [[("org-eu-123", ""), ""]], True),
            ("negative", [], False),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    @patch("posthog.hogql.query.execute_hogql_query")
    @patch("products.conversations.backend.events.get_group_types_for_project")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_analytics_fallback_result_is_cached(
        self, _name, results, expect_groups, mock_get_persons, mock_group_types, mock_hogql, mock_capture
    ):
        from posthog.models.person.person import Person

        mock_get_persons.return_value = [Person(team_id=self.team.id, is_identified=True)]
        mock_group_types.return_value = [{"group_type": "organization", "group_type_index": 0}]
        mock_hogql.return_value.results = results

        capture_ticket_created(self.ticket)
        capture_message_received(self.ticket, "msg-456", "Hello support")

        mock_hogql.assert_called_once()
        assert mock_capture.call_count == 2
        for call in mock_capture.call_args_list:
            if expect_groups:
                assert call.kwargs["properties"]["$groups"]["organization"] == "org-eu-123"
            else:
                assert "$groups" not in call.kwargs["properties"]

    @parameterized.expand(
        [
            # Events keyed by the bare email distinct_id are public-token-captured, so anyone
            # who knows the email can plant a $groups value on them. Whether person lookups
            # miss or fail, and even for a verified sender, those events must never attribute
            # the ticket without a resolved-person anchor.
            ("person_lookups_miss", False),
            ("person_lookups_fail", True),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    @patch("posthog.hogql.query.execute_hogql_query")
    @patch("products.conversations.backend.events.get_group_types_for_project")
    @patch("products.conversations.backend.person_lookup._get_persons_by_email")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_no_person_means_no_event_keyed_attribution(
        self, _name, lookups_fail, mock_get_persons, mock_get_by_email, mock_group_types, mock_hogql, mock_capture
    ):
        if lookups_fail:
            mock_get_persons.side_effect = Exception("personhog down")
            mock_get_by_email.side_effect = Exception("person query failed")
        else:
            mock_get_persons.return_value = []
            mock_get_by_email.return_value = {}
        mock_group_types.return_value = [{"group_type": "organization", "group_type_index": 0}]
        mock_hogql.return_value.results = [[("attacker-org", ""), ""]]

        ticket = Ticket.objects.create_with_number(
            team=self.team,
            widget_session_id="",
            distinct_id="victim@bigcorp.com",
            channel_source="email",
            identity_verified=True,
            anonymous_traits={"name": "Victim", "email": "victim@bigcorp.com"},
        )

        capture_ticket_created(ticket)

        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is False
        assert "$groups" not in call_kwargs["properties"]
        ticket.refresh_from_db()
        assert ticket.organization_id is None

    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_persists_organization_id_for_verified_relayed_ticket(
        self, mock_get_persons, mock_capture
    ):
        from posthog.models.person.person import Person

        person_org = Organization.objects.create(name="Persist Org")
        person_user = User.objects.create(email="persist@example.com", distinct_id="customer-123")
        OrganizationMembership.objects.create(user=person_user, organization=person_org)

        mock_get_persons.return_value = [Person(team_id=self.team.id, is_identified=True)]
        self.ticket.channel_source = "email"
        self.ticket.identity_verified = True
        self.ticket.anonymous_traits = {**(self.ticket.anonymous_traits or {}), "email_relayed": True}

        assert self.ticket.organization_id is None
        capture_ticket_created(self.ticket)

        # Fetch a fresh instance: refresh_from_db() on self.ticket would leave mypy's
        # None-narrowing from the precondition assert in place, making the equality
        # assert "unreachable".
        stored = Ticket.objects.get(id=self.ticket.id)
        assert stored.organization_id == str(person_org.id)
        assert stored.organization_id_source == OrganizationIdSource.PERSON

    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_relayed_ticket_does_not_resolve_organization_from_asserted_requester(self, mock_get_persons, mock_capture):
        ticket = Ticket.objects.create_with_number(
            team=self.team,
            widget_session_id="",
            distinct_id="customer@example.com",
            channel_source="email",
            identity_verified=False,
            anonymous_traits={
                "name": "Customer",
                "email": "customer@example.com",
                "email_relayed": True,
            },
        )

        capture_ticket_created(ticket)

        mock_get_persons.assert_not_called()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is False
        assert "$groups" not in call_kwargs["properties"]
        ticket.refresh_from_db()
        assert ticket.organization_id is None

    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events._resolve_org_groups")
    def test_capture_message_received_uses_stored_organization_id(self, mock_resolve, mock_capture):
        self.ticket.organization_id = "stored-org-123"
        self.ticket.save(update_fields=["organization_id"])

        capture_message_received(self.ticket, "msg-456", "Hello support")

        mock_resolve.assert_not_called()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is True
        groups = call_kwargs["properties"]["$groups"]
        assert groups["organization"] == "stored-org-123"
        assert "project" not in groups
        assert groups["instance"] == SITE_URL

    def _configure_account_group_type(self, index: int | None) -> None:
        config = self.team.customer_analytics_config
        config.account_group_type_index = index
        config.save()

    def _create_slack_ticket(self, distinct_id: str = "", slack_channel_id: str | None = "C123") -> Ticket:
        return Ticket.objects.create_with_number(
            team=self.team,
            widget_session_id="",
            distinct_id=distinct_id,
            channel_source="slack",
            slack_channel_id=slack_channel_id,
            slack_thread_ts="1234.5678",
            anonymous_traits={"name": "Unknown"},
        )

    @patch("products.customer_analytics.backend.facade.api.get_account_ref_by_slack_channel_id")
    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_group_types_for_project")
    def test_capture_ticket_created_slack_channel_account_fallback(
        self, mock_group_types, mock_capture, mock_get_account
    ):
        """Unidentified Slack requester: the ticket is attributed to the customer analytics
        account bound to its channel, and the provenance is persisted for the UI."""
        self._configure_account_group_type(1)
        mock_group_types.return_value = [{"group_type": "organization", "group_type_index": 1}]
        mock_get_account.return_value = ca_contracts.AccountRef(
            id=str(uuid.uuid4()), name="Acme Corp", external_id="acme-org-1"
        )

        ticket = self._create_slack_ticket()
        capture_ticket_created(ticket)

        mock_get_account.assert_called_once_with(self.team.id, "C123")
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is False
        assert call_kwargs["properties"]["$groups"] == {"instance": SITE_URL, "organization": "acme-org-1"}
        ticket.refresh_from_db()
        assert ticket.organization_id == "acme-org-1"
        assert ticket.organization_id_source == OrganizationIdSource.SLACK_CHANNEL_ACCOUNT

    @parameterized.expand(
        [
            # name, config_index, account_ref_kwargs (None -> facade returns None), ticket_channel, expect_lookup
            ("config_index_unset", None, {"external_id": "acme-org-1"}, "C123", False),
            ("config_index_not_in_group_types", 3, {"external_id": "acme-org-1"}, "C123", False),
            ("no_matching_account", 1, None, "C123", True),
            ("account_without_external_id", 1, {"external_id": None}, "C123", True),
            ("ticket_without_slack_channel", 1, {"external_id": "acme-org-1"}, None, False),
        ]
    )
    @patch("products.customer_analytics.backend.facade.api.get_account_ref_by_slack_channel_id")
    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_group_types_for_project")
    def test_capture_ticket_created_slack_channel_fallback_not_applied_when(
        self,
        _name,
        config_index,
        account_ref_kwargs,
        ticket_channel,
        expect_lookup,
        mock_group_types,
        mock_capture,
        mock_get_account,
    ):
        self._configure_account_group_type(config_index)
        mock_group_types.return_value = [{"group_type": "organization", "group_type_index": 1}]
        mock_get_account.return_value = (
            ca_contracts.AccountRef(id=str(uuid.uuid4()), name="Acme Corp", **account_ref_kwargs)
            if account_ref_kwargs is not None
            else None
        )

        ticket = self._create_slack_ticket(slack_channel_id=ticket_channel)
        capture_ticket_created(ticket)

        assert mock_get_account.called is expect_lookup
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is False
        assert "$groups" not in call_kwargs["properties"]
        ticket.refresh_from_db()
        assert ticket.organization_id is None
        assert ticket.organization_id_source is None

    @patch("products.customer_analytics.backend.facade.api.get_account_ref_by_slack_channel_id")
    @patch("products.conversations.backend.events.capture_internal")
    @patch("posthog.hogql.query.execute_hogql_query")
    @patch("products.conversations.backend.events.get_group_types_for_project")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_identified_person_without_org_falls_back_to_slack_channel(
        self, mock_get_persons, mock_group_types, mock_hogql, mock_capture, mock_get_account
    ):
        """Identified requester with no resolvable org (no membership, no analytics groups):
        the channel association is still better evidence than nothing."""
        from posthog.models.person.person import Person

        self._configure_account_group_type(1)
        mock_get_persons.return_value = [Person(team_id=self.team.id, is_identified=True)]
        mock_group_types.return_value = [{"group_type": "organization", "group_type_index": 1}]
        mock_hogql.return_value.results = []
        mock_get_account.return_value = ca_contracts.AccountRef(
            id=str(uuid.uuid4()), name="Acme Corp", external_id="acme-org-1"
        )

        ticket = self._create_slack_ticket(distinct_id="cust@acme.com")
        capture_ticket_created(ticket)

        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is False
        assert call_kwargs["properties"]["$groups"]["organization"] == "acme-org-1"
        ticket.refresh_from_db()
        assert ticket.organization_id_source == OrganizationIdSource.SLACK_CHANNEL_ACCOUNT

    @patch("products.customer_analytics.backend.facade.api.get_account_ref_by_slack_channel_id")
    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events.get_persons_by_distinct_ids")
    def test_capture_ticket_created_person_resolution_wins_over_slack_channel_fallback(
        self, mock_get_persons, mock_capture, mock_get_account
    ):
        from posthog.models.person.person import Person

        self._configure_account_group_type(1)
        person_org = Organization.objects.create(name="Member Org")
        person_user = User.objects.create(email="member@acme.com", distinct_id="cust@acme.com")
        OrganizationMembership.objects.create(user=person_user, organization=person_org)
        mock_get_persons.return_value = [Person(team_id=self.team.id, is_identified=True)]

        ticket = self._create_slack_ticket(distinct_id="cust@acme.com")
        capture_ticket_created(ticket)

        mock_get_account.assert_not_called()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["properties"]["$groups"]["organization"] == str(person_org.id)
        ticket.refresh_from_db()
        assert ticket.organization_id_source == OrganizationIdSource.PERSON

    @parameterized.expand(
        [
            ("channel_derived", OrganizationIdSource.SLACK_CHANNEL_ACCOUNT.value, False),
            ("person_derived", OrganizationIdSource.PERSON.value, True),
            ("legacy_no_source", None, True),
            # The gate is an allowlist: a source added later that doesn't attest the
            # sender must not silently turn person-profile processing back on.
            ("future_non_person_source", "requester_events", False),
        ]
    )
    @patch("products.conversations.backend.events.capture_internal")
    def test_capture_message_received_stored_org_source_controls_person_processing(
        self, _name, source, expected_process_person, mock_capture
    ):
        """A channel-inferred org says nothing about the sender: reusing it on follow-up
        messages must not create a person profile for the empty/synthetic distinct_id."""
        self.ticket.organization_id = "stored-org-123"
        self.ticket.organization_id_source = source
        self.ticket.save(update_fields=["organization_id", "organization_id_source"])

        capture_message_received(self.ticket, "msg-456", "Hello support")

        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["process_person_profile"] is expected_process_person
        assert call_kwargs["properties"]["$groups"]["organization"] == "stored-org-123"

    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events._resolve_org_groups")
    def test_capture_message_received_persists_resolved_organization_id(self, mock_resolve, mock_capture):
        # A resolution that only succeeds after creation (e.g. the profile property was set
        # later) is persisted so subsequent messages take the stored-org fast path.
        mock_resolve.return_value = (
            True,
            {"instance": SITE_URL, "organization": "late-org-1"},
            OrganizationIdSource.PERSON,
        )

        assert self.ticket.organization_id is None
        capture_message_received(self.ticket, "msg-789", "Hello again")

        # Fetch a fresh instance: refresh_from_db() on self.ticket would leave mypy's
        # None-narrowing from the precondition assert in place, making the equality
        # assert "unreachable".
        stored = Ticket.objects.get(id=self.ticket.id)
        assert stored.organization_id == "late-org-1"
        assert mock_capture.call_args.kwargs["properties"]["$groups"]["organization"] == "late-org-1"

    @patch("products.conversations.backend.events.capture_internal")
    @patch("products.conversations.backend.events._resolve_org_groups")
    def test_capture_message_received_does_not_overwrite_concurrently_persisted_organization_id(
        self, mock_resolve, mock_capture
    ):
        # A concurrent handler persisted an org between this handler's read and its write:
        # first write wins, in DB and on the in-memory ticket.
        mock_resolve.return_value = (
            True,
            {"instance": SITE_URL, "organization": "late-org-2"},
            OrganizationIdSource.PERSON,
        )
        Ticket.objects.filter(id=self.ticket.id).update(organization_id="first-org-1")

        assert self.ticket.organization_id is None  # in-memory instance predates the concurrent write
        capture_message_received(self.ticket, "msg-790", "Hello once more")

        stored = Ticket.objects.get(id=self.ticket.id)
        assert stored.organization_id == "first-org-1"
        assert self.ticket.organization_id is None

    @patch("products.conversations.backend.events.capture_internal")
    def test_capture_ticket_status_changed_system_actor_uses_customer_distinct_id(self, mock_capture):
        """System actions (e.g. snooze wake) use the customer's distinct_id, not an actor's."""
        capture_ticket_status_changed(self.ticket, "on_hold", "open", actor_type="system")

        mock_capture.assert_called_once()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["distinct_id"] == self.ticket.distinct_id
        assert call_kwargs["properties"]["actor_type"] == "system"
        assert call_kwargs["properties"]["actor_id"] is None
        assert call_kwargs["properties"]["actor_email"] is None

    @patch("products.conversations.backend.events.capture_internal")
    def test_capture_ticket_status_changed_external_actor_uses_customer_distinct_id(self, mock_capture):
        """External actions (e.g. GitHub sync) use the customer's distinct_id."""
        capture_ticket_status_changed(self.ticket, "open", "resolved", actor_type="external")

        mock_capture.assert_called_once()
        call_kwargs = mock_capture.call_args.kwargs
        assert call_kwargs["distinct_id"] == self.ticket.distinct_id
        assert call_kwargs["properties"]["actor_type"] == "external"
        assert call_kwargs["properties"]["actor_id"] is None
        assert call_kwargs["properties"]["actor_email"] is None


class TestResolveGroupsFromAnalyticsClickHouse(ClickhouseTestMixin, APIBaseTest):
    """End-to-end coverage of the cross-region fallback against real ClickHouse events.

    The fallback exists to recover an org from a customer's analytics events when the
    region-local OrganizationMembership lookup misses. These events carry $group_N but
    deliberately NO $groupidentify — the common case where an app calls
    posthog.group(type, key) without properties — to prove resolution doesn't depend on
    $groupidentify and reads the org/customer group columns by their per-project index.
    """

    def setUp(self):
        super().setUp()
        cache.clear()

    @patch(
        "products.conversations.backend.events.get_group_types_for_project",
        return_value=[
            {"group_type": "project", "group_type_index": 0},
            {"group_type": "organization", "group_type_index": 1},
            {"group_type": "customer", "group_type_index": 2},
        ],
    )
    def test_resolves_groups_from_event_columns_without_groupidentify(self, _mock_group_types):
        # Plain $pageview events (not $groupidentify) stamped with the customer's groups.
        # Org is at index 1, customer at index 2 — proving column selection follows the
        # project's group-type mapping rather than assuming $group_0.
        for _ in range(3):
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id="eu-user-did",
                properties={"$group_0": "customer-project-uuid", "$group_1": "org-eu-123", "$group_2": "cus_456"},
            )
        flush_persons_and_events()

        groups = _resolve_groups_from_analytics(self.team, ["eu-user-did"])

        assert groups == {
            "instance": SITE_URL,
            "project": "customer-project-uuid",
            "organization": "org-eu-123",
            "customer": "cus_456",
        }

    @patch(
        "products.conversations.backend.events.get_group_types_for_project",
        return_value=[
            {"group_type": "project", "group_type_index": 0},
            {"group_type": "organization", "group_type_index": 1},
        ],
    )
    def test_resolves_org_without_customer_group_type(self, _mock_group_types):
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="eu-user-did",
            properties={"$group_1": "org-eu-123"},
        )
        flush_persons_and_events()

        groups = _resolve_groups_from_analytics(self.team, ["eu-user-did"])

        # No project group on the customer's events: unset beats the support team's own project.
        assert groups == {"instance": SITE_URL, "organization": "org-eu-123"}

    @patch(
        "products.conversations.backend.events.get_group_types_for_project",
        return_value=[
            {"group_type": "project", "group_type_index": 0},
            {"group_type": "organization", "group_type_index": 1},
        ],
    )
    def test_no_org_group_on_events_returns_none(self, _mock_group_types):
        # Events exist but never carried an organization group → nothing to recover.
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="eu-user-did",
            properties={"$group_0": "project:1"},
        )
        flush_persons_and_events()

        assert _resolve_groups_from_analytics(self.team, ["eu-user-did"]) is None

    @patch(
        "products.conversations.backend.events.get_group_types_for_project",
        return_value=[{"group_type": "organization", "group_type_index": 1}],
    )
    def test_lookup_is_scoped_to_the_passed_distinct_ids(self, _mock_group_types):
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="someone-else",
            properties={"$group_1": "org-other"},
        )
        flush_persons_and_events()

        assert _resolve_groups_from_analytics(self.team, ["eu-user-did"]) is None
