from typing import Any

from django.db import models

from drf_spectacular.utils import PolymorphicProxySerializer, extend_schema_field
from rest_framework import serializers
from rest_framework_dataclasses.serializers import DataclassSerializer

from products.hogs.backend.facade import api
from products.hogs.backend.facade.contracts import (
    GoalCheckResult,
    HogGoalDirection,
    HogGoalTrendDirection,
    RoutineDetails,
    ServerSearch,
    SourceCandidate,
    SourceProvider,
    SourceServer,
)
from products.tasks.backend.facade.run_config import REASONING_EFFORTS, RuntimeAdapter

_RULE_OPTIONS = api.rule_options()
_SETUP_LIMITS = api.setup_limits()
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


_GOAL_INSIGHT = _object(("short_id", "name"), short_id=_STRING, name=_STRING)
_SETUP = _object(
    ("goals", "sources", "facts", "scouts", "summary"),
    goals={
        "type": "array",
        "items": _object(
            ("text", "insight"),
            text=_STRING,
            insight=_GOAL_INSIGHT,
            better_when={"type": "string", "enum": HogGoalDirection.values},
        ),
    },
    sources={
        "type": "array",
        "items": _object(
            ("connection", "kind", "key", "label"), connection=_STRING, kind=_STRING, key=_STRING, label=_STRING
        ),
    },
    facts={
        "type": "array",
        "items": _object(
            ("text", "source_label", "source_url"), text=_STRING, source_label=_STRING, source_url=_STRING
        ),
    },
    scouts={"type": "array", "items": _object(("name", "instructions"), name=_STRING, instructions=_STRING)},
    summary=_STRING,
)

