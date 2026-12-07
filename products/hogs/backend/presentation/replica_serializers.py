from typing import Any

from django.db import models

from drf_spectacular.utils import PolymorphicProxySerializer, extend_schema_field
from rest_framework import serializers
from rest_framework_dataclasses.serializers import DataclassSerializer

from products.hogs.backend.facade import api
from products.hogs.backend.facade.contracts import (
    HogChatEditKind,
    HogFactOrigin,
    HogGoalDirection,
    HogGoalPeriod,
    HogGoalProductEffect,
    HogGoalResearchMode,
    HogGoalResearchStatus,
    HogGoalRhythmSource,
    HogGoalRole,
    HogGoalTrendDirection,
    HogGoalTrendUnit,
    HogResearchBasis,
    RoutineDetails,
    ServerSearch,
    SourceCandidate,
    SourceProvider,
    SourceServer,
)
from products.tasks.backend.facade.run_config import REASONING_EFFORTS, RuntimeAdapter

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


class HogBilling(models.TextChoices):
    POSTHOG_GATEWAY = "posthog-gateway", "PostHog credits"
    OWN_SUBSCRIPTION = "own-subscription", "Own subscription"


class HogIconSerializer(serializers.Serializer):
    hedgehog = serializers.CharField(help_text="Portrait name, such as 'classic' or 'wizard'.")
    color = serializers.CharField(help_text="Background color name, such as 'ink' or 'teal'.")


class HogGoalInsightSerializer(serializers.Serializer):
    short_id = serializers.CharField(help_text="Short ID of the saved insight.")
    name = serializers.CharField(help_text="Name of the saved insight.")


class HogGoalWindowSerializer(serializers.Serializer):
    start = serializers.DateField(help_text="First project-local date in the window, inclusive.")
    end = serializers.DateField(help_text="End of the window, exclusive.")


class HogGoalSampleSerializer(HogGoalWindowSerializer):
    value = serializers.FloatField(allow_null=True, help_text="Exact measured value for the window.")
    entrants = serializers.FloatField(allow_null=True, help_text="Funnel entrants, when applicable.")
    converted = serializers.FloatField(allow_null=True, help_text="Funnel entrants who converted, when applicable.")


class HogGoalBaselineSerializer(HogGoalWindowSerializer):
    center = serializers.FloatField(help_text="Median value of the calibration periods.")
    band = serializers.FloatField(help_text="Half-width of the normal range around the median.")
    periods = serializers.IntegerField(help_text="Number of complete calibration periods.")
    representative = HogGoalSampleSerializer(help_text="Observed calibration period nearest the median.")


class HogGoalTrendSerializer(serializers.Serializer):
    state = serializers.ChoiceField(
        choices=HogGoalTrendDirection.choices, help_text="Latest result against the normal range."
    )
    value = serializers.FloatField(allow_null=True, help_text="Most recent complete-period value.")
    unit = serializers.ChoiceField(
        choices=HogGoalTrendUnit.choices,
        allow_null=True,
        required=False,
        help_text="Funnel conversion is a fraction from zero to one.",
    )
    periods_needed = serializers.IntegerField(
        min_value=0, required=False, help_text="Calibration periods needed while learning."
    )
    periods_have = serializers.IntegerField(
        min_value=0, required=False, help_text="Usable calibration periods while learning."
    )
    window = HogGoalWindowSerializer(allow_null=True, help_text="Period measured by the latest check.")
    checked_at = serializers.DateTimeField(help_text="When the result was measured.")
    reason = serializers.CharField(required=False, help_text="Why there is no comparison yet.")


class HogGoalRhythmSerializer(serializers.Serializer):
    period = serializers.ChoiceField(choices=HogGoalPeriod.choices, help_text="Calendar period compared by the check.")
    source = serializers.ChoiceField(choices=HogGoalRhythmSource.choices, help_text="How the cadence was chosen.")


class HogGoalSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Goal ID.")
    text = serializers.CharField(help_text="What the goal asks for, in the person's words.")
    insight = HogGoalInsightSerializer(help_text="Saved insight that measures the goal.")
    role = serializers.ChoiceField(choices=HogGoalRole.choices, help_text="Primary or secondary goal.")
    better_when = serializers.ChoiceField(choices=HogGoalDirection.choices, help_text="Which direction is better.")
    rhythm = HogGoalRhythmSerializer(help_text="Cadence for complete periods.")
    revision = serializers.IntegerField(help_text="Revision of the goal's comparison settings.")
    baseline = HogGoalBaselineSerializer(allow_null=True, help_text="Frozen normal range, once calibrated.")
    baseline_requested = serializers.BooleanField(help_text="Whether the person asked to refresh the normal range.")
    trend = HogGoalTrendSerializer(allow_null=True, help_text="Latest complete-period comparison.")
    flat_periods = serializers.IntegerField(help_text="Consecutive complete periods within the normal range.")
    episode = serializers.UUIDField(allow_null=True, help_text="Identity of the current sustained trend.")
    suggested_rhythm = serializers.ChoiceField(
        choices=HogGoalPeriod.choices, allow_null=True, help_text="A comparison period the person may choose."
    )


class HogGoalComparisonSerializer(serializers.Serializer):
    before = HogGoalSampleSerializer(help_text="Measured period representing the normal range.")
    after = HogGoalSampleSerializer(help_text="Completed window that triggered research.")


class HogGoalSegmentSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="Stable key for the segment.")
    property = serializers.CharField(help_text="Property used to split the insight.")
    value = serializers.JSONField(help_text="Exact scalar value of the property.")
    before = serializers.FloatField(allow_null=True, help_text="Segment value in the reference window.")
    after = serializers.FloatField(allow_null=True, help_text="Segment value in the research window.")
    before_entrants = serializers.FloatField(
        allow_null=True, help_text="Segment funnel entrants in the reference window."
    )
    after_entrants = serializers.FloatField(
        allow_null=True, help_text="Segment funnel entrants in the research window."
    )
    before_converted = serializers.FloatField(
        allow_null=True, help_text="Segment funnel conversions in the reference window."
    )
    after_converted = serializers.FloatField(
        allow_null=True, help_text="Segment funnel conversions in the research window."
    )
    unit = serializers.CharField(help_text="Whether values are ratios, counts or values as measured by the insight.")
    contribution = serializers.FloatField(
        allow_null=True, help_text="Fraction of the total change, for additive measures."
    )
    gap = serializers.FloatField(allow_null=True, help_text="Segment's change minus the change in its complement.")
    level_gap = serializers.FloatField(
        allow_null=True, help_text="Complement value minus segment value in the latest period."
    )
    level_gain = serializers.FloatField(
        allow_null=True,
        help_text="Additional conversions if the segment reached the complement rate, when the counts form a partition.",
    )


class HogPendingGoalResearchSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Stable trigger ID.")
    goal_id = serializers.UUIDField(help_text="Goal being researched.")
    goal_revision = serializers.IntegerField(help_text="Goal revision used for the comparison.")
    episode = serializers.UUIDField(help_text="Trend episode that triggered research.")
    mode = serializers.ChoiceField(choices=HogGoalResearchMode.choices, help_text="Reason research is due.")
    status = serializers.ChoiceField(choices=HogGoalResearchStatus.choices, help_text="Research status.")
    attempts = serializers.IntegerField(min_value=0, required=False, help_text="Number of research attempts.")
    root_trigger_id = serializers.UUIDField(required=False, help_text="Original trigger for a follow-up round.")
    round = serializers.IntegerField(min_value=1, max_value=2, required=False, help_text="Follow-up round.")
    retry_at = serializers.DateTimeField(required=False, help_text="Earliest a later daily check can retry.")
    reason = serializers.CharField(required=False, allow_null=True, help_text="Why research is waiting or closed.")
    proposal_id = serializers.UUIDField(required=False, help_text="Completed proposal that is being measured.")
    comparison = HogGoalComparisonSerializer(help_text="Frozen measurement windows.")
    segments = HogGoalSegmentSerializer(many=True, help_text="Frozen exact measurements by segment.")


class HogGoalEvidenceSerializer(serializers.Serializer):
    what = serializers.CharField(help_text="Measurement shown in the evidence row.")
    period = serializers.CharField(help_text="Windows compared.")
    before = serializers.FloatField(help_text="Value before.")
    after = serializers.FloatField(help_text="Value after.")
    gap = serializers.FloatField(allow_null=True, help_text="Measured gap from the frozen row.")
    unit = serializers.CharField(help_text="Unit of the frozen row: ratio, count, or value.")
    segment_row_id = serializers.CharField(help_text="Frozen segment row.")
    query = serializers.CharField(help_text="Saved insight short ID.")


