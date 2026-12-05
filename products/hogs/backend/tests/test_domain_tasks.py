from copy import deepcopy
from typing import Any
from uuid import UUID

import pytest

from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework.exceptions import ValidationError

from products.hogs.backend.domain import transition

_NOW = "2026-01-02T03:04:05Z"
_TOPIC = str(UUID(int=1))
_TASK = str(UUID(int=2))
_RULE = str(UUID(int=3))
_COMMAND = str(UUID(int=4))


def _command(state: dict[str, Any] | None, kind: str, **fields: Any) -> dict[str, Any]:
    return transition(
        "topic",
        state,
        {"id": _COMMAND, "topic": _TOPIC, "issued_at": _NOW, "command": {"kind": kind, **fields}},
        now=_NOW,
    )


def _board(state: dict[str, Any], stage: str, text: str) -> dict[str, Any]:
    return transition("board", state, {"id": _TASK, "stage": stage, "text": text}, now=_NOW)


def _topic() -> dict[str, Any]:
    return _command(None, "CreateTopic", name="Activation", mission="Review onboarding")


def _needs_review() -> dict[str, Any]:
    state = _command(_topic(), "AddTask", id=_TASK, title="Update the onboarding copy")
    state = _board(state, "start", "")
    state = _board(state, "question", "Is this ready?")
    state["tasks"][0]["action"] = {
        "kind": "copy-change",
        "label": "Update copy",
        "done_label": "Updated copy",
        "depends_on_facts": [],
        "payload": {},
    }
    return state


class TestDomainTasks(SimpleTestCase):
    def test_queued_task_uses_the_new_model_and_keeps_a_clarification_until_resumed(self) -> None:
        state = _command(
            _topic(),
            "AddConfiguredTask",
            id=_TASK,
            title="Check activation",
            start=False,
            model="initial-model",
            reasoning_effort="high",
            billing="posthog-gateway",
        )

        state = _command(state, "StartTaskWithInput", task=_TASK, model="updated-model", message="Focus on signup")
        task = state["tasks"][0]
        assert task["model"] == "updated-model"
        assert task["instructions"] == "Check activation\n\nFocus on signup"
        assert not {"billing", "reasoning_effort"} & task.keys()
        assert task["queued"] is False
        state = _board(state, "start", "Checking first visits")
        state = _board(state, "question", "Which time range?")
        assert state["tasks"][0]["input_question"] == "Which time range?"
        with pytest.raises(ValidationError, match="task moved since you opened it"):
            _board(state, "done", "Too soon")

        state = _command(state, "MoveTask", task=_TASK, column="InProgress")
        state = _board(state, "done", "Signup is improving")
        task = state["tasks"][0]
        assert task["column"] == "Done"
        assert task["result"] == "Signup is improving"
        assert "input_question" not in task
        assert task["review_version"] == 1
        assert [entry["text"] for entry in task["log"]] == [
            "Moved “Check activation” to In progress.",
            "Updated progress. Checking first visits.",
            "Which time range?",
            "Moved “Check activation” to In progress.",
            "Completed the task. Signup is improving.",
        ]

    @parameterized.expand(
        [
            ("stale", 1, None, "review has changed"),
            ("denied", 0, "Deny", "blocks this action"),
            ("duplicate_allowance", 0, "Ask", "already made"),
        ]
    )
    def test_rejected_approval_preserves_pending_task(
        self, _case: str, version: int, effect: str | None, error: str
    ) -> None:
        state = _needs_review()
        if effect is not None:
            state = _command(
                state,
                "AddRule",
                rule={"id": _RULE, "text": "Copy change", "effect": {effect: "copy-change"}, "created_at": _NOW},
            )
        previous = deepcopy(state)
        with pytest.raises(ValidationError, match=error):
            _command(
                state,
                "Approve",
                task=_TASK,
                expected_review=version,
                edited_draft="Revised",
                always=True,
                rule_id=_RULE,
            )
        assert state == previous

    def test_allowance_must_address_the_exact_approved_action(self) -> None:
        state = _needs_review()
        state = _command(
            state, "Approve", task=_TASK, expected_review=0, edited_draft="Revised", always=False, rule_id=_RULE
        )
        assert state["tasks"][0]["draft"] == "Revised"

        with pytest.raises(ValidationError, match="review has changed"):
            _command(state, "AllowReviewedAction", task=_TASK, expected_review=1, action_kind="merge-pr", rule_id=_RULE)

        state = _command(
            state, "AllowReviewedAction", task=_TASK, expected_review=1, action_kind="copy-change", rule_id=_RULE
        )
        assert state["topic"]["rules"] == [
            {
                "id": _RULE,
                "text": "Always allow copy-only changes.",
                "effect": {"Allow": "copy-change"},
                "from_task": _TASK,
                "created_at": _NOW,
            }
        ]