_SUGGESTION = _variant(
    ("AnswerInChat", "Investigate", "Leave"),
    SortAgain=_object(("message",), message=_ID),
    DraftReply=_object(("draft", "task_title"), draft=_STRING, task_title=_STRING),
    MakeTask=_object(("title",), title=_STRING),
    Setup=_SETUP,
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
_OUTCOME = _variant(
    Reply=_object(("to", "text"), to=_variant(), text=_STRING, at=_TIME, run=_ID, system=_BOOLEAN),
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


class HogBilling(models.TextChoices):
    POSTHOG_GATEWAY = "posthog-gateway", "PostHog credits"
    OWN_SUBSCRIPTION = "own-subscription", "Own subscription"


class HogIconSerializer(serializers.Serializer):
    hedgehog = serializers.CharField(help_text="Portrait name, such as 'classic' or 'wizard'.")
    color = serializers.CharField(help_text="Background color name, such as 'ink' or 'teal'.")


class HogGoalInsightSerializer(serializers.Serializer):
    short_id = serializers.CharField(help_text="Short ID of the saved insight.")
    name = serializers.CharField(help_text="Name of the saved insight.")


class HogGoalTrendSerializer(serializers.Serializer):
    direction = serializers.ChoiceField(choices=HogGoalTrendDirection.choices)
    current = serializers.FloatField(allow_null=True)
    previous = serializers.FloatField(allow_null=True)
    change_pct = serializers.FloatField(allow_null=True, help_text="Relative change. For example, 0.1 means 10%.")
    period_days = serializers.IntegerField(min_value=1)
    checked_at = serializers.DateTimeField()
    reason = serializers.CharField(required=False)


class HogGoalCheckSerializer(DataclassSerializer):
    class Meta:
        dataclass = GoalCheckResult


class HogGoalSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Goal ID.")
    text = serializers.CharField(help_text="What the goal asks for, in the person's words.")
    insight = HogGoalInsightSerializer(
        required=False,
        help_text="Saved insight that measures the goal. Older goals may have no insight.",
    )
    better_when = serializers.ChoiceField(choices=HogGoalDirection.choices)
    trend = HogGoalTrendSerializer(allow_null=True)


class HogFactSourceSerializer(serializers.Serializer):
    url = serializers.CharField(allow_blank=True, help_text="Link to the evidence, or empty for a named source.")
    label = serializers.CharField(help_text="Display name for the evidence link.")


class HogFactProvenanceSerializer(serializers.Serializer):
    author = serializers.CharField(help_text="Who stated the fact, such as 'You' or 'Topic agent'.")
    via = serializers.CharField(
        help_text="Channel the fact came from, such as 'user', 'topic chat' or a connection name."
    )
    at = serializers.DateTimeField(help_text="When the fact was stated.")
    thread = serializers.UUIDField(allow_null=True, required=False, help_text="Conversation thread the fact came from.")
    source = HogFactSourceSerializer(required=False, help_text="Evidence link, when the agent attached one.")


class HogFactSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Fact ID.")
    text = serializers.CharField(help_text="The fact, as one sentence.")
    provenance = HogFactProvenanceSerializer(help_text="Who stated the fact, where and when.")
    superseded_by = serializers.UUIDField(allow_null=True, help_text="ID of the newer fact that replaces this one.")
    invalidated_by = serializers.UUIDField(
        required=False, allow_null=True, help_text="ID of the fact that made this one false."
    )
    withdrawn_at = serializers.DateTimeField(required=False, allow_null=True, help_text="When the fact was withdrawn.")


class HogRuleSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Rule ID.")
    text = serializers.CharField(help_text="The rule, in the person's words.")
    effect = HogRuleEffectField(
        help_text="Allow, Ask, or Deny for an action Hogs can enforce.",
    )
    from_task = serializers.UUIDField(allow_null=True, help_text="Task whose approval created the rule.")
    created_at = serializers.DateTimeField(help_text="When the rule was added.")


class HogContextSourceSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Source link ID.")
    connection = serializers.CharField(help_text="Connection that owns the source, such as 'posthog' or 'github'.")
    kind = serializers.CharField(help_text="Kind of source, such as 'dashboard', 'insight' or 'repository'.")
    key = serializers.CharField(help_text="Identifier of the source in its connection.")
    label = serializers.CharField(help_text="Display name of the source.")


class HogRoutineSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="Routine ID, such as 'workflow-<uuid>'.")
    name = serializers.CharField(help_text="Display name of the routine.")
    trigger = serializers.CharField(help_text="When the routine runs, such as 'Every day at 09:00 UTC'.")
    backend = serializers.CharField(help_text="System that runs the routine, such as 'posthog' or 'system'.")
    external_id = serializers.CharField(help_text="ID of the routine in its backend, such as a workflow ID.")
    enabled = serializers.BooleanField(help_text="Whether the routine runs on its trigger.")
    health = HogVariantField(help_text="Last known run health, such as 'Unknown' or 'Ok'.")


class HogBudgetLimitSerializer(serializers.Serializer):
    weekly_usd = serializers.FloatField(
        allow_null=True, min_value=0, help_text="Weekly limit in US dollars. Null means no limit."
    )


class HogBudgetSerializer(serializers.Serializer):
    spent_usd = serializers.FloatField(help_text="Measured spend this week in US dollars.")
    limit_usd = serializers.FloatField(allow_null=True, help_text="Weekly limit in US dollars, or null for no limit.")
    complete = serializers.BooleanField(help_text="Whether all runs in this week are measured.")
    week_start = serializers.DateTimeField(help_text="Start of this week, Monday at 00:00 UTC.")
    resets_at = serializers.DateTimeField(help_text="Start of next week, Monday at 00:00 UTC.")


class HogTopicSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Hog ID.")
    name = serializers.CharField(allow_blank=True, help_text="Hog name. Empty for a deleted Hog.")
    mission = serializers.CharField(allow_blank=True, help_text="What the Hog works toward.")
    created_at = serializers.DateTimeField(help_text="When the Hog was created.")
    icon = HogIconSerializer(required=False, help_text="Portrait and color of the Hog.")
    goals = HogGoalSerializer(many=True, help_text="Goals under the mission.")
    facts = HogFactSerializer(many=True, help_text="Facts the Hog knows, including replaced ones.")
    rules = HogRuleSerializer(many=True, help_text="Rules the agent follows, in the order they were added.")
    routines = HogRoutineSerializer(many=True, help_text="Routines linked to the Hog.")
    context_sources = HogContextSourceSerializer(many=True, help_text="Sources linked to the Hog.")
    budget = HogBudgetLimitSerializer(help_text="The Hog’s weekly budget.")


class HogMessageOriginSerializer(serializers.Serializer):
    connection = serializers.CharField(help_text="Connection the message came from, such as 'user'.")
    channel = serializers.CharField(allow_blank=True, help_text="Channel in the connection.")
    author = serializers.CharField(help_text="Display name of the author.")
    at = serializers.DateTimeField(help_text="When the message was sent.")


class HogMessageSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Message ID.")
    producer = HogVariantField(help_text="What produced the message, such as 'User', 'System' or a routine.")
    origin = HogMessageOriginSerializer(allow_null=True, help_text="External origin of the message, if any.")
    author = serializers.CharField(help_text="Display name of the author.")
    at = serializers.DateTimeField(help_text="When the message arrived.")
    text = serializers.CharField(allow_blank=True, help_text="Message text, in Markdown.")


class HogPendingQuestionSerializer(serializers.Serializer):
    summary = serializers.CharField(allow_blank=True, help_text="Short summary of the question.")
    reason = serializers.CharField(help_text="Why the agent asks.")
    suggestions = serializers.ListField(child=HogSuggestionField(), help_text="Choices offered to the person.")


class HogReportVerdictSerializer(serializers.Serializer):
    outcome = serializers.CharField(help_text="'Resolved' or 'Dismissed'.")
    reason = serializers.CharField(allow_blank=True, help_text="Why the report was closed.")


class HogReportExternalSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="Report ID in its provider.")
    url = serializers.CharField(required=False, help_text="Link to the report.")