class HogGoalIdeaSerializer(serializers.Serializer):
    kind = serializers.CharField(help_text="How Hogs routes the idea: ask_person, look_deeper, or change_product.")
    step = serializers.CharField(help_text="Suggested action.")
    segment_key = serializers.CharField(help_text="Frozen segment key.")
    gap = serializers.FloatField(help_text="Observed size of the gap on the frozen row.")
    gap_unit = serializers.CharField(help_text="Unit of the observed gap: ratio, count, or value.")
    gap_label = serializers.CharField(help_text="Person-facing explanation of what the proposed change would do.")
    effect = serializers.ChoiceField(
        choices=HogGoalProductEffect.choices,
        required=False,
        help_text="What a proposed product change is intended to do.",
    )
    secondary_effects = serializers.DictField(
        child=serializers.ChoiceField(choices=["none", "may improve", "may worsen"]),
        help_text="Possible effect by secondary goal ID.",
    )


class HogResearchTaskResultSerializer(serializers.Serializer):
    conclusion = serializers.CharField(help_text="Short conclusion from the follow-up check.")
    details = serializers.CharField(allow_blank=True, help_text="The task's own unverified work, in Markdown.")
    answered = serializers.ChoiceField(choices=["yes", "partly", "no"], help_text="How much the check answered.")
    basis = serializers.ChoiceField(
        choices=HogResearchBasis.choices, required=False, help_text="Evidence for the conclusion."
    )


class HogGoalFindingSerializer(serializers.Serializer):
    trigger_id = serializers.UUIDField(help_text="Research trigger.")
    goal_id = serializers.UUIDField(help_text="Goal researched.")
    scout_run_id = serializers.UUIDField(help_text="Signals Scout run.")
    finding = serializers.CharField(help_text="What the Scout found.")
    cause = serializers.CharField(help_text="The Scout's qualitative explanation.")
    evidence = HogGoalEvidenceSerializer(many=True, help_text="Evidence supporting the finding.")
    not_proven = serializers.CharField(help_text="What the evidence does not establish.")
    details = serializers.CharField(
        required=False, max_length=600, help_text="The Scout's optional supporting reasoning, in Markdown."
    )
    idea = HogGoalIdeaSerializer(allow_null=True, help_text="Optional suggested action.")
    report_id = serializers.UUIDField(allow_null=True, help_text="Linked Inbox report, when verified.")
    question_status = serializers.ChoiceField(choices=["open", "answered", "dismissed"], required=False)
    answer_fact_id = serializers.UUIDField(required=False)
    research_task_id = serializers.UUIDField(required=False)
    check_status = serializers.ChoiceField(choices=["held", "started", "dismissed"], required=False)
    check_reason = serializers.CharField(required=False)
    continuation_id = serializers.UUIDField(required=False, help_text="Research queued in response to this finding.")
    route_reason = serializers.CharField(required=False)
    research_result = HogResearchTaskResultSerializer(required=False, help_text="Result from a follow-up check.")


class HogBuildTaskResultSerializer(serializers.Serializer):
    outcome = serializers.ChoiceField(
        choices=["change_ready", "no_change", "blocked", "incomplete"],
        help_text="What the implementation run produced.",
    )
    reason = serializers.CharField(required=False, help_text="Why the change is blocked, incomplete, or unnecessary.")
    details = serializers.CharField(required=False, help_text="The task's supporting work, in Markdown.")
    pr_url = serializers.URLField(
        required=False, help_text="Verified GitHub pull request for a change ready for review."
    )
    pull_request_state = serializers.ChoiceField(
        choices=["open", "merged", "closed"],
        required=False,
        help_text="Pull request merge state, separate from deployment.",
    )


class HogGoalProposalSerializer(HogGoalIdeaSerializer):
    id = serializers.UUIDField(help_text="Proposal ID.")
    trigger_id = serializers.UUIDField(help_text="Research trigger.")
    goal_id = serializers.UUIDField(allow_null=True, help_text="Goal that prompted the proposal, if any.")
    goal_revision = serializers.IntegerField(allow_null=True, help_text="Goal revision used by a goal proposal.")
    comparison = HogGoalComparisonSerializer(allow_null=True, help_text="Comparison for a goal proposal.")
    gap = serializers.FloatField(allow_null=True, help_text="Observed gap for a goal proposal.")
    where = serializers.CharField(allow_null=True, help_text="Linked repository scope, once selected.")
    status = serializers.ChoiceField(
        choices=["open", "declined", "approved", "ready", "completed", "closed"],
        help_text="Review, implementation and live status.",
    )
    task_id = serializers.UUIDField(allow_null=True, help_text="Board task that implements the proposal.")
    outcome_fact_id = serializers.UUIDField(allow_null=True, help_text="Fact saved on live confirmation.")
    completed_at = serializers.DateTimeField(required=False, help_text="Successful completion time.")
    live_at = serializers.DateTimeField(required=False, help_text="When the person confirmed the change was live.")
    build_result = HogBuildTaskResultSerializer(required=False, help_text="Latest implementation run result.")
    result_thread = serializers.UUIDField(required=False, help_text="Main chat event for the implementation result.")
    measure_trigger = serializers.UUIDField(required=False, help_text="Trigger that measures the result.")


