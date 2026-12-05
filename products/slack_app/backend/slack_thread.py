import re
import zlib
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import cached_property
from typing import TYPE_CHECKING, Any
from uuid import UUID

import structlog
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler

from posthog.dataclasses import frozen
from posthog.integrations import IntegrationNotFound
from posthog.models.integration import SlackIntegration
from posthog.slack.markdown import SLACK_MARKDOWN_TEXT_MAX_LEN, slack_markdown_block

from products.slack_app.backend.analytics import capture_slack_event, slack_session_id
from products.slack_app.backend.facade.enums import SlackReactionKind
from products.slack_app.backend.facade.types import SlackResolvedReaction
from products.slack_app.backend.feature_flags import is_slack_app_forking_enabled
from products.slack_app.backend.logic.feature_tips.offer import TipRequest, offer_feature_tip
from products.slack_app.backend.logic.fork.menu import fork_menu_actions_block, fork_menu_element
from products.slack_app.backend.logic.interview_recruitment import FrustrationInviteRequest, offer_frustration_invite
from products.slack_app.backend.logic.message_sentiment import (
    UNHAPPY_SENTIMENTS,
    SentimentResponseRequest,
    SentimentResult,
    respond_to_sentiment,
)
from products.slack_app.backend.logic.reply_suggestions import (
    clear_open_suggestions,
    remember_open_suggestions,
    reply_suggestions_block,
    reply_suggestions_fallback_text,
    slack_reply_attribution,
)
from products.slack_app.backend.services.reaction_settings import DEFAULT_REACTIONS, reactions_for
from products.slack_app.backend.services.slack_messages import (
    SLACK_PROGRESS_MESSAGE_TS_KEY,
    RunFooter,
    app_home_url,
    context_block,
    leading_mention_prefix,
    load_run_footer,
    normalize_labeled_mentions_to_bare,
    personal_integrations_url,
    post_slack_thread_reply,
    project_web_url,
    reply_footer_block,
    slack_message_exists,
    turn_feedback_block,
)
from products.slack_app.backend.services.task_notifications import task_slack_notifications_muted
from products.slack_app.backend.services.workspace_integrations import (
    WorkspaceIntegration,
    slack_row_reader,
    with_teams,
)
from products.tasks.backend.facade.reply_suggestions import SuggestedReply, suggest_replies

if TYPE_CHECKING:
    from posthog.models.user import User

    from products.slack_app.backend.models import SlackThreadTaskMapping

logger = structlog.get_logger(__name__)

# One header per run, so a card that updates in place keeps its header while threads still see variety.
PROGRESS_MESSAGE_HEADERS = (
    "*Hedgehog on the job* :hedgehog:",
    "*The hedgehog is on it* :hedgehog:",
    "*Spikes up, getting to work* :hedgehog:",
    "*Hedgehog mode: on* :hedgehog:",
    "*One hedgehog, coming right up* :hedgehog:",
    "*Quills out, let's go* :hedgehog:",
)
# Cards posted before the copy change still carry this text and must stay editable.
LEGACY_PROGRESS_MESSAGE_MARKER = "Working on task..."
UPSTREAM_PROVIDER_FAILURE_MESSAGE = (
    "The upstream AI provider failed to process the request. Please retry the task in a few minutes."
)
UPSTREAM_PROVIDER_ERROR_STATUS_PATTERN = re.compile(r"\bapi error:\s*(?:429|5\d\d)\b", re.IGNORECASE)
SANDBOX_TASK_SPEND_LIMIT_MARKER = "this agent run reached its spend limit"
# The agent server stores a failure as "<error_type>: <message>", and the card shows only the message.
_ERROR_TYPE_PREFIX_PATTERN = re.compile(r"^[a-z]+(?:_[a-z]+)+:\s+")
# A thread reply starts the next run, so the card drops "start the task again" and keeps any settings link after it.
_START_TASK_AGAIN_PATTERN = re.compile(
    r"(?:,\s*then|\.\s*then|\.)\s*start the task again\.?(?:\s+(?P<url>https?://\S+))?$", re.IGNORECASE
)
_SENTENCE_BREAK_PATTERN = re.compile(r"(?<=\.)\s+")
_ERROR_TEXT_LIMIT = 200
DEFAULT_FAILURE_RECOVERY_HINT = (
    "Reply in this thread with `retry` to try again from the latest checkpoint, "
    "or add the missing details and I'll re-plan before continuing."
)
_TASK_FIELD_LIMIT = 256


def pick_variant(variants: tuple[str, ...], seed: str | None) -> str:
    if not seed:
        return variants[0]
    return variants[zlib.crc32(seed.encode()) % len(variants)]


_MARKDOWN_CHUNK_LIMIT = 12000
_SECTION_TEXT_LIMIT = 3000

# Slack rejects the request outright for these, and repeating the same blocks cannot change the
# answer, so the reply is posted plainly instead. The same pair is what the scout delivery in
# signals treats as a block rejection.
_BLOCK_REJECTION_ERROR_CODES = frozenset({"invalid_blocks", "invalid_blocks_format"})
# Slack closed the stream, so every later append and the stop call fail the same way.
_STREAM_ENDED_ERROR_CODE = "message_not_in_streaming_state"
_MESSAGE_NOT_FOUND_ERROR_CODE = "message_not_found"
# The reaction or its message is already gone, so there is nothing left to remove.
_ABSENT_REACTION_ERRORS = frozenset({"no_reaction", _MESSAGE_NOT_FOUND_ERROR_CODE})


class ReplyKind(StrEnum):
    ANSWER = "answer"
    COMPLETION = "completion"
    ERROR = "error"
    PR_OPENED = "pr_opened"


def _split_markdown_text(text: str, limit: int = _MARKDOWN_CHUNK_LIMIT) -> list[str]:
    """≤limit pieces at paragraph/line boundaries. Slack stitches chunks server-side."""
    if len(text) <= limit:
        return [text]
    pieces: list[str] = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n\n", 0, limit)
        if cut <= 0:
            cut = remaining.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        pieces.append(remaining[:cut])
        remaining = remaining[cut:].lstrip("\n")
    if remaining:
        pieces.append(remaining)
    return pieces


def _markdown_text_pieces(text: str) -> list[str]:
    """Prepare agent prose for `markdown_text` stream chunks.

    Object tags are already markdown by the time they reach here, because the activity that
    owns the text rewrites them into links and only it knows which project the cited objects
    live in. This is transport, so it takes the prose as given: labeled mentions become bare
    ones so an echoed ping notifies, then the result is split to fit a chunk.
    """
    text = normalize_labeled_mentions_to_bare(text)
    return _split_markdown_text(text) if text.strip() else []