class HogReportSourcesSerializer(serializers.Serializer):
    references = serializers.ListField(child=serializers.CharField(), help_text="IDs of messages the report cites.")
    verdict = HogReportVerdictSerializer(required=False, help_text="How the person closed the report.")
    external = HogReportExternalSerializer(required=False, allow_null=True, help_text="Report in an external system.")
    priority = serializers.CharField(
        required=False, help_text="Report priority, such as 'P1'. Only older reports carry it. Lower sorts first."
    )


class HogSetupCountsSerializer(serializers.Serializer):
    goals = serializers.IntegerField(min_value=0, help_text="Number of goals.")
    sources = serializers.IntegerField(min_value=0, help_text="Number of linked sources.")
    facts = serializers.IntegerField(min_value=0, help_text="Number of facts.")
    scouts = serializers.IntegerField(min_value=0, help_text="Number of scouts.")


class HogSetupAppliedSerializer(serializers.Serializer):
    applied = HogSetupCountsSerializer(help_text="Selected items that this approval added to the Hog.")
    already_present = HogSetupCountsSerializer(help_text="Selected items that the Hog already had at approval.")


class HogThreadSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Thread ID. For a chat thread, the ID of its first message.")
    key = serializers.CharField(
        allow_blank=True, help_text="Thread key. A file review uses 'file-review/<revision>/<path>'."
    )
    subject = serializers.CharField(allow_blank=True, help_text="First line of the thread.")
    summary = serializers.CharField(allow_blank=True, help_text="Current summary of the thread.")
    state = HogThreadStateField(help_text="Thread state: 'Sorting', 'Handled', NeedsYou with a question, or Skipped.")
    review_version = serializers.IntegerField(help_text="Version of the open question. Commands send it back.")
    parent_task = serializers.UUIDField(required=False, allow_null=True, help_text="Task that started the thread.")
    pending_questions = HogPendingQuestionSerializer(
        many=True, required=False, help_text="Questions that wait behind the open one."
    )
    report_sources = HogReportSourcesSerializer(required=False, help_text="Report details, for an agent report.")
    setup_applied = HogSetupAppliedSerializer(required=False, help_text="What happened when the person approved setup.")
    messages = HogMessageSerializer(many=True, help_text="Messages in the thread, oldest first.")
    outcomes = serializers.ListField(child=HogOutcomeField(), help_text="Replies, tasks and facts that came from it.")
    unseen = serializers.BooleanField(help_text="Whether the thread changed since the person opened it.")
    created_at = serializers.DateTimeField(help_text="When the thread started.")
    updated_at = serializers.DateTimeField(help_text="When the thread last changed.")


class HogTaskActionSerializer(serializers.Serializer):
    kind = serializers.CharField(help_text="Kind of action that needs approval, such as 'send-email'.")
    label = serializers.CharField(help_text="What the agent asks to do.")


class HogTaskLogEntrySerializer(serializers.Serializer):
    at = serializers.DateTimeField(help_text="When the entry was written.")
    text = serializers.CharField(help_text="What happened.")


class HogTaskSerializer(serializers.Serializer):
    goal_id = serializers.UUIDField(required=False, help_text="Goal that prompted this investigation.")
    id = serializers.UUIDField(help_text="Task ID.")
    title = serializers.CharField(allow_blank=True, help_text="Task title.")
    column = serializers.ChoiceField(choices=HogTaskColumn.choices, help_text="Board column of the task.")
    added_by = HogVariantField(help_text="Who added the task: 'User', 'Agent', or a Routine with its ID.")
    assignment = HogVariantField(
        required=False,
        allow_null=True,
        help_text="Who does the task, such as 'ChatAnswer', 'Human' or a Routine with its ID.",
    )
    from_thread = serializers.UUIDField(allow_null=True, help_text="Thread that started the task.")
    parent = serializers.UUIDField(required=False, allow_null=True, help_text="Parent task, for a subtask.")
    queued = serializers.BooleanField(help_text="Whether the task waits to start.")
    review_before_start = serializers.BooleanField(help_text="Whether the task waits for approval before it starts.")
    budget_blocked = serializers.BooleanField(
        required=False, help_text="Whether the budget stopped this task from starting."
    )
    review_version = serializers.IntegerField(help_text="Version of the open review. Commands send it back.")
    worker = serializers.CharField(allow_null=True, help_text="Current worker status text, such as 'Revising'.")
    action = HogTaskActionSerializer(allow_null=True, help_text="Action that waits for approval, if any.")
    instructions = serializers.CharField(required=False, allow_blank=True, help_text="Brief the agent works from.")
    input_question = serializers.CharField(
        required=False, allow_null=True, help_text="Question the agent asks the person."
    )
    result = serializers.CharField(allow_null=True, allow_blank=True, help_text="Result text, in Markdown.")
    draft = serializers.CharField(allow_null=True, allow_blank=True, help_text="Draft reply for the person to check.")
    model = serializers.CharField(required=False, help_text="Model the task runs with.")
    log = HogTaskLogEntrySerializer(many=True, help_text="Task history, oldest first.")
    created_at = serializers.DateTimeField(help_text="When the task was added.")
    updated_at = serializers.DateTimeField(help_text="When the task last changed.")


