from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Annotated, Any, Final, Literal, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, WithJsonSchema
from pydantic.alias_generators import to_camel

from posthog.dataclasses import frozen
from posthog.enums import LabeledStrEnum

from products.access_control.backend.facade.contracts import ObjectAccessRef

from ..logic.traces.turn_timing import SLOW_TRACE_S


class Contract(BaseModel):
    # Without `json_schema_serialization_defaults_required`, fields with defaults generate as optional in TypeScript.
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        frozen=True,
        json_schema_serialization_defaults_required=True,
    )


TraceNodeKind = Literal["trace", "span", "generation", "embedding"]
TRACE_NODE_KINDS: tuple[TraceNodeKind, ...] = get_args(TraceNodeKind)


class TraceNodeStats(Contract):
    cost_usd: float | None
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    latency_ms: float | None


class TraceNode(Contract):
    id: str
    kind: TraceNodeKind
    name: str
    label: str = Field(
        description="The node's name, numbered #1, #2 and so on when nodes in the trace share it, in tree order."
    )
    model: str | None
    stats: TraceNodeStats
    has_error: bool
    children: list["TraceNode"]


class TraceTimelineRow(Contract):
    id: str
    kind: TraceNodeKind
    name: str
    depth: int
    start_ms: float
    duration_ms: float | None
    has_error: bool


class TracePerson(Contract):
    distinct_id: str
    label: str


class TraceGit(Contract):
    branch: str = Field(description="The git branch checked out when the trace ran.")
    repo: str | None = Field(description="The repository as owner/name, or null when the branch's event has none.")


class TraceOverview(Contract):
    id: str
    name: str | None
    created_at: datetime
    session_id: str | None
    totals: TraceNodeStats
    has_error: bool
    error_count: int
    totals_partial: bool = Field(
        description="Whether the token counts, error count and tools were computed from only some of the trace's "
        "events, because the trace has more events than were read or may have started before the time range read."
    )
    cost_and_latency_partial: bool = Field(
        description="Whether the cost and latency were computed from only some of the trace's events, because the "
        "trace may have started before the time range read. Otherwise they cover the whole trace, even when the "
        "token counts are partial."
    )


class Trace(TraceOverview):
    person: TracePerson | None
    tree: list[TraceNode]
    timeline: list[TraceTimelineRow]
    total_ms: float
    thread_node_ids: list[str]
    default_node_id: str
    node_ids_by_alias: dict[str, str]
    git: TraceGit | None = Field(
        description="The branch the trace's work ran on: the latest stamped branch other than main or master, else "
        "the first stamp. Null when no event carries a branch."
    )


class TraceNodeIOKeys(Contract):
    input: str | None
    output: str | None
    tools: str | None


class TraceNodeMetadata(Contract):
    provider: str | None
    temperature: float | None
    session_id: str | None
    prompt_name: str | None
    prompt_version: float | None


class TraceNodeDetailEvent(Contract):
    name: str
    uuid: str
    timestamp: datetime


class TraceNodeEvent(TraceNodeDetailEvent):
    properties: dict[str, Any] = Field(
        description="The event's properties as ingested, including its input and output values."
    )
    io_keys: TraceNodeIOKeys = Field(
        description="Which keys of `properties` hold the node's input, output and tools, or null when it has none."
    )


TraceMessageRole = Literal["system", "user", "assistant", "tool"]
# Unlike a bare Literal, a type alias becomes an OpenAPI component named after the alias. A bare Literal would take a
# name derived from the field, `MediaTypeEnum`, which any other `media_type` field could collide with.
type TraceAttachmentMediaType = Literal["image", "audio", "video", "file"]


class TraceTextPart(Contract):
    kind: Literal["text"]
    text: str = Field(description="The text of the message, as captured.")


class TraceThinkingPart(Contract):
    kind: Literal["thinking"]
    text: str = Field(description="The model's reasoning text.")


class TraceToolCallPart(Contract):
    kind: Literal["toolCall"]
    name: str = Field(description="The name of the called tool, or an empty string when the event has none.")
    args: Any = Field(
        description="The call's arguments, parsed from JSON text when they parse, with JSON text inside them parsed "
        "too. Otherwise the text as captured."
    )
    result: Any | None = Field(
        description="The content of the tool message that answers this call, parsed from JSON text when no number "
        "loses precision in a browser, with JSON text inside it parsed the same way. Null when no tool message "
        "answers the call."
    )


class TraceAttachmentPart(Contract):
    kind: Literal["attachment"]
    media_type: TraceAttachmentMediaType = Field(description="The kind of media, which decides how it is shown.")
    name: str | None = Field(
        description="The file name, or the content item's type for an item that is not known media. Null otherwise."
    )
    mime_type: str | None = Field(description="The MIME type, such as `image/png`, or null when it is not known.")
    url: str | None = Field(
        description="A URL that loads the media: a link or data URI from the event, a project blob URL for offloaded "
        "media, or a data URI built from base64 data. Null when the media cannot be shown or was redacted."
    )


TraceMessagePart = Annotated[
    TraceTextPart | TraceThinkingPart | TraceToolCallPart | TraceAttachmentPart, Field(discriminator="kind")
]


class TraceMessage(Contract):
    id: str = Field(description="An id that is unique within the node, made of the node id, the side and a position.")
    role: TraceMessageRole
    parts: list[TraceMessagePart] = Field(
        description="The message's text, reasoning, tool calls and attachments, in order."
    )
    is_internal: bool = Field(
        description="Whether the message is a tool message, or holds only reasoning and tool calls."
    )
    source_node_id: str | None = Field(
        description="The id of the node whose input or output holds this message, or null when it is not known."
    )


class TraceMessagesSide(Contract):
    kind: Literal["messages"]
    messages: list[TraceMessage] = Field(
        description="The conversation, normalized from the provider's format by the built-in parsers and the "
        "project's custom parsers."
    )


