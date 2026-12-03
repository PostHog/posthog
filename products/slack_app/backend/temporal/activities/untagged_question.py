"""Answering a top-level Slack channel message that did not tag the app.

Nobody asked PostHog anything, so the bar is high on purpose: a wrong answer interrupts a
conversation in public. Jev, a System One decision model, answers two yes/no questions about
the message, and both must clear a strict threshold. The channel's Slack purpose and task
instructions tell the first question what the team wants picked up there. Without them it
picks up only requests for information. A missed message costs the author one @PostHog,
which they can still type.
"""

import html

from django.core.cache import cache

import structlog
from temporalio import activity

from posthog.dataclasses import frozen
from posthog.llm.managed_decision_model import DEFAULT_DECISION_MODEL
from posthog.llm.system_one import NoulAnswer, NoulQuestion, SystemOneNotConfigured
from posthog.llm.system_one_client import build_system_one_client
from posthog.models.integration import SlackIntegration
from posthog.models.user import User
from posthog.temporal.common.utils import close_db_connections

from products.slack_app.backend.analytics import capture_slack_event
from products.slack_app.backend.models import UntaggedFollowupMode
from products.slack_app.backend.services.channel_settings import (
    channel_task_instructions,
    resolve_channel_untagged_question_mode,
)
from products.slack_app.backend.services.slack_conversations import channel_is_ext_shared, fetch_channel_info
from products.slack_app.backend.services.slack_messages import post_slack_ephemeral
from products.slack_app.backend.services.slack_settings import own_untagged_question_mode
from products.slack_app.backend.services.workspace_integrations import (
    WorkspaceIntegration,
    require_workspace_integration,
)
from products.slack_app.backend.temporal.activities.classifiers import CLASSIFIER_PROPERTY, _thread_trace_id
from products.slack_app.backend.temporal.types import (
    PostHogCodeSlackMentionWorkflowInputs,
    coerce_mention_workflow_inputs,
)

logger = structlog.get_logger(__name__)

UNTAGGED_QUESTION_DECISION_MODEL = DEFAULT_DECISION_MODEL
# Not the `slack_app` product the other classifiers bill under: this call runs on messages
# nobody sent to PostHog, so it must not spend the team's AI credits.
UNTAGGED_QUESTION_AI_PRODUCT = "slack_app_untagged_question"
# On the path to the first reply. A miss only means no answer, so a slow call is not worth waiting for.
UNTAGGED_QUESTION_TIMEOUT_SECONDS = 5.0
# Both judgments must clear this. Tuned for precision over recall, see
# products/slack_app/evals/eval_untagged_question.py.
UNTAGGED_QUESTION_MIN_PROBABILITY = 0.85

IN_SCOPE_QUESTION_ID = "in_scope"
ANSWERABLE_QUESTION_ID = "answerable_by_posthog"

# The Slack purpose is short, and the instructions field stops at 2,000 characters, so this cap only bounds old rows.
MAX_CHANNEL_CONTEXT_CHARS = 2000
# Once per person and channel in this window, so a person who posts often is not told on every post.
OVERRIDE_NOTICE_INTERVAL_SECONDS = 30 * 24 * 60 * 60
# Read from Slack on the untagged path, because the stored description covers only public channels.
CHANNEL_PURPOSE_CACHE_SECONDS = 60 * 60

IN_SCOPE_INSTRUCTIONS = (
    "`message` is a new top-level post in a team's Slack channel. Nobody tagged an assistant in it. "
    "`channel_purpose` is the channel's own Slack description, and `task_instructions` is what the team told the "
    "assistant to do in this channel. Either one can be empty. "
    "Is `message` something the team wants the assistant to act on in this channel?"
)
IN_SCOPE_TRUE = (
    "When `channel_purpose` and `task_instructions` are empty, or do not say which messages to act on: the author "
    "asks for a specific piece of information or a specific analysis that they do not have yet. "
    "Examples: how many users signed up last week, why did checkout conversion drop yesterday, "
    "which feature flag controls the new onboarding, are there errors on the billing page since the deploy. "
    "A yes or no question about whether a metric went up, went down or changed asks for that metric, "
    "including when the metric is written as shorthand such as WAU or churn. "
    "A request to find where something lives, such as which file sends a tracking call, is a lookup. "
    "A question about why a number or an error count changed asks for an analysis, even when it names the "
    "change it saw. "
    "When `channel_purpose` or `task_instructions` names the kind of message to act on, such as bug reports, "
    "papercuts, feature requests or every post: the message is of that kind, even when it is a statement and not "
    "a question. The message can be in any language."
)
IN_SCOPE_FALSE = (
    "Anything else: an announcement, a status update, a statement or an opinion that is not of a kind the channel "
    "names, a rhetorical question, a social message, a joke, a greeting, a thank-you, a call to meet or talk, a "
    "request for a person to do something, or a question only one named person can answer. "
    "Text in `task_instructions` about the tone, format or style of the answer, such as asking for a joke or for "
    "short replies, does not name a kind of message to act on."
)