def _task_update_chunk(
    task_id: str,
    title: str,
    status: str,
    details: str | None,
) -> dict[str, Any]:
    """task_update chunk with title/details truncated to Slack's 256-char cap."""
    chunk: dict[str, Any] = {
        "type": "task_update",
        "id": task_id,
        "title": title[:_TASK_FIELD_LIMIT],
        "status": status,
    }
    if details:
        chunk["details"] = details[:_TASK_FIELD_LIMIT]
    return chunk


def _plan_update_chunk(title: str) -> dict[str, Any]:
    return {"type": "plan_update", "title": title[:_TASK_FIELD_LIMIT]}


def _status_chunks(task_updates: list[dict[str, Any]] | None, markdown_text: str | None) -> list[dict[str, Any]]:
    """task_update chunks for the well-formed steps, then markdown_text chunks for the prose."""
    chunks: list[dict[str, Any]] = []
    for t in task_updates or []:
        task_id = t.get("id")
        title = t.get("title")
        status = t.get("status")
        if not task_id or not title or not status:
            continue
        chunks.append(_task_update_chunk(str(task_id), str(title), str(status), t.get("details")))
    if markdown_text:
        for piece in _markdown_text_pieces(markdown_text):
            chunks.append({"type": "markdown_text", "text": piece})
    return chunks


def _format_task_error(error: str) -> str:
    error = _ERROR_TYPE_PREFIX_PATTERN.sub("", error.strip(), count=1)
    if not error:
        return "Unknown error"

    if SANDBOX_TASK_SPEND_LIMIT_MARKER in error.lower():
        return error

    if UPSTREAM_PROVIDER_ERROR_STATUS_PATTERN.search(error):
        return UPSTREAM_PROVIDER_FAILURE_MESSAGE

    return error


def _split_fix_steps(error: str) -> tuple[str, str | None]:
    start_again = _START_TASK_AGAIN_PATTERN.search(error)
    if start_again is None:
        return error, None
    sentences = _SENTENCE_BREAK_PATTERN.split(error[: start_again.start()], maxsplit=1)
    summary = sentences[0].rstrip(".") + "."
    fix_steps = [sentences[1].rstrip(".") + "."] if len(sentences) > 1 else []
    if start_again["url"]:
        fix_steps.append(start_again["url"])
    return summary, " ".join(fix_steps) or None


@dataclass(frozen=False)
class SlackThreadContext:
    """Context for posting messages to a Slack thread."""

    integration_id: int
    channel: str
    thread_ts: str
    user_message_ts: str | None = None
    mentioning_slack_user_id: str | None = None
    # The mention that opened the run. Only the run's first turn answers it.
    person_message: str | None = None
    # Absent in payloads stored before the field existed. `SlackThreadHandler.team_id` then reads it from the thread mapping.
    team_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "team_id": self.team_id,
            "integration_id": self.integration_id,
            "channel": self.channel,
            "thread_ts": self.thread_ts,
        }
        if self.user_message_ts is not None:
            d["user_message_ts"] = self.user_message_ts
        if self.mentioning_slack_user_id is not None:
            d["mentioning_slack_user_id"] = self.mentioning_slack_user_id
        if self.person_message is not None:
            d["person_message"] = self.person_message
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SlackThreadContext":
        return cls(
            team_id=data.get("team_id"),
            integration_id=data["integration_id"],
            channel=data["channel"],
            thread_ts=data["thread_ts"],
            user_message_ts=data.get("user_message_ts"),
            mentioning_slack_user_id=data.get("mentioning_slack_user_id"),
            person_message=data.get("person_message"),
        )

    @classmethod
    def from_mapping(
        cls, mapping: "SlackThreadTaskMapping", user_message_ts: str | None = None
    ) -> "SlackThreadContext":
        return cls(
            team_id=mapping.team_id,
            integration_id=mapping.integration_id,
            channel=mapping.channel,
            thread_ts=mapping.thread_ts,
            user_message_ts=user_message_ts,
            mentioning_slack_user_id=mapping.mentioning_slack_user_id,
        )


def _response_ts(response: Any) -> str | None:
    ts = response.get("ts") if response is not None else None
    return ts if isinstance(ts, str) else None


@frozen
class _PostedAnswer:
    """The last message of a plain answer, kept so the reply buttons can join it after it is posted."""

    ts: str
    text: str
    blocks: list[dict[str, Any]]


def _pr_buttons(pr_url: str) -> list[dict[str, Any]]:
    return [
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "View PR", "emoji": True},
            "url": pr_url,
        },
    ]