class TraceJsonSide(Contract):
    kind: Literal["json"]
    value: Any = Field(
        description="The side's value for a side that is not a conversation, with JSON text in it parsed when no "
        "number loses precision in a browser. The value as captured when the side could not be normalized."
    )


TraceSideContent = Annotated[TraceMessagesSide | TraceJsonSide, Field(discriminator="kind")]


class TraceNodeContent(Contract):
    input: TraceSideContent = Field(description="The node's input, as messages or as JSON.")
    output: TraceSideContent = Field(description="The node's output, as messages or as JSON.")


PARSER_RECIPE_MAX_SOURCE_LENGTH: Final = 100_000


class TraceParserTestError(Contract):
    source: Literal["existing_recipes", "candidate"] = Field(
        description="Whose parsers failed on the side: the project's saved ones, so the side fails with or without the "
        "parser under test, or the parser under test."
    )
    message: str = Field(description="Why the parsers stopped, such as running out of time or work budget.")


class TraceParserTestSide(Contract):
    needed_fixing: bool = Field(
        description="The side has content that the project's saved parsers leave unparsed, so it renders as raw JSON "
        "or as one message holding its JSON."
    )
    fixed: bool = Field(description="The side needed fixing, and the parser under test makes it recognized.")
    broken: bool = Field(
        description="The project's saved parsers parse the side, and with the parser under test added it is no longer "
        "parsed, for example because the parser uses up the time the side needed."
    )
    error: TraceParserTestError | None = Field(description="Set when parsing the side failed instead of finishing.")


class TraceNodeParserTest(Contract):
    content: TraceNodeContent = Field(
        description="The node's input and output as they would render with the parser under test saved."
    )
    input: TraceParserTestSide
    output: TraceParserTestSide
    passed: bool = Field(
        description="At least one side needed fixing, the parser under test fixes every side that did, and it breaks "
        "no side. Nothing is saved either way."
    )


class TraceNodeDetail(Contract):
    id: str
    kind: TraceNodeKind
    error: str | None
    metadata: TraceNodeMetadata
    event: TraceNodeDetailEvent | None
    content: TraceNodeContent = Field(description="The node's input and output, ready to render.")


class TraceNodeRaw(Contract):
    id: str = Field(description="The node id: the event's uuid, or the trace id for the root node.")
    kind: TraceNodeKind
    event: TraceNodeEvent | None = Field(
        description="The node's event as ingested, or null for a root node whose trace has no `$ai_trace` event."
    )


_JSON_VALUE_VARIANTS: list[dict[str, Any]] = [
    {"type": "object", "additionalProperties": True},
    {"type": "array", "items": {}},
    {"type": "string"},
    {"type": "number"},
    {"type": "boolean"},
]
JSONValue = Annotated[Any, WithJsonSchema({"oneOf": _JSON_VALUE_VARIANTS})]
NullableJSONValue = Annotated[Any, WithJsonSchema({"oneOf": [*_JSON_VALUE_VARIANTS, {"type": "null"}]})]


class TraceNodeDatasetItem(Contract):
    client_item_id: str = Field(
        description="An id that identifies the step among dataset items: the event's uuid, or the trace id for the root."
    )
    source_trace_id: str = Field(description="The id of the trace the step belongs to.")
    source_event_id: str = Field(description="The step's event uuid, or the trace id for the root.")
    source_timestamp: datetime = Field(description="When the trace happened, as given by the timestamp hint.")
    input: JSONValue = Field(description="The step's input value as ingested, or an empty object when it has none.")
    source_output: NullableJSONValue = Field(
        description="The step's output value as ingested, or null when it has none."
    )
    metadata: dict[str, Any] = Field(
        description="The step's custom event properties, without `$` names. Empty for the root."
    )


class EvaluationPassFilters(Contract):
    """HogQL conditions over `$ai_evaluation` events, built from each evaluation's current output config."""

    graded: str  # The run counts toward a pass rate.
    passed: str  # The run passed. Implies `graded`.


# HogQL filter keys that stand in for `EvaluationPassFilters` in a stored filter, so that the stored filter holds no
# evaluation rules and always grades with the current ones. `resolve_evaluation_pass_markers` replaces them at query time.
EVALUATION_GRADED_MARKER = "aiEvaluationGraded()"
EVALUATION_PASSED_MARKER = "aiEvaluationPassed()"


EvaluationOutcome = Literal["pass", "fail", "inconclusive", "unrated"]
EvaluationRollupOutcome = Literal["pass", "fail", "unrated"]


class TraceEvaluationResult(Contract):
    id: str
    evaluation_id: str | None
    evaluation_name: str
    target_node_id: str = Field(
        description="The tree node the result grades: the generation's event uuid, or the trace id for a trace-level result."
    )
    outcome: EvaluationOutcome
    label: str = Field(description='What the result says, such as "True", "0.82", "Positive" or "Skipped".')
    score: float | None = Field(description="The numeric result of a numeric evaluation, null for every other type.")
    reasoning: str | None
    timestamp: datetime
    is_backfill: bool


class TraceNodeEvaluationRollup(Contract):
    node_id: str = Field(description="The tree node the results grade.")
    outcome: EvaluationRollupOutcome = Field(
        description="Fail if any evaluation fails on the node, else pass if any passes, else unrated."
    )


class TraceEvaluationSummary(Contract):
    """Counts the latest run of each evaluation on each node, by when the run started, so re-runs and backfills
    count once. Inconclusive results count as unrated. Computed over the results returned, at most 250."""

    passed: int
    failed: int
    unrated: int
    nodes: list[TraceNodeEvaluationRollup] = Field(description="One entry per node with results, sorted by node id.")


class TraceEvaluationResults(Contract):
    results: list[TraceEvaluationResult]
    summary: TraceEvaluationSummary


