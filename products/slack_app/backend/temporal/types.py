"""Shared dataclasses for PostHog Slack App Temporal workflows.

Living here (and not in the workflow modules) so activities split into this
package can take the inputs dataclass as their typed signature without
creating an import cycle with the workflow modules.
"""

import json
import hashlib
from dataclasses import dataclass, field, fields
from typing import Any, Literal

from pydantic import BaseModel

from posthog.dataclasses import frozen


@dataclass(frozen=True)
class PostHogSlackInboxOnboardingInputs:
    integration_id: int
    # Absent in workflows started before the field existed.
    team_id: int | None = None

    @property
    def properties_to_log(self) -> dict[str, object]:
        return {"team_id": self.team_id, "integration_id": self.integration_id}


@dataclass(frozen=True)
class SlackAppOnboardingInputs:
    integration_id: int
    slack_team_id: str
    slack_user_id: str
    # Spreads a burst of new members over time. Only a fresh run waits; continue_as_new resets it to 0.
    start_delay_seconds: int = 0

    @property
    def properties_to_log(self) -> dict[str, object]:
        return {"slack_team_id": self.slack_team_id, "integration_id": self.integration_id}


@dataclass(frozen=True)
class SlackAppDailySummaryIndexInputs:
    integration_id: int
    slack_team_id: str
    # The people in this workspace whose daily run the sweep is about to start. The index is built when one of them
    # gets the daily summary.
    slack_user_ids: list[str]

    @property
    def properties_to_log(self) -> dict[str, object]:
        return {"slack_team_id": self.slack_team_id, "integration_id": self.integration_id}


@dataclass(frozen=True)
class SlackAppWorkFocusInputs:
    integration_id: int
    slack_team_id: str
    slack_user_id: str
    # Set on a daily run: the previous run time, as epoch seconds. The run reads the messages sent after it.
    since: int | None = None
    # Set on a daily run: the run time the sweep claimed, as epoch seconds. The run sends only while the row still
    # names it, so a retry that a later sweep overtook sends nothing.
    run_at: int | None = None
    start_delay_seconds: int = 0

    @property
    def properties_to_log(self) -> dict[str, object]:
        return {"slack_team_id": self.slack_team_id, "integration_id": self.integration_id}


@frozen
class SlackAppOnboardingMessage:
    """One message of a person's onboarding thread. For an edit, ``ts`` names the message. ``planned``,
    ``root_status`` and ``summarizes_step`` say what to store after it."""

    kind: Literal["root", "step", "ready"]
    text: str
    blocks: list[dict[str, Any]]
    step: str | None = None
    ts: str | None = None
    root_status: str | None = None
    planned: list[str] | None = None
    summarizes_step: bool = False

    @property
    def summary(self) -> str:
        """The label of the activity that sends this message, shown in the Temporal UI."""
        if self.kind == "step" and self.summarizes_step:
            return f"{self.step}: shrink to one line"
        if self.kind == "step":
            return f"{self.step}: show step"
        if self.kind == "root":
            progress, _, _ = (self.root_status or "").partition("\n")
            return f"top message: {progress}"
        return "ready message"


@frozen
class SlackAppOnboardingPlan:
    edits: list[SlackAppOnboardingMessage]
    post: SlackAppOnboardingMessage | None
    finished: bool
    # Shown as the workflow's current details in the Temporal UI.
    status: str = ""

    @property
    def plan_again(self) -> bool:
        # The first step reply goes under the top message, so it needs one more plan after the top post.
        return self.post is not None and self.post.kind == "root"


ONBOARDING_DONE_PLAN = SlackAppOnboardingPlan(edits=[], post=None, finished=True, status="Done")


@frozen
class SlackAppOnboardingMessageInputs:
    setup: SlackAppOnboardingInputs
    message: SlackAppOnboardingMessage


def insight_render_key(insight_id: int) -> str:
    return f"insight:{insight_id}"


@frozen
class SlackUnfurlChartRequest:
    url: str
    title: str
    insight_id: int | None = None
    query: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if (self.insight_id is None) == (self.query is None):
            raise ValueError("Set exactly one of insight_id or query")

    @property
    def render_key(self) -> str:
        if self.insight_id is not None:
            return insight_render_key(self.insight_id)
        return "query:" + hashlib.sha256(json.dumps(self.query, sort_keys=True).encode()).hexdigest()