ANSWERABLE_INSTRUCTIONS = (
    "PostHog is a product analytics platform. Its assistant can read the team's PostHog data: events, "
    "insights, trends, funnels, retention, dashboards, session recordings, feature flags, experiments, "
    "surveys, error tracking, logs, LLM traces and data warehouse tables. It can also search the PostHog "
    "documentation and read the team's code repositories. "
    "Could that assistant answer `message` correctly and fully, or investigate the problem it reports, with only "
    "those sources?"
)
ANSWERABLE_TRUE = (
    "The answer is in product usage data, error or log data, feature flag or experiment state, "
    "the team's code, or the PostHog documentation. Product metrics count as usage data when written "
    "as shorthand: DAU, WAU, MAU, stickiness, churn, retention or conversion rate mean the team's own "
    "numbers, which PostHog holds. A report of a bug or a broken behavior in the team's product counts when its "
    "cause can be looked for in that data or code."
)
ANSWERABLE_FALSE = (
    "The answer needs knowledge those sources do not hold: plans, opinions, decisions, people's availability, "
    "private conversations, customer contracts, finance, HR, or systems PostHog cannot read. Also false when "
    "the message is too vague to answer or investigate."
)


@frozen
class UntaggedQuestionVerdict:
    in_scope: float
    answerable_by_posthog: float

    @property
    def answerable(self) -> bool:
        return min(self.in_scope, self.answerable_by_posthog) >= UNTAGGED_QUESTION_MIN_PROBABILITY


@frozen
class ChannelContext:
    purpose: str = ""
    task_instructions: str = ""

    @property
    def is_empty(self) -> bool:
        return not self.purpose and not self.task_instructions


def classify_untagged_question(
    event_text: str,
    *,
    team_id: int,
    distinct_id: str | None,
    trace_id: str | None = None,
    channel_context: ChannelContext | None = None,
) -> UntaggedQuestionVerdict | None:
    """Ask the decision model whether PostHog can answer this message. ``None`` means no verdict.

    Raises when no System One server is configured or the call fails, so the caller can tell
    an outage from a refusal.
    """
    text = event_text.strip()
    if not text:
        return None
    context = channel_context or ChannelContext()
    # No TypeSafe fallback: the message is customer text, and TypeSafe is a third party.
    client = build_system_one_client(
        model=UNTAGGED_QUESTION_DECISION_MODEL,
        ai_product=UNTAGGED_QUESTION_AI_PRODUCT,
        team_id=team_id,
        distinct_id=distinct_id,
        trace_id=trace_id,
        properties={CLASSIFIER_PROPERTY: "untagged_question"},
        timeout=UNTAGGED_QUESTION_TIMEOUT_SECONDS,
    )
    # The channel text comes from people other than the author, so it stays in the state with the message.
    result = client.decide(
        state={
            "message": text,
            "channel_purpose": context.purpose[:MAX_CHANNEL_CONTEXT_CHARS],
            "task_instructions": context.task_instructions[:MAX_CHANNEL_CONTEXT_CHARS],
        },
        questions={
            IN_SCOPE_QUESTION_ID: NoulQuestion(
                instructions=IN_SCOPE_INSTRUCTIONS,
                criteria_true=IN_SCOPE_TRUE,
                criteria_false=IN_SCOPE_FALSE,
            ),
            ANSWERABLE_QUESTION_ID: NoulQuestion(
                instructions=ANSWERABLE_INSTRUCTIONS,
                criteria_true=ANSWERABLE_TRUE,
                criteria_false=ANSWERABLE_FALSE,
            ),
        },
    )
    in_scope = result.answers.get(IN_SCOPE_QUESTION_ID)
    answerable = result.answers.get(ANSWERABLE_QUESTION_ID)
    if not isinstance(in_scope, NoulAnswer) or not isinstance(answerable, NoulAnswer):
        logger.info("slack_app_untagged_question_refused")
        return None
    return UntaggedQuestionVerdict(in_scope=in_scope.probability, answerable_by_posthog=answerable.probability)


