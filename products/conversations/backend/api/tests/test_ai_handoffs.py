from datetime import UTC, datetime, timedelta
from typing import Any

from posthog.test.base import APIBaseTest

from django.core.cache import cache

from parameterized import parameterized

from posthog.models.comment import Comment

from products.conversations.backend.models import Ticket, TicketAssignment
from products.conversations.backend.models.constants import Channel, Status

RUN_FINISHED_AT = datetime(2026, 5, 4, 12, 0, tzinfo=UTC)


def _triage(result: str, **extra: Any) -> dict[str, Any]:
    return {"status": "done", "result": result, "finished_at": RUN_FINISHED_AT.isoformat(), **extra}


class TestAiHandoffs(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.team.conversations_enabled = True
        self.team.save()
        self.list_url = f"/api/projects/{self.team.id}/conversations/tickets/"
        self.counts_url = f"{self.list_url}ai_handoff_counts/"

    def _ticket(self, ai_triage: dict[str, Any] | None, status: str = Status.OPEN) -> Ticket:
        return Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="handoff-session",
            distinct_id="customer-1",
            status=status,
            ai_triage=ai_triage or {},
        )

    def _comment(
        self, ticket: Ticket, *, minutes_after_run: int, by_teammate: bool, context: dict[str, Any], content: str = "Hi"
    ) -> Comment:
        deleted = bool(context.get("_deleted"))
        comment = Comment.objects.create(
            team=self.team,
            scope="conversations_ticket",
            item_id=str(ticket.id),
            content=content,
            created_by=self.user if by_teammate else None,
            item_context={key: value for key, value in context.items() if key != "_deleted"},
            deleted=deleted,
        )
        Comment.objects.filter(id=comment.id).update(created_at=RUN_FINISHED_AT + timedelta(minutes=minutes_after_run))
        return comment

    def _listed_ids(self, reasons: str = "reply_ready,question_ready,needs_answer") -> set[str]:
        response = self.client.get(self.list_url, {"ai_handoff": reasons})
        assert response.status_code == 200, response.json()
        return {ticket["id"] for ticket in response.json()["results"]}

    @parameterized.expand(
        [
            ("no_reply_yet", Status.OPEN, None, True),
            ("teammate_replied_after_the_run", Status.OPEN, (5, True, {"is_private": False}), False),
            ("teammate_replied_before_the_run", Status.OPEN, (-5, True, {"is_private": False}), True),
            ("teammate_left_a_private_note", Status.OPEN, (5, True, {"is_private": True}), True),
            ("teammate_deleted_their_reply", Status.OPEN, (5, True, {"is_private": False, "_deleted": True}), True),
            ("customer_wrote_again", Status.OPEN, (5, False, {"author_type": "customer"}), True),
            ("ticket_set_to_pending", Status.PENDING, None, False),
            ("ticket_resolved", Status.RESOLVED, None, False),
        ]
    )
    def test_handoff_ends_when_a_teammate_acts(
        self, _name: str, status: str, comment: tuple[int, bool, dict[str, Any]] | None, expected: bool
    ) -> None:
        ticket = self._ticket(_triage("suggested"), status=status)
        if comment:
            minutes_after_run, by_teammate, context = comment
            self._comment(ticket, minutes_after_run=minutes_after_run, by_teammate=by_teammate, context=context)

        assert (str(ticket.id) in self._listed_ids()) is expected
        assert self.client.get(self.counts_url).json()["total"] == (1 if expected else 0)

    def test_reason_filter_and_counts_agree_with_the_reason_on_each_ticket(self) -> None:
        reply = self._ticket(_triage("suggested"))
        held_back = self._ticket(_triage("persisted", published=False))
        question = self._ticket(_triage("suggested_clarification"))
        cold = self._ticket(_triage("escalated_no_reply"))
        self._ticket(_triage("persisted", published=True))
        self._ticket({"status": "in_progress"})
        self._ticket(None)

        assert self._listed_ids("reply_ready") == {str(reply.id), str(held_back.id)}
        assert self._listed_ids("question_ready") == {str(question.id)}
        assert self._listed_ids("needs_answer") == {str(cold.id)}

        response = self.client.get(self.list_url, {"ai_handoff": "reply_ready,question_ready,needs_answer"})
        assert {ticket["id"]: ticket["ai_handoff_reason"] for ticket in response.json()["results"]} == {
            str(reply.id): "reply_ready",
            str(held_back.id): "reply_ready",
            str(question.id): "question_ready",
            str(cold.id): "needs_answer",
        }
        assert self.client.get(self.counts_url).json() == {
            "total": 4,
            "reply_ready": 2,
            "question_ready": 1,
            "needs_answer": 1,
            "in_progress": 1,
        }

    def test_counts_follow_the_filters_of_the_list(self) -> None:
        mine = self._ticket(_triage("suggested"))
        TicketAssignment.objects.create(ticket=mine, user=self.user)
        self._ticket(_triage("escalated_no_reply"))
        self._ticket({"status": "in_progress"})

        # The unfiltered call fills the cache, and the filtered call must not read it.
        assert self.client.get(self.counts_url).json()["total"] == 2
        assert self.client.get(self.counts_url, {"assignee": "me"}).json() == {
            "total": 1,
            "reply_ready": 1,
            "question_ready": 0,
            "needs_answer": 0,
            "in_progress": 0,
        }

    def test_list_carries_the_latest_ai_note(self) -> None:
        ticket = self._ticket(_triage("suggested"))
        ai_note = {"author_type": "AI", "is_private": True}
        self._comment(ticket, minutes_after_run=-2, by_teammate=False, context=ai_note, content="First draft")
        self._comment(ticket, minutes_after_run=-1, by_teammate=False, context=ai_note, content="Second draft")

        response = self.client.get(self.list_url, {"ai_handoff": "reply_ready"})

        assert [ticket["ai_note_preview"] for ticket in response.json()["results"]] == ["Second draft"]

    def test_a_stored_finish_time_that_is_not_a_date_does_not_fail_the_queue(self) -> None:
        ticket = self._ticket({"status": "done", "result": "suggested", "finished_at": "2026-02-30T01:02:03"})
        self._comment(ticket, minutes_after_run=5, by_teammate=True, context={"is_private": False})

        assert self.client.get(self.list_url, {"ai_handoff": "reply_ready"}).status_code == 200
        assert self.client.get(self.counts_url).status_code == 200

    def test_counts_are_zero_when_support_is_off(self) -> None:
        self._ticket(_triage("suggested"))
        self.team.conversations_enabled = False
        self.team.save()

        assert self.client.get(self.counts_url).json()["total"] == 0
