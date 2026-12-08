import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from threading import Barrier, Event
from uuid import UUID, uuid4

import time_machine
from posthog.test.base import (
    APIBaseTest,
    BaseTest,
    ClickhouseTestMixin,
    NonAtomicBaseTest,
    _create_person,
    get_index_from_explain,
    get_inner_person_subquery_clickhouse_sql,
    materialized,
    snapshot_clickhouse_queries,
)
from unittest.mock import patch

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections, connection, transaction
from django.db.utils import IntegrityError
from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized
from PIL import Image
from rest_framework import status
from rest_framework.test import APIClient

from posthog.schema import HogQLQueryModifiers, MaterializationMode

from posthog.hogql import ast
from posthog.hogql.query import execute_hogql_query

from posthog.api.tagged_item import TAG_NAME_MAX_LENGTH
from posthog.models import ActivityLog, Comment, Organization, Tag, TaggedItem, Team, User
from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.uploaded_media import (
    MEDIA_PURPOSE_CONVERSATIONS_PRIVATE_ATTACHMENT,
    MEDIA_PURPOSE_CONVERSATIONS_UNSENT_PRIVATE_ATTACHMENT,
    UploadedMedia,
)
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.rate_limit import TicketTagsBurstThrottle
from posthog.redis import get_client
from posthog.test.persons import create_person

from products.access_control.backend.models.access_control import AccessControl
from products.access_control.backend.models.role import Role
from products.conversations.backend import reply_dedupe
from products.conversations.backend.api.ticket_filters import query_params_to_view_filters, search_terms
from products.conversations.backend.api.tickets import (
    MAX_TAGS_ADDED_PER_UPDATE,
    ComposeTicketSerializer,
    TicketPagination,
    TicketReplyRequestSerializer,
    TicketUpdateRequestSerializer,
    TicketViewSet,
)
from products.conversations.backend.models import (
    EmailChannel,
    EmailChannelKind,
    EmailMessageMapping,
    EmailOutboxMessage,
    SigningSecret,
    Ticket,
    TicketAssignment,
    TicketView,
)
from products.conversations.backend.models.constants import Channel, ChannelDetail, Priority, Status
from products.conversations.backend.person_lookup import PERSON_EMAIL_LOOKUP_QUERY, _get_persons_by_email
from products.conversations.backend.reply_dedupe import (
    REPLY_IN_PROGRESS_ERROR_TYPE,
    ComposeFingerprint,
    ReplyFingerprint,
    reserve,
)
from products.conversations.backend.services.attachments import CONVERSATIONS_ATTACHMENT_MEDIA_PURPOSE
from products.conversations.backend.services.identity import compute_identity_hash
from products.conversations.backend.services.team_attachments import (
    UNSENT_DOCUMENT_MAX_AGE,
    sweep_unsent_team_documents,
)
from products.dashboards.backend.facade.testing import create_dashboard

from ee.clickhouse.materialized_columns.columns import get_bloom_filter_lower_index_name


class TestComposeTicketSerializer(SimpleTestCase):
    def _payload(self, **overrides):
        data = {
            "recipient_email": "someone@example.com",
            "email_config_id": "00000000-0000-0000-0000-000000000000",
            "message": "Hello!",
        }
        data.update(overrides)
        return data

    def test_rejects_more_than_100_tags(self):
        # The compose write applies each tag inside the ticket-creation transaction, which
        # holds the ticket-number allocation lock. An unbounded list would fan out that work
        # under the lock, so the field is capped at 100 before any DB work starts.
        serializer = ComposeTicketSerializer(data=self._payload(tags=[f"t{i}" for i in range(101)]))
        assert not serializer.is_valid()
        assert set(serializer.errors) == {"tags"}

    def test_accepts_up_to_100_tags(self):
        serializer = ComposeTicketSerializer(data=self._payload(tags=[f"t{i}" for i in range(100)]))
        assert serializer.is_valid(), serializer.errors


class TestTicketUpdateRequestSerializer(SimpleTestCase):
    @parameterized.expand(
        [
            ("at_the_cap", MAX_TAGS_ADDED_PER_UPDATE, True),
            ("over_the_cap", MAX_TAGS_ADDED_PER_UPDATE + 1, False),
        ]
    )
    def test_caps_new_tags_and_not_the_list_length(self, _name: str, new_tag_count: int, expected_valid: bool) -> None:
        current = [f"current-{i}" for i in range(MAX_TAGS_ADDED_PER_UPDATE + 50)]
        ticket = Ticket()
        ticket.prefetched_tags = [TaggedItem(tag=Tag(name=name)) for name in current]  # type: ignore[attr-defined]
        resent = [f" {name.upper()} " for name in current]
        tags = [*resent, *(f"new-{i}" for i in range(new_tag_count))]

        serializer = TicketUpdateRequestSerializer(ticket, data={"tags": tags}, partial=True)

        assert serializer.is_valid() is expected_valid, serializer.errors

    @parameterized.expand([("list", []), ("text", "Jane")])
    def test_rejects_customer_details_that_are_not_an_object(self, _name: str, traits: object) -> None:
        serializer = TicketUpdateRequestSerializer(Ticket(), data={"anonymous_traits": traits}, partial=True)

        assert not serializer.is_valid()
        assert serializer.errors["anonymous_traits"][0].code == "invalid"


# Patch on_commit to execute immediately in tests
def immediate_on_commit(func):
    func()


class TestSearchTerms(SimpleTestCase):
    @parameterized.expand(
        [
            ("splits_on_whitespace", "refund  for\tjohn", ["refund", "for", "john"]),
            ("drops_repeated_words", "Refund refund john", ["Refund", "john"]),
            ("keeps_the_typed_case", "İpek REFUND", ["İpek", "REFUND"]),
            ("drops_short_words_next_to_long_ones", "how do i export", ["how", "export"]),
            ("drops_punctuation_next_to_words", "refund ... ----", ["refund"]),
            ("drops_numeric_symbols_next_to_words", "refund ½½½ ²²²", ["refund"]),
            ("keeps_the_whole_text_when_no_word_is_indexed", "a b ...", ["a b ..."]),
            ("blank", "   ", []),
            ("stops_at_the_term_limit", " ".join(f"word{i}" for i in range(12)), [f"word{i}" for i in range(8)]),
        ]
    )
    def test_search_terms(self, _name, search, expected):
        assert search_terms(search) == expected