class HogActivitySerializer(serializers.Serializer):
    at = serializers.DateTimeField(help_text="When it happened.")
    actor = HogVariantField(help_text="Who did it: 'User', 'Agent', or an Inbox thread.")
    subject = HogSubjectField(help_text="What changed: 'Topic', or a Task, Thread, Fact or Rule with its ID.")
    text = serializers.CharField(help_text="What happened.")


class HogHistoryEntrySerializer(serializers.Serializer):
    at = serializers.DateTimeField(help_text="When the change happened.")
    kind = HogHistoryKindField(help_text="The change, such as TaskMoved or FactRemoved with its details.")


class HogScoutReportSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="Report ID.")
    title = serializers.CharField(help_text="Report title.")
    summary = serializers.CharField(allow_blank=True, help_text="Report summary.")
    filed_at = serializers.DateTimeField(help_text="When the scout filed the report.")


class HogScoutSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="Scout ID.")
    skill_name = serializers.CharField(help_text="Skill the scout runs.")
    name = serializers.CharField(help_text="Display name of the scout.")
    enabled = serializers.BooleanField(help_text="Whether the scout runs.")
    reports = HogScoutReportSerializer(many=True, help_text="Reports the scout filed.")


class HogTopicStateSerializer(serializers.Serializer):
    topic = HogTopicSerializer(help_text="Name, mission and knowledge of the Hog.")
    archived = serializers.BooleanField(help_text="Whether the Hog is archived.")
    deleted = serializers.BooleanField(help_text="Whether the Hog is deleted.")
    archived_threads = serializers.ListField(child=serializers.UUIDField(), help_text="IDs of archived threads.")
    deleted_files = serializers.DictField(
        child=serializers.IntegerField(), help_text="Deleted file paths, with the revision at deletion."
    )
    removed_facts = serializers.DictField(child=HogFactSerializer(), help_text="Removed facts, by ID.")
    removed_rules = serializers.DictField(
        child=HogRemovedRuleField(), help_text="Removed rules, by ID: [removed at, position, rule]."
    )
    threads = HogThreadSerializer(many=True, help_text="Chat threads, inbox items and agent reports.")
    tasks = HogTaskSerializer(many=True, help_text="Tasks on the board, including chat answer tasks.")
    activity = HogActivitySerializer(many=True, help_text="Activity log, oldest first.")
    history = HogHistoryEntrySerializer(many=True, help_text="Change history, oldest first.")
    scouts = HogScoutSerializer(many=True, required=False, help_text="Linked scouts, when the Hog has any.")


class HogLiveSerializer(serializers.Serializer):
    threads = serializers.ListField(child=serializers.UUIDField(), help_text="Chat threads with a running reply.")
    tasks = serializers.ListField(child=serializers.UUIDField(), help_text="Tasks with a running run.")


class HogSnapshotSerializer(serializers.Serializer):
    revision = serializers.IntegerField(help_text="Revision of the Hog. A higher revision is newer.")
    state = HogTopicStateSerializer(help_text="Full state of the Hog.")
    live = HogLiveSerializer(help_text="Replies and tasks that run now.")


class HogChangesQuerySerializer(serializers.Serializer):
    cursor = serializers.IntegerField(
        min_value=0,
        max_value=2**63 - 1,
        default=0,
        help_text="Cursor from the previous page. Use 0 for the first load.",
    )
    compact = serializers.BooleanField(
        default=False,
        help_text="Return each changed Hog once, in one page. Use it for the first load.",
    )


class HogChangesSerializer(serializers.Serializer):
    topics = HogSnapshotSerializer(many=True, help_text="Hogs that changed after the cursor, at their latest revision.")
    cursor = serializers.IntegerField(help_text="Cursor for the next request.")
    more = serializers.BooleanField(help_text="Whether more changes wait. Request again with the new cursor.")


def _command(kind: str, description: str, **fields: serializers.Field) -> type[serializers.Serializer]:
    kind_class = extend_schema_field({"type": "string", "const": kind})(
        type(f"Hog{kind}KindField", (serializers.ChoiceField,), {"__module__": __name__})
    )
    kind_field = kind_class(choices=[kind], help_text="Command kind.")
    return type(
        f"Hog{kind}CommandSerializer",
        (serializers.Serializer,),
        {"__doc__": description, "__module__": __name__, "kind": kind_field, **fields},
    )


def _id(help_text: str, **kwargs: Any) -> serializers.UUIDField:
    return serializers.UUIDField(help_text=help_text, **kwargs)


def _text(help_text: str, **kwargs: Any) -> serializers.CharField:
    return serializers.CharField(help_text=help_text, **kwargs)