class TraceCluster(Contract):
    run_id: str = Field(
        description="The clustering run that put the trace in this cluster. The cluster page is addressed by this id and the cluster id."
    )
    run_at: datetime = Field(description="When the run finished.")
    job_id: str | None = Field(description="The clustering job the run belongs to, null for a run without a job.")
    job_name: str | None
    cluster_id: int = Field(description="The cluster's id within its run. -1 is the run's outliers.")
    title: str | None
    label: str = Field(
        description="The cluster's title, or Outliers for the run's outliers, or Cluster <id> when the run gave it no title."
    )
    description: str | None
    is_outlier: bool = Field(description="The trace fit no cluster in this run.")


class TraceClusters(Contract):
    clusters: list[TraceCluster] = Field(
        description="The clusters that list the trace: for each clustering job, the newest scheduled run that lists it. "
        "Manual runs are left out. Clusters come before outliers, then newest first."
    )


class TraceFeedbackScore(Contract):
    id: str
    name: str | None
    value: str = Field(
        description="The score as text: a string as sent, any other value as compact JSON, such as 0, false or 4.5."
    )
    node_id: str = Field(
        description="The tree node the score targets: the step's event uuid, or the trace id for a trace-level score."
    )
    timestamp: datetime


class TraceFeedbackText(Contract):
    kind: Literal["text"]
    id: str
    text: str
    node_id: str = Field(
        description="The tree node the feedback targets: the step's event uuid, or the trace id for trace-level feedback."
    )
    timestamp: datetime


class TraceSurvey(Contract):
    id: str
    name: str | None = Field(description="Null when the survey no longer exists.")


class TraceThumbsAnswer(Contract):
    kind: Literal["thumbs"]
    question: str
    up: bool


class TraceRatingAnswer(Contract):
    kind: Literal["rating"]
    question: str
    value: str
    scale: int | None
    lower_label: str | None
    upper_label: str | None


class TraceChoiceAnswer(Contract):
    kind: Literal["choice"]
    question: str
    choices: list[str]


class TraceTextAnswer(Contract):
    kind: Literal["text"]
    question: str
    text: str


TraceSurveyAnswer = Annotated[
    TraceThumbsAnswer | TraceRatingAnswer | TraceChoiceAnswer | TraceTextAnswer, Field(discriminator="kind")
]


class TraceSurveyResponse(Contract):
    kind: Literal["survey"]
    id: str
    node_id: str = Field(
        description="The tree node the response targets: the trace id, as a survey response covers the whole trace."
    )
    timestamp: datetime
    survey: TraceSurvey
    answers: list[TraceSurveyAnswer]
    complete: bool = Field(description="False when the user left the survey before its end.")
    unavailable: Literal["survey_not_found", "no_questions"] | None = Field(
        description="Why the answers cannot be shown: the survey was deleted, or it has no questions."
    )


class TraceUnansweredSurvey(Contract):
    survey: TraceSurvey
    timestamp: datetime = Field(description="When the survey was first shown.")


TraceSurveyResponsesStatus = Literal["ok", "failed", "not_permitted"]


TraceFeedbackResponse = Annotated[TraceFeedbackText | TraceSurveyResponse, Field(discriminator="kind")]


class TraceFeedbackSummary(Contract):
    total: int = Field(description="Scores plus responses.")
    thumbs_up: int = Field(description="Thumbs up answers to 2-point survey rating questions.")
    thumbs_down: int = Field(description="Thumbs down answers to 2-point survey rating questions.")


class TraceStepFeedback(Contract):
    node_id: str = Field(
        description="The tree node the entries target: the step's event uuid, or the trace id for trace-level feedback."
    )
    scores: list[TraceFeedbackScore] = Field(description="Oldest first.")
    response_count: int
    total: int = Field(description="Scores plus responses.")


class TraceFeedback(Contract):
    scores: list[TraceFeedbackScore] = Field(description="Oldest first.")
    responses: list[TraceFeedbackResponse] = Field(description="What users said, oldest first.")
    unanswered: list[TraceUnansweredSurvey] = Field(
        description="Surveys shown with the trace and not answered, oldest first."
    )
    survey_responses_status: TraceSurveyResponsesStatus = Field(
        description="ok when survey responses are included, failed when the survey read failed, not_permitted when the token lacks the survey:read and query:read scopes."
    )
    summary: TraceFeedbackSummary
    steps: list[TraceStepFeedback] = Field(description="One entry per node with feedback, sorted by node id.")


class TraceHumanReviewScore(Contract):
    name: str = Field(description="The scorer's name.")
    value: str = Field(
        description="The saved score as a reviewer reads it: option labels joined by commas, a number, or the "
        "scorer's yes or no label."
    )
    label: str = Field(description="The scorer's name and the score together, such as `Tone: 4.5`.")


class TraceHumanReview(Contract):
    reviewed_by: str | None = Field(
        description="The display name of whoever last saved the review, or null when that user was removed."
    )
    reviewed_at: datetime = Field(description="When the review was last saved.")
    comment: str | None = Field(description="The reviewer's reasoning, if any.")
    scores: list[TraceHumanReviewScore] = Field(
        description="Ordered by scorer name. Empty when the review only marks the trace as reviewed."
    )


class TraceReviewQueueAssignment(Contract):
    id: str = Field(description="The review queue's id.")
    name: str = Field(description="The review queue's name.")
    item_id: str = Field(description="The queue item that holds the trace, for moving or removing it.")


class TraceReviewStatus(Contract):
    review: TraceHumanReview | None = Field(
        description="The trace's human review, or null when it has none or the user may not see it."
    )
    queue: TraceReviewQueueAssignment | None = Field(
        description="The review queue the trace waits in, or null when it waits in none the user may see. Saving a review "
        "normally takes the trace out of its queue."
    )


