from copy import deepcopy
from typing import Any

import pytest

from rest_framework.exceptions import ValidationError

from products.hogs.backend.topic_domain import context, tasks

_NOW = "2026-12-01T10:00:00Z"
_TOPIC = "00000000-0000-0000-0000-000000000001"
_FALLBACK = "system:sort-inbox"


@pytest.fixture
def topic_state() -> dict[str, Any]:
    return {
        "topic": {
            "id": _TOPIC,
            "mission": "",
            "goals": [],
            "rules": [],
            "facts": [],
            "context_sources": [],
            "routines": [],
            "fallback": {
                "id": _FALLBACK,
                "backend": "system",
                "external_id": "",
                "enabled": False,
                "watches": [],
            },
            "settings": {"check_facts": True},
        },
        "threads": [],
        "tasks": [],
        "history": [],
        "activity": [],
        "removed_facts": {},
        "removed_rules": {},
    }


def _fact(fact_id: str) -> dict[str, Any]:
    return {
        "id": fact_id,
        "text": fact_id,
        "provenance": {"author": "Alex", "via": "Chat", "thread": None, "at": _NOW},
        "superseded_by": None,
    }


def _rule(rule_id: str) -> dict[str, Any]:
    return {
        "id": rule_id,
        "text": rule_id,
        "effect": {"Skip": {"connection": None, "channel": "archive"}},
        "from_task": None,
        "created_at": _NOW,
    }


def _watch(watch_id: str) -> dict[str, str]:
    return {"id": watch_id, "connection": "example", "kind": "channel", "key": watch_id, "label": watch_id}


def _routine(routine_id: str) -> dict[str, Any]:
    return {
        "id": routine_id,
        "backend": "posthog",
        "external_id": routine_id,
        "name": routine_id,
        "trigger": "Manual",
        "watches": [],
    }


def _apply(topic_state: dict[str, Any], kind: str, **fields: Any) -> None:
    assert context.apply(topic_state, {"kind": kind, **fields}, _NOW)


def test_restoring_replacement_fact_preserves_evidence_chain(topic_state: dict[str, Any]) -> None:
    first, replacement = _fact("first"), _fact("replacement")
    _apply(topic_state, "AddFact", fact=first)
    _apply(topic_state, "AddFact", fact=replacement)
    context.resolve_facts(topic_state, "replacement", "first", "KeepChanged", "User", _NOW)
    _apply(topic_state, "RemoveFact", fact="replacement")

    assert topic_state["topic"]["facts"] == [
        {**_fact("first"), "superseded_by": "replacement"},
        {**_fact("replacement"), "withdrawn_at": _NOW},
    ]
    assert topic_state["removed_facts"] == {"replacement": _fact("replacement")}
    with pytest.raises(ValidationError, match="This fact no longer exists"):
        _apply(topic_state, "RemoveFact", fact="replacement")

    _apply(topic_state, "RestoreFact", fact="replacement")
    assert topic_state["topic"]["facts"] == [
        {**_fact("first"), "superseded_by": "replacement"},
        _fact("replacement"),
    ]
    assert [change["kind"] for change in topic_state["history"]] == [
        {"FactAdded": "first"},
        {"FactAdded": "replacement"},
        {"FactSuperseded": ["first", "replacement"]},
        {"FactRemoved": "replacement"},
        {"FactAdded": "replacement"},
    ]


def test_withdrawn_evidence_can_retire_a_dependent_fact(topic_state: dict[str, Any]) -> None:
    _apply(topic_state, "AddFact", fact=_fact("evidence"))
    _apply(topic_state, "AddFact", fact=_fact("dependent"))
    _apply(topic_state, "RemoveFact", fact="evidence")

    assert context.can_resolve_facts(topic_state, "evidence", "dependent", "RetireDependent")
    assert not context.can_resolve_facts(topic_state, "evidence", "dependent", "KeepChanged")
    context.resolve_facts(topic_state, "evidence", "dependent", "RetireDependent", "User", _NOW)

    assert topic_state["topic"]["facts"] == [{**_fact("dependent"), "invalidated_by": "evidence"}]
    assert topic_state["history"][-1]["kind"] == {"FactInvalidated": ["dependent", "evidence"]}
    with pytest.raises(ValidationError, match="no longer current"):
        context.check_action_evidence(topic_state, {"depends_on_facts": ["dependent"]})