def _flag(help_text: str, **kwargs: Any) -> serializers.BooleanField:
    return serializers.BooleanField(help_text=help_text, **kwargs)


def _review(help_text: str = "Review version from the task. A stale version is rejected.") -> serializers.IntegerField:
    return serializers.IntegerField(min_value=0, required=False, allow_null=True, help_text=help_text)


class HogSourceLinkSerializer(serializers.Serializer):
    id = _id("Source link ID. Generate a new one.")
    connection = _text("Connection that owns the source, such as 'posthog' or 'github'.")
    kind = _text("Kind of source, such as 'dashboard' or 'repository'.")
    key = _text("Identifier of the source in its connection.")
    label = _text("Display name of the source.")


class HogSetupSelectionsSerializer(serializers.Serializer):
    goals = serializers.ListField(
        child=serializers.IntegerField(min_value=0),
        max_length=_SETUP_LIMITS.goals,
        help_text="Selected goal indices.",
    )
    sources = serializers.ListField(
        child=serializers.IntegerField(min_value=0),
        max_length=_SETUP_LIMITS.sources,
        help_text="Selected source indices.",
    )
    facts = serializers.ListField(
        child=serializers.IntegerField(min_value=0),
        max_length=_SETUP_LIMITS.facts,
        help_text="Selected fact indices.",
    )
    scouts = serializers.ListField(
        child=serializers.IntegerField(min_value=0),
        max_length=_SETUP_LIMITS.scouts,
        help_text="Selected scout indices.",
    )


class HogRoutineBindingSerializer(serializers.Serializer):
    id = _text("Routine ID.")
    name = _text("Display name of the routine.")
    trigger = _text("When the routine runs.")
    backend = _text("System that runs the routine. Only 'posthog' is accepted.")
    external_id = _text("ID of the routine in its backend.")
    enabled = _flag("Whether the routine runs on its trigger.", default=True)