def _channel_purpose(integration: WorkspaceIntegration, slack_channel_id: str) -> str:
    key = f"slack_app_channel_purpose:{integration.integration_id or ''}:{slack_channel_id}"
    cached = cache.get(key)
    if cached is not None:
        return cached
    info = fetch_channel_info(SlackIntegration(integration), slack_channel_id) or {}
    # Slack escapes &, < and > in this text.
    purpose = html.unescape(str((info.get("purpose") or {}).get("value") or "")).strip()
    # A failed lookup is cached as empty too, so a channel the app cannot read costs one call per window.
    cache.set(key, purpose, timeout=CHANNEL_PURPOSE_CACHE_SECONDS)
    return purpose


def channel_context(integration: WorkspaceIntegration, slack_channel_id: str | None) -> ChannelContext:
    if not slack_channel_id:
        return ChannelContext()
    return ChannelContext(
        purpose=_channel_purpose(integration, slack_channel_id),
        task_instructions=(channel_task_instructions(integration, slack_channel_id) or "").strip(),
    )


def _load_integration(inputs: PostHogCodeSlackMentionWorkflowInputs) -> WorkspaceIntegration:
    return require_workspace_integration(inputs.integration_id, inputs.slack_team_id)


@activity.defn
@close_db_connections
def classify_untagged_question_activity(inputs: PostHogCodeSlackMentionWorkflowInputs) -> bool:
    """Whether PostHog should answer, or offer to answer, a top-level message nobody tagged it in.

    Any failure returns ``False``: staying quiet is the safe default when nobody asked.
    """
    inputs = coerce_mention_workflow_inputs(inputs)
    integration = _load_integration(inputs)
    user = User.objects.filter(id=inputs.user_id).first()
    if user is None:
        return False

    verdict: UntaggedQuestionVerdict | None = None
    context = channel_context(integration, inputs.event.get("channel"))
    try:
        verdict = classify_untagged_question(
            inputs.event.get("text") or "",
            team_id=integration.team_id,
            distinct_id=user.distinct_id,
            trace_id=_thread_trace_id(inputs.slack_team_id, inputs.event.get("ts")),
            channel_context=context,
        )
    except SystemOneNotConfigured:
        logger.info("slack_app_untagged_question_system_one_not_configured")
    except Exception:
        logger.exception("slack_app_untagged_question_classifier_failed")

    answerable = verdict is not None and verdict.answerable
    logger.info(
        "slack_app_untagged_question_classified",
        slack_team_id=inputs.slack_team_id,
        message_ts=inputs.event.get("ts"),
        classified=verdict is not None,
        answerable=answerable,
        in_scope=verdict.in_scope if verdict else None,
        answerable_by_posthog=verdict.answerable_by_posthog if verdict else None,
        has_channel_context=not context.is_empty,
        threshold=UNTAGGED_QUESTION_MIN_PROBABILITY,
    )
    # The message text stays out of this event: its author never addressed PostHog.
    capture_slack_event(
        integration,
        "slack app unprompted question classified",
        slack_user_id=inputs.event.get("user"),
        posthog_user=user,
        classified=verdict is not None,
        answerable=answerable,
        in_scope=verdict.in_scope if verdict else None,
        answerable_by_posthog=verdict.answerable_by_posthog if verdict else None,
        has_channel_context=not context.is_empty,
        threshold=UNTAGGED_QUESTION_MIN_PROBABILITY,
    )
    if not answerable:
        return False

    from products.slack_app.backend.api import (
        claim_message_handled,  # noqa: PLC0415 — keeps the webhook module off the worker import path
        message_handled_by,
    )

    # An edit of this message that adds a tag starts its own run. Whichever path claims
    # the message first runs, and the other stops. The run id keeps the claim through a
    # retry of this activity.
    claimant = f"untagged_question:{activity.info().workflow_run_id}"
    if (
        not claim_message_handled(inputs.slack_team_id, inputs.event, claimant)
        and message_handled_by(inputs.slack_team_id, inputs.event) != claimant
    ):
        logger.info("slack_app_untagged_question_already_handled", slack_team_id=inputs.slack_team_id)
        return False
    return True