@frozen
class SlackAppUnfurlChartsWorkflowInputs:
    team_id: int
    integration_id: int
    user_id: int
    slack_user_id: str
    channel: str
    message_ts: str
    unfurl_id: str | None
    source: str | None
    # The cards the webhook already posted, keyed by url. chat.unfurl replaces the unfurls it is
    # given, so the charts go out together with the cards from the first call.
    unfurls: dict[str, Any]
    charts: list[SlackUnfurlChartRequest]
    # Read from settings by the starter, because a workflow body must not read settings.
    export_task_queue: str

    @property
    def properties_to_log(self) -> dict[str, object]:
        return {"team_id": self.team_id, "integration_id": self.integration_id}


@frozen
class SlackUnfurlChartAsset:
    asset_id: int
    # Set for a saved insight so that a worker on the previous version, which reads only insight_id,
    # still decodes the asset during a rolling deploy.
    insight_id: int | None = None
    render_key: str = ""

    def __post_init__(self) -> None:
        # An asset recorded by the previous version has an insight_id and no render_key.
        if not self.render_key and self.insight_id is not None:
            object.__setattr__(self, "render_key", insight_render_key(self.insight_id))


@frozen
class SlackAppUnfurlChartsPrepared:
    distinct_id: str
    assets: list[SlackUnfurlChartAsset]


@frozen
class SlackAppUnfurlChartsPostInput:
    request: SlackAppUnfurlChartsWorkflowInputs
    rendered: list[SlackUnfurlChartAsset]
    elapsed_ms: int


@frozen
class SlackAppForkThreadInputs:
    """The Slack interactivity payload behind a fork menu click, verbatim.

    Passed through rather than parsed at the boundary: the webhook's only job is to ack
    inside Slack's three-second budget, so everything it could read from the payload is
    read in the activity instead. A fork into a channel rebuilds the payload from the
    channel picker's metadata, and names the picked channel in ``target_channel``.
    Without it the fork goes to the clicker's DM.
    """

    payload: dict[str, Any]
    target_channel: str | None = None


@frozen
class PostHogCodeSlackMentionWorkflowInputs:
    event: dict[str, Any]
    integration_id: int
    slack_team_id: str
    # Resolved at routing time: dispatch never reaches this workflow without a
    # PostHog user, on either the ``app_mention`` or the untagged-reply path.
    user_id: int
    # Event that dispatched the workflow
    slack_event_id: str | None = None
    report_implementation_message_ts: str | None = None
    # True when the workflow was started for an untagged thread reply (event type
    # ``message``) rather than an explicit ``app_mention``. The routing layer
    # already verified a ``SlackThreadTaskMapping`` exists before dispatch, but
    # if the mapping is gone by the time the followup activity runs (race with
    # cleanup), we must NOT fall through to the new-task path — the user never
    # tagged us, so kicking off a brand-new agent run would be wrong.
    untagged_followup: bool = False
    # True when the thread's author already confirmed this untagged reply from the
    # ephemeral prompt. The classifier ran before the prompt was posted and the
    # answer is in, so the run skips both on the way back through.
    untagged_followup_confirmed: bool = False
    # True when the workflow was started for a top-level channel message that did not
    # tag the app. Nothing visible happens until the classifier says PostHog can answer
    # it and the author's untagged-message mode allows it.
    untagged_question: bool = False
    # True when the author already accepted the private offer to answer, so the run
    # skips the classifier and the offer on the way back through.
    untagged_question_confirmed: bool = False
    # True when the thread creator let this person join and the message that asked is sent
    # again. The same Slack event already came through once to raise the join prompt.
    thread_join_approved: bool = False
    # Slack sets this on the event envelope for Slack Connect channels. It is
    # threaded through to task run state so customer-facing Slack replies remain
    # approval-gated even when a user's internal-write tier is full-auto.
    is_ext_shared_channel: bool = False
    # Set only on a forked run. The workflow
    # runs against a DM thread — that pair owns the task, the mapping, the answer
    # and every follow-up — but reads its `<slack_thread_context>` from the channel
    # thread the user forked, which these two point at. Unset everywhere else, so
    # the two pairs coincide and the fork branch is invisible.
    fork_source_channel: str | None = None
    fork_source_thread_ts: str | None = None
    # The message the reader forked from. The context block stops here: what was said
    # in the thread afterwards is not what they were looking at when they forked.
    fork_source_message_ts: str | None = None
    # The forked thread's own task, when it had one. Named in the context block so the
    # agent can pull that task's runs, logs and artifacts if the question needs more
    # than the messages.
    fork_source_task_id: str | None = None
    # The first line of the forked thread's opening message. Another person wrote it, so
    # task creation places it inside the attributed context block, never in the request.
    fork_source_title: str | None = None

    @property
    def untagged_confirmed(self) -> bool:
        return self.untagged_followup_confirmed or self.untagged_question_confirmed

    # PostHogClientInterceptor adds ``properties_to_log`` to the exception it captures when an activity or a
    # workflow that takes these inputs fails, which ties the error to the Slack workspace.
    @property
    def properties_to_log(self) -> dict[str, object]:
        return {"slack_team_id": self.slack_team_id, "integration_id": self.integration_id}


