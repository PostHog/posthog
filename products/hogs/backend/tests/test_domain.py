from uuid import UUID

import pytest

from rest_framework.exceptions import ValidationError

from products.hogs.backend.domain import transition

TOPIC = UUID("b3000003-0000-4000-8000-000000000001")
NOW = "2026-02-01T04:05:06Z"


def edit(state, command, topic=TOPIC):
    return transition("topic", state, {"id": TOPIC, "topic": topic, "issued_at": NOW, "command": command}, now=NOW)


def test_archive_and_delete_control_future_writes():
    original = edit(None, {"kind": "CreateTopic", "name": "Research", "mission": "Follow up"})
    archived = edit(original, {"kind": "ArchiveTopic"})
    with pytest.raises(ValidationError, match="archived or deleted"):
        edit(archived, {"kind": "Chat", "text": "Question", "message_id": TOPIC, "task_id": TOPIC})
    assert original["archived"] is False
    renamed = edit(archived, {"kind": "RenameTopic", "name": "  Renamed  "})
    active = edit(renamed, {"kind": "UnarchiveTopic"})
    assert active["topic"]["name"] == "Renamed"
    assert [entry["seq"] for entry in active["history"]] == [1, 2, 3, 4]
    deleted = edit(active, {"kind": "DeleteTopic"})
    assert deleted["deleted"] and deleted["topic"]["mission"] == "" and deleted["history"] == []
    with pytest.raises(ValidationError, match="archived or deleted"):
        edit(deleted, {"kind": "UnarchiveTopic"})


def test_envelope_cannot_edit_another_topic():
    state = edit(None, {"kind": "CreateTopic", "name": "Research", "mission": ""})
    with pytest.raises(ValidationError, match="belongs to another Hog"):
        edit(state, {"kind": "DeleteTopic"}, UUID(int=2))
    assert state["deleted"] is False
    with pytest.raises(ValidationError, match="changed in another tab"):
        edit(state, {"kind": "SetMission", "mission": "Grow", "expected": "Stale"})
    assert edit(state, {"kind": "SetMission", "mission": "Grow", "expected": ""})["topic"]["mission"] == "Grow"


def test_task_approval_rejects_a_string_boolean_before_applying_the_action():
    state = edit(None, {"kind": "CreateTopic", "name": "Research", "mission": ""})
    with pytest.raises(ValidationError, match="boolean"):
        edit(state, {"kind": "Approve", "task": TOPIC, "always": "false", "rule_id": TOPIC})
    assert state["topic"]["rules"] == []


def test_invalid_text_cannot_enter_the_topic_or_its_history():
    with pytest.raises(ValidationError, match="Unicode"):
        edit(None, {"kind": "CreateTopic", "name": "\ud800", "mission": ""})


def test_report_rejects_non_ascii_fractional_seconds():
    state = edit(None, {"kind": "CreateTopic", "name": "Research", "mission": ""})
    with pytest.raises(ValidationError, match="timestamp"):
        edit(
            state,
            {
                "kind": "ReceiveReport",
                "thread": TOPIC,
                "message": TOPIC,
                "report_id": "sample",
                "title": "Finding",
                "summary": "Details",
                "url": "",
                "at": "2026-02-01T04:05:06.１２３Z",
            },
        )
