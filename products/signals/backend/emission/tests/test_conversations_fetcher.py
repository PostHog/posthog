import uuid
from datetime import timedelta

import pytest
from posthog.test.base import BaseTest
from unittest.mock import patch

from django.utils import timezone

from parameterized import parameterized

from posthog.models.comment import Comment

from products.conversations.backend.models import Ticket
from products.signals.backend.emission.conversations_tickets import (
    CONVERSATIONS_TICKETS_CONFIG,
    conversations_ticket_emitter,
)
from products.signals.backend.emission.fetchers.conversations import conversations_ticket_fetcher
from products.signals.backend.models import SignalEmissionRecord


def _make_ticket(team, **kwargs):
    return Ticket.objects.create_with_number(
        team=team,
        widget_session_id=str(uuid.uuid4()),
        distinct_id="user-123",
        channel_source="widget",
        **kwargs,
    )


def _backdate_ticket(ticket, hours=2):
    Ticket.objects.filter(id=ticket.id).update(created_at=timezone.now() - timedelta(hours=hours))


def _set_last_message_at(ticket, minutes_ago):
    Ticket.objects.filter(id=ticket.id).update(last_message_at=timezone.now() - timedelta(minutes=minutes_ago))


def _backdate_emission(team, ticket, hours):
    SignalEmissionRecord.objects.filter(team=team, source_id=str(ticket.id)).update(
        emitted_at=timezone.now() - timedelta(hours=hours)
    )


def _add_comment(team, ticket, content="Hello", author_type="customer", deleted=False, rich_content=None):
    return Comment.objects.create(
        team=team,
        scope="conversations_ticket",
        item_id=str(ticket.id),
        content=content,
        item_context={"author_type": author_type},
        deleted=deleted,
        rich_content=rich_content,
    )


def _rich_content_with_images(*srcs):
    return {
        "type": "doc",
        "content": [{"type": "image", "attrs": {"src": src, "alt": "image"}} for src in srcs],
    }


@pytest.mark.django_db
class TestConversationsTicketFetcherEligibility(BaseTest):
    def test_returns_eligible_ticket(self):
        ticket = _make_ticket(self.team)
        _backdate_ticket(ticket, hours=2)

        result = conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})

        assert len(result) == 1
        assert result[0]["id"] == ticket.id

    def test_already_emitted_ticket_not_fetched_again(self):
        ticket = _make_ticket(self.team)
        _backdate_ticket(ticket, hours=2)

        first = conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})
        assert len(first) == 1

        second = conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})
        assert second == []

    def test_ticket_still_being_replied_to_is_not_fetched(self):
        ticket = _make_ticket(self.team)
        _backdate_ticket(ticket, hours=6)
        _set_last_message_at(ticket, minutes_ago=5)

        assert conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {}) == []

    def test_ticket_is_resnapshotted_once_new_messages_land(self):
        ticket = _make_ticket(self.team)
        _backdate_ticket(ticket, hours=47)
        assert len(conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})) == 1

        _backdate_ticket(ticket, hours=24 * 30)
        _backdate_emission(self.team, ticket, hours=30)
        assert conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {}) == []
        _set_last_message_at(ticket, minutes_ago=90)

        resnapshot = conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})
        assert [t["id"] for t in resnapshot] == [ticket.id]
        # The re-snapshot must advance the ledger, or the ticket would be fetched on every run.
        assert conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {}) == []

    def test_new_messages_within_the_resnapshot_interval_are_not_fetched(self):
        ticket = _make_ticket(self.team)
        _backdate_ticket(ticket, hours=47)
        assert len(conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})) == 1

        _backdate_emission(self.team, ticket, hours=2)
        _set_last_message_at(ticket, minutes_ago=90)

        assert conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {}) == []

    def test_automated_pr_update_does_not_resnapshot_ticket(self):
        ticket = _make_ticket(self.team)
        _backdate_ticket(ticket, hours=47)
        assert len(conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})) == 1
        _backdate_emission(self.team, ticket, hours=30)

        with patch("products.conversations.backend.signals.capture_message_sent") as capture_reply:
            with self.captureOnCommitCallbacks(execute=True):
                Comment.objects.create(
                    team=self.team,
                    scope="conversations_ticket",
                    item_id=str(ticket.id),
                    content="A pull request is open",
                    item_context={"author_type": "AI", "is_private": False, "automated_update_key": "pr-123"},
                )
            capture_reply.assert_not_called()

        ticket.refresh_from_db()
        assert ticket.last_message_at is None
        assert conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {}) == []