class TraceListItem(TraceOverview):
    default_node_id: str | None = Field(
        description="The step the trace opens on. Null when the totals are partial, because the opening step may be "
        "among the events not read."
    )
    first_error: str | None = Field(
        description="The error text of the trace's earliest failed step that carries one, cut at 200 characters. "
        "Null when no failed step carries error text."
    )
    tools_called: list[str] = Field(
        description="The tools the trace's steps called, each once, in the order first called."
    )
    is_support_trace: bool = Field(description="Whether a support agent ran the trace while impersonating the user.")
    is_slow: bool = Field(
        description=f"Whether the trace took at least {SLOW_TRACE_S:g} seconds, by the same rule as the Slow filter."
    )
    review: TraceReviewStatus | None = Field(
        description="The trace's review and review queue, or null when it has neither that the user may see."
    )


class SessionListItem(Contract):
    """A session and its facts. The facts cover every trace of the session that the AI events retention still holds,
    whatever a list's date range, and at most its 1,000 most recent traces. A session the AI events retention does not
    hold whole is read from the shared events table instead, over fewer of its most recent traces the more such
    sessions a list page holds: from a week before a list's date range to its end, or for a single session from 10
    minutes before its timestamp hint to now."""

    id: str = Field(description="The session id, as sent in `$ai_session_id`.")
    first_seen: datetime = Field(
        description="When the session's first turn started. Send it as the timestamp hint of links into the session."
    )
    last_seen: datetime = Field(description="When the session's last activity ended.")
    duration_ms: float | None = Field(description="Milliseconds from the first turn's start to the last answer.")
    turn_count: int = Field(description="How many traces the session holds, one per turn.")
    totals: TraceNodeStats = Field(
        description="The sum of the session's trace totals. Latency is the total time the user waited, summed over the "
        "turns."
    )
    errored_turns: int = Field(description="How many of the session's turns have an error.")
    totals_partial: bool = Field(
        description="Whether the session holds more traces than were read, so that the first seen time, duration, "
        "turn count, totals and errored turns were computed from only its most recent traces."
    )


class SessionList(Contract):
    items: list[SessionListItem] = Field(description="A page of sessions, by latest activity in range, newest first.")
    next_cursor: str | None = Field(description="The cursor of the next page, or null on the last one.")


class TraceListCounts(Contract):
    total: int = Field(description="How many traces the selection holds, ignoring its quick filter.")
    errors: int = Field(description="How many of them have an error.")
    feedback: int = Field(description="How many of them have user feedback.")
    slow: int = Field(description=f"How many of them took at least {SLOW_TRACE_S:g} seconds.")
    needs_review: int = Field(
        description=f"How many of them have an error or took at least {SLOW_TRACE_S:g} seconds, and have no saved "
        "human review."
    )


class TraceList(Contract):
    items: list[TraceListItem] = Field(description="A page of traces, newest first.")
    counts: TraceListCounts | None = Field(description="The selection's counts, on the first page only.")
    next_cursor: str | None = Field(description="The cursor of the next page, or null on the last one.")
    slow_after_ms: int = Field(
        description="How long a trace runs before it counts as slow, in milliseconds: the rule behind `isSlow`, the "
        "`slow` view and its count."
    )


class TracePreviewMissingReason(LabeledStrEnum):
    TOO_LARGE = "too_large"
    TIMED_OUT = "timed_out"


class TracePreview(Contract):
    trace_id: str = Field(description="The trace the preview belongs to.")
    input: str | None = Field(
        description="The user's message the trace answered, cut at 200 characters. Null when there is nothing to "
        "show, or when it could not be read and `inputMissingReason` says why."
    )
    output: str | None = Field(
        description="The trace's answer, cut at 200 characters. Null when there is nothing to show, or when it could "
        "not be read and `outputMissingReason` says why."
    )
    input_missing_reason: TracePreviewMissingReason | None = Field(
        description="Why `input` is null: `too_large` when the message is too large to preview, `timed_out` when the "
        "page ran out of time before reading it. Set only when `input` is null. Null with a null `input` means there "
        "is nothing to show."
    )
    output_missing_reason: TracePreviewMissingReason | None = Field(
        description="Why `output` is null: `too_large` when the answer is too large to preview, `timed_out` when the "
        "page ran out of time before reading it. Set only when `output` is null. Null with a null `output` means "
        "there is nothing to show."
    )


class TracePreviewList(Contract):
    items: list[TracePreview] = Field(
        description="One preview per requested trace, in the order requested. A trace that is not found previews as "
        "nulls."
    )


class TraceTurnSides(Contract):
    input: TraceSideContent | None = Field(
        description="What the trace added to the conversation: the user's message and what followed it, without the "
        "history earlier turns carry. Null when it could not be read or there is nothing to show."
    )
    output: TraceSideContent | None = Field(
        description="The trace's answer, with the hidden steps that led to it. Null when it could not be read or "
        "there is nothing to show."
    )
    input_missing_reason: TracePreviewMissingReason | None = Field(
        description="Why `input` is null or cut: `too_large` when part of it is too large to read, `timed_out` when "
        "the page ran out of time before reading it. Null with a null `input` means there is nothing to show."
    )
    output_missing_reason: TracePreviewMissingReason | None = Field(
        description="Why `output` is null or cut: `too_large` when part of it is too large to read, `timed_out` when "
        "the page ran out of time before reading it. Null with a null `output` means there is nothing to show."
    )


class TraceTurn(TraceTurnSides):
    trace_id: str = Field(description="The trace the turn belongs to.")


class SessionTurn(TraceListItem):
    wait_slow: bool = Field(description="Whether the user waited 10 seconds or more for the turn's answer.")
    silence_before_ms: int | None = Field(
        description="Milliseconds from the previous turn's answer to this turn's start, when they are a minute or "
        "more. Null for a shorter gap and for the session's first turn."
    )