_COMMAND_SERIALIZERS: dict[str, type[serializers.Serializer]] = {
    "CreateTopic": _command(
        "CreateTopic",
        "Create the Hog and post its mission as the first chat message.",
        name=_text("Hog name."),
        mission=_text("What the Hog works toward.", allow_blank=True),
        weekly_usd=serializers.FloatField(
            required=False, allow_null=True, min_value=1, help_text="Weekly limit of at least $1. Null means no limit."
        ),
    ),
    "CreateTopicWithoutSort": _command(
        "CreateTopicWithoutSort",
        "Create the Hog without starting a conversation.",
        name=_text("Hog name."),
        mission=_text("What the Hog works toward.", allow_blank=True),
        weekly_usd=serializers.FloatField(
            required=False, allow_null=True, min_value=1, help_text="Weekly limit of at least $1. Null means no limit."
        ),
    ),
    "RenameTopic": _command("RenameTopic", "Rename the Hog.", name=_text("New name.")),
    "SetTopicIcon": _command(
        "SetTopicIcon", "Change the portrait and color.", icon=HogIconSerializer(help_text="New icon.")
    ),
    "ArchiveTopic": _command("ArchiveTopic", "Archive the Hog and stop its work."),
    "UnarchiveTopic": _command("UnarchiveTopic", "Restore an archived Hog."),
    "DeleteTopic": _command("DeleteTopic", "Delete the Hog and stop its work."),
    "DeleteTask": _command("DeleteTask", "Delete a task.", task=_id("Task to delete.")),
    "ArchiveThread": _command("ArchiveThread", "Archive an inbox item.", thread=_id("Thread to archive.")),
    "DeleteFile": _command("DeleteFile", "Delete a file.", path=_text("Path of the file.")),
    "RestoreFact": _command("RestoreFact", "Restore a removed fact.", fact=_id("Fact to restore.")),
    "RestoreRule": _command("RestoreRule", "Restore a removed rule.", rule=_id("Rule to restore.")),
    "SetReportVerdict": _command(
        "SetReportVerdict",
        "Resolve, dismiss or reopen an agent report.",
        thread=_id("Report thread."),
        outcome=serializers.ChoiceField(
            choices=["Resolved", "Dismissed"], allow_null=True, help_text="Verdict, or null to reopen."
        ),
        reason=_text("Why.", allow_blank=True),
    ),
    "AddConfiguredTask": _command(
        "AddConfiguredTask",
        "Add a task, and start it unless start is false.",
        start=_flag("Start the task now.", default=True),
        id=_id("Task ID. Generate a new one."),
        title=_text("Task title.", allow_blank=True),
        model=_text("Model for the task.", required=False, allow_null=True),
        reasoning_effort=_text("Reasoning effort for the task.", required=False, allow_null=True),
        instructions=_text("Brief for the agent.", required=False, allow_null=True),
        billing=_text("Billing for the task.", required=False, allow_null=True),
        untitled=_flag("Let the agent name the task.", default=False),
        by_agent=_flag("Whether the agent added the task.", default=False),
    ),
    "Answer": _command(
        "Answer",
        "Answer an open question with one of its suggestions.",
        thread=_id("Thread with the question."),
        expected_review=_review("Review version from the thread."),
        suggestion=HogSuggestionField(help_text="The chosen suggestion."),
        task_id=_id("ID for a task the answer may create. Generate a new one."),
    ),
    "Approve": _command(
        "Approve",
        "Approve the action a task waits on.",
        task=_id("Task to approve."),
        expected_review=_review(),
        edited_draft=_text(
            "Edited draft to send instead of the agent's draft.", allow_null=True, allow_blank=True, required=False
        ),
        always=_flag("Also add a rule that allows this kind of action."),
        rule_id=_id("ID for the rule that always creates. Generate a new one."),
    ),
    "DeclineFollowUp": _command(
        "DeclineFollowUp",
        "Decline a follow-up task.",
        task=_id("Task to decline."),
        expected_review=serializers.IntegerField(min_value=0, help_text="Review version from the task."),
    ),
    "SendBack": _command(
        "SendBack",
        "Send a task back to the agent with a note.",
        task=_id("Task to send back."),
        expected_review=_review(),
        note=_text("What to change.", allow_blank=True),
    ),
    "CancelRun": _command("CancelRun", "Stop the run of a task.", task=_id("Task to stop.")),
    "MoveTask": _command(
        "MoveTask",
        "Move a task to another column.",
        task=_id("Task to move."),
        column=serializers.ChoiceField(choices=HogTaskColumn.choices, help_text="Target column."),
    ),
    "StartTask": _command("StartTask", "Start a queued task.", task=_id("Task to start.")),
    "StartTaskWithInput": _command(
        "StartTaskWithInput",
        "Start a task with extra input from the person.",
        task=_id("Task to start."),
        message=_text("Input for the agent.", allow_blank=True),
        model=_text("Model for the run.", allow_null=True, allow_blank=True, required=False),
    ),
    "SetMission": _command(
        "SetMission",
        "Change the mission.",
        mission=_text("New mission.", allow_blank=True),
        expected=_text(
            "Mission the person edited. A different current mission rejects the change.",
            required=False,
            allow_null=True,
            allow_blank=True,
        ),
    ),
    "AddGoal": _command(
        "AddGoal",
        "Add a goal measured by a saved insight.",
        text=_text("What the goal asks for.", max_length=500),
        better_when=serializers.ChoiceField(choices=HogGoalDirection.choices, required=False, default="up"),
        insight_short_id=_text("Short ID of a saved insight in the project.", max_length=12),
    ),
    "SetGoalInsight": _command(
        "SetGoalInsight",
        "Link a saved insight to an existing goal.",
        goal=_id("Goal ID."),
        insight_short_id=_text("Short ID of a saved insight in the project.", max_length=12),
    ),
    "SetGoalDirection": _command(
        "SetGoalDirection",
        "Choose what counts as an improvement for a goal.",
        goal=_id("Goal ID."),
        better_when=serializers.ChoiceField(choices=HogGoalDirection.choices),
    ),
    "RemoveGoal": _command("RemoveGoal", "Remove a goal.", goal=_id("Goal ID.")),
    "ApproveSetup": _command(
        "ApproveSetup",
        "Apply the selected items from the current proposal.",
        thread=_id("Thread with the proposed setup."),
        expected_review=serializers.IntegerField(min_value=0, help_text="Review version from the thread."),
        accepted=HogSetupSelectionsSerializer(help_text="Selected zero-based indices for each group."),
    ),
    "DismissSetup": _command(
        "DismissSetup",
        "Close the proposed setup without applying it.",
        thread=_id("Thread with the proposed setup."),
        expected_review=serializers.IntegerField(min_value=0, help_text="Review version from the thread."),
    ),
    "SetBudget": _command(
        "SetBudget",
        "Set the Hog’s weekly budget.",
        weekly_usd=serializers.FloatField(
            allow_null=True,
            min_value=1,
            help_text="Weekly limit of at least $1. Null means no limit.",
        ),
    ),
    "AddRule": _command("AddRule", "Add a rule.", rule=HogRuleSerializer(help_text="The rule.")),
    "RemoveRule": _command("RemoveRule", "Remove a rule.", rule=_id("Rule to remove.")),
    "AddContextSource": _command(
        "AddContextSource",
        "Link a source.",
        source=HogSourceLinkSerializer(help_text="The source."),
        by_agent=_flag("Whether the agent linked the source.", default=False),
    ),
    "RemoveContextSource": _command("RemoveContextSource", "Unlink a source.", source=_id("Source link to remove.")),
    "ReceiveReport": _command(
        "ReceiveReport",
        "File a report in the inbox.",
        thread=_id("Thread ID for the report."),
        message=_id("Message ID for the report."),
        report_id=_text("Report ID in its provider."),
        title=_text("Report title."),
        summary=_text("Report summary.", allow_blank=True),
        url=_text("Link to the report."),
        at=serializers.DateTimeField(help_text="When the report was filed."),
    ),
    "MarkSeen": _command("MarkSeen", "Mark a thread as seen.", thread=_id("Thread to mark.")),
    "AddFact": _command("AddFact", "Add a fact.", fact=HogFactSerializer(help_text="The fact.")),
    "RemoveFact": _command("RemoveFact", "Remove a fact.", fact=_id("Fact to remove.")),
    "Chat": _command(
        "Chat",
        "Send a chat message.",
        message_id=_id("Message ID. Generate a new one."),
        text=_text("Message text, from 1 to 32000 characters."),
        task_id=_id("ID for the chat answer task. Generate a new one."),
        queue=_flag("Queue the message behind the running reply.", default=False),
    ),
    "SetRoutine": _command(
        "SetRoutine", "Link or update a routine.", routine=HogRoutineBindingSerializer(help_text="The routine.")
    ),
}