@pytest.mark.django_db
class TestConversationsTicketFetcherMessages(BaseTest):
    def setUp(self):
        super().setUp()
        self.ticket = _make_ticket(self.team)
        _backdate_ticket(self.ticket, hours=2)

    def test_attaches_messages_to_ticket(self):
        _add_comment(self.team, self.ticket, content="Hello there", author_type="customer")

        result = conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})

        assert len(result) == 1
        messages = result[0]["messages"]
        assert len(messages) == 1
        assert messages[0] == ("customer", "Hello there")

    def test_excludes_automated_pr_update_from_snapshot(self):
        _add_comment(self.team, self.ticket, content="Real customer message")
        Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="A pull request is open",
            item_context={"author_type": "AI", "is_private": False, "automated_update_key": "pr-123"},
        )
        Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            created_by=self.user,
            content="A team message",
            item_context={"author_type": "AI", "is_private": False, "automated_update_key": "user-supplied"},
        )

        result = conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})

        assert result[0]["messages"] == [("customer", "Real customer message"), ("AI", "A team message")]

    def test_attaches_multiple_messages_across_author_types(self):
        _add_comment(self.team, self.ticket, content="User question", author_type="customer")
        _add_comment(self.team, self.ticket, content="Team reply", author_type="team")

        result = conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})

        messages = result[0]["messages"]
        assert ("customer", "User question") in messages
        assert ("team", "Team reply") in messages

    def test_skips_empty_content_comments(self):
        _add_comment(self.team, self.ticket, content="Real message", author_type="customer")
        Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="",
            item_context={"author_type": "customer"},
        )

        result = conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})

        messages = result[0]["messages"]
        assert len(messages) == 1
        assert messages[0][1] == "Real message"

    def test_skips_none_content_comments(self):
        _add_comment(self.team, self.ticket, content="Real message", author_type="customer")
        Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content=None,
            item_context={"author_type": "customer"},
        )

        result = conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})

        messages = result[0]["messages"]
        assert len(messages) == 1
        assert messages[0][1] == "Real message"

    def test_ticket_with_no_comments_gets_empty_messages(self):
        result = conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})

        assert len(result) == 1
        assert result[0]["messages"] == []

    def test_extracts_image_attachments_from_rich_content_with_author_attribution(self):
        _add_comment(
            self.team,
            self.ticket,
            content="See screenshot",
            author_type="customer",
            rich_content=_rich_content_with_images("https://media.posthog.com/a.png"),
        )
        _add_comment(
            self.team,
            self.ticket,
            content="Here's our annotated version",
            author_type="team",
            rich_content=_rich_content_with_images(
                "https://media.posthog.com/b.png", "https://media.posthog.com/c.png"
            ),
        )

        result = conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})

        assert len(result) == 1
        assert result[0]["image_attachments"] == [
            {"url": "https://media.posthog.com/a.png", "author": "customer"},
            {"url": "https://media.posthog.com/b.png", "author": "team"},
            {"url": "https://media.posthog.com/c.png", "author": "team"},
        ]

    def test_image_attachments_empty_when_no_rich_content(self):
        _add_comment(self.team, self.ticket, content="Plain text only", author_type="customer")

        result = conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})

        assert result[0]["image_attachments"] == []

    def test_comments_isolated_by_ticket(self):
        other_ticket = _make_ticket(self.team)
        _backdate_ticket(other_ticket, hours=2)

        _add_comment(self.team, self.ticket, content="Message for ticket one", author_type="customer")
        _add_comment(self.team, other_ticket, content="Message for ticket two", author_type="team")

        result = conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})

        by_id = {r["id"]: r["messages"] for r in result}
        assert by_id[self.ticket.id] == [("customer", "Message for ticket one")]
        assert by_id[other_ticket.id] == [("team", "Message for ticket two")]