class HogGoalScoutRunSerializer(serializers.Serializer):
    state = serializers.CharField(help_text="Submission, execution or accounting state.")
    submitted_at = serializers.DateTimeField(help_text="When the Hog requested a run.")
    task_run_id = serializers.UUIDField(allow_null=True, help_text="Tasks run identified by reconciliation.")


class HogFactSourceSerializer(serializers.Serializer):
    url = serializers.CharField(allow_blank=True, help_text="Link to the evidence, or empty for a named source.")
    label = serializers.CharField(help_text="Display name for the evidence link.")
    message_id = serializers.UUIDField(required=False, help_text="Owner message that supplied the fact.")


class HogFactProvenanceSerializer(serializers.Serializer):
    author = serializers.CharField(help_text="Who stated the fact, such as 'You' or 'Topic agent'.")
    via = serializers.CharField(help_text="Channel the fact came from, such as 'user', 'chat' or a connection name.")
    at = serializers.DateTimeField(help_text="When the fact was stated.")
    fact_origin = serializers.ChoiceField(
        choices=HogFactOrigin.choices, required=False, help_text="Where the fact came from."
    )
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
    scout_cost_known = serializers.BooleanField(help_text="Whether all Scout costs for this Hog are known.")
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


class HogNeedMcpGrantSerializer(serializers.Serializer):
    gateway_server_id = serializers.UUIDField(help_text="Server to share using the signed-in member's connection.")
    agent = serializers.ChoiceField(choices=["scout", "workflow"], help_text="Built-in agent receiving the grant.")


class HogNeedOptionSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="Option ID. Send this exact value to answer the card.")
    label = serializers.CharField(help_text="Label shown on the card.")
    emphasis = serializers.ChoiceField(
        choices=["primary", "default", "quiet"], help_text="Button emphasis on the card."
    )
    hint = serializers.CharField(required=False, help_text="More detail about what this option does.")
    input = serializers.ChoiceField(
        choices=["text", "note", "draft", "repository", "model", "amount"],
        allow_null=True,
        help_text="Value the person enters or selects, if any.",
    )
    person_only = serializers.BooleanField(help_text="Whether the person must use the card directly.")
    href = serializers.CharField(required=False, help_text="Native connection authorization link, if needed.")
    default_text = serializers.CharField(required=False, help_text="Initial text for a draft input.")
    mcp_grant = HogNeedMcpGrantSerializer(required=False, help_text="Team grant to apply after the person agrees.")


class HogNeedResolutionSerializer(serializers.Serializer):
    option = serializers.CharField(help_text="ID of the chosen option.")
    message = serializers.CharField(help_text="What happened after the choice.")
    answer_message_id = serializers.UUIDField(required=False, help_text="Person message that answered this card.")
    answer_text = serializers.CharField(required=False, help_text="Typed answer when no chat message was created.")
    task_id = serializers.UUIDField(required=False, help_text="Related board task after the choice.")
    task_column = serializers.ChoiceField(
        choices=HogTaskColumn.choices, required=False, help_text="Column of the related task when the answer was saved."
    )


class HogNeedSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Card ID shared by the main timeline and Needs you.")
    kind = serializers.CharField(
        help_text="Kind of question or decision, such as approval for a task waiting to start."
    )
    question = serializers.CharField(
        help_text="Question shown in chat. Task and goal research questions are capped at 200 characters."
    )
    details = serializers.CharField(required=False, help_text="Optional Markdown with what the task or Scout checked.")
    status = serializers.ChoiceField(choices=["open", "resolved", "closed"], help_text="Current status of the card.")
    source = serializers.UUIDField(help_text="ID of the work that produced the card.")
    opened_at = serializers.DateTimeField(help_text="When the card appeared.")
    options = HogNeedOptionSerializer(many=True, help_text="Choices and inputs accepted for this request.")
    resolution = HogNeedResolutionSerializer(required=False, help_text="The recorded choice and what happened.")


class HogThreadSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Thread ID. For a chat thread, the ID of its first message.")
    key = serializers.CharField(
        allow_blank=True, help_text="Thread key. A file review uses 'file-review/<revision>/<path>'."
    )
    subject = serializers.CharField(allow_blank=True, help_text="First line of the thread.")
    summary = serializers.CharField(allow_blank=True, help_text="Current summary of the thread.")
    state = HogThreadStateField(help_text="Thread state: 'Sorting', 'Handled', NeedsYou with a question, or Skipped.")
    need = HogNeedSerializer(required=False, help_text="The request for a person shown in the main timeline.")
    review_version = serializers.IntegerField(help_text="Version of the open question. Commands send it back.")
    parent_task = serializers.UUIDField(required=False, allow_null=True, help_text="Task that started the thread.")
    pending_questions = HogPendingQuestionSerializer(
        many=True, required=False, help_text="Questions that wait behind the open one."
    )
    report_sources = HogReportSourcesSerializer(required=False, help_text="Report details, for an agent report.")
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


@extend_schema_field(
    {
        "oneOf": [
            _object(("recommendation",), recommendation=_STRING),
            _object(("question",), question=_STRING),
        ]
    }
)
class HogInvestigationNextField(serializers.DictField):
    pass


class HogTaskSerializer(serializers.Serializer):
    proposal_id = serializers.UUIDField(required=False, help_text="Goal proposal approved to start this task.")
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
    change = HogMissionChangeField(required=False, help_text="Identity and value of a mission change.")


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
    goal_findings = serializers.DictField(child=HogGoalFindingSerializer(), help_text="Findings by trigger ID.")
    goal_proposals = serializers.DictField(child=HogGoalProposalSerializer(), help_text="Proposals by ID.")
    goal_scout_runs = serializers.DictField(
        child=HogGoalScoutRunSerializer(), help_text="Goal Scout runs by trigger ID."
    )
    pending_goal_research = HogPendingGoalResearchSerializer(many=True, help_text="Goal research due to start.")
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
    scouts = serializers.ListField(child=serializers.UUIDField(), required=False, help_text="Running Scout IDs.")


class HogChatItemKeySerializer(serializers.Serializer):
    thread_id = serializers.UUIDField(allow_null=True, help_text="Chat thread ID. Null for a standalone routine row.")
    item_id = serializers.CharField(help_text="Message, reply, status or routine key as displayed in chat.")