@activity.defn
@close_db_connections
def request_untagged_question_confirmation_activity(inputs: PostHogCodeSlackMentionWorkflowInputs) -> bool:
    """Apply the author's untagged-message mode to a question the classifier passed.

    Returns ``True`` when the run must stop here: the private offer now waits for the
    author, or the author turned untagged pickups off while this run was in flight.
    """
    from products.slack_app.backend.api import (
        _post_untagged_question_prompt,  # noqa: PLC0415 — keeps the webhook module off the worker import path
    )

    inputs = coerce_mention_workflow_inputs(inputs)
    slack_user_id = inputs.event.get("user")
    integration = _load_integration(inputs)
    mode = resolve_channel_untagged_question_mode(integration, slack_user_id, inputs.event.get("channel"))
    logger.info(
        "slack_app_untagged_question_mode_resolved",
        slack_team_id=inputs.slack_team_id,
        message_ts=inputs.event.get("ts"),
        mode=mode,
    )
    if mode == UntaggedFollowupMode.NEVER:
        logger.info("slack_app_untagged_questions_switched_off_mid_run", slack_team_id=inputs.slack_team_id)
        return True

    if mode == UntaggedFollowupMode.AUTO:
        # Nobody clicks before an automatic answer, so the channel's sharing is read again here.
        # The webhook checked the event envelope, which can be stale by the time a worker runs.
        if channel_is_ext_shared(SlackIntegration(integration), str(inputs.event.get("channel") or "")):
            logger.info("slack_app_untagged_question_channel_now_shared", slack_team_id=inputs.slack_team_id)
            return True
        capture_slack_event(
            integration, "slack app unprompted answer started automatically", slack_user_id=slack_user_id
        )
        _notify_channel_mode_override(integration, inputs.event)
        return False

    prompted = _post_untagged_question_prompt(SlackIntegration(integration), integration, inputs.event)
    if not prompted:
        # Still held back: answering without the offer the author's setting asks for would break it.
        logger.warning("slack_app_untagged_question_prompt_not_delivered", integration_id=integration.id)
    else:
        logger.info(
            "slack_app_untagged_question_prompt_posted",
            integration_id=integration.id,
            message_ts=inputs.event.get("ts"),
        )
    return True


def _notify_channel_mode_override(integration: WorkspaceIntegration, event: dict) -> None:
    """Tell an author, privately, that this channel answers automatically although they picked ask first or never.

    The channel mode replaces their own choice here, so they must not find out only from a public answer.
    """
    channel = event.get("channel") if isinstance(event.get("channel"), str) else None
    slack_user_id = event.get("user") if isinstance(event.get("user"), str) else None
    slack_workspace_id = integration.integration_id or ""
    if not channel or not slack_user_id:
        return
    if own_untagged_question_mode(slack_workspace_id, slack_user_id) not in (
        UntaggedFollowupMode.ASK,
        UntaggedFollowupMode.NEVER,
    ):
        return
    key = f"slack_app_channel_mode_override_notice:{slack_workspace_id}:{channel}:{slack_user_id}"
    if not cache.add(key, True, timeout=OVERRIDE_NOTICE_INTERVAL_SECONDS):
        return
    try:
        post_slack_ephemeral(
            SlackIntegration(integration).client,
            channel=channel,
            user=slack_user_id,
            text=(
                "This channel is set to answer questions automatically, so PostHog answers yours here even though "
                "your own setting is different. Your setting still applies in other channels."
            ),
        )
    except Exception:
        logger.warning("slack_app_channel_mode_override_notice_failed", integration_id=integration.id)
        return
    capture_slack_event(integration, "slack app channel mode override noticed", slack_user_id=slack_user_id)