@pytest.mark.django_db
class TestConversationsTicketFetcherAuthorType(BaseTest):
    def setUp(self):
        super().setUp()
        self.ticket = _make_ticket(self.team)
        _backdate_ticket(self.ticket, hours=2)

    @parameterized.expand(
        [
            ("none_context", None),
            ("empty_context", {}),
            ("missing_author_type_key", {"other_key": "value"}),
        ]
    )
    def test_defaults_author_type_to_customer(self, _name, item_context):
        Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(self.ticket.id),
            content="Some message",
            item_context=item_context,
        )

        result = conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})

        messages = result[0]["messages"]
        assert messages[0][0] == "customer"

    def test_preserves_team_author_type(self):
        _add_comment(self.team, self.ticket, content="Team message", author_type="team")

        result = conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})

        messages = result[0]["messages"]
        assert messages[0][0] == "team"

    def test_preserves_ai_author_type(self):
        _add_comment(self.team, self.ticket, content="AI message", author_type="AI")

        result = conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})

        messages = result[0]["messages"]
        assert messages[0][0] == "AI"


@pytest.mark.django_db
class TestConversationsTicketFetcherEmitterIntegration(BaseTest):
    """End-to-end: Postgres ticket + comments → fetcher → emitter → signal output."""

    def test_image_attachments_flow_from_rich_content_into_signal_extra(self):
        ticket = _make_ticket(self.team, status="open", priority="high")
        _backdate_ticket(ticket, hours=2)
        _add_comment(
            self.team,
            ticket,
            content="Something's broken, see screenshot",
            author_type="customer",
            rich_content=_rich_content_with_images("https://media.posthog.com/bug.png"),
        )
        _add_comment(
            self.team,
            ticket,
            content="Got it, reproducing now",
            author_type="team",
            rich_content=_rich_content_with_images("https://media.posthog.com/repro.png"),
        )

        records = conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})
        assert len(records) == 1

        output = conversations_ticket_emitter(team_id=self.team.id, record=records[0])

        assert output is not None
        assert output.extra["images"] == [
            {"url": "https://media.posthog.com/bug.png", "author": "customer"},
            {"url": "https://media.posthog.com/repro.png", "author": "team"},
        ]


@pytest.mark.django_db
class TestConversationsTicketFetcherMarkEmitted(BaseTest):
    def _has_emission(self, ticket):
        return SignalEmissionRecord.objects.filter(
            team=self.team,
            source_product="conversations",
            source_type="ticket",
            source_id=str(ticket.id),
        ).exists()

    def test_marks_empty_ticket_processed_without_billable_work(self):
        ticket = _make_ticket(self.team)
        _backdate_ticket(ticket, hours=2)

        conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})

        assert self._has_emission(ticket)

    def test_leaves_ticket_with_messages_eligible_until_processed(self):
        ticket = _make_ticket(self.team)
        _backdate_ticket(ticket, hours=2)
        _add_comment(self.team, ticket, content="Export does not finish")

        first = conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})
        assert [record["id"] for record in first] == [ticket.id]
        assert not self._has_emission(ticket)
        assert conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {}) == first

    def test_does_not_create_emission_record_when_result_empty(self):
        ticket = _make_ticket(self.team)
        # ticket is too recent — no eligible tickets

        conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})

        assert not self._has_emission(ticket)

    def test_only_records_emission_for_fetched_tickets(self):
        eligible = _make_ticket(self.team, status="open")
        _backdate_ticket(eligible, hours=2)

        too_recent = _make_ticket(self.team, status="open")
        # too_recent is created now — within cooldown, so not fetched

        conversations_ticket_fetcher(self.team, CONVERSATIONS_TICKETS_CONFIG, {})

        assert self._has_emission(eligible)
        assert not self._has_emission(too_recent)