@pytest.mark.parametrize(
    ("action", "held"),
    [({}, True), ({"depends_on_facts": ["under_review"]}, True), ({"depends_on_facts": ["independent"]}, False)],
)
@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("stale", [False, True])
def test_active_or_queued_fact_review_holds_only_dependent_actions(
    topic_state: dict[str, Any], action: dict[str, Any], held: bool, queued: bool, stale: bool
) -> None:
    _apply(topic_state, "AddFact", fact=_fact("independent"))
    _apply(topic_state, "AddFact", fact=_fact("under_review"))
    if not stale:
        _apply(topic_state, "AddFact", fact=_fact("rival"))
    question = {
        "suggestions": [{"ResolveFacts": {"changed": "under_review", "other": "rival", "resolution": "KeepBoth"}}]
    }
    topic_state["threads"] = [
        {
            "state": "Sorting" if queued else {"NeedsYou": question},
            "pending_questions": [question] if queued else [],
        }
    ]
    if held and not stale:
        with pytest.raises(ValidationError, match="Resolve the disputed evidence"):
            context.check_action_evidence(topic_state, action)
    else:
        context.check_action_evidence(topic_state, action)


def test_restore_rule_preserves_precedence_and_exact_expiry(topic_state: dict[str, Any]) -> None:
    for rule_id in ("first", "second", "third"):
        _apply(topic_state, "AddRule", rule=_rule(rule_id))
    assert context.apply(topic_state, {"kind": "RemoveRule", "rule": "second"}, "2026-12-01T10:00:00.000000001Z")
    with pytest.raises(ValidationError, match="already made"):
        _apply(topic_state, "AddRule", rule=_rule("second"))
    with pytest.raises(ValidationError, match="can no longer be restored"):
        context.apply(topic_state, {"kind": "RestoreRule", "rule": "second"}, "2026-12-31T10:00:00.000000001Z")

    assert context.apply(topic_state, {"kind": "RestoreRule", "rule": "second"}, "2026-12-31T10:00:00Z")
    assert [entry["id"] for entry in topic_state["topic"]["rules"]] == ["first", "second", "third"]


def test_repository_retries_preserve_passive_sources_and_watch_owners(topic_state: dict[str, Any]) -> None:
    unrelated = _watch("channel")
    topic_state["topic"]["fallback"]["watches"] = [unrelated]
    _apply(topic_state, "AddContextSource", source=unrelated)
    _apply(topic_state, "SelectGithubRepository", previous=None, id="first", repository="Example/Atlas")
    saved = deepcopy(topic_state)
    _apply(topic_state, "SelectGithubRepository", previous=None, id="duplicate", repository="example/atlas")
    _apply(topic_state, "SelectGithubRepository", previous="stale", id="second", repository="example/app")
    assert topic_state == saved

    _apply(topic_state, "SelectGithubRepository", previous="first", id="second", repository="example/app")
    _apply(topic_state, "RemoveContextSource", source="second")
    assert topic_state["topic"]["context_sources"] == [unrelated]
    assert topic_state["topic"]["fallback"]["watches"] == [unrelated]


def test_acknowledgement_only_clears_the_current_routine_dispatch(topic_state: dict[str, Any]) -> None:
    _apply(topic_state, "SetRoutine", routine=_routine("weekly"))
    routine = topic_state["topic"]["routines"][0]
    routine["uncertain_manual_run"] = "run-2"
    with pytest.raises(ValidationError, match="uncertain run changed"):
        _apply(topic_state, "AcknowledgeRoutineDispatch", routine="weekly", expected="run-1")
    assert routine["uncertain_manual_run"] == "run-2"

    _apply(topic_state, "AcknowledgeRoutineDispatch", routine="weekly", expected="run-2")
    assert "uncertain_manual_run" not in routine
    assert topic_state["activity"][-1]["text"] == "Acknowledged the uncertain run of weekly."


def test_rebinding_routine_invalidates_only_its_waiting_reviews(topic_state: dict[str, Any]) -> None:
    holding = tasks.new_task("holding", "Check report", "User", None, _NOW)
    unrelated = tasks.new_task("unrelated", "Compare report", "User", None, _NOW)
    for task, routine in ((holding, "weekly"), (unrelated, "monthly")):
        task.update(column="NeedsYou", review_before_start=True, assignment={"Routine": routine})
    topic_state["tasks"] = [holding, unrelated]

    _apply(topic_state, "SetRoutine", routine=_routine("weekly"))

    assert holding["review_version"] == 1
    assert holding["column"] == "NeedsYou"
    assert unrelated["review_version"] == 0
    assert topic_state["history"][-1]["kind"] == {"TaskUpdated": "holding"}