HogCommand = PolymorphicProxySerializer(
    component_name="HogCommand",
    serializers=_COMMAND_SERIALIZERS,
    resource_type_field_name="kind",
)


@extend_schema_field(HogCommand)
class HogCommandField(serializers.DictField):
    pass


class HogCommandEnvelopeSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Command ID. Reuse it when you retry the same command.")
    topic = serializers.UUIDField(help_text="Hog the command changes.")
    command = HogCommandField(help_text="The change, tagged by kind.")
    steer = serializers.BooleanField(
        required=False,
        default=False,
        help_text="For a Chat command sent while the Hog is answering: deliver it to the running reply now instead of waiting for the reply to finish.",
    )


class HogCommandsRequestSerializer(serializers.Serializer):
    commands = HogCommandEnvelopeSerializer(many=True, max_length=64, help_text="Commands to apply, in order.")


class HogCommandReceiptSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=HogCommandStatus.choices,
        help_text="'applied' when saved, 'retry' when the Hog is busy, 'rejected' with a reason.",
    )
    id = serializers.UUIDField(help_text="Command ID.")
    topic = serializers.UUIDField(required=False, help_text="Hog the command changed, when applied.")
    revision = serializers.IntegerField(required=False, help_text="Hog revision after the command, when applied.")
    reason = serializers.CharField(required=False, help_text="Why the command was not applied.")

    def to_representation(self, instance: Any) -> dict[str, Any]:
        return {key: value for key, value in super().to_representation(instance).items() if value is not None}


class HogCommandsResponseSerializer(serializers.Serializer):
    results = HogCommandReceiptSerializer(many=True, help_text="One receipt per command, in order.")


class HogTaskMessageSerializer(serializers.Serializer):
    text = serializers.CharField(max_length=32000, help_text="Follow-up message for the task.")
    model = serializers.CharField(
        max_length=255, required=False, allow_null=True, help_text="Model for a new run of the task."
    )


class HogStopSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=["stopped", "stopping", "unavailable"],
        help_text="Whether the runs stopped, are still stopping, or the request could not be saved.",
    )
    reason = serializers.CharField(required=False, help_text="What happened if the runs could not stop immediately.")


class HogTaskAttemptSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Run ID.")
    task_id = serializers.UUIDField(help_text="PostHog task that ran.")
    started_at = serializers.DateTimeField(allow_null=True, help_text="When the run started.")
    finished_at = serializers.DateTimeField(allow_null=True, help_text="When the run finished or stopped.")
    initial = serializers.BooleanField(help_text="Whether the run is the first one of its task.")
    logs = serializers.CharField(allow_blank=True, help_text="Run log as JSON lines.")
    reply = serializers.CharField(allow_null=True, allow_blank=True, help_text="Final answer of the run.")
    followup = serializers.CharField(allow_null=True, allow_blank=True, help_text="Pending follow-up message.")
    followup_text = serializers.CharField(
        allow_null=True, allow_blank=True, help_text="Follow-up the person sent to start this run."
    )
    status = serializers.CharField(help_text="Run status, such as 'in_progress', 'completed' or 'cancelled'.")


class HogTaskConversationSerializer(serializers.Serializer):
    status = serializers.CharField(allow_blank=True, help_text="Status of the latest run.")
    brief = serializers.CharField(allow_blank=True, help_text="Brief the first run started from.")
    attempts = HogTaskAttemptSerializer(many=True, help_text="Runs, oldest first.")


class HogChatModelSerializer(serializers.Serializer):
    runtime_adapter = serializers.ChoiceField(
        choices=RuntimeAdapter.choices, help_text="Runtime that drives this model, such as 'claude' or 'codex'."
    )
    model = serializers.CharField(help_text="Model ID.")
    display_name = serializers.CharField(help_text="Display name of the model.")
    supported_efforts = serializers.ListField(
        child=serializers.ChoiceField(choices=list(REASONING_EFFORTS)),
        help_text="Reasoning efforts the model accepts, in ascending order.",
    )
    cost_multiplier = serializers.CharField(
        allow_null=True, required=False, help_text="Per-token cost against the baseline, such as '2.5x'."
    )
    context_window = serializers.IntegerField(required=False, help_text="Largest context window, in tokens.")
    allowed = serializers.BooleanField(required=False, help_text="Whether the plan may run this model.")