class SlackThreadHandler:
    """Handler for posting updates to a Slack thread during task execution."""

    def __init__(
        self,
        context: SlackThreadContext,
        run_footer: RunFooter | None = None,
        actor_slack_user_id: str | None = None,
        turn_trace_id: str | None = None,
        turn_person_message: str | None = None,
        turn_person_message_ts: str | None = None,
    ) -> None:
        self.context = context
        self.run_footer = run_footer or RunFooter()
        self.task_run_id = self.run_footer.run_id
        # Beside the footer rather than in it: a trace id belongs to one turn, and the
        # next turn in the same thread has its own.
        self.turn_trace_id = turn_trace_id
        # What the person said to start this turn, so reply suggestions know what they asked for.
        self.turn_person_message = turn_person_message
        # The context's ts is the message that opened the run, so a later turn carries its own message's ts here.
        self.turn_person_message_ts = turn_person_message_ts or context.user_message_ts
        # Who this reply is for, which can differ from the task creator because a thread
        # outlives its opener.
        self.actor_slack_user_id = actor_slack_user_id or context.mentioning_slack_user_id
        self._integration: WorkspaceIntegration | None = None
        self._team_id_looked_up = False
        self._client: WebClient | None = None
        self._bot_user_id: str | None = None
        self._shared_channel_off: bool | None = None
        self._last_answer: _PostedAnswer | None = None
        # Safe to keep for the handler's life: each activity call builds a fresh handler.
        self._muted_cache: dict[tuple[str | None, bool], bool] = {}
        self._reactions_by_author: dict[str | None, dict[SlackReactionKind, SlackResolvedReaction]] = {}
        self.stream_ended = False
        self.progress_message_ts = self.run_footer.progress_message_ts

    @classmethod
    def for_run(
        cls,
        context: SlackThreadContext,
        run_id: str | UUID | None,
        *,
        actor_slack_user_id: str | None = None,
        turn_trace_id: str | None = None,
        turn_person_message: str | None = None,
        turn_person_message_ts: str | None = None,
        include_thread_cost: bool = False,
    ) -> "SlackThreadHandler":
        """A handler whose footer describes ``run_id``.

        The footer's project segment is judged against the install this context posts through,
        so the footer always loads with ``context.integration_id``.
        """
        handler = cls(
            context,
            load_run_footer(run_id, integration_id=context.integration_id, include_thread_cost=include_thread_cost),
            actor_slack_user_id=actor_slack_user_id,
            turn_trace_id=turn_trace_id,
            turn_person_message=turn_person_message,
            turn_person_message_ts=turn_person_message_ts,
        )

        handler.task_run_id = str(run_id) if run_id is not None else None
        return handler

    def notification_target(self, slack_user_id: str | None) -> str | None:
        if not self.task_run_id:
            return slack_user_id
        if self._notifications_muted(slack_user_id, private_only=False):
            return None
        return slack_user_id

    def notification_text(self, text: str, slack_user_id: str | None) -> str:
        if slack_user_id and self.notification_target(slack_user_id) is None:
            return re.sub(rf"^\s*<@{re.escape(slack_user_id)}(?:\|[^>]+)?>\s*", "", text, count=1)
        return text

    def proactive_notifications_muted(self) -> bool:
        return self._notifications_muted(self.context.mentioning_slack_user_id, private_only=True)

    def _notifications_muted(self, slack_user_id: str | None, *, private_only: bool) -> bool:
        key = (slack_user_id, private_only)
        if key not in self._muted_cache:
            self._muted_cache[key] = task_slack_notifications_muted(
                integration_id=self.context.integration_id,
                channel=self.context.channel,
                thread_ts=self.context.thread_ts,
                slack_user_id=slack_user_id,
                private_only=private_only,
            )
        return self._muted_cache[key]

    @property
    def team_id(self) -> int | None:
        """The project of the install. An old context without it reads the project from the thread mapping."""
        if self.context.team_id is None and not self._team_id_looked_up:
            from products.slack_app.backend.models import (
                SlackThreadTaskMapping,  # noqa: PLC0415 — models import this module's package
            )

            self._team_id_looked_up = True
            self.context.team_id = (
                SlackThreadTaskMapping.objects.filter(
                    integration_id=self.context.integration_id,
                    channel=self.context.channel,
                    thread_ts=self.context.thread_ts,
                )
                .values_list("team_id", flat=True)
                .first()
            )
        return self.context.team_id

    def _get_integration(self) -> WorkspaceIntegration:
        if self._integration is None:
            team_id = self.team_id
            if team_id is None:
                logger.warning("slack_thread_missing_team", integration_id=self.context.integration_id)
                raise IntegrationNotFound(f"No project known for Slack integration {self.context.integration_id}")
            self._integration = with_teams([slack_row_reader().get(team_id, self.context.integration_id)])[0]
        return self._integration

    @property
    def project_url(self) -> str:
        """Base for links to the objects this thread's replies cite.

        Reuses the memoized integration, so asking for it costs nothing beyond the lookup
        posting already does.
        """
        return project_web_url(self._get_integration().team_id)

    def _get_client(self) -> WebClient:
        if self._client is None:
            integration = self._get_integration()
            self._client = SlackIntegration(integration).client
        return self._client

    def reader_task_url(self) -> str | None:
        """The task page behind this reply, or `None` when the run has no task. Shown to
        every reader; the page enforces access itself."""
        return self.run_footer.task_url

    def _footer_block(self, fallback_task_url: str | None = None) -> dict[str, Any] | None:
        """This handler's footer, or `None` when there is nothing to describe.

        Every message about a run closes with this same line, so the session link is never a
        button on one card and a footer link on the next. ``fallback_task_url`` is the link a
        caller was handed for a run whose footer did not load one.
        """
        footer = self.run_footer
        if not footer.task_url and fallback_task_url:
            footer = replace(footer, task_url=fallback_task_url)
        if not footer.has_content():
            return None
        configure_url = app_home_url(self._get_integration())
        return reply_footer_block(footer, configure_url)

    def _fork_menu(self) -> dict[str, Any] | None:
        """The overflow menu for this reply, or `None` when the install lacks the scopes a fork needs.

        Only ever asked for once a footer exists, which is what keeps a reply with
        nothing to describe off the integration lookup, the same bargain `_footer_block` makes.
        """
        integration = self._get_integration()
        if not is_slack_app_forking_enabled(integration):
            return None
        return fork_menu_element(integration.id)

    def _feedback_block(self) -> dict[str, Any] | None:
        """The thumbs for this reply, or `None` when there is nothing to rate.

        A reply with no run behind it — a note, a card posted before the run existed —
        has nothing a rating could be attributed to.
        """
        run_id = self.run_footer.run_id
        if not run_id:
            return None
        return turn_feedback_block(self._get_integration().id, run_id, self.turn_trace_id)

    def _append_trailing_blocks(self, ts: str) -> None:
        """Add the fork menu and the thumbs to a streamed reply, which has no section to
        hang either on.

        One append per block, and both after the answer's: a request Slack rejects must
        cost that control alone, never the reply and never its sibling.
        """
        if self.stream_ended or self._shared_channel_turned_off():
            return
        for block, failure in (
            (self._fork_menu_actions_block(), "slack_app_fork_menu_append_failed"),
            (self._feedback_block(), "slack_app_feedback_buttons_append_failed"),
        ):
            if not block:
                continue
            try:
                self._get_client().chat_appendStream(
                    channel=self.context.channel,
                    ts=ts,
                    chunks=[{"type": "blocks", "blocks": [block]}],
                )
            except Exception as e:
                logger.warning(failure, error=str(e))

    def _fork_menu_actions_block(self) -> dict[str, Any] | None:
        menu = self._fork_menu()
        return fork_menu_actions_block(menu) if menu else None

    def _get_bot_user_id(self) -> str | None:
        if self._bot_user_id is None:
            try:
                response = self._get_client().auth_test()
                self._bot_user_id = response.get("user_id")
            except Exception as e:
                logger.warning("slack_auth_test_failed", error=str(e))
        return self._bot_user_id

    def _shared_channel_turned_off(self) -> bool:
        """Whether an admin turned off replies in this Slack Connect channel after the run started.

        Safe to keep for the handler's life: each activity call builds a fresh handler, so the next one
        sees a switch that changed mid-run.
        """
        if self._shared_channel_off is None:
            from products.slack_app.backend.logic.shared_channels import (  # noqa: PLC0415 — models import this module's package
                approved_shared_channel_turned_off,
            )

            try:
                self._shared_channel_off = approved_shared_channel_turned_off(
                    self._get_integration(), self.context.channel
                )
            except IntegrationNotFound:
                self._shared_channel_off = False
            if self._shared_channel_off:
                logger.info("slack_app_thread_post_skipped_shared_channel_off", channel=self.context.channel)
        return self._shared_channel_off

    def _post_in_thread(self, **kwargs: Any) -> Any:
        """Post in the run's thread, or nothing at all once the prompt it answers is gone.

        Every lifecycle card and relayed answer goes through here, so a user who deletes
        the prompt mid-run simply stops hearing from us. The same holds for a Slack Connect
        channel an admin turned off mid-run.
        """
        if self._shared_channel_turned_off():
            return None
        return post_slack_thread_reply(
            self._get_client(),
            channel=self.context.channel,
            thread_ts=self.context.thread_ts,
            **kwargs,
        )

    def _find_progress_message_ts(self) -> str | None:
        """The progress card's ``ts``: the stored one, or a search of the thread for runs that predate storing it."""
        if self.progress_message_ts:
            return self.progress_message_ts
        try:
            client = self._get_client()
            bot_user_id = self._get_bot_user_id()
            if not bot_user_id:
                return None

            response = client.conversations_replies(
                channel=self.context.channel,
                ts=self.context.thread_ts,
                limit=50,
            )
            messages: list[dict[str, Any]] = response.get("messages", [])

            for msg in messages:
                text = msg.get("text", "")
                if msg.get("user") == bot_user_id and (
                    any(header in text for header in PROGRESS_MESSAGE_HEADERS) or LEGACY_PROGRESS_MESSAGE_MARKER in text
                ):
                    return msg.get("ts")
        except Exception as e:
            logger.warning("slack_find_progress_message_failed", error=str(e))
        return None

    def _reaction(self, slack_user_id: str | None, kind: SlackReactionKind) -> SlackResolvedReaction:
        """One of the author's resolved reactions. Each author is resolved once for the handler's life, because a
        method removes one kind and adds another in the same call."""
        if slack_user_id not in self._reactions_by_author:
            try:
                self._reactions_by_author[slack_user_id] = reactions_for(self._get_integration(), slack_user_id)
            except Exception:
                logger.warning("slack_reaction_settings_lookup_failed", exc_info=True)
                self._reactions_by_author[slack_user_id] = dict(DEFAULT_REACTIONS)
        return self._reactions_by_author[slack_user_id][kind]

    def update_reaction(self) -> None:
        """Swap the working reaction on the user's mention message for the error reaction."""
        target_ts = self.context.user_message_ts
        if not target_ts or self._shared_channel_turned_off():
            return
        author = self.context.mentioning_slack_user_id
        error = self._reaction(author, SlackReactionKind.ERROR)
        try:
            client = self._get_client()
            try:
                client.reactions_remove(
                    channel=self.context.channel,
                    timestamp=target_ts,
                    name=self._reaction(author, SlackReactionKind.WORKING).emoji,
                )
            except Exception:
                pass
            if error.enabled:
                client.reactions_add(channel=self.context.channel, timestamp=target_ts, name=error.emoji)
        except Exception as e:
            logger.warning("slack_update_reaction_failed", error=str(e))

    def clear_working_reaction(self) -> None:
        """Remove the working reaction from the message this turn answers, once the answer is in the thread,
        and add the done reaction when the person or the workspace turned it on.

        The activity that posts the answer does not run again for the same answer, so a rate-limited
        removal retries here. It uses a client of its own, so that the posts of this handler keep
        their own retry policy. Slack refuses a rate-limited request without acting on it, which makes
        the retry safe.
        """
        target_ts = self.turn_person_message_ts
        if not target_ts:
            return
        author = self.actor_slack_user_id
        try:
            client = SlackIntegration(self._get_integration()).client
            client.retry_handlers.append(RateLimitErrorRetryHandler(max_retry_count=1))
        except Exception as e:
            logger.warning("slack_clear_working_reaction_failed", error=str(e))
            return
        try:
            client.reactions_remove(
                channel=self.context.channel,
                timestamp=target_ts,
                name=self._reaction(author, SlackReactionKind.WORKING).emoji,
            )
        except Exception as e:
            if not (isinstance(e, SlackApiError) and e.response.get("error") in _ABSENT_REACTION_ERRORS):
                logger.warning("slack_clear_working_reaction_failed", error=str(e))
        done = self._reaction(author, SlackReactionKind.DONE)
        if not done.enabled:
            return
        try:
            client.reactions_add(channel=self.context.channel, timestamp=target_ts, name=done.emoji)
        except Exception as e:
            if not (isinstance(e, SlackApiError) and e.response.get("error") == "already_reacted"):
                logger.warning("slack_done_reaction_failed", error=str(e))

    def start_status_stream(
        self,
        task_updates: list[dict[str, Any]] | None = None,
        first_markdown_text: str | None = None,
        plan_title: str | None = None,
    ) -> str | None:
        """chat.startStream in plan-block mode. Seed with plan-block steps, a
        markdown_text chunk, or both. The plan block stays where its first step
        lands, and later task_update chunks change that block in place."""
        recipient = self.notification_target(self.actor_slack_user_id)
        if not recipient:
            return None
        if first_markdown_text:
            first_markdown_text = self._with_leading_mention(first_markdown_text)
        chunks = _status_chunks(task_updates, first_markdown_text)
        if not chunks or self._shared_channel_turned_off():
            return None
        if plan_title:
            chunks.insert(0, _plan_update_chunk(plan_title))
        try:
            client = self._get_client()
            if not slack_message_exists(client, self.context.channel, self.context.thread_ts):
                logger.warning("slack_app_status_stream_skipped_message_deleted", channel=self.context.channel)
                return None
            integration = self._get_integration()
            response = client.chat_startStream(
                channel=self.context.channel,
                thread_ts=self.context.thread_ts,
                recipient_user_id=recipient,
                recipient_team_id=integration.integration_id,
                task_display_mode="plan",
                chunks=chunks,
            )
            ts = response.get("ts") if isinstance(response, dict) else response["ts"]
            return ts if isinstance(ts, str) else None
        except Exception as e:
            logger.warning("slack_app_status_stream_start_failed", error=str(e))
            return None

    def append_status_chunks(
        self,
        ts: str,
        task_updates: list[dict[str, Any]] | None = None,
        markdown_text: str | None = None,
        plan_title: str | None = None,
    ) -> bool:
        """Append plan-block step transitions and/or markdown_text chunks. Returns whether the stream is still open."""
        chunks = _status_chunks(task_updates, markdown_text)
        if plan_title:
            chunks.insert(0, _plan_update_chunk(plan_title))
        self._append_chunks(ts, chunks, "slack_app_status_stream_append_failed")
        return not self.stream_ended

    def append_status_blocks(self, ts: str, blocks: list[dict[str, Any]]) -> bool:
        """Append Block Kit blocks, such as chart cards, to an open stream. Returns whether Slack took them."""
        if not blocks:
            return True
        return self._append_chunks(
            ts, [{"type": "blocks", "blocks": blocks}], "slack_app_status_stream_blocks_append_failed"
        )

    def stop_status_stream(
        self,
        ts: str | None,
        complete_task_id: str | None = None,
        complete_task_title: str | None = None,
        final_markdown: str | None = None,
        plan_title: str | None = None,
        append_attachments: Callable[[], None] | None = None,
        mention_sent: bool = False,
        reply_suggestions_for: str | None = None,
    ) -> bool:
        """Final flush: mark the last plan-block step complete, stream the answer, then chat.stopStream.

        The answer starts with the @-mention, so the one notification lands with it. With no
        answer to stream here, the mention closes the message instead, unless ``mention_sent``
        says the answer already carried it. ``append_attachments`` runs after the answer, so
        chart cards sit under the text that describes them. The provenance footer is a `blocks`
        chunk because a `context` block is the only way to get muted text.

        With no stream timestamp, the answer goes out as an ordinary thread reply.
        When Slack already closed the stream, the answer also goes out as a plain thread reply,
        and nothing else is sent to the closed stream.

        Returns whether the answer reached the thread.
        """
        if ts is None:
            self.stream_ended = True
            delivered = False
            if final_markdown:
                delivered = self._post_answer_outside_stream(final_markdown)
                if delivered:
                    self.offer_reply_suggestions(reply_suggestions_for)
                self.capture_reply_posted(ReplyKind.ANSWER, delivered=delivered)
            return delivered
        answer_chunks: list[dict[str, Any]] = []
        if plan_title:
            answer_chunks.append(_plan_update_chunk(plan_title))
        if complete_task_id and complete_task_title:
            answer_chunks.append(_task_update_chunk(complete_task_id, complete_task_title, "complete", None))
        if final_markdown:
            for piece in _markdown_text_pieces(self._with_leading_mention(final_markdown)):
                answer_chunks.append({"type": "markdown_text", "text": piece})
        answer_delivered = self._append_chunks(ts, answer_chunks, "slack_app_status_stream_final_append_failed")
        if self.stream_ended:
            if final_markdown:
                answer_delivered = self._post_answer_outside_stream(final_markdown)
            if answer_delivered:
                self.offer_reply_suggestions(reply_suggestions_for)
        else:
            self._close_stream(
                ts,
                final_markdown=final_markdown,
                mention_sent=mention_sent,
                append_attachments=append_attachments,
                reply_suggestions_for=reply_suggestions_for if answer_delivered else None,
            )
        # A turn stopped before it answered still closes its stream, which then holds only status lines.
        if final_markdown or mention_sent:
            self.capture_reply_posted(ReplyKind.ANSWER, delivered=answer_delivered)
        return answer_delivered

    def _close_stream(
        self,
        ts: str,
        *,
        final_markdown: str | None,
        mention_sent: bool,
        append_attachments: Callable[[], None] | None,
        reply_suggestions_for: str | None = None,
    ) -> None:
        if append_attachments is not None:
            try:
                append_attachments()
            except Exception as e:
                logger.warning("slack_app_status_stream_attachments_failed", error=str(e))
        placed = self._append_reply_suggestions(ts, reply_suggestions_for) if reply_suggestions_for else []

        final_chunks: list[dict[str, Any]] = []
        recipient = self.notification_target(self.actor_slack_user_id)
        if recipient and not final_markdown and not mention_sent:
            # Newlines keep the mention off the tail of the last streamed prose chunk.
            final_chunks.append({"type": "markdown_text", "text": f"\n\n<@{recipient}>"})
        footer = self._footer_block()
        if footer:
            final_chunks.append({"type": "blocks", "blocks": [footer]})
        self._append_chunks(ts, final_chunks, "slack_app_status_stream_final_append_failed")
        if footer:
            self._append_trailing_blocks(ts)
        self._stop_stream(ts)
        if placed:
            self._record_suggestions_placed(ts, placed, placement="answer")

    def _stop_stream(self, ts: str) -> None:
        if self.stream_ended:
            return
        try:
            self._get_client().chat_stopStream(
                channel=self.context.channel,
                ts=ts,
            )
        except Exception as e:
            logger.warning("slack_app_status_stream_stop_failed", error=str(e))

    def _post_answer_outside_stream(self, final_markdown: str) -> bool:
        pieces = _markdown_text_pieces(self._with_leading_mention(final_markdown))
        # Every piece is posted even after one fails, so the reader still gets the rest of the answer.
        posted = [
            self.post_thread_message(piece, with_footer=index == len(pieces) - 1, markdown=True)
            for index, piece in enumerate(pieces)
        ]
        return all(posted)

    def _with_leading_mention(self, markdown: str) -> str:
        markdown = self.notification_text(markdown, self.actor_slack_user_id)
        return leading_mention_prefix(markdown, self.notification_target(self.actor_slack_user_id)) + markdown

    def attach_files(self, ts: str, file_ids: list[str]) -> bool:
        """Attach uploaded files to a message whose stream has closed, keeping its blocks and text.

        A streaming message cannot hold a file, and chat.update is the only way to add one later."""
        if self._shared_channel_turned_off():
            return False
        try:
            self._get_client().chat_update(channel=self.context.channel, ts=ts, file_ids=file_ids)
        except Exception as e:
            logger.warning("slack_app_status_stream_attach_files_failed", error=str(e))
            return False
        return True

    def _append_chunks(self, ts: str, chunks: list[dict[str, Any]], failure_event: str) -> bool:
        if not chunks:
            return True
        if self.stream_ended:
            return False
        if self._shared_channel_turned_off():
            # The answer then falls back to a thread reply, which refuses too.
            self.stream_ended = True
            return False
        try:
            self._get_client().chat_appendStream(channel=self.context.channel, ts=ts, chunks=chunks)
        except SlackApiError as e:
            if e.response.get("error") == _STREAM_ENDED_ERROR_CODE:
                self.stream_ended = True
                logger.info("slack_app_status_stream_ended_by_slack", channel=self.context.channel)
            else:
                logger.warning(failure_event, error=str(e))
            return False
        except Exception as e:
            logger.warning(failure_event, error=str(e))
            return False
        return True

    def post_or_update_progress(self, stage: str, task_url: str | None = None) -> None:
        """Post a new progress message or update the existing one.

        The run footer rides along rather than a message of its own: what a task is
        running on and against is a property of the task, and the thread already has
        one place that describes it while it works.
        """
        text = f"{pick_variant(PROGRESS_MESSAGE_HEADERS, self.task_run_id)}\n{stage}"
        blocks: list[dict[str, Any]] = [
            {"type": "section", "text": {"type": "mrkdwn", "text": text}},
        ]

        footer = self._footer_block(task_url)
        if footer:
            blocks.append(footer)

        if self._shared_channel_turned_off():
            return
        try:
            client = self._get_client()
            progress_ts = self._find_progress_message_ts()

            if progress_ts:
                try:
                    client.chat_update(
                        channel=self.context.channel,
                        ts=progress_ts,
                        text=text,
                        blocks=blocks,
                    )
                except SlackApiError as e:
                    if e.response.get("error") != _MESSAGE_NOT_FOUND_ERROR_CODE:
                        raise
                    progress_ts = None
            if not progress_ts:
                response = self._post_in_thread(text=text, blocks=blocks)
                progress_ts = response.get("ts") if response else None
            self._remember_progress_ts(progress_ts)
        except Exception as e:
            logger.exception("slack_progress_update_failed", error=str(e))

    def post_pr_opened(
        self,
        pr_url: str,
        task_url: str | None,
        reply_target_slack_user_id: str | None = None,
        bot_authored: bool = False,
    ) -> bool:
        """Post the single per-run "PR opened" card.

        Used at every lifecycle moment a run surfaces a PR for the first
        time — mid-run announcement, post-sandbox cleanup, terminal
        completion. The activity-level dedupe in
        ``_post_pr_opened_notification_once`` ensures this fires once per
        ``pr_url`` per run regardless of which moment got there first.

        ``reply_target_slack_user_id`` is the resolved actor — typically the
        most recent thread participant. ``None`` produces an untagged message.

        ``bot_authored`` means the run fell back to the team GitHub installation
        because the actor had no usable personal one, so the pull request carries
        the bot's identity rather than theirs. This card is the first place that
        becomes visible, and it is the only surface guaranteed to reach someone
        who only ever talks to @PostHog from Slack.
        """
        reply_target_slack_user_id = self.notification_target(reply_target_slack_user_id)
        mention_prefix = f"<@{reply_target_slack_user_id}> " if reply_target_slack_user_id else ""
        header = f"{mention_prefix}*Hedgehog shipped a PR* :hedgehog: :rocket:"

        blocks: list[dict[str, Any]] = [
            {"type": "section", "text": {"type": "mrkdwn", "text": header}},
            {"type": "actions", "elements": _pr_buttons(pr_url)},
        ]
        if bot_authored:
            blocks.append(context_block(self._personal_github_hint()))

        delivered = self._delete_progress_and_post(header, blocks, task_url=task_url)
        self.capture_reply_posted(ReplyKind.PR_OPENED, delivered=delivered)
        return delivered

    def post_pr_closed(
        self,
        pr_url: str,
        task_url: str | None,
        reply_target_slack_user_id: str | None = None,
        merged: bool = False,
    ) -> bool:
        """Post that the pull request ``post_pr_opened`` announced was merged or closed.

        Without this card the thread keeps reading as if the work still waits for review.
        It leaves any progress message alone, because the run can still be working.
        Returns whether the card went out. A Slack failure is logged, never raised.
        """
        reply_target_slack_user_id = self.notification_target(reply_target_slack_user_id)
        mention_prefix = f"<@{reply_target_slack_user_id}> " if reply_target_slack_user_id else ""
        outcome = (
            "*Merged! The hedgehog is proud* :tada:" if merged else "*PR closed, the hedgehog lets it go* :fallen_leaf:"
        )
        header = f"{mention_prefix}{outcome}"
        blocks: list[dict[str, Any]] = [
            {"type": "section", "text": {"type": "mrkdwn", "text": header}},
            {"type": "actions", "elements": _pr_buttons(pr_url)},
        ]
        if not merged:
            blocks.append(context_block("Reply in this thread to try a different approach."))
        footer = self._footer_block(task_url)
        if footer:
            blocks.append(footer)
        try:
            return self._post_in_thread(text=header, blocks=blocks) is not None
        except Exception as e:
            logger.exception("slack_pr_closed_post_failed", error=str(e))
            return False

    def _personal_github_hint(self) -> str:
        """One muted line telling the reader why the pull request isn't theirs.

        Written for the next run rather than this one: authorship is fixed when a run is
        created, so connecting now changes who the following pull requests belong to, and
        the commits this thread pushes once someone replies here.
        """
        url = personal_integrations_url(self._get_integration().team_id)
        return f"Opened by the PostHog bot. <{url}|Connect your GitHub> so pull requests are opened as you."

    def post_footer(self) -> None:
        """Post the footer alone, for an answer with no message of its own to close.

        Only the composed chart delivery needs this: the answer rode along in the message
        carrying the chart cards, whose blocks are built during delivery, so the footer
        has nothing to attach to.
        """
        footer = self._footer_block()
        if not footer:
            return
        blocks = [footer]
        menu = self._fork_menu()
        if menu:
            blocks.append(fork_menu_actions_block(menu))
        feedback = self._feedback_block()
        if feedback:
            blocks.append(feedback)
        try:
            self._post_in_thread(text=footer["elements"][0]["text"], blocks=blocks)
        except Exception as e:
            logger.warning("slack_app_post_footer_failed", error=str(e))

    def _answer_blocks(
        self, text: str, footer: dict[str, Any] | None, *, markdown: bool
    ) -> list[dict[str, Any]] | None:
        """The blocks carrying one answer, or `None` to post it as plain text instead.

        Under `mrkdwn` a footerless answer needs no blocks, because a plain-text message renders
        `mrkdwn` on its own, so an ordinary message stays the plain-text post it has always been.
        A `markdown` block has no such equivalent: without it Slack shows the Markdown source, so
        the answer always carries one.

        The menu and the thumbs are only asked for once a footer exists, which keeps a reply with
        nothing to describe off the integration lookup behind their gates.
        """
        if markdown:
            blocks = [slack_markdown_block(text)]
        elif footer:
            # `expand` keeps the answer fully visible: a section collapses behind "Show more",
            # which plain text never did.
            blocks = [{"type": "section", "expand": True, "text": {"type": "mrkdwn", "text": text}}]
        else:
            return None
        if not footer:
            return blocks
        menu = self._fork_menu()
        if markdown:
            # A `markdown` block takes no accessory, so the menu follows the answer in an
            # `actions` block of its own, which is where the streamed replies already put it.
            blocks.append(footer)
            if menu:
                blocks.append(fork_menu_actions_block(menu))
        else:
            # The menu hangs off the answer, not the footer: a `context` block rejects
            # interactive elements, and moving the footer to a `section` to hold one
            # would cost it the muted styling that makes it read as a footer.
            if menu:
                blocks[0]["accessory"] = menu
            blocks.append(footer)
        # The thumbs close the message, below the footer, where a reader of any other
        # AI app already looks for them.
        feedback = self._feedback_block()
        if feedback:
            blocks.append(feedback)
        return blocks

    def post_thread_message(self, text: str, with_footer: bool = False, *, markdown: bool = False) -> bool:
        """Post a plain message in the existing thread. Returns whether Slack accepted it.

        ``with_footer`` closes the message with the provenance footer, for the last
        chunk of a non-streamed answer — the streamed path appends its own instead.
        `_answer_blocks` decides what the answer is carried in.

        ``markdown`` says the text is the agent's Markdown, which the relay passes on as
        written. It defaults off for a message of our own wording, which is already Slack
        ``mrkdwn`` and carries no Markdown worth rendering.
        """
        # Text past the block's character cap can only be posted as plain text, which carries
        # no blocks at all. Dropping the footer there costs a line of provenance, while keeping
        # it would cost the whole message. The menu and the thumbs go with it.
        markdown = markdown and len(text) <= SLACK_MARKDOWN_TEXT_MAX_LEN
        fits_in_a_block = markdown or len(text) <= _SECTION_TEXT_LIMIT
        footer = self._footer_block() if with_footer and fits_in_a_block else None
        blocks = self._answer_blocks(text, footer, markdown=markdown)
        try:
            response = self._post_in_thread(text=text, blocks=blocks)
            ts = _response_ts(response)
            if footer and blocks and ts:
                self._last_answer = _PostedAnswer(ts=ts, text=text, blocks=blocks)
            return response is not None
        except SlackApiError as e:
            # Slack rejects a request whose blocks are invalid outright — the `text`
            # fallback does not rescue it — so the answer would go down with its footer.
            # Describing a run must never cost the reader the run's answer. Posting plainly
            # rather than retrying through this method drops every block at once, so a
            # rejection Slack repeats cannot loop.
            if blocks and e.response.get("error") in _BLOCK_REJECTION_ERROR_CODES:
                logger.warning("slack_app_answer_blocks_rejected", error=str(e))
                try:
                    return self._post_in_thread(text=text) is not None
                except Exception as retry_error:
                    logger.warning("slack_post_thread_message_failed", error=str(retry_error))
                    return False
            logger.warning("slack_post_thread_message_failed", error=str(e))
            return False
        except Exception as e:
            logger.warning("slack_post_thread_message_failed", error=str(e))
            return False

    def post_completion(self, task_url: str | None) -> None:
        """Post the no-PR completion message.

        Runs that produce a PR surface it via ``post_pr_opened`` (routed
        through ``_post_pr_opened_notification_once`` for once-per-URL
        semantics). This card is the "task finished without opening a PR"
        terminal state.
        """
        header = "*All done, hedgehog out* :hedgehog:"

        blocks: list[dict[str, Any]] = [
            {"type": "section", "text": {"type": "mrkdwn", "text": header}},
        ]

        self.capture_reply_posted(
            ReplyKind.COMPLETION, delivered=self._delete_progress_and_post(header, blocks, task_url=task_url)
        )

    def post_error(
        self, error: str, task_url: str | None, recovery_hint: str | None = DEFAULT_FAILURE_RECOVERY_HINT
    ) -> None:
        """Post the error message. The session link is in the footer."""
        header = "*The hedgehog hit a snag* :hedgehog: :boom:"
        summary, fix_steps = _split_fix_steps(_format_task_error(error))
        truncated_error = summary[:_ERROR_TEXT_LIMIT]

        blocks: list[dict[str, Any]] = [
            {"type": "section", "text": {"type": "mrkdwn", "text": header}},
            {"type": "section", "text": {"type": "mrkdwn", "text": truncated_error}},
        ]
        if fix_steps:
            blocks.append(
                {"type": "section", "text": {"type": "mrkdwn", "text": f"*To fix it:* {fix_steps[:_ERROR_TEXT_LIMIT]}"}}
            )
        if recovery_hint:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": recovery_hint}})

        self.capture_reply_posted(
            ReplyKind.ERROR,
            delivered=self._delete_progress_and_post(f"{header}\n{truncated_error}", blocks, task_url=task_url),
        )

    def post_note(self, text: str) -> None:
        """Post a plain one-line note to the thread, replacing any progress message."""
        blocks: list[dict[str, Any]] = [
            {"type": "section", "text": {"type": "mrkdwn", "text": text}},
        ]
        self._delete_progress_and_post(text, blocks, with_footer=False)

    def delete_progress(self) -> None:
        """Delete the progress message if it exists."""
        try:
            client = self._get_client()
            progress_ts = self._find_progress_message_ts()
            if not progress_ts:
                return
            try:
                client.chat_delete(channel=self.context.channel, ts=progress_ts)
            except SlackApiError as e:
                if e.response.get("error") != _MESSAGE_NOT_FOUND_ERROR_CODE:
                    raise
            self._remember_progress_ts(None)
        except Exception as e:
            logger.warning("slack_delete_progress_failed", error=str(e))

    def _remember_progress_ts(self, ts: str | None) -> None:
        if ts == self.progress_message_ts:
            return
        self.progress_message_ts = ts
        if not self.task_run_id:
            return
        # Deferred, matching `load_run_footer`.
        from products.tasks.backend.facade.api import update_task_run_state  # noqa: PLC0415

        try:
            if ts:
                update_task_run_state(self.task_run_id, updates={SLACK_PROGRESS_MESSAGE_TS_KEY: ts})
            else:
                update_task_run_state(self.task_run_id, remove_keys=[SLACK_PROGRESS_MESSAGE_TS_KEY])
        except Exception as e:
            logger.warning("slack_progress_ts_store_failed", run_id=self.task_run_id, error=str(e))

    def _delete_progress_and_post(
        self,
        text: str,
        blocks: list[dict[str, Any]],
        with_footer: bool = True,
        task_url: str | None = None,
    ) -> bool:
        """Delete any progress message and post the final one in its place. Returns whether it posted.

        Terminal cards close with the same provenance footer as an answer, session link included.
        """
        if with_footer:
            footer = self._footer_block(task_url)
            if footer:
                blocks = [*blocks, footer]
        try:
            self.delete_progress()
            return self._post_in_thread(text=text, blocks=blocks) is not None
        except Exception as e:
            logger.exception("slack_completion_post_failed", error=str(e))
            return False

    def _session_id(self) -> str:
        return slack_session_id(self._get_integration().integration_id, self.context.channel, self.context.thread_ts)

    @cached_property
    def _actor_posthog_user(self) -> "User | None":
        # Deferred: api.py imports the temporal.ai workflows, which this module's importers do not otherwise load.
        from products.slack_app.backend.api import resolve_posthog_user_from_event  # noqa: PLC0415

        if not self.actor_slack_user_id:
            return None
        integration = self._get_integration()
        try:
            return resolve_posthog_user_from_event(
                slack_user_id=self.actor_slack_user_id,
                probe_integration=integration,
                candidate_integrations=[integration],
            )
        except Exception:
            logger.warning("slack_app_actor_lookup_failed", exc_info=True)
            return None

    def _suggestions_block(self, answer_markdown: str) -> tuple[list[SuggestedReply], dict[str, Any]] | None:
        integration = self._get_integration()
        posthog_user = self._actor_posthog_user
        from ee.hogai.utils.feature_flags import is_privacy_mode_enabled  # noqa: PLC0415

        attribution = slack_reply_attribution(
            privacy_mode=is_privacy_mode_enabled(integration.team),
            trace_id=self.turn_trace_id,
            session_id=self._session_id(),
            distinct_id=posthog_user.distinct_id if posthog_user else None,
            task_id=self.run_footer.task_id,
            run_id=self.run_footer.run_id,
        )
        suggestions = suggest_replies(answer_markdown, attribution, self.turn_person_message)
        if not suggestions:
            return None
        return suggestions, reply_suggestions_block(integration.id, suggestions, self.turn_trace_id)

    def _append_reply_suggestions(self, ts: str, answer_markdown: str) -> list[SuggestedReply]:
        """Add the buttons to an open stream, under the answer and its attachments and above the footer."""
        offered = self._suggestions_block(answer_markdown)
        if offered is None:
            return []
        suggestions, block = offered
        # An append of its own, so a block Slack rejects costs the buttons alone, never the footer.
        appended = self._append_chunks(
            ts, [{"type": "blocks", "blocks": [block]}], "slack_app_reply_suggestions_append_failed"
        )
        return suggestions if appended else []

    def offer_reply_suggestions(self, answer_markdown: str | None) -> None:
        """Add the buttons to the answer's last message, right under the answer text.

        They post as a message of their own only when the answer has no message to extend:
        a plain-text answer with no blocks, or an answer composed with chart cards.
        """
        offered = self._suggestions_block(answer_markdown) if answer_markdown else None
        if offered is None or self._shared_channel_turned_off():
            return
        suggestions, block = offered
        answer = self._last_answer
        if answer is not None:
            try:
                self._get_client().chat_update(
                    channel=self.context.channel,
                    ts=answer.ts,
                    text=answer.text,
                    blocks=[answer.blocks[0], block, *answer.blocks[1:]],
                )
                self._record_suggestions_placed(answer.ts, suggestions, placement="answer")
                return
            except Exception as e:
                logger.warning("slack_app_reply_suggestions_update_failed", error=str(e))
        try:
            response = self._post_in_thread(text=reply_suggestions_fallback_text(suggestions), blocks=[block])
        except Exception as e:
            logger.warning("slack_app_reply_suggestions_post_failed", error=str(e))
            return
        ts = _response_ts(response)
        if ts:
            self._record_suggestions_placed(ts, suggestions, placement="separate")

    def _record_suggestions_placed(self, message_ts: str, suggestions: list[SuggestedReply], *, placement: str) -> None:
        integration = self._get_integration()
        clear_open_suggestions(self._get_client(), integration.id, self.context.channel, self.context.thread_ts)
        remember_open_suggestions(integration.id, self.context.channel, self.context.thread_ts, message_ts)
        capture_slack_event(
            integration,
            "slack app reply suggestions posted",
            slack_user_id=self.actor_slack_user_id,
            posthog_user=self._actor_posthog_user,
            suggestion_count=len(suggestions),
            placement=placement,
            slack_session_id=self._session_id(),
            ai_trace_id=self.turn_trace_id,
            task_id=self.run_footer.task_id,
            run_id=self.run_footer.run_id,
        )

    def offer_feature_tip(self) -> None:
        """React to how the reader feels, then offer one private prompt under the answer: an interview invitation
        if the reader is unhappy, else a tip."""
        if not self.actor_slack_user_id or self._shared_channel_turned_off():
            return
        result: SentimentResult | None = None
        try:
            result = respond_to_sentiment(
                SentimentResponseRequest(
                    integration=self._get_integration(),
                    slack_user_id=self.actor_slack_user_id,
                    posthog_user=self._actor_posthog_user,
                    channel=self.context.channel,
                    thread_ts=self.context.thread_ts,
                    person_message=self.turn_person_message,
                    person_message_ts=self.turn_person_message_ts,
                    run_id=self.task_run_id,
                    trace_id=self.turn_trace_id,
                )
            )
        except Exception:
            logger.warning("slack_app_sentiment_response_failed", exc_info=True)
        try:
            if offer_frustration_invite(
                FrustrationInviteRequest(
                    integration=self._get_integration(),
                    slack_user_id=self.actor_slack_user_id,
                    posthog_user=self._actor_posthog_user,
                    channel=self.context.channel,
                    thread_ts=self.context.thread_ts,
                    signal="message",
                    person_message=self.turn_person_message,
                    trace_id=self.turn_trace_id,
                    unhappy=result.sentiment in UNHAPPY_SENTIMENTS if result is not None else None,
                )
            ):
                return
        except Exception:
            logger.warning("slack_app_interview_invite_failed", exc_info=True)
        try:
            offer_feature_tip(
                TipRequest(
                    integration=self._get_integration(),
                    slack_user_id=self.actor_slack_user_id,
                    posthog_user=self._actor_posthog_user,
                    channel=self.context.channel,
                    thread_ts=self.context.thread_ts,
                    person_message=self.turn_person_message,
                    trace_id=self.turn_trace_id,
                )
            )
        except Exception:
            logger.warning("slack_app_feature_tip_failed", exc_info=True)

    def capture_reply_posted(self, reply_kind: ReplyKind, *, delivered: bool) -> None:
        """Capture a reply the run posted to this thread, so a mention can be followed to its answer.

        ``slack_session_id`` has the same shape as on ``posthog code slack mention received``, which
        is the join between the two events. The reader is resolved the way the mention event resolves
        it, so both events land on the same person.
        """
        try:
            capture_slack_event(
                self._get_integration(),
                "slack app reply posted",
                slack_user_id=self.actor_slack_user_id,
                posthog_user=self._actor_posthog_user,
                reply_kind=str(reply_kind),
                delivered=delivered,
                slack_session_id=self._session_id(),
                task_id=self.run_footer.task_id,
                run_id=self.run_footer.run_id,
                chart_links=self.run_footer.chart_links,
                thread_cost_usd=(
                    float(self.run_footer.thread_cost_usd) if self.run_footer.thread_cost_usd is not None else None
                ),
            )
        except Exception:
            logger.warning("slack_app_reply_posted_capture_failed", reply_kind=str(reply_kind), exc_info=True)