@patch.object(transaction, "on_commit", side_effect=immediate_on_commit)
class TestTicketAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="test-session-123",
            distinct_id="user-123",
            status=Status.NEW,
        )

    def test_delete_soft_deletes_and_logs_who(self, mock_on_commit):
        from products.conversations.backend.cache import get_cached_tickets, set_cached_tickets

        comment = Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="Customer wrote this",
            created_by=self.user,
        )
        outbox = EmailOutboxMessage.objects.create(
            team=self.team, ticket=self.ticket, comment=comment, message_id="<reply@example.com>"
        )
        set_cached_tickets(
            self.team.id,
            self.ticket.widget_session_id,
            {"count": 1, "results": [{"id": str(self.ticket.id)}]},
        )

        response = self.client.delete(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT, response.content)

        self.ticket.refresh_from_db()
        self.assertIsNotNone(self.ticket.deleted_at)
        self.assertEqual(self.ticket.deleted_by_id, self.user.id)
        self.assertFalse(Ticket.objects.filter(id=self.ticket.id).exists())

        log = ActivityLog.objects.get(
            team_id=self.team.id, scope="Ticket", item_id=str(self.ticket.id), activity="deleted"
        )
        self.assertEqual(log.user_id, self.user.id)
        assert log.detail is not None
        self.assertEqual(log.detail["name"], f"Ticket #{self.ticket.ticket_number}")
        outbox.refresh_from_db()
        self.assertEqual(outbox.status, EmailOutboxMessage.Status.FAILED_PERMANENT)

        listed = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/")
        self.assertEqual(listed.json()["count"], 0)
        retrieved = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")
        self.assertEqual(retrieved.status_code, status.HTTP_404_NOT_FOUND)
        messages = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/messages/")
        self.assertEqual(messages.status_code, status.HTTP_404_NOT_FOUND)
        comment_detail = self.client.get(f"/api/projects/{self.team.id}/comments/{comment.id}/")
        self.assertEqual(comment_detail.status_code, status.HTTP_404_NOT_FOUND)
        self.assertIsNone(get_cached_tickets(self.team.id, self.ticket.widget_session_id))

    @time_machine.travel("2026-01-15T12:00:00Z", tick=False)
    def test_update_after_delete_keeps_ticket_deleted(self, mock_on_commit):
        load_ticket = TicketViewSet.get_object

        def load_then_delete(view: TicketViewSet) -> Ticket:
            ticket = load_ticket(view)
            Ticket.all_objects.filter(id=ticket.id).update(deleted_at=timezone.now())
            return ticket

        with patch.object(TicketViewSet, "get_object", load_then_delete):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/", {"status": Status.RESOLVED}
            )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND, response.content)
        ticket = Ticket.all_objects.get(id=self.ticket.id)
        self.assertIsNotNone(ticket.deleted_at)
        self.assertEqual(ticket.status, Status.NEW)

    @time_machine.travel("2026-01-15T12:00:00Z", tick=False)
    def test_soft_deleted_ticket_number_is_not_reused(self, mock_on_commit):
        deleted_number = self.ticket.ticket_number
        self.ticket.deleted_at = timezone.now()
        self.ticket.save(update_fields=["deleted_at"])

        nxt = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="next-session",
            distinct_id="user-next",
        )
        self.assertEqual(nxt.ticket_number, deleted_number + 1)

    def test_list_tickets(self, mock_on_commit):
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["results"][0]["id"], str(self.ticket.id))

    @parameterized.expand(
        [
            ("no_messages", [], None, False),
            ("customer_last", [("teammate", False), ("customer", False)], "customer", False),
            ("teammate_last", [("customer", False), ("teammate", False)], "teammate", True),
            ("private_note_skipped", [("customer", False), ("teammate", True)], "customer", False),
            ("ai_last", [("customer", False), ("AI", False)], "ai", False),
        ]
    )
    def test_list_tickets_reports_who_wrote_the_last_public_message(
        self, mock_on_commit, _name, messages, expected_from, expect_author_id
    ):
        start = timezone.now() - timedelta(hours=1)
        for index, (author, is_private) in enumerate(messages):
            item_context: dict = {"author_type": "human" if author == "teammate" else author}
            if is_private:
                item_context["is_private"] = True
            comment = Comment.objects.create(
                team=self.team,
                scope="conversations_ticket",
                item_id=str(self.ticket.id),
                content=f"Message {index}",
                created_by=self.user if author == "teammate" else None,
                item_context=item_context,
            )
            Comment.objects.filter(id=comment.id).update(created_at=start + timedelta(minutes=index))

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        result = response.json()["results"][0]
        self.assertEqual(result["last_message_from"], expected_from)
        self.assertEqual(result["last_message_author_id"], self.user.id if expect_author_id else None)

        detail = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/").json()
        self.assertEqual(detail["last_message_from"], expected_from)
        self.assertEqual(detail["last_message_author_id"], self.user.id if expect_author_id else None)

    @parameterized.expand(["session", "personal_api_key"])
    def test_create_ticket_not_allowed(self, mock_on_commit, auth):
        # The bare collection POST was never a real intake path — DRF's default create
        # can't set team/ticket_number and used to 500 (issue #71101). It must 405 instead.
        # The reporter used a ticket:write personal API key, so cover that path too: with
        # "create" kept in scope_object_write_actions the token clears the scope gate and
        # reaches the 405 rather than a misleading "not supported" 403.
        if auth == "personal_api_key":
            raw_key = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="ticket-write",
                user=self.user,
                secure_value=hash_key_value(raw_key),
                scopes=["ticket:write"],
            )
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_key}")

        response = self.client.post(
            f"/api/projects/{self.team.id}/conversations/tickets/",
            data={"status": "new"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def _ticket_with_tags(self, *tag_names):
        ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="-".join(tag_names) or "untagged",
            distinct_id="user-123",
            status=Status.NEW,
        )
        for name in tag_names:
            tag, _ = Tag.objects.get_or_create(name=name, team_id=self.team.id)
            ticket.tagged_items.create(tag=tag)
        return ticket

    def _list_ids(self, **params):
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/", data=params)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {r["id"] for r in response.json()["results"]}

    @parameterized.expand(
        [
            ("tags_matches_any", {"tags": '["alpha", "beta"]'}, {"alpha_beta", "alpha", "beta_gamma"}),
            ("tags_all_matches_every", {"tags_all": '["alpha", "beta"]'}, {"alpha_beta"}),
            # tags and tags_all must compose (AND), not clobber each other.
            ("tags_composes_with_tags_all", {"tags": '["gamma"]', "tags_all": '["beta"]'}, {"beta_gamma"}),
            ("tags_exclude_drops_tagged", {"tags_exclude": '["gamma"]'}, {"alpha_beta", "alpha"}),
            (
                "tags_all_composes_with_tags_exclude",
                {"tags_all": '["alpha"]', "tags_exclude": '["beta"]'},
                {"alpha"},
            ),
            ("malformed_json_ignored", {"tags_all": "not-json"}, {"alpha_beta", "alpha", "beta_gamma"}),
            ("oversized_list_capped_not_500", {"tags_all": json.dumps([f"t{i}" for i in range(200)])}, set()),
        ]
    )
    def test_filter_tags(self, mock_on_commit, _name, params, expected_keys):
        # Expectations are fixture keys rather than ids (tickets don't exist at decorator
        # time); the response is projected onto the fixture, which also keeps the untagged
        # setUp ticket out of the comparison.
        fixture = {
            "alpha_beta": self._ticket_with_tags("alpha", "beta"),
            "alpha": self._ticket_with_tags("alpha"),
            "beta_gamma": self._ticket_with_tags("beta", "gamma"),
        }
        ids = self._list_ids(**params)
        self.assertEqual({key for key, ticket in fixture.items() if str(ticket.id) in ids}, expected_keys)

    def test_list_tickets_only_returns_team_tickets(self, mock_on_commit):
        other_ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.EMAIL,
            widget_session_id="other-session",
            distinct_id="other-user",
        )
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 2)
        ticket_ids = {t["id"] for t in response.json()["results"]}
        self.assertIn(str(self.ticket.id), ticket_ids)
        self.assertIn(str(other_ticket.id), ticket_ids)

    def test_retrieve_ticket(self, mock_on_commit):
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["id"], str(self.ticket.id))
        self.assertEqual(response.json()["status"], Status.NEW)

    def test_retrieve_ticket_by_ticket_number(self, mock_on_commit):
        """Test retrieving a ticket by ticket_number instead of UUID."""
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.ticket_number}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["id"], str(self.ticket.id))
        self.assertEqual(response.json()["ticket_number"], self.ticket.ticket_number)

    def test_retrieve_ticket_by_uuid_still_works(self, mock_on_commit):
        """Test that UUID lookup still works for backward compatibility."""
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["id"], str(self.ticket.id))

    def test_retrieve_ticket_invalid_identifier_returns_404(self, mock_on_commit):
        """Test that invalid identifier returns 404."""
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/invalid/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_update_ticket_by_ticket_number(self, mock_on_commit):
        """Test updating a ticket using ticket_number."""
        response = self.client.patch(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.ticket_number}/",
            {"status": "resolved"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["status"], "resolved")

    @parameterized.expand(
        [
            ("inbound_markers", {"name": "Jane", "email_relayed": True, "email_forwarded": True}),
            ("malformed_stored_traits", ["x"]),
        ]
    )
    def test_editing_customer_details_keeps_inbound_email_traits(self, mock_on_commit, _name: str, stored: object):
        inbound = {"email_relayed": True, "email_forwarded": True} if isinstance(stored, dict) else {}
        self.ticket.anonymous_traits = stored
        self.ticket.save(update_fields=["anonymous_traits"])

        response = self.client.patch(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/",
            {"anonymous_traits": {"name": "Jane Doe", "email": "jane@example.net"}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        self.ticket.refresh_from_db()
        assert self.ticket.anonymous_traits == {"name": "Jane Doe", "email": "jane@example.net", **inbound}

    def test_retrieve_ticket_marks_as_read(self, mock_on_commit):
        self.ticket.unread_team_count = 5
        self.ticket.save()

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["unread_team_count"], 0)

        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.unread_team_count, 0)

    def test_retrieve_ticket_includes_anonymous_traits(self, mock_on_commit):
        """Test that retrieve includes anonymous_traits."""
        self.ticket.anonymous_traits = {"name": "John Doe", "email": "john@example.com"}
        self.ticket.save()

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("anonymous_traits", response.json())
        self.assertEqual(response.json()["anonymous_traits"]["name"], "John Doe")
        self.assertEqual(response.json()["anonymous_traits"]["email"], "john@example.com")

    def test_list_tickets_includes_anonymous_traits(self, mock_on_commit):
        """Test that list includes anonymous_traits."""
        self.ticket.anonymous_traits = {"name": "Jane Doe", "company": "ACME"}
        self.ticket.save()

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)
        self.assertIn("anonymous_traits", response.json()["results"][0])
        self.assertEqual(response.json()["results"][0]["anonymous_traits"]["name"], "Jane Doe")
        self.assertEqual(response.json()["results"][0]["anonymous_traits"]["company"], "ACME")

    def test_update_sla_due_at(self, mock_on_commit):
        sla_time = timezone.now() + timedelta(hours=5)
        response = self.client.patch(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/",
            {"sla_due_at": sla_time.isoformat()},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNotNone(response.json()["sla_due_at"])

        self.ticket.refresh_from_db()
        self.assertIsNotNone(self.ticket.sla_due_at)

    @parameterized.expand(
        [
            (
                "sla_due_at",
                {"sla_due_at": "2030-01-01T00:00:00+00:00"},
                {"sla_due_at": (None, "2030-01-01T00:00:00+00:00")},
            ),
            (
                "status_and_priority",
                {"status": Status.RESOLVED, "priority": Priority.HIGH},
                {"status": (Status.NEW, Status.RESOLVED), "priority": (None, Priority.HIGH)},
            ),
        ]
    )
    def test_update_logs_every_changed_field_in_one_activity_entry(
        self, mock_on_commit, _name, payload, expected_changes
    ):
        response = self.client.patch(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/",
            payload,
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        entries = list(
            ActivityLog.objects.filter(
                team_id=self.team.id,
                scope="Ticket",
                item_id=str(self.ticket.id),
                activity="updated",
            )
        )
        self.assertEqual(len(entries), 1)

        detail = entries[0].detail
        assert detail is not None
        changes = detail.get("changes", [])
        self.assertEqual(
            {change["field"]: (change["before"], change["after"]) for change in changes},
            expected_changes,
        )

    @parameterized.expand(
        [
            ("status", Status.RESOLVED, Status.RESOLVED),
            ("priority", Priority.HIGH, Priority.HIGH),
        ]
    )
    def test_update_ticket_field(self, mock_on_commit, field_name, update_value, expected_response_value):
        response = self.client.patch(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/",
            {field_name: update_value},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()[field_name], expected_response_value)

        self.ticket.refresh_from_db()
        self.assertEqual(getattr(self.ticket, field_name), expected_response_value)

    @parameterized.expand(
        [
            ("default_replaces", ["bug"], {"tags": ["urgent"]}, ["urgent"]),
            ("set_replaces", ["bug"], {"tags": ["urgent"], "tags_mode": "set"}, ["urgent"]),
            ("add_keeps_existing", ["bug"], {"tags": ["urgent"], "tags_mode": "add"}, ["bug", "urgent"]),
            (
                "remove_deletes_only_named",
                ["bug", "urgent", "billing"],
                {"tags": ["bug", "billing"], "tags_mode": "remove"},
                ["urgent"],
            ),
        ]
    )
    def test_update_tags_mode(self, mock_on_commit, _name, existing_tags, payload, expected_tags):
        for name in existing_tags:
            self.ticket.tagged_items.create(tag=Tag.objects.create(name=name, team_id=self.team.id))

        response = self.client.patch(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/",
            payload,
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(sorted(response.json()["tags"]), expected_tags)
        self.assertEqual(sorted(self.ticket.tagged_items.values_list("tag__name", flat=True)), expected_tags)

    @parameterized.expand(
        [
            ("set_too_long", "set", TAG_NAME_MAX_LENGTH + 1, status.HTTP_400_BAD_REQUEST),
            ("add_too_long", "add", TAG_NAME_MAX_LENGTH + 1, status.HTTP_400_BAD_REQUEST),
            ("remove_too_long", "remove", TAG_NAME_MAX_LENGTH + 1, status.HTTP_400_BAD_REQUEST),
            ("add_at_limit", "add", TAG_NAME_MAX_LENGTH, status.HTTP_200_OK),
        ]
    )
    def test_update_tags_name_length(self, mock_on_commit, _name, tags_mode, length, expected_status):
        name = "a" * length

        response = self.client.patch(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/",
            {"tags": [name], "tags_mode": tags_mode},
            format="json",
        )

        self.assertEqual(response.status_code, expected_status)
        expected_tags = [name] if expected_status == status.HTTP_200_OK else []
        self.assertEqual(list(self.ticket.tagged_items.values_list("tag__name", flat=True)), expected_tags)

    @parameterized.expand(
        [
            ("add", {"tags": ["urgent"], "tags_mode": "add"}, ["bug", "urgent"]),
            ("remove", {"tags": ["urgent"], "tags_mode": "remove"}, ["bug"]),
        ]
    )
    def test_update_tags_add_and_remove_ignore_the_tags_loaded_with_the_ticket(
        self, mock_on_commit, _name, payload, expected_tags
    ):
        self.ticket.tagged_items.create(tag=Tag.objects.create(name="bug", team_id=self.team.id))
        self.ticket.tagged_items.create(tag=Tag.objects.create(name="urgent", team_id=self.team.id))
        # Another request tagged the ticket after this one loaded it, so the loaded tags are stale.
        # add and remove must not write from them, or they delete that request's tag.
        self.ticket.prefetched_tags = []

        serializer = TicketUpdateRequestSerializer(self.ticket, data=payload, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()

        self.assertEqual(sorted(self.ticket.tagged_items.values_list("tag__name", flat=True)), expected_tags)

    @parameterized.expand(
        [
            (f"status={Status.NEW}", Status.NEW, "status", Status.NEW, {"status": Status.RESOLVED}),
            (f"priority={Priority.HIGH}", Priority.HIGH, "priority", Priority.HIGH, {"priority": Priority.LOW}),
            (
                f"channel_source={Channel.WIDGET}",
                Channel.WIDGET,
                "channel_source",
                Channel.WIDGET,
                {"channel_source": Channel.EMAIL},
            ),
            (
                f"channel_detail={ChannelDetail.WIDGET_EMBEDDED}",
                ChannelDetail.WIDGET_EMBEDDED,
                "channel_detail",
                ChannelDetail.WIDGET_EMBEDDED,
                {"channel_detail": ChannelDetail.WIDGET_API},
            ),
            ("distinct_ids=user-123", "user-123", "distinct_id", "user-123", {}),
        ]
    )
    def test_filter_tickets(
        self, mock_on_commit, filter_param, expected_value, response_field, expected_response_value, other_ticket_attrs
    ):
        """Test filtering tickets by various fields."""
        if expected_value and expected_value != "user-123":
            setattr(self.ticket, response_field, expected_value)
            self.ticket.save()

        other_channel = other_ticket_attrs.pop("channel_source", Channel.WIDGET)
        other_distinct_id = other_ticket_attrs.pop("distinct_id", "other-user")

        Ticket.objects.create_with_number(
            team=self.team,
            channel_source=other_channel,
            widget_session_id="other-session",
            distinct_id=other_distinct_id,
            **other_ticket_attrs,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?{filter_param}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)

        result = response.json()["results"][0]
        if expected_response_value is None:
            self.assertIsNone(result[response_field])
        else:
            self.assertEqual(result[response_field], expected_response_value)

    @parameterized.expand([("status", "invalid"), ("priority", "invalid")])
    def test_invalid_filter_ignored(self, mock_on_commit, filter_name, invalid_value):
        """Test that invalid filter values are ignored and all tickets are returned."""
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?{filter_name}={invalid_value}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)

    def test_filter_by_multiple_statuses(self, mock_on_commit):
        """Test filtering tickets by multiple statuses (comma-separated)."""
        self.ticket.status = Status.NEW
        self.ticket.save()

        open_ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="open-session",
            distinct_id="open-user",
            status=Status.OPEN,
        )
        resolved_ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="resolved-session",
            distinct_id="resolved-user",
            status=Status.RESOLVED,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?status=new,open")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 2)
        ticket_ids = {t["id"] for t in response.json()["results"]}
        self.assertIn(str(self.ticket.id), ticket_ids)
        self.assertIn(str(open_ticket.id), ticket_ids)
        self.assertNotIn(str(resolved_ticket.id), ticket_ids)

    def test_filter_by_multiple_priorities(self, mock_on_commit):
        """Test filtering tickets by multiple priorities (comma-separated)."""
        self.ticket.priority = Priority.LOW
        self.ticket.save()

        high_ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="high-session",
            distinct_id="high-user",
            priority=Priority.HIGH,
        )
        medium_ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="medium-session",
            distinct_id="medium-user",
            priority=Priority.MEDIUM,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?priority=low,high")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 2)
        ticket_ids = {t["id"] for t in response.json()["results"]}
        self.assertIn(str(self.ticket.id), ticket_ids)
        self.assertIn(str(high_ticket.id), ticket_ids)
        self.assertNotIn(str(medium_ticket.id), ticket_ids)

    def test_filter_multiple_statuses_and_priorities(self, mock_on_commit):
        """Test filtering tickets by multiple statuses AND multiple priorities."""
        self.ticket.status = Status.NEW
        self.ticket.priority = Priority.HIGH
        self.ticket.save()

        open_low = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="open-low-session",
            distinct_id="open-low-user",
            status=Status.OPEN,
            priority=Priority.LOW,
        )
        resolved_high = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="resolved-high-session",
            distinct_id="resolved-high-user",
            status=Status.RESOLVED,
            priority=Priority.HIGH,
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/conversations/tickets/?status=new,open&priority=high,low"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 2)
        ticket_ids = {t["id"] for t in response.json()["results"]}
        self.assertIn(str(self.ticket.id), ticket_ids)
        self.assertIn(str(open_low.id), ticket_ids)
        self.assertNotIn(str(resolved_high.id), ticket_ids)

    def test_filter_multiple_statuses_with_invalid_value(self, mock_on_commit):
        """Test that invalid values in comma-separated list are ignored."""
        self.ticket.status = Status.NEW
        self.ticket.save()

        open_ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="open-session",
            distinct_id="open-user",
            status=Status.OPEN,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?status=new,invalid,open")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 2)
        ticket_ids = {t["id"] for t in response.json()["results"]}
        self.assertIn(str(self.ticket.id), ticket_ids)
        self.assertIn(str(open_ticket.id), ticket_ids)

    def test_filter_empty_status_returns_all(self, mock_on_commit):
        """Test that empty status param returns all tickets."""
        Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="other-session",
            distinct_id="other-user",
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?status=")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 2)

    def test_filter_single_status_backward_compatible(self, mock_on_commit):
        """Test that single status filter still works (backward compatibility)."""
        self.ticket.status = Status.NEW
        self.ticket.save()

        Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="open-session",
            distinct_id="open-user",
            status=Status.OPEN,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?status=new")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["results"][0]["id"], str(self.ticket.id))

    def test_filter_date_from_all_returns_all_tickets(self, mock_on_commit):
        """Test that date_from=all returns all tickets without date filtering."""
        Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="other-session",
            distinct_id="other-user",
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?date_from=all")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 2)

    def test_filter_sla_breached(self, mock_on_commit):
        """Test filtering tickets by breached SLA."""
        self.ticket.sla_due_at = timezone.now() - timedelta(hours=1)
        self.ticket.save()

        Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="on-track-session",
            distinct_id="on-track-user",
            sla_due_at=timezone.now() + timedelta(hours=5),
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?sla=breached")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["results"][0]["id"], str(self.ticket.id))

    def test_filter_sla_at_risk(self, mock_on_commit):
        """Test filtering tickets by at-risk SLA (within 1 hour)."""
        self.ticket.sla_due_at = timezone.now() + timedelta(minutes=30)
        self.ticket.save()

        Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="on-track-session",
            distinct_id="on-track-user",
            sla_due_at=timezone.now() + timedelta(hours=5),
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?sla=at-risk")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["results"][0]["id"], str(self.ticket.id))

    def test_filter_sla_on_track(self, mock_on_commit):
        """Test filtering tickets by on-track SLA (more than 1 hour remaining)."""
        self.ticket.sla_due_at = timezone.now() + timedelta(hours=5)
        self.ticket.save()

        Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="breached-session",
            distinct_id="breached-user",
            sla_due_at=timezone.now() - timedelta(hours=1),
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?sla=on-track")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["results"][0]["id"], str(self.ticket.id))

    def test_order_by_sla_due_at(self, mock_on_commit):
        """Test ordering tickets by SLA deadline."""
        self.ticket.sla_due_at = timezone.now() + timedelta(hours=5)
        self.ticket.save()

        urgent_ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="urgent-session",
            distinct_id="urgent-user",
            sla_due_at=timezone.now() + timedelta(hours=1),
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?order_by=sla_due_at")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        self.assertEqual(results[0]["id"], str(urgent_ticket.id))
        self.assertEqual(results[1]["id"], str(self.ticket.id))

    @parameterized.expand(
        [
            ("sla_due_at", ["soon", "later", "null_c", "null_b", "null_a"]),
            ("-sla_due_at", ["later", "soon", "null_c", "null_b", "null_a"]),
        ]
    )
    def test_order_by_sla_due_at_is_stable_across_pages(self, mock_on_commit, order_by, expected):
        # Most tickets have no SLA (NULL sla_due_at), so the sort key ties across many rows.
        # Without a unique tiebreaker the tied rows have no stable order across the separate
        # LIMIT/OFFSET page queries, so paging duplicates or drops rows and the sort looks lost.
        # ticket_numbers: null_a=1 (setUp), null_b=2, null_c=3, soon=4, later=5.
        now = timezone.now()
        tickets: dict[str, Ticket] = {"null_a": self.ticket}
        for key in ("null_b", "null_c", "soon", "later"):
            tickets[key] = Ticket.objects.create_with_number(
                team=self.team,
                channel_source=Channel.WIDGET,
                widget_session_id=key,
                distinct_id=key,
                sla_due_at={"soon": now + timedelta(hours=1), "later": now + timedelta(hours=5)}.get(key),
            )

        seen: list[str] = []
        for offset in range(0, len(tickets), 2):
            response = self.client.get(
                f"/api/projects/{self.team.id}/conversations/tickets/?order_by={order_by}&limit=2&offset={offset}"
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            seen.extend(r["id"] for r in response.json()["results"])

        # Real deadlines sort first (ascending/descending), no-SLA tickets last, ties broken by
        # -ticket_number — a single total order, so the pages concatenate back to exactly it.
        self.assertEqual(seen, [str(tickets[key].id) for key in expected])

    def test_filter_multiple_priorities_excludes_null(self, mock_on_commit):
        """Test that multiple priority filter excludes tickets with NULL priority."""
        self.ticket.priority = Priority.LOW
        self.ticket.save()

        high_ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="high-session",
            distinct_id="high-user",
            priority=Priority.HIGH,
        )
        Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="null-session",
            distinct_id="null-user",
            priority=None,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?priority=low,high")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 2)
        ticket_ids = {t["id"] for t in response.json()["results"]}
        self.assertIn(str(self.ticket.id), ticket_ids)
        self.assertIn(str(high_ticket.id), ticket_ids)

    def test_search_by_ticket_number(self, mock_on_commit):
        response = self.client.get(
            f"/api/projects/{self.team.id}/conversations/tickets/?search={self.ticket.ticket_number}"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["results"][0]["id"], str(self.ticket.id))

    def test_search_by_ticket_number_with_hash_prefix(self, mock_on_commit):
        response = self.client.get(
            f"/api/projects/{self.team.id}/conversations/tickets/?search=%23{self.ticket.ticket_number}"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["results"][0]["id"], str(self.ticket.id))

    def test_search_with_non_ascii_digit_does_not_error(self, mock_on_commit):
        # "²" passes str.isdigit() but int() rejects it; it must fall through to text search
        # rather than 500.
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?search=%C2%B2")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 0)

    @parameterized.expand(
        [
            ("anonymous_name", {"anonymous_traits": {"name": "Alice Wonder"}}, "alice"),
            ("name_with_a_dotted_capital_i", {"anonymous_traits": {"name": "İpek Wonder"}}, "İpek"),
            ("anonymous_email", {"anonymous_traits": {"email": "bob@example.com"}}, "bob@example"),
            ("email_subject", {"email_subject": "Billing issue", "channel_source": Channel.EMAIL}, "billing"),
        ]
    )
    def test_search_by_field(self, mock_on_commit, _name, field_overrides, query):
        for field, value in field_overrides.items():
            setattr(self.ticket, field, value)
        self.ticket.save()

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?search={query}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["results"][0]["id"], str(self.ticket.id))

    def test_search_by_comment_content(self, mock_on_commit):
        Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="I need help with the API integration",
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?search=API+integration")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["results"][0]["id"], str(self.ticket.id))

    @parameterized.expand(
        [
            ("words_reordered_in_one_message", "twice charged", 1),
            ("words_in_different_messages", "charged refund", 1),
            ("words_in_name_and_message", "alice refund", 1),
            ("short_word_is_ignored", "refund to alice", 1),
            ("one_word_matches_nothing", "alice invoice", 0),
        ]
    )
    def test_search_matches_every_word(self, mock_on_commit, _name, query, expected_count):
        self.ticket.anonymous_traits = {"name": "Alice Wonder"}
        self.ticket.save()
        for content in ("I was charged twice", "Please refund the second payment"):
            Comment.objects.create(
                team=self.team,
                scope="conversations_ticket",
                item_id=str(self.ticket.id),
                content=content,
            )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/", {"search": query})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], expected_count)

    def test_search_matches_older_comment_not_just_last(self, mock_on_commit):
        Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="First message about passwords",
        )
        Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="Thanks, all sorted now",
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?search=passwords")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)

    def test_search_excludes_deleted_comments(self, mock_on_commit):
        comment = Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="Secret deleted message",
        )
        comment.deleted = True
        comment.save()

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?search=secret+deleted")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 0)

    def test_search_no_match_returns_empty(self, mock_on_commit):
        response = self.client.get(
            f"/api/projects/{self.team.id}/conversations/tickets/?search=nonexistent_query_xyzzy"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 0)

    def test_search_excludes_other_team_comments(self, mock_on_commit):
        # The comment pre-query filters by the request's team; a matching comment in
        # another team pointing at this ticket's id must not surface the ticket, while
        # the same content on a same-team ticket must — so a search that filters
        # everything out (or nothing) can't pass this test.
        other_team = Team.objects.create(organization=self.organization, name="Other team")
        Comment.objects.create(
            team=other_team,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="zebra migration question",
        )
        same_team_ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="zebra-session",
            distinct_id="zebra-user",
        )
        Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(same_team_ticket.id),
            content="zebra migration question",
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?search=zebra")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["results"][0]["id"], str(same_team_ticket.id))

    def test_search_ignores_too_long_query(self, mock_on_commit):
        long_query = "a" * 201
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?search={long_query}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)

    @parameterized.expand(
        [
            (
                "message_count",
                [("First message", False), ("Second message", False)],
                {"message_count": 2},
            ),
            (
                "last_message",
                [("First message", False), ("Latest message", False)],
                {"last_message_text": "Latest message", "last_message_at": "not_none"},
            ),
            (
                "deleted_messages_excluded",
                [("Active message", False), ("Deleted message", "soft_delete")],
                {"message_count": 1},
            ),
        ]
    )
    def test_message_annotations(self, mock_on_commit, test_name, messages, expected_fields):
        """Test that denormalized message stats are correctly maintained on tickets."""
        for content, should_delete in messages:
            comment = Comment.objects.create(
                team=self.team,
                scope="conversations_ticket",
                item_id=str(self.ticket.id),
                content=content,
            )
            # Soft-delete after creation (realistic flow)
            if should_delete == "soft_delete":
                comment.deleted = True
                comment.save()

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        for field_name, expected_value in expected_fields.items():
            if expected_value == "not_none":
                self.assertIsNotNone(response.json()[field_name])
            else:
                self.assertEqual(response.json()[field_name], expected_value)

    def test_list_tickets_no_n_plus_one_queries(self, mock_on_commit):
        """Verify ticket list doesn't trigger N+1 queries for assigned users or persons.
        Message stats (message_count, last_message_at, last_message_text) are now
        denormalized on the Ticket model, so no subqueries needed.
        Person data is batch-fetched in a single query.
        """
        # Two tickets are enough to detect a query that scales with the result count.
        for i in range(2):
            ticket = Ticket.objects.create_with_number(
                team=self.team,
                channel_source=Channel.WIDGET,
                widget_session_id=f"session-{i}",
                distinct_id=f"user-{i}",
            )
            # Create person for this ticket
            create_person(
                team=self.team,
                distinct_ids=[f"user-{i}"],
                properties={"email": f"user{i}@example.com"},
            )
            # Assign user to ticket
            TicketAssignment.objects.create(ticket=ticket, user=self.user)
            # Add 2 messages per ticket (updates denormalized fields via signal)
            Comment.objects.create(
                team=self.team,
                scope="conversations_ticket",
                item_id=str(ticket.id),
                content=f"Message 1 for ticket {i}",
                created_by=self.user,
            )
            Comment.objects.create(
                team=self.team,
                scope="conversations_ticket",
                item_id=str(ticket.id),
                content=f"Message 2 for ticket {i}",
                created_by=self.user,
            )

        list_url = f"/api/projects/{self.team.id}/conversations/tickets/"
        # Warm auth, settings, and session metadata so the measured requests differ only by page size.
        warmup_response = self.client.get(f"{list_url}?limit=1")
        self.assertEqual(warmup_response.status_code, status.HTTP_200_OK)

        # Person reads go through personhog, so both page sizes should use the same database queries.
        for limit in (2, 3):
            with self.subTest(limit=limit), self.assertNumQueries(8):
                response = self.client.get(f"{list_url}?limit={limit}")
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.json()["count"], 3)
                self.assertEqual(len(response.json()["results"]), limit)
                # Verify all denormalized fields are present
                for ticket_data in response.json()["results"]:
                    self.assertIn("message_count", ticket_data)
                    self.assertIn("last_message_at", ticket_data)
                    self.assertIn("last_message_text", ticket_data)
                    self.assertIn("assignee", ticket_data)
                    self.assertIn("person", ticket_data)

    def test_send_test_creates_a_tagged_ticket_with_a_customer_message(self, mock_on_commit):
        self.team.conversations_enabled = True
        self.team.save()

        response = self.client.post(
            f"/api/projects/{self.team.id}/conversations/tickets/send_test/",
            {"message": "Does this work?"},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        ticket = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{response.json()['id']}/").json()
        assert ticket["channel_source"] == "widget"
        assert ticket["tags"] == ["test"]
        assert ticket["last_message_text"] == "Does this work?"
        assert ticket["anonymous_traits"]["email"] == self.user.email
        assert ActivityLog.objects.filter(
            scope="Ticket", activity="created", item_id=ticket["id"], user=self.user
        ).exists()

    def test_send_test_is_rejected_while_support_is_off(self, mock_on_commit):
        response = self.client.post(f"/api/projects/{self.team.id}/conversations/tickets/send_test/")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert Ticket.objects.filter(team=self.team).count() == 1


@patch.object(transaction, "on_commit", side_effect=immediate_on_commit)
class TestBulkUpdateStatus(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.tickets = [
            Ticket.objects.create_with_number(
                team=self.team,
                channel_source=Channel.WIDGET,
                widget_session_id=f"sess-{i}",
                distinct_id=f"user-{i}",
                status=Status.NEW,
            )
            for i in range(3)
        ]

    def _bulk_url(self) -> str:
        return f"/api/projects/{self.team.id}/conversations/tickets/bulk_update_status/"

    def test_bulk_update_status(self, mock_on_commit):
        ids = [str(t.id) for t in self.tickets]
        response = self.client.post(
            self._bulk_url(),
            {"ids": ids, "status": "open"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["updated"], 3)
        self.assertEqual(set(data["ids"]), set(ids))
        for t in self.tickets:
            t.refresh_from_db()
            self.assertEqual(t.status, Status.OPEN)

    def test_skips_tickets_already_in_target_status(self, mock_on_commit):
        self.tickets[0].status = Status.OPEN
        self.tickets[0].save(update_fields=["status"])
        ids = [str(t.id) for t in self.tickets]
        response = self.client.post(
            self._bulk_url(),
            {"ids": ids, "status": "open"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["updated"], 2)
        self.assertNotIn(str(self.tickets[0].id), response.json()["ids"])

    def test_ignores_other_team_ids(self, mock_on_commit):
        other_org = Organization.objects.create(name="Other Org")
        other_team = self.create_team_with_organization(organization=other_org)
        other_ticket = Ticket.objects.create_with_number(
            team=other_team,
            channel_source=Channel.WIDGET,
            widget_session_id="other-sess",
            distinct_id="other-user",
            status=Status.NEW,
        )
        ids = [str(self.tickets[0].id), str(other_ticket.id)]
        response = self.client.post(
            self._bulk_url(),
            {"ids": ids, "status": "open"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["updated"], 1)
        self.assertEqual(response.json()["ids"], [str(self.tickets[0].id)])
        other_ticket.refresh_from_db()
        self.assertEqual(other_ticket.status, Status.NEW)

    def test_skips_tickets_denied_at_object_level(self, mock_on_commit):
        # Bulk status update must respect object-level access control the same way single-ticket
        # updates do via get_object() -- a ticket explicitly denied to the caller must not be
        # mutated just because its UUID was included in the request.
        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()
        AccessControl.objects.create(
            resource="ticket",
            resource_id=str(self.tickets[0].id),
            organization_member=self.user.organization_memberships.get(organization=self.organization),
            team=self.team,
            access_level="none",
        )
        ids = [str(t.id) for t in self.tickets]
        response = self.client.post(
            self._bulk_url(),
            {"ids": ids, "status": "open"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["updated"], 2)
        self.assertNotIn(str(self.tickets[0].id), response.json()["ids"])
        self.tickets[0].refresh_from_db()
        self.assertEqual(self.tickets[0].status, Status.NEW)

    def test_creates_activity_log_entries(self, mock_on_commit):
        ids = [str(t.id) for t in self.tickets[:2]]
        self.client.post(
            self._bulk_url(),
            {"ids": ids, "status": "resolved"},
            format="json",
        )
        logs = ActivityLog.objects.filter(
            team_id=self.team.id,
            scope="Ticket",
            activity="updated",
        )
        self.assertEqual(logs.count(), 2)
        logged_ids = {log.item_id for log in logs}
        self.assertEqual(logged_ids, set(ids))

    @patch("products.conversations.backend.api.tickets.invalidate_unread_count_cache")
    def test_invalidates_cache_on_resolved_transition(self, mock_invalidate, mock_on_commit):
        ids = [str(self.tickets[0].id)]
        self.client.post(
            self._bulk_url(),
            {"ids": ids, "status": "resolved"},
            format="json",
        )
        mock_invalidate.assert_called_once_with(self.team.id)

    @patch("products.conversations.backend.api.tickets.invalidate_unread_count_cache")
    def test_no_cache_invalidation_without_resolved(self, mock_invalidate, mock_on_commit):
        ids = [str(self.tickets[0].id)]
        self.client.post(
            self._bulk_url(),
            {"ids": ids, "status": "open"},
            format="json",
        )
        mock_invalidate.assert_not_called()

    def test_rejects_empty_ids(self, mock_on_commit):
        response = self.client.post(
            self._bulk_url(),
            {"ids": [], "status": "open"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_rejects_invalid_status(self, mock_on_commit):
        response = self.client.post(
            self._bulk_url(),
            {"ids": [str(self.tickets[0].id)], "status": "bogus"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class TestBulkUpdateTicketTags(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.tickets = [
            Ticket.objects.create_with_number(
                team=self.team,
                channel_source=Channel.WIDGET,
                widget_session_id=f"sess-{i}",
                distinct_id=f"user-{i}",
                status=Status.NEW,
            )
            for i in range(3)
        ]

    def _bulk_url(self) -> str:
        return f"/api/projects/{self.team.id}/conversations/tickets/bulk_update_tags/"

    def _ticket_tags(self, ticket: Ticket) -> set[str]:
        return set(ticket.tagged_items.values_list("tag__name", flat=True))

    def test_bulk_add_tags_with_uuid_ids(self):
        ids = [str(t.id) for t in self.tickets]
        response = self.client.post(
            self._bulk_url(),
            {"ids": ids, "action": "add", "tags": ["billing", "urgent"]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual({row["id"] for row in data["updated"]}, set(ids))
        self.assertEqual(data["skipped"], [])
        for ticket in self.tickets:
            self.assertEqual(self._ticket_tags(ticket), {"billing", "urgent"})

    def test_other_team_ids_reported_not_found(self):
        other_org = Organization.objects.create(name="Other Org")
        other_team = self.create_team_with_organization(organization=other_org)
        other_ticket = Ticket.objects.create_with_number(
            team=other_team,
            channel_source=Channel.WIDGET,
            widget_session_id="other-sess",
            distinct_id="other-user",
            status=Status.NEW,
        )
        response = self.client.post(
            self._bulk_url(),
            {"ids": [str(self.tickets[0].id), str(other_ticket.id)], "action": "add", "tags": ["urgent"]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual([row["id"] for row in data["updated"]], [str(self.tickets[0].id)])
        # Missing and inaccessible ids share one skip reason so callers can't probe which ids exist.
        self.assertEqual(data["skipped"], [{"id": str(other_ticket.id), "reason": "Not found or no edit access"}])
        self.assertEqual(self._ticket_tags(other_ticket), set())

    def test_denied_ticket_skipped_with_permission_denied(self):
        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()
        AccessControl.objects.create(
            resource="ticket",
            resource_id=str(self.tickets[0].id),
            organization_member=self.user.organization_memberships.get(organization=self.organization),
            team=self.team,
            access_level="none",
        )
        ids = [str(t.id) for t in self.tickets]
        response = self.client.post(
            self._bulk_url(),
            {"ids": ids, "action": "add", "tags": ["urgent"]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        # Missing and inaccessible ids share one skip reason so callers can't probe which ids exist.
        self.assertEqual(data["skipped"], [{"id": str(self.tickets[0].id), "reason": "Not found or no edit access"}])
        self.assertEqual({row["id"] for row in data["updated"]}, {str(t.id) for t in self.tickets[1:]})
        self.assertEqual(self._ticket_tags(self.tickets[0]), set())

    def test_bulk_tags_mirror_activity_onto_ticket_timeline(self):
        # Ticket-scope entries come from the TaggedItem mirror (RELATED_OBJECT_ACTIVITY_LOGGERS),
        # so the bulk path must keep flowing through signal-firing TaggedItem writes — and exactly
        # one entry per ticket per tag guards against the bulk endpoint double-logging.
        ids = [str(t.id) for t in self.tickets[:2]]
        self.client.post(
            self._bulk_url(),
            {"ids": ids, "action": "add", "tags": ["urgent"]},
            format="json",
        )
        logs = ActivityLog.objects.filter(team_id=self.team.id, scope="Ticket", activity="updated")
        self.assertEqual(logs.count(), 2)
        self.assertEqual({log.item_id for log in logs}, set(ids))
        for log in logs:
            ticket = next(t for t in self.tickets if str(t.id) == log.item_id)
            assert log.detail is not None
            self.assertEqual(log.detail["name"], f"Ticket #{ticket.ticket_number}")
            [change] = log.detail["changes"]
            self.assertEqual(change["field"], "tag")
            self.assertEqual(change["action"], "created")
            self.assertEqual(change["after"], "urgent")


class TestTicketTagsList(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.tickets = [
            Ticket.objects.create_with_number(
                team=self.team,
                channel_source=Channel.WIDGET,
                widget_session_id=f"sess-{i}",
                distinct_id=f"user-{i}",
                status=Status.NEW,
            )
            for i in range(2)
        ]

    def _list(self, team: Team | None = None, **params: str) -> dict:
        response = self.client.get(f"/api/projects/{(team or self.team).id}/conversations/tickets/tags/", params)
        assert response.status_code == status.HTTP_200_OK, response.json()
        return response.json()

    def _tag(self, ticket: Ticket, *names: str) -> None:
        for name in names:
            tag, _ = Tag.objects.get_or_create(name=name, team_id=ticket.team_id)
            ticket.tagged_items.create(tag=tag)

    def _names(self, team: Team | None = None, **params: str) -> list[str]:
        return [row["name"] for row in self._list(team, **params)["results"]]

    def _new_ticket(self, team: Team) -> Ticket:
        return Ticket.objects.create_with_number(
            team=team,
            channel_source=Channel.WIDGET,
            widget_session_id=f"sess-team-{team.id}",
            distinct_id="user-elsewhere",
            status=Status.NEW,
        )

    def test_lists_each_tag_once_in_name_order(self):
        self._tag(self.tickets[0], "urgent", "billing")
        self._tag(self.tickets[1], "billing", "feature-request")

        assert self._names() == ["billing", "feature-request", "urgent"]

    @parameterized.expand(["dashboard", "other_team_ticket", "deleted_ticket"])
    def test_leaves_out_tags_on_no_visible_ticket_of_this_team(self, case):
        self._tag(self.tickets[0], "billing")
        if case == "dashboard":
            create_dashboard(team_id=self.team.id, name="Weekly numbers", tags=["elsewhere"])
        elif case == "other_team_ticket":
            other_team = self.create_team_with_organization(organization=Organization.objects.create(name="Other"))
            self._tag(self._new_ticket(other_team), "elsewhere")
        else:
            self._tag(self.tickets[1], "elsewhere")
            Ticket.all_objects.filter(id=self.tickets[1].id).update(deleted_at=timezone.now())

        assert self._names() == ["billing"]

    def test_each_environment_lists_only_its_own_tickets_tags(self):
        # Both tags are stored on the project's root team, so the child environment's call
        # finds its tag only because the tag lookup is rewritten to the root team.
        environment = Team.objects.create(organization=self.organization, project=self.project, parent_team=self.team)
        self._tag(self.tickets[0], "billing")
        self._tag(self._new_ticket(environment), "elsewhere")

        assert self._names() == ["billing"]
        assert self._names(environment) == ["elsewhere"]

    def test_leaves_out_tags_only_on_tickets_the_caller_cannot_open(self):
        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()
        AccessControl.objects.create(
            resource="ticket",
            resource_id=str(self.tickets[1].id),
            organization_member=self.user.organization_memberships.get(organization=self.organization),
            team=self.team,
            access_level="none",
        )
        self._tag(self.tickets[0], "billing", "shared")
        self._tag(self.tickets[1], "restricted", "shared")

        assert self._names() == ["billing", "shared"]

    @parameterized.expand(
        [
            ("substring", "ill", ["billing"]),
            ("case_insensitive", "URG", ["urgent"]),
            ("no_match", "nothing", []),
            ("empty_lists_all", "", ["billing", "urgent"]),
        ]
    )
    def test_search(self, _name, search, expected):
        self._tag(self.tickets[0], "billing", "urgent")

        assert self._names(search=search) == expected

    def test_pages_with_limit_and_offset(self):
        self._tag(self.tickets[0], "alpha", "bravo", "charlie")

        page = self._list(limit="2", offset="1")

        assert page["count"] == 3
        assert [row["name"] for row in page["results"]] == ["bravo", "charlie"]

    @parameterized.expand(["session", "personal_api_key", "oauth"])
    def test_throttles_every_kind_of_caller(self, auth):
        if auth == "personal_api_key":
            key = self.create_personal_api_key_with_scopes(["ticket:read"])
        elif auth == "oauth":
            application = OAuthApplication.objects.create(
                name="Ticket tags test",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                algorithm="RS256",
                redirect_uris="https://example.com/callback",
                organization=self.organization,
                user=self.user,
            )
            key = "pha_ticket_tags_throttle_test"
            OAuthAccessToken.objects.create(
                user=self.user,
                application=application,
                token=key,
                scope="ticket:read",
                expires=timezone.now() + timedelta(hours=1),
                scoped_teams=[self.team.id],
            )
        if auth != "session":
            self.client.logout()
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")
        url = f"/api/projects/{self.team.id}/conversations/tickets/tags/"

        cache.clear()
        try:
            with patch.object(TicketTagsBurstThrottle, "rate", "1/minute"):
                assert self.client.get(url).status_code == status.HTTP_200_OK
                assert self.client.get(url).status_code == status.HTTP_429_TOO_MANY_REQUESTS
        finally:
            cache.clear()

    def test_limit_is_capped(self):
        self._tag(self.tickets[0], "alpha", "bravo", "charlie")

        with patch.object(TicketPagination, "max_limit", 2):
            names = self._names(limit="50")

        assert names == ["alpha", "bravo"]


class TestTicketAssignment(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="test-session-123",
            distinct_id="user-123",
            status=Status.NEW,
        )
        self.role = Role.objects.create(name="Support Team", organization=self.organization)

    def test_assign_ticket_to_user(self):
        """Test assigning a ticket to a user."""
        self.assertEqual(TicketAssignment.objects.count(), 0)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/",
            {"assignee": {"id": self.user.id, "type": "user"}},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["assignee"]["id"], self.user.id)
        self.assertEqual(response.json()["assignee"]["type"], "user")

        self.assertEqual(TicketAssignment.objects.count(), 1)
        assignment = TicketAssignment.objects.get(ticket=self.ticket)
        self.assertEqual(assignment.user_id, self.user.id)
        self.assertIsNone(assignment.role_id)

    def test_assign_ticket_to_role(self):
        """Test assigning a ticket to a role."""
        self.assertEqual(TicketAssignment.objects.count(), 0)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/",
            {"assignee": {"id": str(self.role.id), "type": "role"}},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["assignee"]["id"], str(self.role.id))
        self.assertEqual(response.json()["assignee"]["type"], "role")

        self.assertEqual(TicketAssignment.objects.count(), 1)
        assignment = TicketAssignment.objects.get(ticket=self.ticket)
        self.assertIsNone(assignment.user_id)
        self.assertEqual(assignment.role_id, self.role.id)

    def test_update_assignment_from_user_to_role(self):
        """Test updating assignment from user to role."""
        TicketAssignment.objects.create(ticket=self.ticket, user=self.user)
        self.assertEqual(TicketAssignment.objects.count(), 1)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/",
            {"assignee": {"id": str(self.role.id), "type": "role"}},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["assignee"]["type"], "role")

        self.assertEqual(TicketAssignment.objects.count(), 1)
        assignment = TicketAssignment.objects.get(ticket=self.ticket)
        self.assertIsNone(assignment.user_id)
        self.assertEqual(assignment.role_id, self.role.id)

    def test_remove_assignment(self):
        """Test removing assignment from ticket."""
        TicketAssignment.objects.create(ticket=self.ticket, user=self.user)
        self.assertEqual(TicketAssignment.objects.count(), 1)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/",
            {"assignee": None},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.json()["assignee"])
        self.assertEqual(TicketAssignment.objects.count(), 0)

    def test_serialization_returns_correct_format(self):
        """Test that assignee serialization returns correct {id, type} format."""
        TicketAssignment.objects.create(ticket=self.ticket, user=self.user)

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("assignee", response.json())
        self.assertEqual(response.json()["assignee"]["id"], self.user.id)
        self.assertEqual(response.json()["assignee"]["type"], "user")

    def test_unassigned_ticket_returns_null_assignee(self):
        """Test that unassigned ticket returns null for assignee."""
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.json()["assignee"])

    def test_filter_by_user_assignment(self):
        """Test filtering tickets by user assignment."""
        TicketAssignment.objects.create(ticket=self.ticket, user=self.user)

        Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="other-session",
            distinct_id="other-user",
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?assignee=user:{self.user.id}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["results"][0]["id"], str(self.ticket.id))

    def test_filter_by_role_assignment(self):
        """Test filtering tickets by role assignment."""
        TicketAssignment.objects.create(ticket=self.ticket, role=self.role)

        Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="other-session",
            distinct_id="other-user",
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?assignee=role:{self.role.id}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["results"][0]["id"], str(self.ticket.id))

    def test_filter_unassigned_tickets(self):
        """Test filtering for unassigned tickets."""
        assigned_ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="assigned-session",
            distinct_id="assigned-user",
        )
        TicketAssignment.objects.create(ticket=assigned_ticket, user=self.user)

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?assignee=unassigned")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["results"][0]["id"], str(self.ticket.id))

    @parameterized.expand(
        [
            ("user_and_role", "user:{user_id},role:{role_id}", {"user", "role"}),
            ("unassigned_and_user", "unassigned,user:{user_id}", {"user", "unassigned"}),
            ("multiple_users", "user:{user_id},user:{other_user_id}", {"user", "other_user"}),
            ("invalid_entries_ignored", "user:abc,role:not-a-uuid,user:{user_id}", {"user"}),
            ("all_invalid_applies_no_filter", "user:abc,bogus", {"user", "role", "other_user", "unassigned"}),
        ]
    )
    def test_filter_by_multiple_assignees(self, _name: str, assignee_template: str, expected_keys: set[str]) -> None:
        other_user = User.objects.create_and_join(self.organization, "other-assignee@posthog.com", None)
        TicketAssignment.objects.create(ticket=self.ticket, user=self.user)
        tickets = {"user": self.ticket}
        for key, assignment in (
            ("role", {"role": self.role}),
            ("other_user", {"user": other_user}),
            ("unassigned", None),
        ):
            ticket = Ticket.objects.create_with_number(
                team=self.team,
                channel_source=Channel.WIDGET,
                widget_session_id=f"session-{key}",
                distinct_id=f"distinct-{key}",
            )
            if assignment:
                TicketAssignment.objects.create(ticket=ticket, **assignment)
            tickets[key] = ticket

        assignee_param = assignee_template.format(
            user_id=self.user.id, other_user_id=other_user.id, role_id=self.role.id
        )
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?assignee={assignee_param}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        returned_ids = {result["id"] for result in response.json()["results"]}
        self.assertEqual(returned_ids, {str(tickets[key].id) for key in expected_keys})

    def test_filter_by_me_resolves_to_requesting_user(self):
        """The dynamic `me` token filters to whoever is making the request."""
        TicketAssignment.objects.create(ticket=self.ticket, user=self.user)

        other_user = User.objects.create_and_join(self.organization, "other-me@posthog.com", None)
        other_ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="other-session",
            distinct_id="other-user",
        )
        TicketAssignment.objects.create(ticket=other_ticket, user=other_user)

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?assignee=me")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["results"][0]["id"], str(self.ticket.id))

    def test_filter_by_me_combined_with_unassigned(self):
        """`me` composes with other assignee entries in a match-any list."""
        TicketAssignment.objects.create(ticket=self.ticket, user=self.user)
        unassigned_ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="unassigned-session",
            distinct_id="unassigned-user",
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?assignee=me,unassigned")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        returned_ids = {result["id"] for result in response.json()["results"]}
        self.assertEqual(returned_ids, {str(self.ticket.id), str(unassigned_ticket.id)})

    def test_assignment_logs_activity(self):
        """Test that assignment changes are logged in activity log."""
        response = self.client.patch(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/",
            {"assignee": {"id": self.user.id, "type": "user"}},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        activity = ActivityLog.objects.filter(
            team_id=self.team.id,
            scope="Ticket",
            item_id=str(self.ticket.id),
            activity="assigned",
        ).first()

        assert activity is not None
        assert activity.detail is not None
        self.assertEqual(activity.detail["changes"][0]["field"], "assignee")
        self.assertIsNone(activity.detail["changes"][0]["before"])
        self.assertEqual(activity.detail["changes"][0]["after"]["id"], self.user.id)
        self.assertEqual(activity.detail["changes"][0]["after"]["type"], "user")

    @parameterized.expand(
        [
            ("missing_type", {"id": 1}, "must have 'type' and 'id'"),
            ("missing_id", {"type": "user"}, "must have 'type' and 'id'"),
            ("invalid_type", {"id": 1, "type": "invalid"}, "type must be 'user' or 'role'"),
            ("not_an_object", "invalid", "must be an object"),
        ]
    )
    def test_invalid_assignee_payload(self, name, payload, expected_error):
        response = self.client.patch(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/",
            {"assignee": payload},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(expected_error, str(response.json()))

    @parameterized.expand(
        [
            ("user", "not a member of this organization"),
            ("role", "does not belong to this organization"),
        ]
    )
    def test_invalid_assignee_membership_does_not_update_ticket(self, assignee_type: str, expected_error: str) -> None:
        if assignee_type == "user":
            assignee_id: int | str = User.objects.create(email="other@example.com").id
        else:
            other_org = Organization.objects.create(name="Other Org")
            assignee_id = str(Role.objects.create(name="Other Role", organization=other_org).id)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/",
            {"assignee": {"id": assignee_id, "type": assignee_type}, "status": Status.PENDING},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(expected_error, str(response.json()))
        self.assertEqual(TicketAssignment.objects.count(), 0)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, Status.NEW)


@patch.object(transaction, "on_commit", side_effect=immediate_on_commit)
class TestUnreadCountEndpoint(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.team.conversations_enabled = True
        self.team.save()

    def test_unread_count_returns_zero_when_no_tickets(self, mock_on_commit):
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/unread_count/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 0)

    def test_unread_count_returns_sum_of_unread_team_count(self, mock_on_commit):
        Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="session-1",
            distinct_id="user-1",
            unread_team_count=3,
        )
        Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="session-2",
            distinct_id="user-2",
            unread_team_count=2,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/unread_count/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 5)

    def test_unread_count_excludes_resolved_tickets(self, mock_on_commit):
        Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="session-1",
            distinct_id="user-1",
            unread_team_count=3,
            status=Status.NEW,
        )
        Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="session-2",
            distinct_id="user-2",
            unread_team_count=5,
            status=Status.RESOLVED,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/unread_count/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 3)

    def test_unread_count_returns_zero_when_conversations_disabled(self, mock_on_commit):
        self.team.conversations_enabled = False
        self.team.save()

        Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="session-1",
            distinct_id="user-1",
            unread_team_count=5,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/unread_count/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 0)

    @patch("products.conversations.backend.api.tickets.invalidate_unread_count_cache")
    def test_retrieve_ticket_invalidates_cache_when_marking_as_read(self, mock_invalidate, mock_on_commit):
        ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="session-1",
            distinct_id="user-1",
            unread_team_count=3,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{ticket.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_invalidate.assert_called_once_with(self.team.id)

    @patch("products.conversations.backend.api.tickets.invalidate_unread_count_cache")
    def test_retrieve_ticket_does_not_invalidate_cache_when_already_read(self, mock_invalidate, mock_on_commit):
        ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="session-1",
            distinct_id="user-1",
            unread_team_count=0,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{ticket.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_invalidate.assert_not_called()

    @patch("products.conversations.backend.api.tickets.invalidate_unread_count_cache")
    def test_update_ticket_invalidates_cache_when_resolved(self, mock_invalidate, mock_on_commit):
        ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="session-1",
            distinct_id="user-1",
            status=Status.NEW,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/conversations/tickets/{ticket.id}/",
            {"status": Status.RESOLVED},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_invalidate.assert_called_once_with(self.team.id)

    @patch("products.conversations.backend.api.tickets.invalidate_unread_count_cache")
    def test_update_ticket_invalidates_cache_when_reopened(self, mock_invalidate, mock_on_commit):
        ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="session-1",
            distinct_id="user-1",
            status=Status.RESOLVED,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/conversations/tickets/{ticket.id}/",
            {"status": Status.OPEN},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_invalidate.assert_called_once_with(self.team.id)

    @patch("products.conversations.backend.api.tickets.invalidate_unread_count_cache")
    def test_update_ticket_does_not_invalidate_cache_for_other_changes(self, mock_invalidate, mock_on_commit):
        ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="session-1",
            distinct_id="user-1",
            status=Status.NEW,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/conversations/tickets/{ticket.id}/",
            {"priority": Priority.HIGH},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_invalidate.assert_not_called()


@patch.object(transaction, "on_commit", side_effect=immediate_on_commit)
class TestPrivateMessageAppAPI(APIBaseTest):
    """Test that authenticated App API users can create private messages."""

    def setUp(self):
        super().setUp()
        self.ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="test-session-123",
            distinct_id="user-123",
            status=Status.NEW,
        )

    def test_app_api_can_create_private_message(self, mock_on_commit):
        """Verify authenticated users can create private messages via App API."""
        response = self.client.post(
            f"/api/projects/{self.team.id}/comments/",
            {
                "content": "Private internal note",
                "scope": "conversations_ticket",
                "item_id": str(self.ticket.id),
                "item_context": {"author_type": "support", "is_private": True},
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify comment was created with is_private=True
        comment = Comment.objects.get(id=response.json()["id"])
        assert comment.item_context is not None
        self.assertTrue(comment.item_context["is_private"])

        # Verify private message doesn't affect denormalized stats
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.message_count, 0)
        self.assertIsNone(self.ticket.last_message_text)

    def test_app_api_private_message_visible_in_comments_list(self, mock_on_commit):
        """Verify private messages are returned in App API comments list."""
        Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="Private note",
            created_by=self.user,
            item_context={"author_type": "support", "is_private": True},
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/comments/?scope=conversations_ticket&item_id={self.ticket.id}"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), 1)
        self.assertEqual(response.json()["results"][0]["content"], "Private note")
        self.assertTrue(response.json()["results"][0]["item_context"]["is_private"])


class TestTicketManager(BaseTest):
    def test_requires_team(self):
        with self.assertRaises(ValueError) as ctx:
            Ticket.objects.create_with_number(
                channel_source=Channel.WIDGET,
                widget_session_id="test-session",
                distinct_id="user-123",
            )
        self.assertEqual(str(ctx.exception), "team is required")

    def test_auto_increments_ticket_number(self):
        ticket1 = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="session-1",
            distinct_id="user-1",
        )
        ticket2 = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="session-2",
            distinct_id="user-2",
        )

        self.assertEqual(ticket1.ticket_number, 1)
        self.assertEqual(ticket2.ticket_number, 2)

    def test_unrelated_integrity_error_propagates(self):
        Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.GITHUB,
            widget_session_id="",
            distinct_id="github:octocat",
            github_repo="org/repo",
            github_issue_number=42,
        )
        with self.assertRaises(IntegrityError):
            Ticket.objects.create_with_number(
                team=self.team,
                channel_source=Channel.GITHUB,
                widget_session_id="",
                distinct_id="github:octocat",
                github_repo="org/repo",
                github_issue_number=42,
            )
        remaining = Ticket.objects.get(team=self.team)
        self.assertEqual(remaining.ticket_number, 1)
        self.assertEqual(remaining.github_issue_number, 42)


class TestTicketNumberAllocationConcurrency(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    @patch("products.conversations.backend.signals.capture_ticket_created")
    def test_concurrent_creates_get_unique_sequential_numbers(self, _mock_capture):
        worker_count = 4
        team_id = self.team.id
        start_barrier = Barrier(worker_count)

        def create_one(index: int) -> int:
            close_old_connections()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '10s'")
                    cursor.execute("SET statement_timeout = '15s'")
                team = Team.objects.get(id=team_id)
                start_barrier.wait(timeout=5)
                ticket = Ticket.objects.create_with_number(
                    team=team,
                    channel_source=Channel.WIDGET,
                    widget_session_id=f"session-{index}",
                    distinct_id=f"user-{index}",
                )
                return ticket.ticket_number
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = [executor.submit(create_one, i) for i in range(worker_count)]
            numbers = [future.result(timeout=20) for future in futures]

        self.assertEqual(sorted(numbers), list(range(1, worker_count + 1)))
        self.assertEqual(Ticket.objects.filter(team_id=team_id).count(), worker_count)

    @patch("products.conversations.backend.signals.capture_ticket_created")
    def test_create_does_not_lock_the_team_row(self, _mock_capture):
        # Concurrent uniqueness still passes if allocation takes Team FOR UPDATE again.
        # Pause before the insert so the advisory lock is held and the Team row is not.
        paused = Event()
        resume = Event()
        real_create = type(Ticket.all_objects).create

        def pausing_create(manager, *args, **kwargs):
            paused.set()
            if not resume.wait(timeout=5):
                raise TimeoutError("test did not resume allocation")
            return real_create(manager, *args, **kwargs)

        def allocate() -> None:
            close_old_connections()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '10s'")
                    cursor.execute("SET statement_timeout = '15s'")
                Ticket.objects.create_with_number(
                    team=self.team,
                    channel_source=Channel.WIDGET,
                    widget_session_id="session-team-lock",
                    distinct_id="user-team-lock",
                )
            finally:
                close_old_connections()

        with patch.object(type(Ticket.all_objects), "create", pausing_create):
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(allocate)
                if not paused.wait(timeout=5):
                    resume.set()
                    future.result(timeout=1)
                    self.fail("allocator did not pause before insert")
                try:
                    with connection.cursor() as cursor:
                        cursor.execute("SET lock_timeout = '250ms'")
                    with transaction.atomic():
                        Team.objects.select_for_update().get(id=self.team.id)
                finally:
                    with connection.cursor() as cursor:
                        cursor.execute("RESET lock_timeout")
                    resume.set()
                future.result(timeout=5)
        self.assertTrue(Ticket.objects.filter(team=self.team, widget_session_id="session-team-lock").exists())


@patch.object(transaction, "on_commit", side_effect=immediate_on_commit)
class TestTicketPersonData(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="test-session-123",
            distinct_id="user-123",
            status=Status.NEW,
        )

    def test_retrieve_ticket_includes_person_data(self, mock_on_commit):
        person = create_person(
            team=self.team,
            distinct_ids=["user-123", "user@example.com", "another-id"],
            properties={"email": "test@example.com", "name": "Test User"},
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")

        assert response.status_code == status.HTTP_200_OK
        person_data = response.json()["person"]
        assert person_data is not None
        assert person_data["id"] == str(person.uuid)
        assert person_data["properties"]["email"] == "test@example.com"
        assert set(person_data["distinct_ids"]) == {"user-123", "user@example.com", "another-id"}

    def test_retrieve_ticket_person_null_when_no_person(self, mock_on_commit):
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["person"] is None

    def test_list_tickets_includes_person_data(self, mock_on_commit):
        create_person(
            team=self.team,
            distinct_ids=["user-123", "user@example.com"],
            properties={"email": "test@example.com"},
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 1
        person_data = response.json()["results"][0]["person"]
        assert person_data is not None
        assert person_data["properties"]["email"] == "test@example.com"
        assert set(person_data["distinct_ids"]) == {"user-123", "user@example.com"}

    def test_list_tickets_person_null_when_no_person(self, mock_on_commit):
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 1
        assert response.json()["results"][0]["person"] is None

    def test_person_data_scoped_to_team(self, mock_on_commit):
        other_team = self.organization.teams.create(name="Other Team")
        create_person(
            team=other_team,
            distinct_ids=["user-123"],
            properties={"email": "other@example.com"},
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["person"] is None


@patch.object(transaction, "on_commit", side_effect=immediate_on_commit)
class TestTicketEmailFallbackPersonLookup(ClickhouseTestMixin, APIBaseTest):
    """Tests the email-property fallback in _attach_persons_to_tickets.

    When an email-channel ticket's distinct_id doesn't match any person,
    the fallback queries ClickHouse for persons whose properties.email
    matches the ticket's email_from field.
    """

    def _create_email_ticket(self, email_from, distinct_id=None, anonymous_traits=None, identity_verified=False):
        return Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.EMAIL,
            distinct_id=distinct_id or email_from,
            email_from=email_from,
            status=Status.NEW,
            anonymous_traits=anonymous_traits or {},
            identity_verified=identity_verified,
        )

    @parameterized.expand(
        [
            ("direct_email", {}, False, True),
            ("unverified_relayed_email", {"email_relayed": True}, False, False),
            ("verified_relayed_email", {"email_relayed": True}, True, True),
        ]
    )
    def test_email_fallback_matches_person_by_email_property(
        self, mock_on_commit, _name, anonymous_traits, identity_verified, expect_person
    ):
        _create_person(
            team=self.team,
            distinct_ids=["some-other-id"],
            properties={"email": "alice@example.com"},
            immediate=True,
        )
        self._create_email_ticket(
            email_from="alice@example.com",
            distinct_id="alice@example.com",
            anonymous_traits=anonymous_traits,
            identity_verified=identity_verified,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/")

        assert response.status_code == status.HTTP_200_OK
        person_data = response.json()["results"][0]["person"]
        if expect_person:
            assert person_data is not None
            assert person_data["properties"]["email"] == "alice@example.com"
        else:
            assert person_data is None

    def test_email_fallback_not_triggered_when_distinct_id_matches(self, mock_on_commit):
        person = _create_person(
            team=self.team,
            distinct_ids=["alice@example.com"],
            properties={"email": "alice@example.com"},
            immediate=True,
        )
        self._create_email_ticket(email_from="alice@example.com", distinct_id="alice@example.com")

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/")

        assert response.status_code == status.HTTP_200_OK
        person_data = response.json()["results"][0]["person"]
        assert person_data is not None
        assert person_data["id"] == str(person.uuid)

    def test_email_fallback_no_match_returns_null_person(self, mock_on_commit):
        self._create_email_ticket(email_from="nobody@example.com", distinct_id="nobody@example.com")

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["results"][0]["person"] is None

    def test_email_fallback_batch_multiple_tickets(self, mock_on_commit):
        _create_person(
            team=self.team,
            distinct_ids=["uid-a"],
            properties={"email": "a@example.com"},
            immediate=True,
        )
        _create_person(
            team=self.team,
            distinct_ids=["uid-b"],
            properties={"email": "b@example.com"},
            immediate=True,
        )
        self._create_email_ticket(email_from="a@example.com", distinct_id="a@example.com")
        self._create_email_ticket(email_from="b@example.com", distinct_id="b@example.com")
        self._create_email_ticket(email_from="c@example.com", distinct_id="c@example.com")

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/")

        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        person_emails = {
            r["email_from"]: r["person"]["properties"]["email"] for r in results if r["person"] is not None
        }
        assert person_emails == {
            "a@example.com": "a@example.com",
            "b@example.com": "b@example.com",
        }
        no_person = [r for r in results if r["person"] is None]
        assert len(no_person) == 1
        assert no_person[0]["email_from"] == "c@example.com"

    def test_email_fallback_scoped_to_team(self, mock_on_commit):
        other_team = self.organization.teams.create(name="Other Team")
        _create_person(
            team=other_team,
            distinct_ids=["uid-other"],
            properties={"email": "scoped@example.com"},
            immediate=True,
        )
        self._create_email_ticket(email_from="scoped@example.com", distinct_id="scoped@example.com")

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["results"][0]["person"] is None

    def test_email_fallback_skipped_for_non_email_channels(self, mock_on_commit):
        _create_person(
            team=self.team,
            distinct_ids=["uid-widget"],
            properties={"email": "widget@example.com"},
            immediate=True,
        )
        Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            distinct_id="unmatched-did",
            status=Status.NEW,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["results"][0]["person"] is None

    def test_lookup_prefers_identified_person_when_email_is_shared(self, mock_on_commit):
        # The stub is inserted first so that, without deterministic ordering, an
        # unordered read would return it first and win the first-match pick. Its only
        # distinct_id is the email address itself, which resolves no membership or
        # analytics groups downstream — the identified person must win.
        _create_person(
            team=self.team,
            distinct_ids=["shared@example.com"],
            properties={"email": "shared@example.com"},
            immediate=True,
        )
        identified = _create_person(
            team=self.team,
            distinct_ids=["real-app-distinct-id"],
            properties={"email": "shared@example.com"},
            is_identified=True,
            immediate=True,
        )

        person = _get_persons_by_email(self.team, ["shared@example.com"]).get("shared@example.com")

        assert person is not None
        assert str(person.uuid) == str(identified.uuid)

    @snapshot_clickhouse_queries
    def test_email_fallback_uses_bloom_filter_lower_skip_index(self, mock_on_commit):
        _create_person(
            team=self.team,
            distinct_ids=["idx-test-id"],
            properties={"email": "indexed@example.com"},
            immediate=True,
        )

        with materialized("person", "email", create_bloom_filter_lower_index=True) as mat_col:
            index_name = get_bloom_filter_lower_index_name(mat_col.name)
            modifiers = HogQLQueryModifiers(materializationMode=MaterializationMode.AUTO)

            assert "indexed@example.com" in _get_persons_by_email(
                self.team, ["indexed@example.com"], modifiers=modifiers
            )

            # EXPLAIN the person-filter subquery of the exact query that ran, not a hand-written approximation
            result = execute_hogql_query(
                PERSON_EMAIL_LOOKUP_QUERY,
                placeholders={"emails": ast.Constant(value=["indexed@example.com"])},
                team=self.team,
                modifiers=modifiers,
            )
            assert result.clickhouse
            subquery = get_inner_person_subquery_clickhouse_sql(result.clickhouse)
            index_info = get_index_from_explain(subquery, index_name)
            assert index_info is not None, f"Expected skip index {index_name} to be used:\n{subquery}"


@patch.object(transaction, "on_commit", side_effect=immediate_on_commit)
class TestTicketEmailFilter(APIBaseTest):
    """Tests the `emails` query param used by the previous-tickets panel to match related tickets."""

    def _create_ticket(self, distinct_id, email_from=None):
        return Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.EMAIL,
            distinct_id=distinct_id,
            email_from=email_from,
            status=Status.NEW,
        )

    def _numbers(self, response):
        return {r["ticket_number"] for r in response.json()["results"]}

    def test_filter_by_email_matches_email_from_case_insensitively(self, mock_on_commit):
        match = self._create_ticket(distinct_id="did-1", email_from="Alice@Example.com")
        self._create_ticket(distinct_id="did-2", email_from="bob@example.com")

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?emails=alice@example.com")

        assert response.status_code == status.HTTP_200_OK
        assert self._numbers(response) == {match.ticket_number}

    def test_filter_by_distinct_ids_or_emails_returns_union(self, mock_on_commit):
        by_did = self._create_ticket(distinct_id="did-1", email_from="unrelated@example.com")
        by_email = self._create_ticket(distinct_id="did-2", email_from="alice@example.com")
        self._create_ticket(distinct_id="did-3", email_from="bob@example.com")

        response = self.client.get(
            f"/api/projects/{self.team.id}/conversations/tickets/?distinct_ids=did-1&emails=alice@example.com"
        )

        assert response.status_code == status.HTTP_200_OK
        assert self._numbers(response) == {by_did.ticket_number, by_email.ticket_number}

    def test_filter_by_email_no_match_returns_empty(self, mock_on_commit):
        self._create_ticket(distinct_id="did-1", email_from="alice@example.com")

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/?emails=nobody@example.com")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 0


@patch.object(transaction, "on_commit", side_effect=immediate_on_commit)
class TestComposeTicketAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.team.conversations_enabled = True
        self.team.conversations_settings = {"email_enabled": True}
        self.team.save()
        self.email_config = EmailChannel.objects.create(
            team=self.team,
            from_email="support@example.com",
            from_name="Support",
            domain="example.com",
            domain_verified=True,
            inbound_token="test-token-compose",
        )
        # fakeredis keeps one FakeServer per process, so dedupe reservations would otherwise leak
        # between tests.
        get_client().flushall()

    def _compose(self, data):
        return self.client.post(
            f"/api/projects/{self.team.id}/conversations/tickets/compose/",
            data,
            format="json",
        )

    @parameterized.expand(
        [
            (
                "matching_email",
                ["user-abc"],
                {"email": "customer@test.com"},
                "customer@test.com",
                "user-abc",
                status.HTTP_201_CREATED,
                None,
            ),
            (
                "mismatched_email_rejected",
                ["user-abc"],
                {"email": "real@test.com"},
                "fake@other.com",
                "user-abc",
                status.HTTP_400_BAD_REQUEST,
                "does not match",
            ),
            (
                "person_has_no_email_allows_any",
                ["user-no-email"],
                {"name": "No Email User"},
                "anything@test.com",
                "user-no-email",
                status.HTTP_201_CREATED,
                None,
            ),
            (
                "person_not_found_allows_any",
                None,
                None,
                "someone@test.com",
                "nonexistent-user",
                status.HTTP_201_CREATED,
                None,
            ),
            (
                "no_distinct_id_no_validation",
                ["someone@test.com"],
                {"email": "someone@test.com"},
                "someone@test.com",
                None,
                status.HTTP_201_CREATED,
                None,
            ),
            (
                "case_insensitive_email_match",
                ["user-case"],
                {"email": "Customer@Test.COM"},
                "customer@test.com",
                "user-case",
                status.HTTP_201_CREATED,
                None,
            ),
        ]
    )
    def test_compose_email_validation(
        self,
        mock_on_commit,
        _name,
        distinct_ids,
        person_props,
        recipient_email,
        recipient_distinct_id,
        expected_status,
        expected_detail,
    ):
        if distinct_ids is not None:
            _create_person(
                team=self.team,
                distinct_ids=distinct_ids,
                properties=person_props or {},
                immediate=True,
            )

        data = {
            "recipient_email": recipient_email,
            "email_config_id": str(self.email_config.id),
            "message": "Hello!",
        }
        if recipient_distinct_id:
            data["recipient_distinct_id"] = recipient_distinct_id

        response = self._compose(data)

        assert response.status_code == expected_status
        if expected_detail:
            assert expected_detail in response.json()["detail"]

    def test_compose_rejects_customer_communication_channel(self, mock_on_commit) -> None:
        customer_channel = EmailChannel.objects.create(
            team=self.team,
            kind=EmailChannelKind.CUSTOMER_COMMUNICATION,
            owner=self.user,
            from_email="csm@example.com",
            from_name="Customer success",
            domain="example.com",
            domain_verified=True,
            inbound_token="customer-channel-compose",
        )

        response = self._compose(
            {
                "recipient_email": "someone@test.com",
                "email_config_id": str(customer_channel.id),
                "message": "Hello!",
            }
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not Ticket.objects.filter(team=self.team).exists()

    @parameterized.expand([("with_default_channel", True), ("without_default_channel", False)])
    def test_compose_without_channel_id_uses_the_default_support_channel(
        self, mock_on_commit, _name, has_default
    ) -> None:
        self.email_config.is_default = has_default
        self.email_config.save()

        response = self._compose({"recipient_email": "someone@test.com", "message": "Hello!"})

        if has_default:
            assert response.status_code == status.HTTP_201_CREATED
            assert Ticket.objects.get(team=self.team).email_config_id == self.email_config.id
        else:
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert not Ticket.objects.filter(team=self.team).exists()

    def test_composed_ticket_is_not_born_verified(self, mock_on_commit):
        # The team typed the recipient address; the recipient never proved they control it,
        # so an outbound ticket must start with unknown identity (None) — never verified.
        response = self._compose(
            {
                "recipient_email": "someone@test.com",
                "email_config_id": str(self.email_config.id),
                "message": "Hello!",
            }
        )
        assert response.status_code == status.HTTP_201_CREATED
        ticket = Ticket.objects.get(team=self.team)
        assert ticket.identity_verified is None

    def test_composed_ticket_stores_recipient_email_in_traits(self, mock_on_commit):
        response = self._compose(
            {
                "recipient_email": "someone@test.com",
                "email_config_id": str(self.email_config.id),
                "message": "Hello!",
            }
        )
        assert response.status_code == status.HTTP_201_CREATED
        ticket = Ticket.objects.get(team=self.team)
        assert ticket.anonymous_traits == {"email": "someone@test.com"}

        search = self.client.get(
            f"/api/projects/{self.team.id}/conversations/tickets/?search=someone@test.com",
        )
        assert search.status_code == status.HTTP_200_OK
        assert [t["id"] for t in search.json()["results"]] == [str(ticket.id)]

    def test_compose_identical_request_is_idempotent(self, mock_on_commit):
        # A caller that retries a slow compose (e.g. a workflow webhook whose fetch timed out) must
        # get the same ticket back, not a second one — and the customer must not be emailed twice.
        payload = {
            "recipient_email": "pitch@test.com",
            "email_config_id": str(self.email_config.id),
            "email_subject": "Thanks for your pitch",
            "message": "Great idea, we logged it.",
        }

        first = self._compose(payload)
        second = self._compose(payload)

        assert first.status_code == status.HTTP_201_CREATED
        assert second.status_code == status.HTTP_200_OK
        assert first.json() == second.json()
        assert Ticket.objects.filter(team=self.team).count() == 1
        assert Comment.objects.filter(scope="conversations_ticket", item_id=first.json()["id"]).count() == 1

    def test_compose_recovers_the_existing_ticket_when_the_reservation_is_lost(self, mock_on_commit):
        # The Redis reservation can vanish (eviction, restart) after a ticket commits. A retry then
        # reserves cleanly and must recover the existing ticket from the database — via
        # find_persisted_match — instead of opening a second one and re-emailing the customer.
        payload = {
            "recipient_email": "pitch@test.com",
            "email_config_id": str(self.email_config.id),
            "email_subject": "Thanks for your pitch",
            "message": "Great idea, we logged it.",
        }

        first = self._compose(payload)
        assert first.status_code == status.HTTP_201_CREATED
        get_client().flushall()

        second = self._compose(payload)

        assert second.status_code == status.HTTP_200_OK
        assert second.json() == first.json()
        assert Ticket.objects.filter(team=self.team).count() == 1

    def test_compose_distinct_messages_are_not_deduplicated(self, mock_on_commit):
        base = {
            "recipient_email": "pitch@test.com",
            "email_config_id": str(self.email_config.id),
        }

        first = self._compose({**base, "message": "First idea"})
        second = self._compose({**base, "message": "Second, different idea"})

        assert first.status_code == status.HTTP_201_CREATED
        assert second.status_code == status.HTTP_201_CREATED
        assert first.json()["id"] != second.json()["id"]
        assert Ticket.objects.filter(team=self.team).count() == 2

    def test_compose_same_message_to_different_persons_is_not_deduplicated(self, mock_on_commit):
        # Two people can share one email address (person merging leaves this common). A compose to
        # each — same subject and body, different recipient_distinct_id — is two distinct tickets,
        # each linked to its own person. The fingerprint must not collapse them onto one.
        _create_person(
            team=self.team,
            distinct_ids=["person-a"],
            properties={"email": "shared@test.com"},
            immediate=True,
        )
        _create_person(
            team=self.team,
            distinct_ids=["person-b"],
            properties={"email": "shared@test.com"},
            immediate=True,
        )
        base = {
            "recipient_email": "shared@test.com",
            "email_config_id": str(self.email_config.id),
            "message": "Same body",
        }

        first = self._compose({**base, "recipient_distinct_id": "person-a"})
        second = self._compose({**base, "recipient_distinct_id": "person-b"})

        assert first.status_code == status.HTTP_201_CREATED
        assert second.status_code == status.HTTP_201_CREATED
        assert first.json()["id"] != second.json()["id"]
        assert Ticket.objects.filter(team=self.team).count() == 2
        assert Ticket.objects.get(pk=first.json()["id"]).distinct_id == "person-a"
        assert Ticket.objects.get(pk=second.json()["id"]).distinct_id == "person-b"

    def test_compose_same_content_from_different_agents_is_not_deduplicated(self, mock_on_commit):
        # Two support agents can each reach out to the same recipient with the same subject and body
        # within the dedupe window. Those are two distinct tickets, each authored by its own agent,
        # so the fingerprint must not collapse them onto one.
        other_user = User.objects.create_and_join(self.organization, "other-agent@posthog.com", None)
        payload = {
            "recipient_email": "pitch@test.com",
            "email_config_id": str(self.email_config.id),
            "message": "Same body",
        }

        first = self._compose(payload)
        self.client.force_login(other_user)
        second = self._compose(payload)

        assert first.status_code == status.HTTP_201_CREATED
        assert second.status_code == status.HTTP_201_CREATED
        assert first.json()["id"] != second.json()["id"]
        assert Ticket.objects.filter(team=self.team).count() == 2

    def test_compose_same_content_with_different_tags_is_deduplicated(self, mock_on_commit):
        # Tags are not part of the dedupe identity, so the same content to the same recipient
        # replays the first ticket. A replay does not re-tag, so the first ticket's tags stand.
        base = {
            "recipient_email": "pitch@test.com",
            "email_config_id": str(self.email_config.id),
            "message": "Great idea, we logged it.",
        }

        first = self._compose({**base, "tags": ["roadmap_pitch"]})
        second = self._compose({**base, "tags": ["bug_report"]})

        assert first.status_code == status.HTTP_201_CREATED
        assert second.status_code == status.HTTP_200_OK
        assert first.json()["id"] == second.json()["id"]
        assert Ticket.objects.filter(team=self.team).count() == 1

        detail = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{first.json()['id']}/")
        assert detail.json()["tags"] == ["roadmap_pitch"]

    def test_compose_replays_after_the_ticket_gains_a_system_tag(self, mock_on_commit):
        # The system tags a composed ticket after it is created (plan tier at creation, then
        # triage). A retry must still replay the original ticket, not open a duplicate.
        payload = {
            "recipient_email": "pitch@test.com",
            "email_config_id": str(self.email_config.id),
            "message": "Great idea, we logged it.",
            "tags": ["roadmap_pitch"],
        }

        first = self._compose(payload)
        assert first.status_code == status.HTTP_201_CREATED

        ticket = Ticket.objects.get(pk=first.json()["id"])
        plan_tag, _ = Tag.objects.get_or_create(name="plan_free", team_id=self.team.id)
        ticket.tagged_items.create(tag=plan_tag)

        second = self._compose(payload)

        assert second.status_code == status.HTTP_200_OK
        assert second.json()["id"] == first.json()["id"]
        assert Ticket.objects.filter(team=self.team).count() == 1

    def test_compose_recovers_the_existing_ticket_past_newer_unrelated_tickets(self, mock_on_commit):
        # A burst of newer, unrelated tickets to the same channel must not crowd out the real match.
        payload = {
            "recipient_email": "pitch@test.com",
            "email_config_id": str(self.email_config.id),
            "email_subject": "Thanks for your pitch",
            "message": "Great idea, we logged it.",
        }

        first = self._compose(payload)
        assert first.status_code == status.HTTP_201_CREATED
        get_client().flushall()

        # The burst exceeds the compose endpoint's rate limit; unrelated rows need no
        # ticket-number allocation or comment side effects.
        first_ticket_number = first.json()["ticket_number"]
        noise_tickets = Ticket.objects.bulk_create(
            [
                Ticket(
                    team=self.team,
                    ticket_number=first_ticket_number + i + 1,
                    channel_source=Channel.EMAIL,
                    distinct_id="pitch@test.com",
                    status=Status.OPEN,
                    widget_session_id=f"noise-session-{i}",
                    email_config=self.email_config,
                    email_from="pitch@test.com",
                    email_subject=f"Unrelated subject {i}",
                    anonymous_traits={"email": "pitch@test.com"},
                    identity_verified=None,
                )
                for i in range(20)
            ]
        )
        Comment.objects.bulk_create(
            [
                Comment(
                    team=self.team,
                    created_by=self.user,
                    scope="conversations_ticket",
                    item_id=str(noise_ticket.id),
                    content="Unrelated content",
                    item_context={"author_type": "human", "is_private": False},
                )
                for noise_ticket in noise_tickets
            ]
        )
        get_client().flushall()

        second = self._compose(payload)

        assert second.status_code == status.HTTP_200_OK
        assert second.json() == first.json()
        assert Ticket.objects.filter(team=self.team).count() == 21

    def test_compose_conflicts_while_an_identical_request_is_in_flight(self, mock_on_commit):
        payload = {
            "recipient_email": "pitch@test.com",
            "email_config_id": str(self.email_config.id),
            "message": "Great idea, we logged it.",
        }
        fingerprint = ComposeFingerprint.build(
            team_id=self.team.id,
            email_config_id=str(self.email_config.id),
            recipient_email="pitch@test.com",
            email_subject="",
            message="Great idea, we logged it.",
            rich_content=None,
            distinct_id="pitch@test.com",
            creator_id=self.user.id,
        )
        assert fingerprint is not None
        # Another request holds the reservation and hasn't finished creating yet.
        held = reply_dedupe.reserve(fingerprint)
        assert held.state is reply_dedupe.ReservationState.ACQUIRED

        response = self._compose(payload)

        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.json()["error_type"] == reply_dedupe.COMPOSE_IN_PROGRESS_ERROR_TYPE
        assert not Ticket.objects.filter(team=self.team).exists()

    def test_compose_applies_tags_to_the_new_ticket(self, mock_on_commit):
        # Tags let support filter composed tickets by source (e.g. roadmap pitches). If compose
        # drops the field, the ticket lands untagged and that filtering breaks.
        response = self._compose(
            {
                "recipient_email": "pitch@test.com",
                "email_config_id": str(self.email_config.id),
                "message": "Great idea, we logged it.",
                "tags": ["roadmap_pitch"],
            }
        )
        assert response.status_code == status.HTTP_201_CREATED

        detail = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{response.json()['id']}/")
        assert detail.status_code == status.HTTP_200_OK
        assert detail.json()["tags"] == ["roadmap_pitch"]


class TestTicketPersonalAPIKeyScopes(APIBaseTest):
    def _auth_with_scopes(self, scopes: list[str]) -> None:
        if "signal_scout_internal:write" in scopes:
            application = OAuthApplication.objects.create(
                name="Ticket scout test",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                algorithm="RS256",
                redirect_uris="https://example.com/callback",
                organization=self.organization,
                user=self.user,
            )
            key = "pha_ticket_scout_test"
            OAuthAccessToken.objects.create(
                user=self.user,
                application=application,
                token=key,
                scope=" ".join(scopes),
                expires=timezone.now() + timedelta(hours=1),
                scoped_teams=[self.team.id],
            )
        else:
            key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")

    def setUp(self):
        super().setUp()
        self.team.conversations_enabled = True
        self.team.save()
        self.ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="test-session",
            distinct_id="user-1",
            status=Status.NEW,
        )

    @parameterized.expand(
        [
            ("list_with_read", "list", "get", None, ["ticket:read"], status.HTTP_200_OK),
            ("list_with_write", "list", "get", None, ["ticket:write"], status.HTTP_200_OK),
            ("retrieve_with_read", "retrieve", "get", True, ["ticket:read"], status.HTTP_200_OK),
            ("retrieve_with_write", "retrieve", "get", True, ["ticket:write"], status.HTTP_200_OK),
            ("unread_count_with_read", "unread_count", "get", None, ["ticket:read"], status.HTTP_200_OK),
            ("unread_count_with_write", "unread_count", "get", None, ["ticket:write"], status.HTTP_200_OK),
            ("list_wrong_scope", "list", "get", None, ["insight:read"], status.HTTP_403_FORBIDDEN),
            ("retrieve_wrong_scope", "retrieve", "get", True, ["insight:read"], status.HTTP_403_FORBIDDEN),
            ("unread_count_wrong_scope", "unread_count", "get", None, ["insight:read"], status.HTTP_403_FORBIDDEN),
            ("tags_with_read", "tags", "get", None, ["ticket:read"], status.HTTP_200_OK),
            ("tags_with_write", "tags", "get", None, ["ticket:write"], status.HTTP_200_OK),
            ("tags_wrong_scope", "tags", "get", None, ["insight:read"], status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_read_actions(self, _name, action, method, use_detail, scopes, expected_status):
        self._auth_with_scopes(scopes)

        base = f"/api/projects/{self.team.id}/conversations/tickets/"
        if use_detail:
            url = f"{base}{self.ticket.id}/"
        elif action in ("list",):
            url = base
        else:
            url = f"{base}{action}/"

        response = getattr(self.client, method)(url)
        assert response.status_code == expected_status, f"{_name}: {response.status_code} != {expected_status}"

    @parameterized.expand(
        [
            ("compose_with_write", "compose", ["ticket:write"], status.HTTP_400_BAD_REQUEST),
            ("scout_compose", "compose", ["ticket:write", "signal_scout_internal:write"], status.HTTP_403_FORBIDDEN),
            ("compose_with_read", "compose", ["ticket:read"], status.HTTP_403_FORBIDDEN),
            ("compose_wrong_scope", "compose", ["insight:write"], status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_write_actions(self, _name, action, scopes, expected_status):
        self._auth_with_scopes(scopes)
        url = f"/api/projects/{self.team.id}/conversations/tickets/{action}/"
        response = self.client.post(url, {}, format="json")
        assert response.status_code == expected_status, f"{_name}: {response.status_code} != {expected_status}"

    @parameterized.expand(
        [
            ("messages_with_read", "messages", "get", ["ticket:read"], status.HTTP_200_OK),
            ("messages_with_write", "messages", "get", ["ticket:write"], status.HTTP_200_OK),
            ("messages_wrong_scope", "messages", "get", ["insight:read"], status.HTTP_403_FORBIDDEN),
            (
                "full_email_with_read",
                "messages/00000000-0000-0000-0000-000000000000/full_email",
                "get",
                ["ticket:read"],
                status.HTTP_404_NOT_FOUND,
            ),
            (
                "full_email_wrong_scope",
                "messages/00000000-0000-0000-0000-000000000000/full_email",
                "get",
                ["insight:read"],
                status.HTTP_403_FORBIDDEN,
            ),
            ("reply_with_write", "reply", "post", ["ticket:write"], status.HTTP_201_CREATED),
            ("reply_with_read_only", "reply", "post", ["ticket:read"], status.HTTP_403_FORBIDDEN),
            ("reply_wrong_scope", "reply", "post", ["insight:write"], status.HTTP_403_FORBIDDEN),
            ("ai_rerun_with_read_only", "ai_rerun", "post", ["ticket:read"], status.HTTP_403_FORBIDDEN),
            (
                "scout_ai_rerun",
                "ai_rerun",
                "post",
                ["ticket:write", "signal_scout_internal:write"],
                status.HTTP_403_FORBIDDEN,
            ),
        ]
    )
    def test_messages_and_reply_scopes(self, _name, action, method, scopes, expected_status):
        self._auth_with_scopes(scopes)

        url = f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/{action}/"
        if method == "post":
            response = self.client.post(url, {"message": "test reply"}, format="json")
        else:
            response = getattr(self.client, method)(url)
        assert response.status_code == expected_status, f"{_name}: {response.status_code} != {expected_status}"

    @parameterized.expand(
        [
            ("note_with_write", "patch", ["ticket:write"], status.HTTP_200_OK),
            ("scout_edit_note", "patch", ["ticket:write", "signal_scout_internal:write"], status.HTTP_403_FORBIDDEN),
            ("scout_delete_note", "delete", ["ticket:write", "signal_scout_internal:write"], status.HTTP_403_FORBIDDEN),
            ("note_with_read_only", "patch", ["ticket:read"], status.HTTP_403_FORBIDDEN),
            ("note_wrong_scope", "patch", ["insight:write"], status.HTTP_403_FORBIDDEN),
            ("delete_note_with_write", "delete", ["ticket:write"], status.HTTP_204_NO_CONTENT),
            ("delete_note_with_read_only", "delete", ["ticket:read"], status.HTTP_403_FORBIDDEN),
            ("delete_note_wrong_scope", "delete", ["insight:write"], status.HTTP_403_FORBIDDEN),
            ("create_note_with_write", "post", ["ticket:write"], status.HTTP_201_CREATED),
            ("create_note_with_read_only", "post", ["ticket:read"], status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_note_scopes(self, _name, method, scopes, expected_status):
        note = Comment.objects.create(
            team=self.team,
            created_by=self.user,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="Original note",
            item_context={"author_type": "support", "is_private": True},
        )
        self._auth_with_scopes(scopes)
        url = f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/notes/{note.id}/"
        if method == "post":
            self.team.conversations_enabled = True
            self.team.save(update_fields=["conversations_enabled"])
            response = self.client.post(
                f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/notes/",
                {"message": "New note"},
                format="json",
            )
        elif method == "patch":
            response = self.client.patch(url, {"message": "Updated note"}, format="json")
        else:
            response = self.client.delete(url)
        assert response.status_code == expected_status, f"{_name}: {response.status_code} != {expected_status}"

    @parameterized.expand(
        [
            ("omitted", {}, status.HTTP_403_FORBIDDEN),
            ("public", {"is_private": False}, status.HTTP_403_FORBIDDEN),
            ("private", {"is_private": True}, status.HTTP_201_CREATED),
        ]
    )
    def test_scout_reply(self, _name: str, fields: dict[str, object], expected_status: int) -> None:
        self._auth_with_scopes(["ticket:write", "signal_scout_internal:write"])
        response = self.client.post(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/reply/",
            {"message": "Private investigation result", **fields},
            format="json",
        )
        assert response.status_code == expected_status
        messages = Comment.objects.filter(team=self.team, item_id=str(self.ticket.id))
        if expected_status == status.HTTP_201_CREATED:
            assert messages.get().item_context["is_private"] is True
        else:
            assert not messages.exists()

    @parameterized.expand(
        [
            ("identity", {"anonymous_traits": {"email": "other@example.com"}}, status.HTTP_403_FORBIDDEN),
            ("status", {"status": Status.RESOLVED}, status.HTTP_200_OK),
        ]
    )
    def test_scout_update(self, _name: str, fields: dict[str, object], expected_status: int) -> None:
        self._auth_with_scopes(["ticket:write", "signal_scout_internal:write"])
        original_traits = self.ticket.anonymous_traits
        response = self.client.patch(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/", fields, format="json"
        )
        assert response.status_code == expected_status
        self.ticket.refresh_from_db()
        assert self.ticket.anonymous_traits == original_traits
        if expected_status == status.HTTP_200_OK:
            assert self.ticket.status == Status.RESOLVED

    @parameterized.expand(
        [
            ("create", "post", "conversations_ticket", ""),
            ("update", "patch", "conversations_ticket", "{id}/"),
            ("send_to_slack", "post", "Ticket", "{id}/send_to_slack/"),
        ]
    )
    @patch("posthog.api.comments.CommentViewSet._slack_mirror_flag_enabled", return_value=True)
    def test_scout_cannot_write_generic_ticket_comments(
        self, _name: str, method: str, scope: str, path: str, _flag: object
    ) -> None:
        note = Comment.objects.create(
            team=self.team,
            created_by=self.user,
            scope=scope,
            item_id=str(self.ticket.id),
            content="Original note",
            item_context={"author_type": "support", "is_private": True},
        )
        self._auth_with_scopes(["ticket:write", "signal_scout_internal:write"])
        response = getattr(self.client, method)(
            f"/api/projects/{self.team.id}/comments/{path.format(id=note.id)}",
            {
                "scope": scope,
                "item_id": str(self.ticket.id),
                "content": "Changed note",
                "item_context": {"author_type": "customer"},
            },
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        note.refresh_from_db()
        assert note.content == "Original note"
        assert Comment.objects.filter(team=self.team, item_id=str(self.ticket.id)).count() == 1


@patch.object(transaction, "on_commit", side_effect=immediate_on_commit)
class TestTicketMessagesAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.EMAIL,
            widget_session_id="test-session",
            distinct_id="user-1",
            status=Status.OPEN,
            anonymous_traits={"name": "Alice", "email": "alice@example.com"},
        )
        self.url = f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/messages/"

    def test_messages_returns_thread_in_order(self, mock_on_commit):
        base = timezone.now()
        # Stamp explicit, strictly-increasing created_at so ordering can't tie on fast DBs.
        for offset, (content, author_type, is_private, author) in enumerate(
            [
                ("Hello from customer", "customer", False, None),
                ("Hi there!", "support", False, self.user),
                ("Internal note", "support", True, self.user),
            ]
        ):
            comment = Comment.objects.create(
                team=self.team,
                created_by=author,
                scope="conversations_ticket",
                item_id=str(self.ticket.id),
                content=content,
                item_context={"author_type": author_type, "is_private": is_private},
            )
            Comment.objects.filter(id=comment.id).update(created_at=base + timedelta(seconds=offset))

        response = self.client.get(self.url)
        assert response.status_code == status.HTTP_200_OK
        body = response.json()["results"]
        assert len(body) == 3
        assert body[0]["content"] == "Hello from customer"
        assert body[0]["author_type"] == "customer"
        assert body[0]["author_name"] == "Alice"
        assert body[0]["is_private"] is False
        assert body[0]["message_type"] == "customer_message"
        assert body[1]["content"] == "Hi there!"
        assert body[1]["author_type"] == "support"
        assert body[1]["is_private"] is False
        assert body[1]["message_type"] == "sent_reply"
        assert body[2]["content"] == "Internal note"
        assert body[2]["is_private"] is True
        assert body[2]["message_type"] == "internal_note"

    def test_messages_includes_private_notes(self, mock_on_commit):
        Comment.objects.create(
            team=self.team,
            created_by=self.user,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="Secret internal note",
            item_context={"author_type": "support", "is_private": True},
        )

        response = self.client.get(self.url)
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert len(results) == 1
        assert results[0]["is_private"] is True
        assert results[0]["content"] == "Secret internal note"

    def test_messages_excludes_deleted(self, mock_on_commit):
        Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="Visible",
            item_context={"author_type": "customer"},
        )
        Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="Deleted",
            item_context={"author_type": "customer"},
            deleted=True,
        )

        response = self.client.get(self.url)
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert len(results) == 1
        assert results[0]["content"] == "Visible"

    def test_messages_correct_response_shape(self, mock_on_commit):
        Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="test",
            item_context={"author_type": "customer"},
        )

        response = self.client.get(self.url)
        assert response.status_code == status.HTTP_200_OK
        msg = response.json()["results"][0]
        assert set(msg.keys()) == {
            "id",
            "message_type",
            "content",
            "rich_content",
            "author_type",
            "author_name",
            "author_email",
            "is_private",
            "has_full_email_content",
            "created_at",
            "version",
        }

    def test_messages_lookup_by_ticket_number(self, mock_on_commit):
        Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="msg",
            item_context={"author_type": "customer"},
        )

        url = f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.ticket_number}/messages/"
        response = self.client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()["results"]) == 1

    def test_messages_support_author_uses_full_name(self, mock_on_commit):
        self.user.first_name = "Jane"
        self.user.last_name = "Doe"
        self.user.save()
        Comment.objects.create(
            team=self.team,
            created_by=self.user,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="On it",
            item_context={"author_type": "support", "is_private": False},
        )

        response = self.client.get(self.url)
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["results"][0]["author_name"] == "Jane Doe"

    def test_messages_author_email_only_for_posthog_users(self, mock_on_commit):
        base = timezone.now()
        for offset, (content, author_type, author) in enumerate(
            [
                ("Hello from customer", "customer", None),
                ("Hi there!", "support", self.user),
                ("Summary", "AI", None),
            ]
        ):
            comment = Comment.objects.create(
                team=self.team,
                created_by=author,
                scope="conversations_ticket",
                item_id=str(self.ticket.id),
                content=content,
                item_context={"author_type": author_type, "is_private": False},
            )
            Comment.objects.filter(id=comment.id).update(created_at=base + timedelta(seconds=offset))

        response = self.client.get(self.url)
        assert response.status_code == status.HTTP_200_OK
        body = response.json()["results"]
        assert body[0]["author_email"] is None
        assert body[1]["author_email"] == self.user.email
        assert body[2]["author_email"] is None

    @parameterized.expand(
        [
            ("customer_with_name", {"name": "Bob", "email": "bob@example.com"}, "customer", {}, "Bob"),
            ("customer_email_fallback", {"email": "bob@example.com"}, "customer", {}, "bob@example.com"),
            ("customer_default", {}, "customer", {}, "Customer"),
            ("ai_author", {}, "AI", {}, "PostHog Assistant"),
            ("support_without_user", {}, "support", {}, "Support"),
            # Per-comment author overrides the ticket requester (thread replies from other participants)
            (
                "teams_thread_reply_author",
                {"name": "Mark"},
                "customer",
                {"teams_author_name": "Chris"},
                "Chris",
            ),
            (
                "slack_thread_reply_author",
                {"name": "Mark"},
                "customer",
                {"slack_author_name": "Chris"},
                "Chris",
            ),
            (
                "github_comment_author",
                {"name": "Mark"},
                "customer",
                {"from_github": True, "github_login": "chris"},
                "chris",
            ),
            (
                "zendesk_import_author",
                {"name": "Mark"},
                "customer",
                {"author_name": "Chris"},
                "Chris",
            ),
            (
                "context_author_on_support_comment",
                {},
                "support",
                {"teams_author_name": "Chris"},
                "Chris",
            ),
        ]
    )
    def test_messages_author_name_resolution(
        self, mock_on_commit, _name, traits, author_type, extra_context, expected_name
    ):
        self.ticket.anonymous_traits = traits
        self.ticket.save(update_fields=["anonymous_traits"])
        Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="msg",
            item_context={"author_type": author_type, **extra_context},
        )

        response = self.client.get(self.url)
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["results"][0]["author_name"] == expected_name

    @parameterized.expand(
        [
            ("real_true", True, True),
            ("string_false_is_not_private", "false", False),
            ("string_true_is_not_private", "true", False),
            ("missing", None, False),
        ]
    )
    def test_messages_is_private_only_exact_true(self, mock_on_commit, _name, stored_value, expected):
        item_context: dict = {"author_type": "support"}
        if stored_value is not None:
            item_context["is_private"] = stored_value
        Comment.objects.create(
            team=self.team,
            created_by=self.user,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="msg",
            item_context=item_context,
        )

        response = self.client.get(self.url)
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["results"][0]["is_private"] is expected

    def test_messages_cross_team_404(self, mock_on_commit):
        from posthog.models.team import Team

        other_team = Team.objects.create_with_data(
            organization=self.organization, initiating_user=self.user, name="Other"
        )
        other_ticket = Ticket.objects.create_with_number(
            team=other_team,
            channel_source=Channel.WIDGET,
            widget_session_id="other",
            distinct_id="other-user",
            status=Status.NEW,
        )

        url = f"/api/projects/{self.team.id}/conversations/tickets/{other_ticket.id}/messages/"
        response = self.client.get(url)
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_messages_empty_thread(self, mock_on_commit):
        response = self.client.get(self.url)
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["results"] == []
        assert body["count"] == 0

    @parameterized.expand(
        [
            ("different_ticket", True, False),
            ("deleted_message", False, True),
        ]
    )
    def test_full_email_only_returns_visible_ticket_messages(
        self, mock_on_commit, _name: str, use_different_ticket: bool, deleted: bool
    ) -> None:
        ticket = self.ticket
        if use_different_ticket:
            ticket = Ticket.objects.create_with_number(
                team=self.team,
                channel_source=Channel.EMAIL,
                widget_session_id="other-session",
                distinct_id="user-2",
                status=Status.OPEN,
            )
        comment = Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(ticket.id),
            content="Visible reply",
            item_context={"author_type": "customer", "has_full_email_content": True},
            deleted=deleted,
        )
        EmailMessageMapping.objects.create(
            message_id="<other-ticket@example.com>",
            team=self.team,
            ticket=ticket,
            comment=comment,
            full_body_plain="Full body",
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/messages/{comment.id}/full_email/"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_messages_pagination(self, mock_on_commit):
        base = timezone.now()
        # msg-2 and msg-3 tie on created_at, and msg-3 holds the lower id. The ids are
        # explicit so the row order in the table contradicts the expected order.
        rows = [
            ("msg-0", UUID("00000000-0000-7000-8000-000000000001"), 0),
            ("msg-1", UUID("00000000-0000-7000-8000-000000000002"), 1),
            ("msg-2", UUID("00000000-0000-7000-8000-000000000009"), 2),
            ("msg-3", UUID("00000000-0000-7000-8000-000000000003"), 2),
            ("msg-4", UUID("00000000-0000-7000-8000-000000000004"), 3),
        ]
        for content, comment_id, offset in rows:
            Comment.objects.create(
                id=comment_id,
                team=self.team,
                scope="conversations_ticket",
                item_id=str(self.ticket.id),
                content=content,
                item_context={"author_type": "customer"},
            )
            Comment.objects.filter(id=comment_id).update(created_at=base + timedelta(seconds=offset))

        response = self.client.get(self.url, {"limit": 2})
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["count"] == 5
        assert len(body["results"]) == 2
        assert body["results"][0]["content"] == "msg-0"
        assert body["next"] is not None

        response = self.client.get(self.url, {"limit": 2, "offset": 4})
        body = response.json()
        assert len(body["results"]) == 1
        assert body["results"][0]["content"] == "msg-4"

        # Walk every page. Tied rows must keep one stable position, so no message is
        # lost between pages and none appears twice.
        walked: list[str] = []
        for offset in range(0, len(rows), 2):
            page = self.client.get(self.url, {"limit": 2, "offset": offset}).json()
            walked.extend(message["id"] for message in page["results"])

        assert walked == [str(comment_id) for _, comment_id, _ in sorted(rows, key=lambda row: (row[2], row[1]))]


@patch.object(transaction, "on_commit", side_effect=immediate_on_commit)
class TestTicketReplyAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.team.conversations_enabled = True
        self.team.save()
        self.ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.EMAIL,
            widget_session_id="test-session",
            distinct_id="user-1",
            status=Status.OPEN,
        )
        self.url = f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/reply/"
        # Reply dedupe reservations live in fakeredis, which is a single process-wide store.
        get_client().flushall()

    @parameterized.expand(
        [
            ("public", False),
            ("private", True),
        ]
    )
    def test_reply_creates_comment(self, mock_on_commit, _name, is_private):
        response = self.client.post(self.url, {"message": "A reply", "is_private": is_private}, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        body = response.json()
        assert body["content"] == "A reply"
        assert body["author_type"] == "support"
        assert body["is_private"] is is_private
        assert body["author_name"] == (f"{self.user.first_name} {self.user.last_name}".strip() or self.user.email)

        comment = Comment.objects.get(id=body["id"])
        assert comment.created_by == self.user
        assert comment.scope == "conversations_ticket"
        assert comment.item_id == str(self.ticket.id)
        expected_context = {"author_type": "support", "is_private": is_private}
        if not is_private:
            # Public replies on an email ticket always get an outbox row; this team has no
            # email channel, so delivery fails immediately and stamps the comment.
            expected_context["email_delivery_status"] = "failed"
        assert comment.item_context == expected_context

    def test_reply_defaults_is_private_to_false(self, mock_on_commit):
        response = self.client.post(self.url, {"message": "Hi"}, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["is_private"] is False

    def test_reply_with_rich_content(self, mock_on_commit):
        rich = {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Hi"}]}]}
        response = self.client.post(self.url, {"message": "Hi", "rich_content": rich}, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["rich_content"] == rich

    @parameterized.expand(
        [
            ("own_team_upload", "personal_api_key", "own", status.HTTP_201_CREATED),
            ("other_team_upload", "personal_api_key", "other_team", status.HTTP_400_BAD_REQUEST),
            ("external_url", "personal_api_key", "https://attacker.example.com/pixel.png", status.HTTP_400_BAD_REQUEST),
            ("relative_path", "personal_api_key", "own_relative", status.HTTP_400_BAD_REQUEST),
            ("trailing_slash", "personal_api_key", "own_trailing_slash", status.HTTP_400_BAD_REQUEST),
            ("malformed_url", "personal_api_key", "https://[invalid/image.png", status.HTTP_400_BAD_REQUEST),
            ("in_app_external_url", "session", "https://example.com/pasted.png", status.HTTP_201_CREATED),
            # Before the rollout, API callers keep sending any image, as they could before.
            ("flag_off_external_url", "personal_api_key", "https://example.com/pasted.png", status.HTTP_201_CREATED),
        ]
    )
    def test_reply_rich_content_image_must_be_own_team_upload(
        self, mock_on_commit, _name, auth, source, expected_status
    ):
        flag_patch = patch(
            "posthog.api.uploaded_media.posthoganalytics.feature_enabled", return_value=not _name.startswith("flag_off")
        )
        flag_patch.start()
        self.addCleanup(flag_patch.stop)
        if auth == "personal_api_key":
            raw_key = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="ticket-write",
                user=self.user,
                secure_value=hash_key_value(raw_key),
                scopes=["ticket:write"],
            )
            self.client.logout()
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_key}")
        other_team = Team.objects.create(organization=self.organization, name="Other")
        own_media = UploadedMedia.objects.create(team=self.team, file_name="own.png", content_type="image/png")
        other_media = UploadedMedia.objects.create(team=other_team, file_name="other.png", content_type="image/png")
        src = {
            "own": own_media.get_absolute_url(),
            "other_team": other_media.get_absolute_url(),
            "own_relative": f"/uploaded_media/{own_media.id}",
            "own_trailing_slash": f"{own_media.get_absolute_url()}/",
        }.get(source, source)
        rich = {"type": "doc", "content": [{"type": "image", "attrs": {"src": src, "alt": "screenshot"}}]}

        response = self.client.post(self.url, {"message": "See image", "rich_content": rich}, format="json")

        assert response.status_code == expected_status, response.json()
        if expected_status == status.HTTP_400_BAD_REQUEST:
            assert response.json()["attr"] == "rich_content"
            assert not Comment.objects.filter(item_id=str(self.ticket.id)).exists()

    @parameterized.expand(
        [
            ("blank", {"message": "   "}),
            ("missing", {}),
            ("rich_content_too_large", {"message": "hi", "rich_content": {"x": "y" * 200_000}}),
        ]
    )
    def test_reply_invalid_payload_rejected(self, mock_on_commit, _name, payload):
        response = self.client.post(self.url, payload, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_reply_cross_team_404(self, mock_on_commit):
        from posthog.models.team import Team

        other_team = Team.objects.create_with_data(
            organization=self.organization, initiating_user=self.user, name="Other"
        )
        other_ticket = Ticket.objects.create_with_number(
            team=other_team,
            channel_source=Channel.WIDGET,
            widget_session_id="other",
            distinct_id="other-user",
            status=Status.NEW,
        )

        url = f"/api/projects/{self.team.id}/conversations/tickets/{other_ticket.id}/reply/"
        response = self.client.post(url, {"message": "hi"}, format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    @parameterized.expand(
        [
            ("public_reply_is_emailed", "reply", {"is_private": False}, True),
            ("private_note_is_not_emailed", "reply", {"is_private": True}, False),
            ("note_endpoint_ignores_is_private", "notes", {"is_private": False}, False),
        ]
    )
    @patch("products.conversations.backend.signals.send_email_reply")
    def test_reply_fans_out_to_customer_only_when_public(
        self, _name, path, extra, expect_delivery, mock_send_email_reply, mock_on_commit
    ):
        # The post_save signal only delivers over email when the ticket is an
        # email channel with email enabled and a sender address.
        self.ticket.email_from = "customer@example.com"
        self.ticket.save(update_fields=["email_from"])
        self.team.conversations_settings = {"email_enabled": True}
        self.team.save(update_fields=["conversations_settings"])

        url = f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/{path}/"
        response = self.client.post(url, {"message": "Reply body", **extra}, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["is_private"] is not expect_delivery

        if expect_delivery:
            mock_send_email_reply.delay.assert_called_once()
        else:
            mock_send_email_reply.delay.assert_not_called()

    @patch("products.conversations.backend.signals.send_email_reply")
    def test_reply_rejected_when_conversations_disabled(self, mock_send_email_reply, mock_on_commit):
        self.team.conversations_enabled = False
        self.team.save()

        response = self.client.post(self.url, {"message": "Hi"}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        # Guard runs before the comment is created, so no fan-out is triggered.
        assert not Comment.objects.filter(scope="conversations_ticket", item_id=str(self.ticket.id)).exists()
        mock_send_email_reply.delay.assert_not_called()

    def test_reply_rich_content_non_json_serializable_rejected(self, mock_on_commit):
        # A non-JSON-serializable value can't arrive over HTTP (the body is already
        # parsed JSON), so validate at the serializer level directly.
        serializer = TicketReplyRequestSerializer(data={"message": "hi", "rich_content": {"amount": Decimal("1.2")}})
        assert not serializer.is_valid()
        assert "rich_content" in serializer.errors

    @patch("products.conversations.backend.signals.send_email_reply")
    def test_retried_reply_returns_the_original_and_delivers_once(self, mock_send_email_reply, mock_on_commit):
        # API clients and gateways replay this POST within a second or two, and each delivery that
        # gets through is a message the customer actually receives twice.
        self.ticket.email_from = "customer@example.com"
        self.ticket.save(update_fields=["email_from"])
        self.team.conversations_settings = {"email_enabled": True}
        self.team.save(update_fields=["conversations_settings"])

        first = self.client.post(self.url, {"message": "On it now"}, format="json")
        second = self.client.post(self.url, {"message": "On it now"}, format="json")

        assert first.status_code == status.HTTP_201_CREATED
        assert second.status_code == status.HTTP_200_OK
        assert second.json() == first.json()
        assert Comment.objects.filter(scope="conversations_ticket", item_id=str(self.ticket.id)).count() == 1
        mock_send_email_reply.delay.assert_called_once()

    @patch("products.conversations.backend.signals.send_email_reply")
    def test_outbox_failure_rolls_back_comment_and_allows_retry(self, mock_send_email_reply, mock_on_commit):
        with patch(
            "products.conversations.backend.signals.EmailOutboxMessage.objects.get_or_create",
            side_effect=RuntimeError("outbox write failed"),
        ):
            response = self.client.post(self.url, {"message": "On it now"}, format="json")

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert not Comment.objects.filter(scope="conversations_ticket", item_id=str(self.ticket.id)).exists()
        assert not EmailOutboxMessage.objects.filter(ticket=self.ticket).exists()
        mock_send_email_reply.delay.assert_not_called()

        retry = self.client.post(self.url, {"message": "On it now"}, format="json")
        assert retry.status_code == status.HTTP_201_CREATED
        assert EmailOutboxMessage.objects.filter(ticket=self.ticket).count() == 1
        mock_send_email_reply.delay.assert_called_once()

    def test_reply_still_being_created_returns_a_conflict(self, mock_on_commit):
        fingerprint = ReplyFingerprint.build(
            team_id=self.team.id,
            created_by_id=self.user.id,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="On it now",
            rich_content=None,
            item_context={"author_type": "support", "is_private": False},
        )
        assert fingerprint is not None
        reserve(fingerprint)

        response = self.client.post(self.url, {"message": "On it now"}, format="json")

        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.json()["error_type"] == REPLY_IN_PROGRESS_ERROR_TYPE
        assert not Comment.objects.filter(scope="conversations_ticket", item_id=str(self.ticket.id)).exists()

    @parameterized.expand(
        [
            ("different_privacy", {"is_private": True}),
            ("different_body", {"message": "Something else"}),
        ]
    )
    def test_a_genuinely_different_reply_is_still_posted(self, mock_on_commit, _name, overrides):
        self.client.post(self.url, {"message": "On it now"}, format="json")

        response = self.client.post(self.url, {"message": "On it now", **overrides}, format="json")

        assert response.status_code == status.HTTP_201_CREATED
        assert Comment.objects.filter(scope="conversations_ticket", item_id=str(self.ticket.id)).count() == 2

    def test_reply_replays_a_message_first_sent_through_the_comments_endpoint(self, mock_on_commit):
        # The composer writes through /comments/ while API clients use /reply/. Both hash into one
        # keyspace, so a retry that arrives on the other path must not post a second message.
        created = self.client.post(
            f"/api/projects/{self.team.id}/comments",
            {
                "content": "On it now",
                "scope": "conversations_ticket",
                "item_id": str(self.ticket.id),
                "item_context": {"author_type": "support", "is_private": False},
            },
            format="json",
        )
        assert created.status_code == status.HTTP_201_CREATED

        replayed = self.client.post(self.url, {"message": "On it now"}, format="json")

        assert replayed.status_code == status.HTTP_200_OK
        assert replayed.json()["id"] == created.json()["id"]
        assert replayed.json()["author_type"] == "support"
        assert Comment.objects.filter(scope="conversations_ticket", item_id=str(self.ticket.id)).count() == 1


def _png_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (1, 1), color="red").save(buf, format="PNG")
    return buf.getvalue()


@patch("products.conversations.backend.services.attachments.save_content_to_object_storage")
class TestTicketAttachmentsAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.team.conversations_enabled = True
        self.team.save()
        self.ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.SLACK,
            widget_session_id="test-session",
            distinct_id="user-1",
            status=Status.OPEN,
        )
        self.url = f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/attachments/"

    def _upload(self, upload: SimpleUploadedFile, url: str | None = None):
        with self.settings(OBJECT_STORAGE_ENABLED=True):
            return self.client.post(url or self.url, {"file": upload}, format="multipart")

    @parameterized.expand(
        [
            ("pdf", "report.pdf", b"%PDF-1.4 test", "application/pdf", "application/pdf"),
            ("log", "server.log", b"line one\nline two", "text/plain", "text/plain"),
            ("png", "shot.png", None, "image/png", "image/png"),
        ]
    )
    def test_upload_stores_file(self, _mock_save, _name, file_name, content, declared_type, expected_type):
        upload = SimpleUploadedFile(file_name, content if content is not None else _png_bytes(), declared_type)

        response = self._upload(upload)

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        body = response.json()
        assert body["name"] == file_name
        assert body["content_type"] == expected_type
        media = UploadedMedia.objects.get(team=self.team, file_name=file_name)
        assert media.purpose == CONVERSATIONS_ATTACHMENT_MEDIA_PURPOSE
        assert media.content_type == expected_type
        assert body["id"] == str(media.id)
        assert body["url"] == media.get_absolute_url()

    def _widget_ticket(self, distinct_id: str = "user_123") -> Ticket:
        return Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id=str(uuid4()),
            distinct_id=distinct_id,
            status=Status.OPEN,
        )

    def _send_with_link(
        self, ticket: Ticket, url: str | None, *, via_ticket_api: bool = False, edit: str | None = None
    ):
        text = {"type": "text", "text": "report.csv"}
        if url is not None:
            text["marks"] = [{"type": "link", "attrs": {"href": url}}]  # type: ignore[assignment]
        message = f"Here it is [report.csv]({url})" if url is not None else "Here it is"
        rich_content = {
            "type": "doc",
            "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Here it is "}, text]}],
        }
        if edit is not None:
            return self.client.patch(
                f"/api/projects/{self.team.id}/comments/{edit}/",
                {"content": message, "rich_content": rich_content},
                format="json",
            )
        if via_ticket_api:
            return self.client.post(
                f"/api/projects/{self.team.id}/conversations/tickets/{ticket.id}/reply/",
                {"message": message, "rich_content": rich_content},
                format="json",
            )
        # The Support UI sends a reply through the comments API.
        return self.client.post(
            f"/api/projects/{self.team.id}/comments/",
            {
                "content": message,
                "rich_content": rich_content,
                "scope": "conversations_ticket",
                "item_id": str(ticket.id),
                "item_context": {"author_type": "support", "is_private": False},
            },
            format="json",
        )

    def test_widget_ticket_image_stays_a_public_file(self, _mock_save):
        ticket = self._widget_ticket()

        response = self._upload(
            SimpleUploadedFile("shot.png", _png_bytes(), "image/png"),
            url=f"/api/projects/{self.team.id}/conversations/tickets/{ticket.id}/attachments/",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        media = UploadedMedia.objects.get(team=self.team, file_name="shot.png")
        assert media.purpose == CONVERSATIONS_ATTACHMENT_MEDIA_PURPOSE
        assert response.json()["url"] == media.get_absolute_url()

    @parameterized.expand(
        [
            ("verified_viewer_comments_api", "verified", False),
            ("session_viewer_comments_api", "session", False),
            ("verified_viewer_ticket_api", "verified", True),
        ]
    )
    @patch(
        "products.conversations.backend.services.team_attachments.object_storage.get_presigned_url",
        return_value="https://storage.example.com/signed-download",
    )
    def test_widget_ticket_document_is_private(self, _name, viewer_kind, via_ticket_api, _mock_presign, _mock_save):
        viewer_verified = viewer_kind == "verified"
        secret = "test_secret_key_for_hmac"
        widget_token = "test_widget_token_team_attachments"
        self.team.conversations_settings = {"widget_public_token": widget_token}
        self.team.save()
        SigningSecret.objects.for_team(self.team.id).create(team=self.team, secret=secret)
        ticket = self._widget_ticket()
        Ticket.objects.filter(id=ticket.id).update(identity_verified=True)
        other_ticket = self._widget_ticket("user_456")
        tickets_url = f"/api/projects/{self.team.id}/conversations/tickets"

        upload = self._upload(
            SimpleUploadedFile("report.csv", b"a,b\n1,2\n", "text/csv"), url=f"{tickets_url}/{ticket.id}/attachments/"
        )
        assert upload.status_code == status.HTTP_201_CREATED, upload.json()
        media = UploadedMedia.objects.get(team=self.team, file_name="report.csv")
        url = upload.json()["url"]
        assert media.purpose == MEDIA_PURPOSE_CONVERSATIONS_UNSENT_PRIVATE_ATTACHMENT
        assert url.endswith(f"/conversations/tickets/{ticket.id}/attachments/{media.id}/")
        media.media_location = "private/report.csv"
        media.save()
        assert self.client.get(f"/uploaded_media/{media.id}").status_code == status.HTTP_404_NOT_FOUND
        # No message links the document yet, so the ticket does not serve it.
        assert self.client.get(url).status_code == status.HTTP_404_NOT_FOUND

        signed_id = "user_123" if viewer_verified else None
        viewer = (
            {"identity_distinct_id": signed_id, "identity_hash": compute_identity_hash(signed_id, secret)}
            if signed_id
            else {"widget_session_id": ticket.widget_session_id}
        )

        def widget_messages(*, clear_cache: bool = True) -> dict:
            if clear_cache:
                cache.clear()
            response = APIClient().get(
                f"/api/conversations/v1/widget/messages/{ticket.id}",
                # The widget polls with this limit, and only this limit is cached.
                {**viewer, "limit": "50"},
                headers={"x-conversations-token": widget_token},
            )
            assert response.status_code == status.HTTP_200_OK, response.json()
            # A response with a download URL is the only one that a browser or proxy must not keep.
            assert (response.get("Cache-Control") == "no-store") == ("signed-download" in response.text)
            return response.json()

        # Neither this ticket's link nor another team member's link gives another ticket the document.
        assert self._send_with_link(other_ticket, url).status_code == status.HTTP_201_CREATED
        other_url = f"{tickets_url}/{other_ticket.id}/attachments/{media.id}/"
        self.client.force_login(User.objects.create_and_join(self.organization, "second@posthog.com", "password"))
        assert self._send_with_link(other_ticket, other_url).status_code == status.HTTP_201_CREATED
        assert self.client.get(other_url).status_code == status.HTTP_404_NOT_FOUND
        # A link from a team member who did not upload the document serves it to nobody.
        assert self._send_with_link(ticket, url).status_code == status.HTTP_201_CREATED
        assert self.client.get(url).status_code == status.HTTP_404_NOT_FOUND
        assert "signed-download" not in json.dumps(widget_messages())
        self.client.force_login(self.user)

        sent = self._send_with_link(ticket, url, via_ticket_api=via_ticket_api)
        assert sent.status_code == status.HTTP_201_CREATED, sent.json()
        download = self.client.get(url)
        assert download.status_code == status.HTTP_302_FOUND
        assert download["Location"] == "https://storage.example.com/signed-download"

        messages = widget_messages()
        message = next(m for m in messages["messages"] if m["attachments"])
        widget_view = json.dumps(messages)
        assert str(media.id) not in widget_view
        assert "report.csv" in message["content"]
        assert [attachment["name"] for attachment in message["attachments"]] == ["report.csv"]
        assert ("signed-download" in widget_view) is viewer_verified
        assert message["attachments"][0].get("url") == (
            "https://storage.example.com/signed-download" if viewer_verified else None
        )

        # Removing the link from the message stops both downloads, also for a poll that the
        # response cache could answer.
        assert self._send_with_link(ticket, None, edit=sent.json()["id"]).status_code == status.HTTP_200_OK
        assert self.client.get(url).status_code == status.HTTP_404_NOT_FOUND
        assert "signed-download" not in json.dumps(widget_messages(clear_cache=False))

    @patch("products.conversations.backend.services.team_attachments.object_storage.delete")
    def test_sweep_deletes_only_old_documents_that_no_message_links(self, mock_delete, _mock_save):
        ticket = self._widget_ticket()
        old = timezone.now() - UNSENT_DOCUMENT_MAX_AGE - timedelta(hours=1)

        def document(name: str, *, created_at=None) -> UploadedMedia:
            media = UploadedMedia.objects.create(
                team=self.team,
                created_by=self.user,
                file_name=name,
                media_location=f"private/{name}",
                purpose=MEDIA_PURPOSE_CONVERSATIONS_UNSENT_PRIVATE_ATTACHMENT,
            )
            if created_at is not None:
                UploadedMedia.objects.filter(id=media.id).update(created_at=created_at)
            return media

        abandoned = document("abandoned.csv", created_at=old)
        pasted = document("pasted.csv", created_at=old)
        taken_down = document("taken_down.csv", created_at=old)
        UploadedMedia.objects.filter(id=taken_down.id).update(serving_disabled_at=timezone.now())
        sent = document("sent.csv", created_at=old)
        draft = document("draft.csv")
        # A message linked this document once, and an edit then removed the link.
        unlinked = document("unlinked.csv", created_at=old)
        UploadedMedia.objects.filter(id=unlinked.id).update(purpose=MEDIA_PURPOSE_CONVERSATIONS_PRIVATE_ATTACHMENT)
        # A link that someone other than the uploader wrote does not keep the document.
        Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(ticket.id),
            content="pasted",
            rich_content={"type": "doc", "content": [{"type": "text", "text": f"/attachments/{pasted.id}/"}]},
        )
        sent_url = f"/api/projects/{self.team.id}/conversations/tickets/{ticket.id}/attachments/{sent.id}/"
        assert self._send_with_link(ticket, sent_url).status_code == status.HTTP_201_CREATED

        assert sweep_unsent_team_documents() == 3
        # The next run checks the document that the first run marked as sent, and keeps it.
        assert sweep_unsent_team_documents() == 0

        assert not UploadedMedia.objects.filter(id__in=[abandoned.id, pasted.id, unlinked.id]).exists()
        assert UploadedMedia.objects.filter(id=taken_down.id).exists()
        assert UploadedMedia.objects.get(id=sent.id).purpose == MEDIA_PURPOSE_CONVERSATIONS_PRIVATE_ATTACHMENT
        assert UploadedMedia.objects.get(id=draft.id).purpose == MEDIA_PURPOSE_CONVERSATIONS_UNSENT_PRIVATE_ATTACHMENT

    def test_upload_rejects_disguised_image(self, _mock_save):
        response = self._upload(SimpleUploadedFile("shot.png", b"<script>alert(1)</script>", "image/png"))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "invalid_image"
        assert not UploadedMedia.objects.filter(team=self.team).exists()

    def test_upload_rejects_large_file(self, _mock_save):
        with patch("products.conversations.backend.api.tickets.CONVERSATIONS_MAX_IMAGE_BYTES", 4):
            response = self._upload(SimpleUploadedFile("report.pdf", b"%PDF-1.4", "application/pdf"))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "file_too_large"

    def test_upload_requires_support_enabled(self, _mock_save):
        self.team.conversations_enabled = False
        self.team.save()

        response = self._upload(SimpleUploadedFile("report.pdf", b"%PDF-1.4", "application/pdf"))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "support_disabled"
        assert not UploadedMedia.objects.filter(team=self.team).exists()

    def test_upload_requires_object_storage(self, _mock_save):
        with self.settings(OBJECT_STORAGE_ENABLED=False):
            response = self.client.post(
                self.url, {"file": SimpleUploadedFile("report.pdf", b"%PDF-1.4", "application/pdf")}, format="multipart"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "object_storage_required"

    def test_upload_requires_file(self, _mock_save):
        with self.settings(OBJECT_STORAGE_ENABLED=True):
            response = self.client.post(self.url, {}, format="multipart")

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_upload_cross_team_404(self, _mock_save):
        other_team = Team.objects.create(organization=self.organization, name="Other")
        other_ticket = Ticket.objects.create_with_number(
            team=other_team,
            channel_source=Channel.SLACK,
            widget_session_id="other-session",
            distinct_id="user-3",
            status=Status.OPEN,
        )

        response = self._upload(
            SimpleUploadedFile("report.pdf", b"%PDF-1.4", "application/pdf"),
            url=f"/api/projects/{self.team.id}/conversations/tickets/{other_ticket.id}/attachments/",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND


@patch.object(transaction, "on_commit", side_effect=immediate_on_commit)
class TestAiFeedbackAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="ai-feedback-session",
            distinct_id="user-123",
            status=Status.OPEN,
            ai_triage={
                "status": "done",
                "result": "persisted",
                "confidence": 0.92,
                "ai_trace_id": "trace-abc",
            },
        )
        self.url = f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/ai_feedback/"

    @patch("products.conversations.backend.api.tickets.posthoganalytics.capture_ai")
    def test_ai_feedback_captures_metric_on_rating(self, mock_capture, mock_on_commit):
        response = self.client.post(
            self.url,
            {"message_id": "msg-1", "rating": "good"},
            format="json",
        )
        assert response.status_code == status.HTTP_202_ACCEPTED
        mock_capture.assert_called_once()
        _, kwargs = mock_capture.call_args
        assert kwargs["event"] == "$ai_metric"
        assert kwargs["properties"]["$ai_metric_name"] == "reviewer_quality"
        assert kwargs["properties"]["$ai_metric_value"] == 1
        assert kwargs["properties"]["$ai_trace_id"] == "trace-abc"
        assert kwargs["properties"]["ticket_id"] == str(self.ticket.id)
        assert kwargs["properties"]["message_id"] == "msg-1"
        assert kwargs["properties"]["ai_triage_result"] == "persisted"
        assert kwargs["properties"]["confidence"] == 0.92

    @parameterized.expand(
        [
            ("bad_without_text", {"message_id": "msg-1", "rating": "bad"}, "$ai_metric", {"$ai_metric_value": 0}),
            (
                "bad_with_text",
                {"message_id": "msg-1", "rating": "bad", "feedback_text": "Wrong answer"},
                "$ai_feedback",
                {"$ai_feedback_text": "Wrong answer", "feedback_reasons": []},
            ),
            (
                "bad_with_reasons_only",
                {"message_id": "msg-1", "rating": "bad", "reasons": ["wrong_tone", "wrong_facts"]},
                "$ai_feedback",
                {"$ai_feedback_text": "", "feedback_reasons": ["wrong_facts", "wrong_tone"]},
            ),
            (
                "good_ignores_reasons",
                {"message_id": "msg-1", "rating": "good", "reasons": ["wrong_facts"]},
                "$ai_metric",
                {"$ai_metric_value": 1},
            ),
        ]
    )
    @patch("products.conversations.backend.api.tickets.posthoganalytics.capture_ai")
    def test_ai_feedback_metric_vs_details_are_mutually_exclusive(
        self, _name, payload, expected_event, expected_properties, mock_capture, mock_on_commit
    ):
        response = self.client.post(self.url, payload, format="json")
        assert response.status_code == status.HTTP_202_ACCEPTED
        mock_capture.assert_called_once()
        _, kwargs = mock_capture.call_args
        assert kwargs["event"] == expected_event
        assert kwargs["groups"]["project"] == str(self.team.uuid)
        assert kwargs["properties"]["$ai_trace_id"] == "trace-abc"
        for key, value in expected_properties.items():
            assert kwargs["properties"][key] == value
        if expected_event == "$ai_metric":
            assert "$ai_feedback_text" not in kwargs["properties"]
        else:
            assert "$ai_metric_name" not in kwargs["properties"]

    def test_ai_feedback_rejects_invalid_rating(self, mock_on_commit):
        response = self.client.post(
            self.url,
            {"message_id": "msg-1", "rating": "meh"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_ai_feedback_rejects_unknown_reason(self, mock_on_commit):
        response = self.client.post(
            self.url,
            {"message_id": "msg-1", "rating": "bad", "reasons": ["made_up"]},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("products.conversations.backend.api.tickets.posthoganalytics.capture_ai")
    def test_ai_feedback_rejects_automated_update(self, mock_capture, mock_on_commit):
        update = Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="Pull request update",
            item_context={"author_type": "AI", "is_private": True, "automated_update_key": "pr-123"},
        )

        response = self.client.post(
            self.url,
            {"message_id": str(update.id), "rating": "good"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_capture.assert_not_called()


class TestTicketAccessControl(APIBaseTest):
    """Resource- and object-level access control for support tickets (the `ticket` RBAC resource)."""

    def setUp(self) -> None:
        super().setUp()
        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()
        self.team.conversations_enabled = True
        self.team.save()
        # A plain member (org admins bypass access control), logged in for every request below.
        self.member = User.objects.create_and_join(self.organization, "ticket-member@posthog.com", "password")
        self.client.force_login(self.member)
        self.ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="ac-session",
            distinct_id="user-ac",
            status=Status.OPEN,
        )

    def _set_resource_level(self, access_level: str) -> None:
        AccessControl.objects.create(resource="ticket", team=self.team, access_level=access_level)

    def _grant_object_level(self, ticket: Ticket, access_level: str) -> None:
        AccessControl.objects.create(
            resource="ticket",
            resource_id=str(ticket.id),
            organization_member=self.member.organization_memberships.get(organization=self.organization),
            team=self.team,
            access_level=access_level,
        )

    @parameterized.expand([("none", status.HTTP_403_FORBIDDEN), ("viewer", status.HTTP_200_OK)])
    def test_list_access_by_resource_level(self, access_level: str, expected_status: int) -> None:
        self._set_resource_level(access_level)
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/")
        self.assertEqual(response.status_code, expected_status)

    @parameterized.expand(
        [
            ("viewer", status.HTTP_403_FORBIDDEN),
            ("editor", status.HTTP_403_FORBIDDEN),
            ("manager", status.HTTP_204_NO_CONTENT),
        ]
    )
    def test_delete_requires_manager(self, access_level: str, expected_status: int) -> None:
        self._set_resource_level(access_level)
        response = self.client.delete(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")
        self.assertEqual(response.status_code, expected_status)
        self.ticket.refresh_from_db()
        if expected_status == status.HTTP_204_NO_CONTENT:
            self.assertIsNotNone(self.ticket.deleted_at)
        else:
            self.assertIsNone(self.ticket.deleted_at)

    def test_delete_api_key_without_manager_is_forbidden(self) -> None:
        self._set_resource_level("editor")
        raw_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="ticket-write",
            user=self.member,
            secure_value=hash_key_value(raw_key),
            scopes=["ticket:write"],
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_key}")
        response = self.client.delete(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.ticket.refresh_from_db()
        self.assertIsNone(self.ticket.deleted_at)

    def test_delete_read_api_key_is_forbidden(self) -> None:
        self._set_resource_level("manager")
        raw_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="ticket-read",
            user=self.member,
            secure_value=hash_key_value(raw_key),
            scopes=["ticket:read"],
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_key}")
        response = self.client.delete(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @parameterized.expand([("viewer", status.HTTP_403_FORBIDDEN), ("editor", status.HTTP_200_OK)])
    def test_update_access_by_resource_level(self, access_level: str, expected_status: int) -> None:
        self._set_resource_level(access_level)
        response = self.client.patch(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/",
            {"status": "resolved"},
        )
        self.assertEqual(response.status_code, expected_status, response.json())

    @parameterized.expand([("viewer", status.HTTP_403_FORBIDDEN), ("editor", status.HTTP_201_CREATED)])
    def test_reply_action_gated_by_resource_level(self, access_level: str, expected_status: int) -> None:
        # `reply` is a write @action; a viewer must not be able to post a reply.
        self._set_resource_level(access_level)
        response = self.client.post(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/reply/",
            {"message": "A reply"},
            format="json",
        )
        self.assertEqual(response.status_code, expected_status, response.json())

    @parameterized.expand(
        [
            ("none", status.HTTP_403_FORBIDDEN),
            ("viewer", status.HTTP_403_FORBIDDEN),
            ("editor", status.HTTP_201_CREATED),
        ]
    )
    def test_send_test_needs_resource_level_editor(self, access_level: str, expected_status: int) -> None:
        self._set_resource_level(access_level)
        self._grant_object_level(self.ticket, "editor")
        response = self.client.post(f"/api/projects/{self.team.id}/conversations/tickets/send_test/")
        self.assertEqual(response.status_code, expected_status, response.json())
        self.assertEqual(Ticket.objects.filter(team=self.team).count(), 2 if expected_status == 201 else 1)

    # This team has no email channel, so a request that passes the permission check stops at the 400.
    @parameterized.expand([("viewer", status.HTTP_403_FORBIDDEN), ("editor", status.HTTP_400_BAD_REQUEST)])
    def test_compose_needs_resource_level_editor(self, access_level: str, expected_status: int) -> None:
        self._set_resource_level(access_level)
        self._grant_object_level(self.ticket, "editor")
        response = self.client.post(
            f"/api/projects/{self.team.id}/conversations/tickets/compose/",
            {"recipient_email": "customer@example.com", "message": "Hello"},
            format="json",
        )
        self.assertEqual(response.status_code, expected_status, response.json())

    def test_user_access_level_reflects_resource_level(self) -> None:
        self._set_resource_level("viewer")
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["user_access_level"], "viewer")

    def test_user_access_level_reflects_object_level(self) -> None:
        # An object-level grant for this ticket wins over the lower resource-level floor.
        self._set_resource_level("viewer")
        self._grant_object_level(self.ticket, "editor")
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["user_access_level"], "editor")

    def test_list_hides_tickets_blocked_at_object_level(self) -> None:
        # Resource-level viewer, but one ticket is explicitly denied to the member.
        blocked = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="ac-blocked",
            distinct_id="user-ac-2",
            status=Status.OPEN,
        )
        self._set_resource_level("viewer")
        self._grant_object_level(blocked, "none")
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        returned_ids = {r["id"] for r in response.json()["results"]}
        self.assertIn(str(self.ticket.id), returned_ids)
        self.assertNotIn(str(blocked.id), returned_ids)

    def test_retrieve_blocked_at_object_level(self) -> None:
        # Resource-level viewer would normally allow retrieve, but an explicit per-ticket
        # deny must still block the detail route (not just list filtering).
        self._set_resource_level("viewer")
        self._grant_object_level(self.ticket, "none")
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_reply_blocked_at_object_level(self) -> None:
        # Resource-level editor would normally allow reply, but an explicit per-ticket deny
        # must still block the write action.
        self._set_resource_level("editor")
        self._grant_object_level(self.ticket, "none")
        response = self.client.post(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/reply/",
            {"message": "A reply"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_viewer_does_not_clear_unread_state_on_retrieve(self) -> None:
        # Retrieve is a read action, but it also marks the ticket read for the team - a viewer
        # must not be able to clear that shared state just by opening the ticket.
        self.ticket.unread_team_count = 3
        self.ticket.save(update_fields=["unread_team_count"])
        self._set_resource_level("viewer")

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.unread_team_count, 3)

    def test_editor_clears_unread_state_on_retrieve(self) -> None:
        self.ticket.unread_team_count = 3
        self.ticket.save(update_fields=["unread_team_count"])
        self._set_resource_level("editor")

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.unread_team_count, 0)

    def test_unread_count_excludes_tickets_blocked_at_object_level(self) -> None:
        # A member restricted to specific tickets must not see unread counts for tickets
        # outside their object-level access, even via the team-wide aggregate endpoint.
        blocked = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="ac-unread-blocked",
            distinct_id="user-ac-unread",
            status=Status.OPEN,
            unread_team_count=5,
        )
        self.ticket.unread_team_count = 2
        self.ticket.save(update_fields=["unread_team_count"])
        self._set_resource_level("viewer")
        self._grant_object_level(blocked, "none")

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/unread_count/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 2)

    def test_ai_handoff_counts_exclude_tickets_blocked_at_object_level(self) -> None:
        handoff = {"status": "done", "result": "suggested"}
        blocked = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="ac-handoff-blocked",
            distinct_id="user-ac-handoff",
            status=Status.OPEN,
            ai_triage=handoff,
        )
        self.ticket.status = Status.OPEN
        self.ticket.ai_triage = handoff
        self.ticket.save(update_fields=["status", "ai_triage"])
        self._set_resource_level("viewer")
        self._grant_object_level(blocked, "none")

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/ai_handoff_counts/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["total"], 1)

    def test_object_access_controls_endpoint_exists(self) -> None:
        # The per-ticket access_controls route (side-panel object permissions) is wired by the mixin.
        self._set_resource_level("viewer")
        response = self.client.get(
            f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/access_controls"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @parameterized.expand([("viewer", status.HTTP_403_FORBIDDEN), ("editor", status.HTTP_201_CREATED)])
    def test_saved_view_create_inherits_ticket_access(self, access_level: str, expected_status: int) -> None:
        # Saved views use the `conversation` scope, which inherits the `ticket` resource's access level.
        self._set_resource_level(access_level)
        response = self.client.post(
            f"/api/projects/{self.team.id}/conversations/views/",
            {"name": "My view", "filters": {"status": ["open"]}},
            format="json",
        )
        self.assertEqual(response.status_code, expected_status, response.json())


class TestTicketViewParamFilter(APIBaseTest):
    def _create_ticket(self, **kwargs) -> Ticket:
        defaults = {
            "team": self.team,
            "channel_source": Channel.WIDGET,
            "widget_session_id": f"session-{Ticket.objects.count()}",
            "distinct_id": "user-123",
            "status": Status.NEW,
        }
        defaults.update(kwargs)
        return Ticket.objects.create_with_number(**defaults)

    def _create_view(self, filters: dict) -> TicketView:
        return TicketView.objects.create(team=self.team, name="Saved view", filters=filters, created_by=self.user)

    def _list_ids(self, **params) -> set[str]:
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/", data=params)
        assert response.status_code == status.HTTP_200_OK, response.json()
        return {r["id"] for r in response.json()["results"]}

    def test_view_param_matches_equivalent_flat_params(self):
        open_high = self._create_ticket(status=Status.OPEN, priority=Priority.HIGH)
        self._create_ticket(status=Status.OPEN, priority=Priority.LOW)
        self._create_ticket(status=Status.RESOLVED, priority=Priority.HIGH)
        view = self._create_view({"status": ["open"], "priority": ["high"]})

        via_view = self._list_ids(view=view.short_id)
        via_params = self._list_ids(status="open", priority="high")
        assert via_view == via_params == {str(open_high.id)}

    def test_explicit_param_overrides_view_filter(self):
        self._create_ticket(status=Status.OPEN)
        resolved = self._create_ticket(status=Status.RESOLVED)
        view = self._create_view({"status": ["open"]})

        assert self._list_ids(view=view.short_id, status="resolved") == {str(resolved.id)}

    def test_unknown_view_short_id_returns_400(self):
        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/", data={"view": "nonexistent"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_other_teams_view_returns_400(self):
        other_team = Team.objects.create(organization=self.organization, name="Team 2")
        other_view = TicketView.objects.create(
            team=other_team, name="Other", filters={"status": ["open"]}, created_by=self.user
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/conversations/tickets/", data={"view": other_view.short_id}
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_view_assignee_me_resolves_to_requesting_user(self):
        mine = self._create_ticket()
        TicketAssignment.objects.create(ticket=mine, user=self.user)
        other_user = User.objects.create_and_join(self.organization, "other@posthog.com", None)
        theirs = self._create_ticket()
        TicketAssignment.objects.create(ticket=theirs, user=other_user)
        self._create_ticket()  # unassigned
        view = self._create_view({"assignee": ["me"]})

        assert self._list_ids(view=view.short_id) == {str(mine.id)}

    def test_invalid_stored_key_dropped_and_rest_of_view_applies(self):
        open_high = self._create_ticket(status=Status.OPEN, priority=Priority.HIGH)
        self._create_ticket(status=Status.OPEN, priority=Priority.LOW)
        view = self._create_view({"status": ["bogus_legacy_status"], "priority": ["high"]})

        assert self._list_ids(view=view.short_id) == {str(open_high.id)}

    def test_invalid_stored_list_entry_keeps_valid_entries(self):
        # One bad legacy entry must narrow to the valid rest, not drop the whole
        # key and widen the view to all statuses.
        open_ticket = self._create_ticket(status=Status.OPEN)
        self._create_ticket(status=Status.RESOLVED)
        view = self._create_view({"status": ["open", "bogus_legacy_status"]})

        assert self._list_ids(view=view.short_id) == {str(open_ticket.id)}

    def test_stored_tags_all_key_is_not_applied(self):
        # tagsAll is a param-only key: the app can't render it, so a stored view
        # carrying one (written via the raw round-trip) must not apply it either.
        tagged = self._create_ticket()
        tag = Tag.objects.create(name="urgent", team_id=self.team.id)
        tagged.tagged_items.create(tag=tag)
        untagged = self._create_ticket()
        view = self._create_view({"tagsAll": ["urgent"]})

        assert self._list_ids(view=view.short_id) == {str(tagged.id), str(untagged.id)}

    def test_invalid_param_value_does_not_clear_view_filter(self):
        open_ticket = self._create_ticket(status=Status.OPEN)
        self._create_ticket(status=Status.RESOLVED)
        view = self._create_view({"status": ["open"]})

        assert self._list_ids(view=view.short_id, status="bogus") == {str(open_ticket.id)}

    @parameterized.expand(
        [
            ("status", "status", "bogus,nonsense", "status"),
            ("priority", "priority", "bogus", "priority"),
            ("assignee_token", "assignee", "bogus", "assignee"),
            ("assignee_bad_user_id", "assignee", "user:abc", "assignee"),
            ("assignee_bad_role_id", "assignee", "role:not-a-uuid", "assignee"),
            ("order_by", "order_by", "bogus", "sorting"),
        ]
    )
    def test_all_invalid_param_values_leave_key_unset(self, _label, param, value, key):
        assert key not in query_params_to_view_filters({param: value})

    def test_legacy_view_filters_blob_applies_without_error(self):
        # Old saved views carry 'all' sentinels, a single-value assignee, and keys the
        # backend never validated. Applying one must filter nothing and respect sorting.
        first = self._create_ticket()
        second = self._create_ticket()
        view = self._create_view(
            {
                "channel": "all",
                "sla": "all",
                "assignee": "all",
                "search": "",
                "futureKey": True,
                "sorting": {"columnKey": "created_at", "order": 1},
            }
        )

        response = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/", data={"view": view.short_id})
        assert response.status_code == status.HTTP_200_OK
        assert [r["id"] for r in response.json()["results"]] == [str(first.id), str(second.id)]


@patch.object(transaction, "on_commit", side_effect=immediate_on_commit)
class TestTicketNoteAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.team.conversations_enabled = True
        self.team.save()
        self.ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="note-session",
            distinct_id="user-1",
            status=Status.OPEN,
        )
        self.note = Comment.objects.create(
            team=self.team,
            created_by=self.user,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="Original private note",
            rich_content={
                "type": "doc",
                "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Original private note"}]}],
            },
            item_context={"author_type": "support", "is_private": True},
        )
        self.url = f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/notes/{self.note.id}/"

    def test_patch_updates_content_and_bumps_version(self, mock_on_commit):
        response = self.client.patch(
            self.url,
            {"message": "Updated note", "rich_content": {"type": "doc", "content": []}},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["content"] == "Updated note"
        assert body["is_private"] is True
        assert body["version"] == 1

        self.note.refresh_from_db()
        assert self.note.content == "Updated note"
        assert self.note.version == 1

    def test_patch_message_only_clears_stale_rich_content(self, mock_on_commit):
        response = self.client.patch(self.url, {"message": "Markdown-only update"}, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["content"] == "Markdown-only update"
        assert response.json()["rich_content"] is None

        self.note.refresh_from_db()
        assert self.note.content == "Markdown-only update"
        assert self.note.rich_content is None

    def test_delete_soft_deletes_and_hides_from_messages(self, mock_on_commit):
        response = self.client.delete(self.url)
        assert response.status_code == status.HTTP_204_NO_CONTENT

        self.note.refresh_from_db()
        assert self.note.deleted is True

        messages = self.client.get(f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/messages/")
        assert messages.status_code == status.HTTP_200_OK
        assert all(m["id"] != str(self.note.id) for m in messages.json()["results"])

    @parameterized.expand(
        [
            ("other_user_author", "other_user", True, status.HTTP_403_FORBIDDEN, "not_note_author"),
            ("ai_note_no_author", "ai", True, status.HTTP_403_FORBIDDEN, "not_note_author"),
            ("public_reply", "self", False, status.HTTP_400_BAD_REQUEST, "not_private_note"),
            ("other_ticket", "other_ticket", True, status.HTTP_404_NOT_FOUND, "note_not_found"),
            ("already_deleted", "deleted", True, status.HTTP_404_NOT_FOUND, "note_not_found"),
            ("invalid_uuid", "invalid_id", True, status.HTTP_404_NOT_FOUND, "note_not_found"),
        ]
    )
    def test_guard_matrix(self, mock_on_commit, _name, setup_kind, is_private, expected_status, expected_error):
        if setup_kind == "other_user":
            other = User.objects.create_and_join(self.organization, "other@posthog.com", "pass")
            note = Comment.objects.create(
                team=self.team,
                created_by=other,
                scope="conversations_ticket",
                item_id=str(self.ticket.id),
                content="Someone else's note",
                item_context={"author_type": "support", "is_private": True},
            )
            url = f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/notes/{note.id}/"
        elif setup_kind == "ai":
            note = Comment.objects.create(
                team=self.team,
                created_by=None,
                scope="conversations_ticket",
                item_id=str(self.ticket.id),
                content="AI note",
                item_context={"author_type": "AI", "is_private": True},
            )
            url = f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/notes/{note.id}/"
        elif setup_kind == "self":
            note = Comment.objects.create(
                team=self.team,
                created_by=self.user,
                scope="conversations_ticket",
                item_id=str(self.ticket.id),
                content="Public reply",
                item_context={"author_type": "support", "is_private": is_private},
            )
            url = f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/notes/{note.id}/"
        elif setup_kind == "other_ticket":
            other_ticket = Ticket.objects.create_with_number(
                team=self.team,
                channel_source=Channel.WIDGET,
                widget_session_id="other-note-session",
                distinct_id="user-2",
                status=Status.OPEN,
            )
            url = f"/api/projects/{self.team.id}/conversations/tickets/{other_ticket.id}/notes/{self.note.id}/"
        elif setup_kind == "deleted":
            self.note.deleted = True
            self.note.save(update_fields=["deleted"])
            url = self.url
        else:
            url = f"/api/projects/{self.team.id}/conversations/tickets/{self.ticket.id}/notes/not-a-uuid/"

        response = self.client.patch(url, {"message": "Hacked"}, format="json")
        assert response.status_code == expected_status
        body = response.json()
        assert body["error_type"] == expected_error
        if expected_error == "not_note_author":
            assert "You can only edit your own private notes." == body["detail"]
        elif expected_error == "not_private_note":
            assert "Only private notes can be edited." == body["detail"]

        # DELETE must produce the same error shape (with delete verbs).
        response = self.client.delete(url)
        assert response.status_code == expected_status
        body = response.json()
        assert body["error_type"] == expected_error
        if expected_error == "not_note_author":
            assert "You can only delete your own private notes." == body["detail"]
        elif expected_error == "not_private_note":
            assert "Only private notes can be deleted." == body["detail"]

    def test_blank_message_rejected(self, mock_on_commit):
        response = self.client.patch(self.url, {"message": "   "}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