class HogChatModelsSerializer(serializers.Serializer):
    models = HogChatModelSerializer(many=True, help_text="Models the Hog chat may use.")
    selected = serializers.CharField(allow_null=True, help_text="Chosen model, or null for the default.")
    effort = serializers.CharField(allow_null=True, help_text="Chosen reasoning effort, or null for the default.")
    default_model = serializers.CharField(allow_null=True, help_text="Model the first run uses with no selection.")
    default_effort = serializers.CharField(allow_null=True, help_text="Reasoning effort for that default model.")
    billing = serializers.ChoiceField(choices=HogBilling.choices, help_text="How the chat is billed.")


class HogChatModelChoiceSerializer(serializers.Serializer):
    model = serializers.CharField(
        max_length=255,
        allow_null=True,
        required=False,
        default=None,
        help_text="Model to use, or null for the default.",
    )
    billing = serializers.ChoiceField(
        choices=HogBilling.choices,
        allow_null=True,
        required=False,
        default=None,
        help_text="How to bill the chat, or null for PostHog credits.",
    )
    effort = serializers.CharField(
        max_length=255,
        allow_null=True,
        required=False,
        default=None,
        help_text="Reasoning effort, or null for the default.",
    )


class HogArtifactSerializer(serializers.Serializer):
    task = serializers.UUIDField(help_text="Task that produced the file.")
    run = serializers.UUIDField(help_text="Run that produced the file.")
    id = serializers.CharField(help_text="Artifact ID.")
    name = serializers.CharField(help_text="File name.")
    kind = serializers.CharField(help_text="Artifact kind, such as 'output'.")
    size = serializers.IntegerField(allow_null=True, help_text="Size in bytes, if known.")
    content_type = serializers.CharField(allow_null=True, help_text="Media type, if known.")
    updated_at = serializers.CharField(allow_null=True, help_text="When the file was uploaded, if known.")


class HogSourceSearchQuerySerializer(serializers.Serializer):
    q = serializers.CharField(
        max_length=200, allow_blank=True, required=False, default="", help_text="Text to search for."
    )


class HogPostHogSourceQuerySerializer(HogSourceSearchQuerySerializer):
    kinds = serializers.CharField(
        allow_blank=True, required=False, default="", help_text="Comma-separated kinds, such as 'dashboard,insight'."
    )


class RoutineDetailsSerializer(DataclassSerializer):
    manual_run_allowed = serializers.BooleanField(help_text="Whether the person may run the routine now.")
    enabled = serializers.BooleanField(help_text="Whether the workflow runs on its trigger.")
    trigger = serializers.CharField(help_text="When the workflow runs.")

    class Meta:
        dataclass = RoutineDetails


class SourceCandidateSerializer(DataclassSerializer):
    connection = serializers.CharField(help_text="Connection that owns the source.")
    kind = serializers.CharField(help_text="Kind of source.")
    key = serializers.CharField(help_text="Identifier of the source in its connection.")
    label = serializers.CharField(help_text="Display name of the source.")
    detail = serializers.CharField(allow_blank=True, help_text="Extra detail, such as a path.")

    class Meta:
        dataclass = SourceCandidate


class SourceProviderSerializer(DataclassSerializer):
    id = serializers.IntegerField(help_text="Integration ID.")
    provider = serializers.CharField(help_text="Integration kind: 'slack', 'linear', 'jira' or 'gitlab'.")
    name = serializers.CharField(help_text="Display name of the integration.")

    class Meta:
        dataclass = SourceProvider


class SourceServerSerializer(DataclassSerializer):
    host = serializers.CharField(help_text="Host of the connected app.")
    name = serializers.CharField(help_text="Display name of the app.")
    connection = serializers.CharField(help_text="Connection kind.")
    installation_id = serializers.CharField(help_text="Installation ID of the app.")
    tool = serializers.CharField(allow_null=True, help_text="Search tool of the app, if any.")

    class Meta:
        dataclass = SourceServer


class ServerSearchSerializer(DataclassSerializer):
    status = serializers.CharField(
        help_text="Search status: 'ok', 'no_search', 'unreadable', 'upstream_error', or the tool call status, such as 'needs_approval'."
    )
    detail = serializers.CharField(allow_blank=True, help_text="Why the search did not return items.")
    tool = serializers.CharField(allow_null=True, help_text="Tool that ran the search, if any.")
    items = SourceCandidateSerializer(many=True, help_text="Matching sources.")

    class Meta:
        dataclass = ServerSearch