class HogSnapshotSerializer(serializers.Serializer):
    revision = serializers.IntegerField(help_text="Revision of the Hog. A higher revision is newer.")
    state = HogTopicStateSerializer(help_text="Full state of the Hog.")
    live = HogLiveSerializer(help_text="Replies, tasks and Scouts running now.")
    first_unseen = HogChatItemKeySerializer(
        allow_null=True, help_text="First chat item from someone other than you since your last visit."
    )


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
    live_scouts = serializers.DictField(
        child=serializers.ListField(child=serializers.UUIDField()),
        required=False,
        help_text="Current Scout run IDs by Hog ID, independent of the change cursor.",
    )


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
        "Create the Hog and send an optional first chat message.",
        name=_text("Hog name."),
        mission=_text("First chat message. An ongoing mission can be saved from chat.", allow_blank=True),
        weekly_usd=serializers.FloatField(
            required=False, allow_null=True, min_value=1, help_text="Weekly limit of at least $1. Null means no limit."
        ),
    ),
    "CreateTopicWithoutSort": _command(
        "CreateTopicWithoutSort",
        "Create the Hog without starting a conversation.",
        name=_text("Hog name."),
        mission=_text("The draft first message. Send it separately with a Chat command.", allow_blank=True),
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
    "MarkVisited": _command("MarkVisited", "Record the current server time as your visit to this Hog."),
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
        mission=_text(
            "New mission in the person's own words. Keep their pronouns, such as tell me. "
            "Use you if addressing them. Never refer to them as the owner.",
            allow_blank=True,
        ),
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
        text=_text("One clause describing the goal, without numbers.", max_length=90),
        role=serializers.ChoiceField(choices=HogGoalRole.choices, help_text="Primary or secondary goal."),
        better_when=serializers.ChoiceField(choices=HogGoalDirection.choices, help_text="Which direction is better."),
        insight_short_id=_text("Short ID of a saved insight in the project.", max_length=12),
        period=serializers.ChoiceField(
            choices=HogGoalPeriod.choices, allow_null=True, required=False, help_text="Period requested by the person."
        ),
    ),
    "SetGoalInsight": _command(
        "SetGoalInsight",
        "Link a saved insight to an existing goal.",
        goal=_id("Goal ID."),
        insight_short_id=_text("Short ID of a saved insight in the project.", max_length=12),
    ),
    "EditGoal": _command(
        "EditGoal",
        "Save a goal’s text, insight, direction, and optional new rhythm together.",
        goal=_id("Goal ID."),
        text=_text("One clause describing the goal, without numbers.", max_length=90),
        insight_short_id=_text("Short ID of a saved insight in the project.", max_length=12),
        better_when=serializers.ChoiceField(choices=HogGoalDirection.choices),
        period=serializers.ChoiceField(
            choices=HogGoalPeriod.choices, allow_null=True, required=False, help_text="New period chosen by the person."
        ),
    ),
    "DismissGoalRhythm": _command("DismissGoalRhythm", "Dismiss the current rhythm suggestion.", goal=_id("Goal ID.")),
    "SetGoalDirection": _command(
        "SetGoalDirection",
        "Choose what counts as an improvement for a goal.",
        goal=_id("Goal ID."),
        better_when=serializers.ChoiceField(choices=HogGoalDirection.choices),
    ),
    "SetGoalRole": _command(
        "SetGoalRole",
        "Promote a goal and demote the previous primary.",
        goal=_id("Goal ID."),
        role=serializers.ChoiceField(choices=HogGoalRole.choices, help_text="The role for this goal."),
    ),
    "SetGoalRhythm": _command(
        "SetGoalRhythm",
        "Set the goal's comparison period.",
        goal=_id("Goal ID."),
        period=serializers.ChoiceField(choices=HogGoalPeriod.choices, help_text="Period chosen by the person."),
    ),
    "ApproveProposal": _command(
        "ApproveProposal", "Approve a proposal and start its task.", proposal=_id("Proposal ID.")
    ),
    "DeclineProposal": _command("DeclineProposal", "Decline a proposal.", proposal=_id("Proposal ID.")),
    "AcceptGoalBaseline": _command(
        "AcceptGoalBaseline",
        "Use recent complete periods to learn a new normal range.",
        goal=_id("Goal ID."),
    ),
    "RemoveGoal": _command(
        "RemoveGoal",
        "Remove a goal and promote a replacement if needed.",
        goal=_id("Goal ID."),
        promote=serializers.UUIDField(required=False, allow_null=True, help_text="Secondary goal to promote."),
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
        need_id=serializers.UUIDField(required=False, help_text="Reply to this card directly without a model turn."),
    ),
    "ResolveNeed": _command(
        "ResolveNeed",
        "Answer an item in the main chat timeline.",
        need_id=_id("Card ID."),
        option=_text("ID of the selected option."),
        text=serializers.CharField(
            required=False,
            allow_blank=True,
            max_length=32000,
            help_text="Answer, note, edited draft, or repository name.",
        ),
        model=serializers.CharField(required=False, help_text="Available model selected for a retry."),
        weekly_usd=serializers.FloatField(required=False, help_text="New weekly budget, where the choice asks for it."),
    ),
    "StopWork": _command(
        "StopWork",
        "Stop the current work or stop a specific board task.",
        task=serializers.UUIDField(required=False, help_text="Task to stop, or omit to stop active work in the Hog."),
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


@extend_schema_field(
    PolymorphicProxySerializer(
        component_name="HogChatEditCommand",
        serializers={kind: _COMMAND_SERIALIZERS[kind] for kind in HogChatEditKind.values},
        resource_type_field_name="kind",
    )
)
class HogChatEditField(serializers.DictField):
    pass


class HogChatEditSerializer(serializers.Serializer):
    request_id = serializers.UUIDField(help_text="ID for this change. Reuse it when retrying.")
    command = HogChatEditField(help_text="The change requested by the person.")


class HogProposalResponseSerializer(serializers.Serializer):
    proposal_id = serializers.UUIDField(help_text="ID of the open proposal the person answered.")
    approve = serializers.BooleanField(help_text="True to approve. False to decline.")


class HogNeedResponseSerializer(serializers.Serializer):
    need_id = serializers.UUIDField(help_text="Card ID the person is answering.")
    option = serializers.CharField(max_length=32, help_text="An option offered by the card.")


class HogStopWorkSerializer(serializers.Serializer):
    task = serializers.UUIDField(required=False, help_text="A task in this Hog, or omit to stop its active work.")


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