class SessionTurnPage(Contract):
    items: list[SessionTurn] = Field(
        description="A page of the session's traces, one per turn, oldest first, each read as the traces list reads "
        "it. A turn's input and output are read by trace id from the traces' turns."
    )
    previous_cursor: str | None = Field(description="The cursor of the page before this one, or null on the first.")
    next_cursor: str | None = Field(
        description="The cursor of the next page, or null on the last one. A page read before a cursor always has one."
    )


class TraceTurnList(Contract):
    items: list[TraceTurn] = Field(
        description="One turn per requested trace that was found, in the order requested. A trace that is not found "
        "is left out."
    )


class TracePersonItem(Contract):
    trace_id: str = Field(description="The trace the person belongs to.")
    person: TracePerson | None = Field(
        description="The person the trace ran for, labeled by the project's display name properties or else by "
        "their distinct id. Null when the trace is not found or carries no distinct id."
    )


class TracePeopleList(Contract):
    items: list[TracePersonItem] = Field(description="One item per requested trace, in the order requested.")


class SessionPreview(Contract):
    session_id: str = Field(description="The session the title belongs to.")
    input: str | None = Field(
        description="The session's title: the user's message its first trace answered, cut at 200 characters. The "
        "first trace is the one whose first event came earliest, ties broken by trace id. Null when there is nothing "
        "to show, when the AI events retention no longer holds the session, or when the message could not be read and "
        "`inputMissingReason` says why."
    )
    input_missing_reason: TracePreviewMissingReason | None = Field(
        description="Why `input` is null: `too_large` when the message is too large to preview, `timed_out` when the "
        "page ran out of time before reading it. Set only when `input` is null. Null with a null `input` means there "
        "is nothing to show."
    )


class SessionPreviewList(Contract):
    items: list[SessionPreview] = Field(
        description="One title per requested session, in the order requested. A session that is not found has a null "
        "title."
    )


class SessionPersonItem(Contract):
    session_id: str = Field(description="The session the person belongs to.")
    person: TracePerson | None = Field(
        description="The person the session's first trace ran for, labeled by the project's display name properties or "
        "else by their distinct id. Null when the AI events retention no longer holds the session, or its first trace "
        "carries no distinct id."
    )


class SessionPeopleList(Contract):
    items: list[SessionPersonItem] = Field(description="One item per requested session, in the order requested.")


TraceSentimentLabel = Literal["positive", "neutral", "negative"]


class TraceSentiment(Contract):
    label: TraceSentimentLabel = Field(
        description="The trace's sentiment, from the average of its latest sentiment result per generation. Neutral "
        "when neither positive nor negative beats neutral by a clear margin."
    )
    score: float = Field(description="The average score of the label, from 0 to 1.")


class TraceSentimentItem(Contract):
    trace_id: str = Field(description="The trace the sentiment belongs to.")
    sentiment: TraceSentiment | None = Field(description="Null when the trace is not found or has no sentiment result.")


class TraceSentimentList(Contract):
    items: list[TraceSentimentItem] = Field(description="One item per requested trace, in the order requested.")


class TraceSearchMatch(Contract):
    node_id: str = Field(description="A step whose stored data contains the query. The root's id is the trace id.")
    count: int = Field(
        description="How many times the query occurs in the step's stored inputs, outputs, state, tools, name, model, provider and error, ignoring case. Keys of the stored JSON count too."
    )


class TraceSearchResults(Contract):
    total: int = Field(description="Occurrences of the query across every matching step.")
    matches: list[TraceSearchMatch] = Field(
        description="Matching steps in tree order, the root first. Steps without a match are left out."
    )


TraceSummaryStatus = Literal["pending", "ready", "failed"]
TraceSummaryFailureReason = Literal[
    "trace_not_found", "too_large", "timeout", "provider_error", "not_approved", "access_changed", "error"
]


@frozen
class TraceSummaryJob:
    """What the trace summary job needs to write one summary. Ids only, so the workflow history stays small.
    `requested_at` is when the pending entry the job fills was written."""

    team_id: int
    trace_id: str
    timestamp_hint: datetime | None
    fingerprint: str
    requester_id: int
    requested_at: datetime


class TraceSummaryItem(Contract):
    text: str
    node_id: str | None = Field(description="The step the item refers to, or null when it names none.")


class TraceSummaryContent(Contract):
    title: str
    bullets: list[TraceSummaryItem]
    notes: list[TraceSummaryItem] = Field(description="Details worth a second look, or empty.")
    flow: str = Field(description="The main steps of the trace as a small text diagram.")
    model: str = Field(description="The model that wrote the summary.")
    generated_at: datetime


class TraceSummaryFailure(Contract):
    reason: TraceSummaryFailureReason
    message: str = Field(description="Why the summary failed, ready to show to the user.")
    retryable: bool = Field(description="Whether a new request could succeed; false when it would fail the same way.")


class TraceSummary(Contract):
    status: TraceSummaryStatus = Field(description="`pending` while the summary is written, then `ready` or `failed`.")
    content: TraceSummaryContent | None = Field(description="The summary when `status` is `ready`, else null.")
    failure: TraceSummaryFailure | None = Field(description="Why it failed when `status` is `failed`, else null.")


@frozen
class TraceSummaryRun:
    """What one run of the trace summary job did, for usage reporting."""

    status: Literal["ready", "failed"]
    failure_reason: TraceSummaryFailureReason | None
    duration_ms: int
    input_characters: int
    model: str
    was_sampled: bool
    distinct_id: str
    groups: dict[str, str]


class TracePullRequest(Contract):
    repo_owner: str = Field(description="The owner of the pull request's repository.")
    repo_name: str = Field(description="The name of the pull request's repository.")
    number: int = Field(description="The pull request number.")
    title: str | None = Field(description="The pull request title, or null when the synced data has none.")


class TracePullRequestLookup(Contract):
    pull_request: TracePullRequest | None = Field(
        description="The pull request the trace's git branch belongs to, ranked by engineering analytics, or null "
        "when the trace has no branch, the project has no GitHub source, or no pull request matches."
    )


