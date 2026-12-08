from typing import Any

from django.db import models

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from products.hogs.backend.facade import api

_RULE_OPTIONS = api.rule_options()

_STRING: dict[str, Any] = {"type": "string"}

_ID: dict[str, Any] = {"type": "string", "format": "uuid"}

_TIME: dict[str, Any] = {"type": "string", "format": "date-time"}

_INTEGER: dict[str, Any] = {"type": "integer"}

_BOOLEAN: dict[str, Any] = {"type": "boolean"}


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    return {"oneOf": [schema, {"type": "null"}]}


def _object(required: tuple[str, ...] = (), **properties: dict[str, Any]) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = list(required)
    return schema


def _variant(units: tuple[str, ...] = (), **payloads: dict[str, Any]) -> dict[str, Any]:
    unit = {"type": "string", "enum": list(units)} if units else _STRING
    return {"oneOf": [unit, _object(**payloads)]}


_SUGGESTION = _variant(
    ("AnswerInChat", "Investigate", "Leave"),
    SortAgain=_object(("message",), message=_ID),
    DraftReply=_object(("draft", "task_title"), draft=_STRING, task_title=_STRING),
    MakeTask=_object(("title",), title=_STRING),
    GoalProposal=_ID,
    AcceptEvidence=_object(("message",), message=_ID, task=_nullable(_ID), fact=_nullable(_STRING)),
    LinkRepository=_object(("repository",), repository=_STRING, previous=_nullable(_ID)),
    ChooseFileRevision=_object(
        ("path", "current", "candidate", "use_candidate"),
        path=_STRING,
        current=_INTEGER,
        candidate=_INTEGER,
        use_candidate=_BOOLEAN,
    ),
    ResolveFacts=_object(
        ("changed", "other", "resolution"),
        changed=_ID,
        other=_ID,
        resolution={
            "type": "string",
            "enum": ["KeepChanged", "KeepExisting", "KeepBoth", "KeepDependent", "RetireDependent"],
        },
    ),
)

_ACTION = {
    "anyOf": [
        {"type": "string", "enum": list(_RULE_OPTIONS.actions)},
        {"type": "string", "pattern": f"^{_RULE_OPTIONS.reply_action_pattern}$"},
    ]
}

_EFFECT = {
    **_object(Allow=_ACTION, Ask=_ACTION, Deny=_ACTION),
    "minProperties": 1,
    "maxProperties": 1,
    "additionalProperties": False,
}

_MISSION_CHANGE = _object(
    ("id", "kind", "mission"),
    id=_ID,
    kind={"type": "string", "enum": ["mission_set"]},
    mission=_STRING,
)


@extend_schema_field(_MISSION_CHANGE)
class HogMissionChangeField(serializers.JSONField):
    pass


_OUTCOME = _variant(
    Reply=_object(
        ("to", "text"),
        to=_variant(),
        text=_STRING,
        at=_TIME,
        run=_ID,
        system=_BOOLEAN,
        change=_MISSION_CHANGE,
        steps_count={
            **_INTEGER,
            "minimum": 0,
            "description": "Visible tool steps in this run. Zero means no steps. Absent when the count is unavailable.",
        },
        work_duration_seconds={
            **_INTEGER,
            "minimum": 0,
            "description": "Elapsed seconds from run creation to completion or stop, rounded to the nearest second.",
        },
    ),
    Task=_ID,
    Fact=_ID,
)

_THREAD_STATE = _variant(
    NeedsYou=_object(("reason", "suggestions"), reason=_STRING, suggestions={"type": "array", "items": _SUGGESTION}),
    Skipped=_object(reason=_STRING, rule=_nullable(_ID)),
)

_SUBJECT = _variant(Task=_ID, Thread=_ID, Fact=_ID, Rule=_ID, Goal=_ID)

_ID_PAIR: dict[str, Any] = {"type": "array", "items": _ID, "minItems": 2, "maxItems": 2}

_HISTORY_KIND = _variant(
    TaskAdded=_ID,
    TaskUpdated=_ID,
    TaskMoved=_object(("task", "from", "to"), task=_ID, **{"from": _STRING}, to=_STRING),
    TaskApproved=_object(("task", "offer_always"), task=_ID, offer_always=_BOOLEAN),
    FactAdded=_ID,
    FactRemoved=_ID,
    FactSuperseded=_ID_PAIR,
    FactInvalidated=_ID_PAIR,
    GoalAdded=_ID,
    RuleAdded=_ID,
    RuleRemoved=_ID,
    ThreadOpened=_ID,
    ThreadUpdated=_ID,
    ThreadSkipped=_ID,
    MessageReceived=_ID_PAIR,
    TopicUpdated=_ID,
)


@extend_schema_field(_variant())
class HogVariantField(serializers.JSONField):
    pass


@extend_schema_field(_SUGGESTION)
class HogSuggestionField(serializers.JSONField):
    pass


@extend_schema_field(_EFFECT)
class HogRuleEffectField(serializers.JSONField):
    def to_internal_value(self, data: Any) -> dict:
        effect = super().to_internal_value(data)
        if isinstance(effect, dict) and len(effect) == 1:
            name, action = next(iter(effect.items()))
            if isinstance(name, str) and isinstance(action, str) and api.is_rule_effect_supported(name, action):
                return effect
        raise serializers.ValidationError(_RULE_OPTIONS.unsupported_message)


@extend_schema_field(_OUTCOME)
class HogOutcomeField(serializers.JSONField):
    pass


@extend_schema_field(_THREAD_STATE)
class HogThreadStateField(serializers.JSONField):
    pass


@extend_schema_field(_SUBJECT)
class HogSubjectField(serializers.JSONField):
    pass


@extend_schema_field(_HISTORY_KIND)
class HogHistoryKindField(serializers.JSONField):
    pass


@extend_schema_field(
    {
        "type": "array",
        "prefixItems": [_TIME, _INTEGER, {"$ref": "#/components/schemas/HogRule"}],
        "minItems": 3,
        "maxItems": 3,
    }
)
class HogRemovedRuleField(serializers.ListField):
    pass


class HogTaskColumn(models.TextChoices):
    TODO = "Todo", "To do"
    IN_PROGRESS = "InProgress", "In progress"
    NEEDS_YOU = "NeedsYou", "Needs you"
    DONE = "Done", "Done"


class HogCommandStatus(models.TextChoices):
    APPLIED = "applied", "Applied"
    RETRY = "retry", "Retry"
    REJECTED = "rejected", "Rejected"
    CLOSED = "closed", "Closed"


class HogNeedStatus(models.TextChoices):
    OPEN = "open", "Open"
    RESOLVED = "resolved", "Resolved"
    CLOSED = "closed", "Closed"


class HogNeedClosureState(models.TextChoices):
    ANSWERED = "answered", "Answered"
    COVERED = "covered", "Covered"
    WITHDRAWN = "withdrawn", "Withdrawn"
    CLOSED = "closed", "Closed"


class HogBilling(models.TextChoices):
    POSTHOG_GATEWAY = "posthog-gateway", "PostHog credits"
    OWN_SUBSCRIPTION = "own-subscription", "Own subscription"