def coerce_mention_workflow_inputs(inputs: object) -> PostHogCodeSlackMentionWorkflowInputs:
    """Normalise an activity's ``inputs`` back into the dataclass.

    Temporal's default converter rebuilds the dataclass from the activity's type
    hint, but during a rolling deploy workers can briefly disagree on the
    activity signature and a payload arrives as a raw ``dict``. Reading
    ``inputs.integration_id`` on a dict then raises an opaque ``AttributeError``
    deep in the body. Rebuilding here keeps the flow working across version skew,
    and unknown keys are dropped so a newer sender's extra field doesn't blow up
    an older activity. A payload missing the required fields fails loudly with
    context instead of surfacing as an ``AttributeError``.
    """
    if isinstance(inputs, PostHogCodeSlackMentionWorkflowInputs):
        return inputs
    if isinstance(inputs, dict):
        known = {f.name for f in fields(PostHogCodeSlackMentionWorkflowInputs)}
        try:
            return PostHogCodeSlackMentionWorkflowInputs(**{k: v for k, v in inputs.items() if k in known})
        except TypeError as e:
            raise TypeError(
                "Could not coerce activity inputs into PostHogCodeSlackMentionWorkflowInputs "
                f"(keys={sorted(inputs)}): {e}"
            ) from e
    raise TypeError(
        f"Unexpected activity inputs type {type(inputs).__name__}; "
        "expected PostHogCodeSlackMentionWorkflowInputs or dict"
    )


@dataclass
class SlackAppMentionWorkflowInputs:
    """Conversation-level inputs for the per-thread queue workflow.

    One workflow instance covers one Slack conversation (channel thread or DM
    thread), identified entirely by its workflow ID; individual messages
    arrive as ``new_message`` signals carrying
    ``PostHogCodeSlackMentionWorkflowInputs``. These fields exist only to
    carry state across ``continue_as_new`` — fresh starts leave them empty.
    """

    pending_messages: list[PostHogCodeSlackMentionWorkflowInputs] = field(default_factory=list)
    processed_event_keys: list[str] = field(default_factory=list)


# The queue reaction contract: the queue workflow adds the queued reaction to
# a message that has to wait behind another, then swaps it for the processing
# one when the message's turn starts. A message processed immediately gets
# only the processing reaction. Both activities must agree, so the names live
# here rather than as literals at each call site.
SLACK_APP_QUEUED_REACTION = "hourglass"
SLACK_APP_PROCESSING_REACTION = "eyes"


class SlackAppMessageReactionInput(BaseModel):
    """Single-argument input for the queue-reaction activities.

    New Slack-app activities take one pydantic model instead of positional
    arguments so the payload can grow fields without signature churn.
    """

    integration_id: int
    slack_team_id: str
    channel: str
    message_ts: str
    # The author of the message, whose own reaction choice applies. None for a task queued before it existed.
    slack_user_id: str | None = None


class SlackAppModelOverrideInput(BaseModel):
    """Single-argument input for the model-override classifier activity.

    ``thread_ts`` only groups the captured generation into its thread's trace, so it
    defaults to None: a task queued before it existed stays bindable on a new worker.
    """

    integration_id: int
    slack_team_id: str
    event_text: str
    thread_ts: str | None = None
    # Who sent the message, so a model named in it counts as a use of that feature. Trailing and
    # defaulted, so a task queued before this field existed still decodes.
    slack_user_id: str | None = None