MAX_DISTRIBUTED_TRACE_CANDIDATES: Final = 20
_DISTRIBUTED_TRACE_ID_DESCRIPTION: Final = (
    "The distributed trace, as lowercase hex. Tracing stores at least one span of it."
)


class DistributedTraceLink(Contract):
    trace_id: str = Field(description=_DISTRIBUTED_TRACE_ID_DESCRIPTION)


class StepDistributedTraceLink(Contract):
    node_id: str = Field(description="The tree node of the step: its event uuid.")
    trace_id: str = Field(description=_DISTRIBUTED_TRACE_ID_DESCRIPTION)
    span_id: str | None = Field(
        description="The step's span in that trace, as lowercase hex. Null when the step sent no valid span id."
    )


class TraceDistributedTraces(Contract):
    trace: DistributedTraceLink | None = Field(
        description="The distributed trace the AI trace as a whole links to: its own id when Tracing stores it, else "
        "its trace event's, else the earliest step's that Tracing stores. Null when none holds spans or the viewer "
        "cannot view Tracing."
    )
    steps: list[StepDistributedTraceLink] = Field(
        description=f"One link per step whose distributed trace Tracing stores, in time order. At most "
        f"{MAX_DISTRIBUTED_TRACE_CANDIDATES} distinct traces are checked per AI trace: the AI trace's own, its trace "
        "event's, then its steps' by time."
    )


TraceExportStatus = Literal["pending", "complete", "failed"]
TRACE_EXPORT_STATUSES: tuple[TraceExportStatus, ...] = get_args(TraceExportStatus)


class TraceExport(Contract):
    id: int = Field(description="The export id, used to read its status and download the file.")
    status: TraceExportStatus = Field(description="Whether the file is still being written, ready, or failed.")
    filename: str = Field(description="The name the downloaded JSON file gets.")
    created_at: datetime = Field(description="When the export was requested.")
    expires_after: datetime | None = Field(description="When the file is deleted.")
    exception: str | None = Field(description="Why the export failed, null unless status is failed.")


class TraceExportFile(Contract):
    trace: Trace = Field(description="The trace as the trace endpoint returns it.")
    truncated: bool = Field(
        description="True when the trace has more events than an export reads. The file then holds the earliest "
        "events only, and leaves out the later steps."
    )
    nodes: list[TraceNodeRaw] = Field(
        description="Every node with its event as ingested: the root first, then the tree in pre-order."
    )


AttentionReason = Literal["errored", "silent", "worse"]
# `any` matches an evaluation with at least one reason.
AttentionFilter = Literal["any", "errored", "silent", "worse"]
BucketStatus = Literal["none", "dip", "normal"]
Interval = Literal["hour", "day"]
ChangeUnit = Literal["pp", "points"]


class PassFailCounts(Contract):
    passed: int
    failed: int


class ScoreScale(Contract):
    min: float
    max: float


class ScoreDistribution(Contract):
    mean: float
    scale: ScoreScale | None = Field(description="The configured score bounds, or null when the evaluation sets none.")


class PassRateSummary(Contract):
    kind: Literal["pass_rate"]
    passed: int
    failed: int
    previous: PassFailCounts | None = Field(
        description="Counts in the previous period, or null when it graded too few to compare."
    )
    score: ScoreDistribution | None = Field(description="The score of numeric evaluations with a passing rule.")


class ScoreSummary(Contract):
    kind: Literal["score"]
    score: ScoreDistribution | None = Field(description="Null when the current period scored nothing.")
    previous_mean: float | None


class CategoryCount(Contract):
    key: str
    label: str
    count: int
    previous_share: float | None = Field(
        description=(
            "Percentage of the previous period's graded runs with this category, or null when it graded too few to compare."
        )
    )


class CategoriesSummary(Contract):
    kind: Literal["categories"]
    multiple: bool
    categories: list[CategoryCount] = Field(description="Sorted by count, most frequent first.")
    no_categories_count: int = Field(description="Multiple-selection runs that returned no category.")


class SentimentSummary(Contract):
    kind: Literal["sentiment"]
    positive: int
    neutral: int
    negative: int
    previous_negative_share: float | None


ResultSummary = Annotated[
    PassRateSummary | ScoreSummary | CategoriesSummary | SentimentSummary, Field(discriminator="kind")
]


class ResultChange(Contract):
    value: float = Field(description="Signed difference against the previous period, rounded for display.")
    unit: ChangeUnit
    subject: str | None = Field(description="What changed when it is not the headline, such as a category label.")


class EvaluationResultTrend(Contract):
    values: list[float | None] = Field(
        description="Headline value per bucket, aligned with the overview's `buckets`. Null where nothing was graded."
    )
    volume: list[int] = Field(description="Graded runs per bucket.")


class EvaluationResult(Contract):
    id: str
    name: str
    directory_name: str | None
    evaluation_type: str
    output_type: str
    enabled: bool
    status_reason: str | None = Field(
        description="Why the evaluation stopped with an error, as an evaluation status reason, or null when it has none."
    )
    created_by: str | None
    graded_count: int
    previous_graded_count: int | None = Field(description="Graded runs in the previous period, or null when none.")
    not_applicable_count: int
    skipped_count: int = Field(description="Runs skipped before scoring.")
    last_run_at: datetime | None = Field(description="The latest graded run in the current or previous period.")
    summary: ResultSummary
    trend: EvaluationResultTrend
    change: ResultChange | None = Field(description="Change against the previous period, or null when not comparable.")
    low_evidence: bool
    attention_reasons: list[AttentionReason]
    bucket_status: list[BucketStatus] = Field(
        description="Each bucket against the previous period. A bucket with too few graded runs to judge is never a dip."
    )
    tracked_category: str | None = Field(description="Key of the category a categorical evaluation's trend follows.")
    urgency_rank: int = Field(
        description="Position in the default urgency order: errored, then worse by how much worse, then silent, "
        "then running evaluations by graded volume, then disabled ones and ones without results. 0 is the most urgent."
    )


