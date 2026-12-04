from copy import deepcopy
from typing import Any
from uuid import UUID

from django.test import SimpleTestCase

from rest_framework.exceptions import ValidationError

from products.hogs.backend.topic_domain import inbox

NOW = "2026-12-01T10:00:00Z"
LATER = "2026-12-01T11:00:00Z"
TOPIC = str(UUID(int=1))
MESSAGE = str(UUID(int=2))
TASK = str(UUID(int=3))


class TestDomainInbox(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.state: dict[str, Any] = {
            "topic": {"id": TOPIC},
            "activity": [],
            "history": [],
            "tasks": [],
            "threads": [],
            "archived_threads": [],
            "deleted_files": {},
        }

    def test_chat_and_reply_record_the_command_identity(self) -> None:
        inbox.apply(
            self.state,
            {"kind": "Chat", "message_id": MESSAGE, "task_id": TASK, "text": "\n First line \nDetails"},
            NOW,
            command_id=TASK,
        )
        (thread,) = self.state["threads"]
        assert thread["subject"] == "First line"
        assert thread["state"] == "Sorting"
        assert self.state["history"][-1]["kind"] == {"MessageReceived": [MESSAGE, MESSAGE]}

        reply_id = str(UUID(int=4))
        inbox.apply(
            self.state,
            {"kind": "Reply", "thread": MESSAGE, "text": "Follow-up"},
            LATER,
            command_id=reply_id,
        )
        assert thread["messages"][-1]["id"] == reply_id
        assert thread["outcomes"] == [{"Reply": {"to": "User", "text": "Follow-up"}}]
        assert thread["state"] == "Handled"
        assert thread["unseen"] is False

    def test_file_head_change_invalidates_the_old_decision(self) -> None:
        path = "notes/activation.md"
        inbox.file(self.state, {"id": MESSAGE, "path": path, "current": 3, "candidate": 4}, NOW)
        (thread,) = self.state["threads"]
        previous_choice = deepcopy(thread["state"]["NeedsYou"]["suggestions"][1])

        inbox.file(self.state, {"id": TASK, "path": path, "current": 5}, LATER)
        assert thread["review_version"] == 1
        assert thread["state"]["NeedsYou"]["suggestions"][1]["ChooseFileRevision"]["current"] == 5
        with self.assertRaisesMessage(ValidationError, "This inbox question has changed."):
            inbox.apply(
                self.state,
                {
                    "kind": "Answer",
                    "thread": MESSAGE,
                    "expected_review": 0,
                    "task_id": TASK,
                    "suggestion": previous_choice,
                },
                LATER,
                command_id=TASK,
            )

        inbox.apply(self.state, {"kind": "DeleteFile", "path": path}, LATER, command_id=TASK)
        assert self.state["deleted_files"] == {path: 0}
        assert thread["state"] == "Handled"
        assert thread["review_version"] == 2

    def test_report_verdict_is_removed_when_reopened(self) -> None:
        inbox.apply(
            self.state,
            {
                "kind": "ReceiveReport",
                "thread": TOPIC,
                "message": MESSAGE,
                "report_id": "report-1",
                "title": "Weekly report",
                "summary": "Activation rose.",
                "url": "https://example.com/report",
                "at": NOW,
            },
            LATER,
            command_id=TASK,
        )
        (thread,) = self.state["threads"]
        assert thread["messages"][0]["at"] == NOW
        assert thread["updated_at"] == LATER

        for outcome in ("Resolved", None):
            inbox.apply(
                self.state,
                {"kind": "SetReportVerdict", "thread": TOPIC, "outcome": outcome, "reason": "  Reviewed  "},
                LATER,
                command_id=TASK,
            )
            if outcome:
                assert thread["report_sources"]["verdict"] == {"outcome": outcome, "reason": "Reviewed", "at": LATER}
        assert "verdict" not in thread["report_sources"]