class SlackAppModelOverride(BaseModel):
    """A per-task model choice read out of the mention text.

    ``model`` is always a live catalogue id (the classifier picks from a list and
    the activity drops anything that isn't on it); ``reasoning_effort`` is a known
    effort value that still has to be checked against whichever model the task ends
    up on. Either field may be absent — "run this with max effort" names no model,
    "use fable" names no effort. The merge onto the resolved preferences happens at
    the point of use, in ``resolve_run_preferences``.
    """

    model: str | None = None
    reasoning_effort: str | None = None


class SlackAppModelRouterInput(BaseModel):
    integration_id: int
    slack_team_id: str
    slack_user_id: str
    user_id: int
    event_text: str
    thread_ts: str | None = None
    repository: str | None = None
    model_override: SlackAppModelOverride | None = None


class SlackAppProjectRouteInput(BaseModel):
    """Single-argument input for the project-route classifier activity.

    ``integration_id`` is the project routing already resolved, which the classifier
    reads as the default it may move the run off.
    """

    integration_id: int
    slack_team_id: str
    event_text: str
    user_id: int
    slack_user_id: str
    thread_ts: str | None = None
    channel: str | None = None
    # An untagged question that started without the author's click. Only a project that answers it automatically can take it.
    automatic_untagged_question: bool = False


class SlackAppProjectRoute(BaseModel):
    """The project a message asked to be answered from.

    ``integration_id`` is always an install the mentioner can reach (the activity offers
    the classifier a list bounded by their access and drops anything off it), and never
    the one routing already resolved. The activity returns ``None`` rather than this when
    the message named no project, which is the overwhelming majority of mentions.
    """

    integration_id: int


@frozen
class PostHogCodeSlackMentionCommandWorkflowInputs:
    event: dict[str, Any]
    integration_ids: list[int]
    slack_team_id: str
    # ``None`` defers resolution into the workflow's first activity, keeping the webhook ack under
    # Slack's 3s budget. The workflow branches on this, so removing either the field or the branch
    # changes a recorded command sequence and breaks replay for runs in flight.
    user_id: int | None = None
    # Read from the payload rather than hardcoded, because a workspace can rename the command.
    command_prefix: str = "/posthog"

    @property
    def properties_to_log(self) -> dict[str, object]:
        return {"slack_team_id": self.slack_team_id}


@frozen
class PostHogCodeRepoCascadeOutcome:
    """Synchronous fast-path repo resolution before the discovery agent runs.

    `auto` → use `repository` directly. `no_repo` → the mentioning user resolves no
    repos, or the needs-repo check said the ask needs no code, so the mention becomes a
    repo-less task. `agent_needed` → there are multiple candidates and no explicit
    mention.

    `needs_repo_classified` marks an `agent_needed` outcome whose ask the cascade already
    judged to need code. The current workflow does not read it. Workflow code from before
    the needs-repo classifier activity was removed reads it, and a False value makes that
    code schedule the removed activity, so the cascade keeps setting it.
    """

    mode: Literal["auto", "no_repo", "agent_needed"]
    repository: str | None
    reason: str
    needs_repo_classified: bool = False


@dataclass(frozen=True)
class SlackRepoSelectionOutcome:
    """Discovery-agent result wrapped at the activity boundary.

    `found` → use `repository`. `no_match` → no plausible candidate, create a
    no-repo task. `failed` → agent crashed/timed out/hallucinated, fall back to
    the interactive repo picker so the user can resolve manually.

    `repo_research_task_id`/`repo_research_run_id` point at the internal sandbox
    run the repo discovery agent spun up to make this call.

    `usage_limited` marks a `failed` outcome where the team has no AI credits left.
    The activity already told the thread, so the workflow stops instead of offering
    the picker. It defaults to False, so histories recorded before it existed decode
    to the picker path.
    """

    status: Literal["found", "no_match", "failed"]
    repository: str | None
    reason: str
    repo_research_task_id: str | None = None
    repo_research_run_id: str | None = None
    usage_limited: bool = False


@dataclass
class PostHogCodeSlackMentionCommandResult:
    """Outcome of the synchronous command-dispatch activity.

    ``status="done"`` means the command was handled (or refused) inline by the
    activity and the workflow has nothing left to do. ``status="needs_picker"``
    means the parsed command is a ``rules add`` without an inline repository,
    and the workflow must drive the interactive repo-picker flow against
    ``target_integration_id`` using ``pending_rule_text``.
    """

    status: str  # "done" | "needs_picker"
    pending_rule_text: str | None = None
    target_integration_id: int | None = None