class PeriodComparison(Contract):
    """The same figure for both periods, over only the evaluations with results in both."""

    current: float
    previous: float


class PassRateOverviewEntry(Contract):
    evaluation_id: str
    rate: float
    low_evidence: bool


class PassRateOverview(Contract):
    entries: list[PassRateOverviewEntry] = Field(
        description="Pass rate evaluations with results in the period, paused ones included, lowest rate first."
    )
    median: float | None = Field(description="Median of the per-evaluation pass rates without low evidence.")
    median_comparison: PeriodComparison | None = Field(
        description="Median pass rate in each period, over evaluations with results in both. Null when none has."
    )


class OverviewSentiment(Contract):
    evaluation_id: str
    negative_share: float
    previous_share: float | None


class OverviewTotals(Contract):
    graded: int
    graded_comparison: PeriodComparison | None = Field(
        description="Graded runs in each period, over evaluations with results in both. Null when none has."
    )
    graded_trend: list[int]
    sentiment: OverviewSentiment | None


class AttentionCounts(Contract):
    """How many evaluations in the scope need attention, before the attention filter applies."""

    needs_attention: int = Field(description="Evaluations with at least one attention reason.")
    errored: int
    silent: int
    worse: int


class OverviewPeriodFields(Contract):
    start: datetime = Field(description="Start of the period, in the project's timezone.")
    end: datetime = Field(description="End of the period, exclusive.")


class EvaluationsOverview(OverviewPeriodFields):
    previous_start: datetime
    previous_end: datetime = Field(
        description="End of the previous period. While the current period runs, the previous one stops at the same "
        "point, so both cover the same length of time."
    )
    interval: Interval = Field(description="`hour` for a period of two days or less, else `day`.")
    buckets: list[datetime] = Field(
        description="Start of each bucket, in the project's timezone. Every series is aligned with it. The first "
        "bucket can start before `start`."
    )
    evaluations: list[EvaluationResult] = Field(
        description="The evaluations in the scope, only those that match the attention filter when one is set."
    )
    totals: OverviewTotals = Field(
        description="Totals over the listed evaluations' results in the period, paused ones included."
    )
    pass_rate_overview: PassRateOverview
    attention_counts: AttentionCounts


class EvaluationRun(Contract):
    timestamp: datetime
    outcome: Literal["passed", "failed", "not_applicable"] | None = Field(
        description="not_applicable when the evaluator found the run does not apply. Null when the evaluation has no "
        "passing rule, or the run was not graded by it."
    )
    reasoning: str | None = Field(description="The evaluator's reasoning, cut to about 1,000 characters.")
    target_event_id: str | None = Field(description="The generation the run graded. Null for trace and session runs.")
    trace_id: str | None
    score: float | None = Field(description="The score a numeric run gave. Null for other runs.")
    categories: list[str] = Field(description="The category keys a categorical run chose. Empty for other runs.")
    sentiment: str | None = Field(description="The label a sentiment run gave. Null for other runs.")


class EvaluationRuns(Contract):
    results: list[EvaluationRun] = Field(description="Newest first.")


class ScoreBucket(Contract):
    label: str
    count: int


class ScoreHistogram(Contract):
    scale: ScoreScale
    buckets: list[ScoreBucket] = Field(
        description="One bucket per integer on a small integer scale, else ten equal buckets across the scale."
    )


EvaluationUnitKind = Literal["generation", "trace", "session"]
PreviewOutcome = Literal["pass", "fail", "na", "error"]


@frozen
class EvaluationPreviewSettle:
    """How an unsaved trace or session evaluation waits for a unit to settle, as far as a preview reads it."""

    strategy: Literal["fixed_window", "inactivity"] | None = None
    window_seconds: int | None = None
    quiet_period_seconds: int | None = None


@frozen
class EvaluationPreviewScope:
    """Which traffic an unsaved evaluation would run on."""

    target: EvaluationUnitKind
    conditions: Sequence[Mapping[str, Any]]
    settle: EvaluationPreviewSettle


@frozen
class EvaluationTrafficSample:
    """One unit an unsaved evaluation would run on, previewed from its latest generation."""

    sample_id: str
    sample_type: EvaluationUnitKind
    trace_id: str | None
    timestamp: datetime
    input_preview: str
    output_preview: str


@frozen
class JudgeModel:
    provider: str
    model: str
    provider_key_id: str | None


@frozen
class UnsavedJudge:
    """An LLM judge that is not saved yet, already validated the way saving validates it."""

    evaluation_config: Mapping[str, Any]
    output_type: Literal["boolean", "numeric", "categorical"]
    output_config: Mapping[str, Any]
    model: JudgeModel | None


@frozen
class EvaluationTestResult:
    """What an unsaved evaluation returned for one unit."""

    sample_id: str
    sample_type: EvaluationUnitKind
    event_uuid: str | None
    trace_id: str | None
    input_preview: str
    output_preview: str
    result: bool | None
    score: float | None
    categories: list[str] | None
    reasoning: str | None
    error: str | None
    outcome: PreviewOutcome | None


class JudgeModelError(Exception):
    """The judge's model settings name a provider key it cannot use."""


class JudgeTestAlreadyRunningError(Exception):
    """This user's previous judge test has not finished."""


@frozen
class EvalSuggestionsPlan:
    """The teams the weekly eval suggestions run covers, and how many run at once."""

    team_ids: list[int]
    max_concurrent_teams: int


@frozen
class EvalSuggestionRun:
    id: UUID
    trigger: str
    created_at: datetime
    completed_at: datetime | None


@frozen
class EvalSuggestion:
    id: UUID
    kind: str
    status: str
    applies: bool
    template_key: str
    headline: str
    outcome: str
    reason: str
    observation: str
    observation_scope: str
    draft: Mapping[str, Any]
    filters: Sequence[Mapping[str, Any]]
    rollout_percentage: float
    measured_failure_rate: float | None
    sample_size: int | None
    evidence: Sequence[Mapping[str, Any]]
    estimated_weekly_runs: int | None
    estimated_weekly_cost_usd: float | None
    judge_model: str
    created_evaluation: UUID | None
    target_evaluation: UUID | None
    target_evaluation_name: str | None
    fix_problem: str | None
    similar_evaluation: UUID | None
    similar_evaluation_name: str | None
    dismiss_reason: str | None
    created_at: datetime


@frozen
class EvalSuggestionList:
    run: EvalSuggestionRun | None
    pending: bool
    results: list[EvalSuggestion]


@frozen
class EvalSuggestionSettings:
    enabled: bool


@frozen
class EvalSuggestionAcceptEstimate:
    target: str
    units: int
    window_start: datetime | None
    window_end: datetime | None
    judge_model: str | None
    estimated_cost_usd: float | None


@frozen
class EvalSuggestionAccepted:
    suggestion: EvalSuggestion
    evaluation_id: UUID
    backfill_id: UUID | None
    backfill_units: int | None
    # A repeat returns the evaluation the first accept created, which can have been restricted since.
    evaluation_access: ObjectAccessRef


class EvalSuggestionNotFoundError(Exception):
    """No suggestion with this id in the team, or it names an evaluation the user cannot read."""


class TraceMetricKey(LabeledStrEnum):
    COST = "cost"
    USERS = "users"
    SESSIONS = "sessions"
    TRACES = "traces"
    ERROR_RATE = "error_rate"
    P95_LATENCY = "p95_latency"


class TraceMetricChangeUnit(LabeledStrEnum):
    PERCENT = "percent"
    POINTS = "points"
    SECONDS = "seconds"


class TraceMetricChangeTone(LabeledStrEnum):
    GOOD = "good"
    BAD = "bad"
    NEUTRAL = "neutral"


class TraceMetricStatus(LabeledStrEnum):
    OK = "ok"
    NOT_SET_UP = "not_set_up"


class TraceMetricBucketSize(LabeledStrEnum):
    HOUR = "hour"
    DAY = "day"


class TraceMetricLatencyQuantiles(Contract):
    p50_seconds: float = Field(description="The median trace latency, in seconds.")
    p99_seconds: float = Field(description="The 99th percentile trace latency, in seconds.")


class TraceMetricTile(Contract):
    key: TraceMetricKey = Field(description="The metric this tile shows.")
    label: str = Field(description="The metric's display name.")
    value: float | None = Field(
        description="The metric over the date range. Cost is in USD, error rate is a fraction from 0 to 1, p95 latency "
        "is in seconds. Null when the range has nothing to compute it from."
    )
    previous: float | None = Field(
        description="The metric over the period of the same length right before the date range, or null."
    )
    change: float | None = Field(
        description="How far the value moved from the previous period, in `changeUnit`. Null when either side is null, "
        "or when a percent change has a previous value of zero."
    )
    change_unit: TraceMetricChangeUnit = Field(description="The unit of `change`.")
    change_tone: TraceMetricChangeTone = Field(
        description="Whether the change is good or bad news. A rising error rate or p95 latency is `bad` and a falling "
        "one `good`. Every other metric, and no change, is `neutral`."
    )
    status: TraceMetricStatus = Field(
        description="`not_set_up` when the project has traces in the range but none carries the data this metric "
        "needs, such as no cost, no latency, no session or no identified user."
    )
    docs_url: str | None = Field(
        description="The docs page that explains how to capture this metric. Set only when `status` is `not_set_up`."
    )
    setup_label: str | None = Field(
        description="The text of the link to `docsUrl`, such as Identify users. Set only when `status` is `not_set_up`."
    )
    detail: str | None = Field(
        description="One line about the value, such as the number of errored traces. Null on the p95 latency tile, "
        "which has `latencyQuantiles` instead, and when the range has nothing to compute it from."
    )
    latency_quantiles: TraceMetricLatencyQuantiles | None = Field(
        description="The p50 and p99 trace latency over the date range. Set only on the p95 latency tile, and null "
        "when the range has no latency."
    )
    series: list[float | None] = Field(
        description="The metric over the traces that started in each bucket, in the order of `bucketStarts`. Null "
        "where a bucket has nothing to compute it from."
    )
    insight_query: str = Field(
        description="A HogQL query that returns `series`: one row per bucket, with its start in `bucket` and the "
        "metric in `value`. Run it as an SQL insight to explore the same numbers."
    )


LAST_BUCKET_PARTIAL_DESCRIPTION: Final = (
    "Whether the last bucket ends after the date range or after now, so its counts cover only part of it."
)


class TraceMetrics(Contract):
    date_from: datetime = Field(description="The start of the date range.")
    date_to: datetime = Field(description="The end of the date range.")
    previous_date_from: datetime = Field(description="The start of the previous period the tiles compare against.")
    previous_date_to: datetime = Field(description="The end of the previous period, which is `dateFrom`.")
    bucket_size: TraceMetricBucketSize = Field(description="The width of each bucket.")
    bucket_starts: list[datetime] = Field(
        description="The start of each hour or day of the date range in the project's time zone, oldest first, with "
        "no gaps."
    )
    last_bucket_partial: bool = Field(description=LAST_BUCKET_PARTIAL_DESCRIPTION)
    tiles: list[TraceMetricTile] = Field(description="One tile for each metric.")


TRACE_METRICS_RANGE_TOO_LONG_DETAIL = "This range is too long to compute. Try a shorter one."


class TraceMetricsRangeTooLong(Contract):
    detail: str = Field(default=TRACE_METRICS_RANGE_TOO_LONG_DETAIL, description="What went wrong, for a person.")
    code: Literal["range_too_long"] = Field(default="range_too_long", description="A stable code to branch on.")
