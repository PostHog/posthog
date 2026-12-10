"""Slack delivery.

The wire and its telemetry come from `posthog/egress/slack`, through `SlackIntegration`. What
stays here is the part that is about alerts: which destination a message goes to, and how a
message becomes blocks.
"""

import re
import unicodedata
from dataclasses import replace
from functools import partial
from http.client import HTTPException
from typing import Any, Final
from urllib.error import HTTPError, URLError

from django.db import DatabaseError

import structlog
from slack_sdk.errors import SlackApiError

from posthog.email import is_email_available
from posthog.integrations import IntegrationManager, IntegrationNotFound, IntegrationRecord
from posthog.models.integration import SlackIntegration
from posthog.models.organization import OrganizationMembership
from posthog.models.team import Team
from posthog.models.user_integration import UserIntegration
from posthog.slack.channels import (
    MAX_SECTION_CHARS,
    SlackButton,
    actions_block,
    clip_text,
    context_block,
    header_block,
    image_block,
    post_message,
    section_block,
    update_message,
)
from posthog.slack.formatting import escape_slack_mrkdwn
from posthog.user_permissions import user_can_access_team

from products.alerts_platform.backend.delivery.describers import slack_renderer_for
from products.alerts_platform.backend.delivery.message import UNTRACKED_GROUPS_LABEL, AlertMessage
from products.alerts_platform.backend.delivery.transport import (
    DeliveryAmbiguous,
    DeliveryError,
    DestinationMisconfigured,
    DestinationRefused,
    MessageHandle,
)
from products.alerts_platform.backend.facade.contracts import (
    SLACK_IMAGE_SLOT_BLOCK_ID,
    AlertDestinationData,
    AlertEventKind,
    MessageDetail,
    MessageImage,
    SlackMemberLookup,
    SlackMessageContent,
)

logger = structlog.get_logger(__name__)

PROVIDER: Final = "slack"

# Slack refuses a post whose context element is over 3000 characters.
MAX_CONTEXT_CHARS: Final = 3000

# Separates alert traffic from the API-driven calls on the shared Slack egress metrics.
EGRESS_SOURCE: Final = "alerts"

# Leave time to send and edit the root even when the optional member lookup is slow.
SLACK_MEMBER_LOOKUP_TIMEOUT_SECONDS: Final = 2
SLACK_SEND_TIMEOUT_SECONDS: Final = 6
SLACK_EDIT_TIMEOUT_SECONDS: Final = 3

# What Slack answers when it cannot fetch an image block, such as an expired chart URL. It refuses
# the whole message, so the message goes again without its image rather than not at all.
IMAGE_REFUSAL: Final = "invalid_blocks"


# Slack leaves a bare URL in a verbatim section as plain text, so a URL detail is written as a
# `<url>` link. The URL is the visible text of its link, so it shows where it goes, and a host holds no
# `user@` prefix that could make it read as another site.
# Only a rule detail whose label ends `_url` becomes a link, so ingested data cannot choose the site it
# opens: a rule label takes no template, and `validate_annotations` lets none into a `_url` host.
# A rule label takes no URL check, so the value must be `https` with a plain host, as a `_url` annotation
# must (`_LINK_HOST` in `rule_metadata.py`), and hold no format character, which could reverse what the
# link shows.
_LINK_VALUE: Final = re.compile(r"https://[a-zA-Z0-9.-]+(?::[0-9]+)?(?:[/?#][^\s<>|]*)?")
_LINK_LABEL: Final = re.compile(r"[\w .-]+")
MAX_LINK_LINES: Final = 8


def _is_link(detail: MessageDetail) -> bool:
    if not detail.label.endswith("_url"):
        return False
    if not (_LINK_VALUE.fullmatch(detail.value) and _LINK_LABEL.fullmatch(detail.label)):
        return False
    return all(unicodedata.category(char) != "Cf" for char in detail.value)


def _line(detail: MessageDetail) -> str:
    # The value carries a query error, which is user-written text. Unescaped `<...>` is live in
    # mrkdwn, so `<!channel>` would broadcast and `<url|label>` would render a disguised link.
    return f"*{detail.label}:* {escape_slack_mrkdwn(detail.value)}"


def _body(details: tuple[MessageDetail, ...]) -> str:
    lines = [_line(detail) for detail in details]
    body = "\n".join(lines)
    if len(body) <= MAX_SECTION_CHARS:
        return body
    # An error message can carry a whole query, so it is the value that overflows. Clipping the
    # joined body would drop every detail after it, and the failure count is one of those.
    share = (MAX_SECTION_CHARS - len(lines) + 1) // len(lines)
    return "\n".join(clip_text(line, share) for line in lines)


def _link_line(detail: MessageDetail) -> str:
    return f"*{detail.label}:* <{escape_slack_mrkdwn(detail.value)}>"


def _verbatim_section(text: str) -> dict[str, Any]:
    block = section_block(text)
    # Escaping stops `<!here>`, but Slack also parses a bare `@here` into a broadcast unless the
    # text is verbatim. A rule annotation can carry query results into this text.
    block["text"]["verbatim"] = True
    return block


def _details_blocks(
    details: tuple[MessageDetail, ...], rule_details: tuple[MessageDetail, ...]
) -> list[dict[str, Any]]:
    # Escaping grows each `&` fivefold, and a link cut in half is broken, so only whole links that
    # fit go in.
    links: list[str] = []
    text = list(details)
    room = MAX_SECTION_CHARS
    for detail in rule_details:
        if len(links) < MAX_LINK_LINES and _is_link(detail) and len(line := _link_line(detail)) <= room:
            links.append(line)
            room -= len(line) + 1
        else:
            text.append(detail)
    blocks: list[dict[str, Any]] = []
    if text:
        blocks.append(_verbatim_section(_body(tuple(text))))
    if links:
        blocks.append(_verbatim_section("\n".join(links)))
    return blocks


def blocks_for(message: AlertMessage) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = [header_block(message.title)]
    blocks.extend(_details_blocks(message.details, message.rule_details))
    elements: list[str] = []
    if message.context:
        # Context names things a user chose, such as services, so it is escaped like a detail.
        # Escaping can grow it fourfold, so the clip comes after it.
        elements.append(clip_text(" | ".join(escape_slack_mrkdwn(line) for line in message.context), MAX_CONTEXT_CHARS))
    if message.project is not None:
        # Its own element, so a clipped context line never cuts the link in half.
        elements.append(f"Project: <{message.project.url}|{escape_slack_mrkdwn(message.project.label)}>")
    if elements:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": text} for text in elements]})
    if message.image is not None:
        blocks.append(image_block(message.image.url, message.image.alt_text))
    actions = actions_block([SlackButton(text=link.label, url=link.url) for link in message.links])
    actions["elements"].extend(message.slack_elements)
    blocks.append(actions)
    return blocks


# Slack refuses the whole message for a picture it cannot show, and for a native chart it cannot
# draw, so both are what the retry leaves out.
_PICTURE_BLOCK_TYPES: Final = frozenset({"image", "data_visualization"})


def _without_images(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [block for block in blocks if block.get("type") not in _PICTURE_BLOCK_TYPES]


def content_for(
    *, team_id: int, message: AlertMessage, lookup_slack_member: SlackMemberLookup | None = None
) -> SlackMessageContent:
    renderer = slack_renderer_for(message.source)
    if renderer is not None:
        try:
            content = renderer(
                team_id=team_id,
                transition=message.transition,
                alert_name=message.alert_name,
                alert_url=message.alert_url,
                project=message.project,
                image=message.image,
                lookup_slack_member=lookup_slack_member,
            )
            if content is not None:
                return _with_untracked_groups(content, message)
        except Exception:
            logger.exception("alerts_platform.slack_renderer_failed", source=message.source.value)
            # Counted as well as logged: the fallback is invisible to the recipient, so a renderer
            # broken for every message would otherwise show up only as a card nobody recognizes.
            # Imported here because source apps reach this module from ready(), and the metrics
            # module would load temporalio into every process at startup.
            from products.alerts_platform.backend.temporal.metrics import (  # noqa: PLC0415 - keeps temporalio off the import path
                increment_slack_renderer_failures,
                safe_record,
            )

            safe_record(increment_slack_renderer_failures, message.source.value)
    return SlackMessageContent(text=escape_slack_mrkdwn(message.title), blocks=blocks_for(message))


def _above_actions(blocks: list[dict[str, Any]], notices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`notices` inserted above the action row, or appended when the blocks have none.

    By position rather than by index from the end, because `SourceSlackRenderer` promises nothing
    about the block order a source returns.
    """
    for index, block in enumerate(blocks):
        if block.get("type") == "actions":
            return [*blocks[:index], *notices, *blocks[index:]]
    return [*blocks, *notices]


def _with_untracked_groups(content: SlackMessageContent, message: AlertMessage) -> SlackMessageContent:
    untracked = tuple(detail for detail in message.details if detail.label == UNTRACKED_GROUPS_LABEL)
    notice_blocks = _details_blocks(untracked, message.rule_details if content.include_platform_context else ())
    if not notice_blocks:
        return content
    # The warning says the alert is at its group limit, so a reader who misses it reads a truncated
    # alert as a complete one. It goes wherever the renderer left room, never nowhere.
    if not content.attachments:
        return replace(content, blocks=_above_actions(content.blocks, notice_blocks))
    last = content.attachments[-1]
    attachments = [*content.attachments[:-1], {**last, "blocks": _above_actions(last.get("blocks", []), notice_blocks)}]
    return replace(content, attachments=attachments)


def _without_image_content(content: SlackMessageContent) -> SlackMessageContent:
    return replace(
        content,
        blocks=_without_images(content.blocks),
        attachments=[
            {**attachment, "blocks": _without_images(attachment.get("blocks", []))}
            for attachment in content.attachments
        ],
    )


# Only codes a customer's own setup causes, each with what happened and what to change. The alert's
# creator is told about these. A code a platform bug can also cause, such as `missing_scope`, stays a
# failure so the platform's alert still sees it. `channel_not_found` counts as the customer's, because
# the destination sends to the channel id it stored, and Slack answers that code for a deleted channel
# or a private channel the app is not in. `invalid_auth` counts too. Slack also answers it for a call from
# an IP outside the app's allowed ranges, but that refuses every workspace at once and shows as a jump in
# `misconfigured` deliveries, not as one alert's failure.
_MISCONFIGURED_ERRORS: Final = {
    "not_in_channel": (
        "The PostHog app is not in this channel.",
        "Invite it with /invite @PostHog in the channel, or pick another channel for the alert.",
    ),
    **dict.fromkeys(
        ("account_inactive", "invalid_auth", "token_revoked"),
        (
            "The Slack connection is no longer active.",
            "Reconnect Slack in the project's integrations, or pick another destination for the alert.",
        ),
    ),
    "is_archived": (
        "This channel is archived.",
        "Unarchive the channel in Slack, or pick another channel for the alert.",
    ),
    "channel_not_found": (
        "Slack can't find this channel. It was deleted, or it is private and the PostHog app is not in it.",
        "Invite the app with /invite @PostHog in the channel, or pick another channel for the alert.",
    ),
}


def _slack_refusal(code: Any, refused: str) -> DeliveryError:
    """The code stays in the text, so a refusal can be searched for in the worker's logs."""
    misconfigured = _MISCONFIGURED_ERRORS.get(code)
    if misconfigured is None:
        return DeliveryError(f"Slack refused the {refused}: {code}")
    explanation, remedy = misconfigured
    return DestinationRefused(f"Slack refused the {refused}: {code}. {explanation}", remedy=remedy)


def _maybe_posted(error: OSError | HTTPException) -> bool:
    """Whether Slack may have taken the post before the failure.

    urllib raises `URLError` only while it is still writing the request, which covers a connect
    timeout, so Slack never had the whole post. Any other socket or HTTP error, a read timeout
    included, comes while waiting for or reading the answer, after the post was sent.
    """
    if isinstance(error, URLError):
        return False
    # slack_sdk reads the body of an HTTP error answer, a 429 included. When that read times out,
    # the timeout carries the answer as its context, and the answer says Slack refused the post.
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, HTTPError):
            return False
        cause = cause.__cause__ or cause.__context__
    return True


def _refused_image(error: SlackApiError, content: SlackMessageContent) -> bool:
    return error.response.get("error") == IMAGE_REFUSAL and _without_image_content(content) != content


def _with_state_line(blocks: list[dict[str, Any]], state_line: str) -> list[dict[str, Any]]:
    """The opening blocks unchanged, with the state line above the buttons `blocks_for` ends with.

    The state line is platform text, built from a state and a time, so it is not escaped.
    A source renderer promises no trailing action row, so an empty list appends instead.
    """
    if not blocks:
        return [context_block(state_line)]
    return [*blocks[:-1], context_block(state_line), blocks[-1]]


def _image_in_slot(blocks: list[dict[str, Any]], image: MessageImage) -> list[dict[str, Any]]:
    return [
        {**image_block(image.url, image.alt_text), "block_id": SLACK_IMAGE_SLOT_BLOCK_ID}
        if block.get("block_id") == SLACK_IMAGE_SLOT_BLOCK_ID
        else block
        for block in blocks
    ]


def _image_slot(content: dict[str, Any]) -> dict[str, Any] | None:
    attachment_blocks = (
        block for attachment in content.get("attachments") or [] for block in attachment.get("blocks", [])
    )
    for block in [*content.get("blocks", []), *attachment_blocks]:
        if block.get("block_id") == SLACK_IMAGE_SLOT_BLOCK_ID:
            return block
    return None


def _root_with_image(root_content: dict[str, Any], image: MessageImage) -> dict[str, Any]:
    content = {**root_content, "blocks": _image_in_slot(root_content.get("blocks", []), image)}
    if attachments := root_content.get("attachments"):
        content["attachments"] = [
            {**attachment, "blocks": _image_in_slot(attachment.get("blocks", []), image)} for attachment in attachments
        ]
    return content


def _opening_content(content: SlackMessageContent) -> dict[str, Any]:
    root_content: dict[str, Any] = {"blocks": content.blocks, "text": content.text}
    if content.parse is not None:
        # Slack resets parsing on edits, so keep the source policy with the opening content.
        root_content["parse"] = content.parse
    if not content.include_platform_context:
        root_content["include_platform_context"] = False
    if content.attachments:
        root_content["attachments"] = content.attachments
        # An attachment card posts no blocks, but a reader from before attachments existed
        # edits `blocks` and indexes its last element. During a rolling deploy or a
        # rollback that reader handles the resolve, so it is given one block to work on.
        # `edit_root` below ignores this and sends the posted blocks instead.
        root_content["blocks"] = content.blocks or [section_block(content.text)]
    return root_content


def _lookup_slack_member(team_id: int, integration: IntegrationRecord, user_id: int) -> str | None:
    workspace = integration.integration_id
    if not workspace:
        return None
    try:
        team = Team.objects.filter(id=team_id).first()
        if team is None:
            return None
        membership = (
            OrganizationMembership.objects.filter(
                organization_id=team.organization_id, user_id=user_id, user__is_active=True
            )
            .select_related("user")
            .first()
        )
        if membership is None or not user_can_access_team(membership.user, team):
            return None
        user = membership.user
        linked_id = (
            UserIntegration.objects.filter(
                user=user, kind=UserIntegration.IntegrationKind.SLACK, config__slack_team_id=workspace
            )
            .order_by("-created_at")
            .values_list("integration_id", flat=True)
            .first()
        )
        slack = SlackIntegration(integration, source=EGRESS_SOURCE, timeout_seconds=SLACK_MEMBER_LOOKUP_TIMEOUT_SECONDS)
        if linked_id:
            member = slack.get_user_by_id(linked_id)
        elif user.is_email_verified and user.email and is_email_available():
            member = slack.get_member_by_email(user.email)
        else:
            return None
        member_id = member.get("id") if member is not None else None
        return member_id if isinstance(member_id, str) else None
    except (DatabaseError, SlackApiError, OSError, HTTPException) as error:
        logger.info(
            "alerts_platform_slack_member_lookup_unavailable", integration_id=integration.id, error=type(error).__name__
        )
        return None


class SlackTransport:
    provider = PROVIDER

    def channel_target(self, target: AlertDestinationData) -> str:
        return target.get("slack_channel_id", "")

    def deliver(
        self,
        *,
        team_id: int,
        target: AlertDestinationData,
        message: AlertMessage,
        in_reply_to: MessageHandle | None = None,
    ) -> MessageHandle | None:
        workspace_id = target.get("slack_workspace_id")
        channel = target.get("slack_channel_id")
        if workspace_id is None or channel is None:
            raise DeliveryError("This Slack destination is missing its workspace or channel.")

        integration = self._integration(team_id=team_id, workspace_id=workspace_id)
        slack = SlackIntegration(integration, source=EGRESS_SOURCE, timeout_seconds=SLACK_SEND_TIMEOUT_SECONDS)
        content = content_for(
            team_id=team_id, message=message, lookup_slack_member=partial(_lookup_slack_member, team_id, integration)
        )

        def post(content: SlackMessageContent) -> Any:
            return post_message(
                slack,
                channel,
                content.blocks,
                content.text,
                thread_ts=in_reply_to.external_ref.get("ts") if in_reply_to else None,
                # A root edit notifies nobody, and a thread reply notifies only the people who follow
                # the thread. So a resolve and a repeat firing also go to the channel, where legacy
                # posted each one as a new message.
                reply_broadcast=in_reply_to is not None
                and message.transition.kind.delivered_as in (AlertEventKind.RESOLVED, AlertEventKind.FIRING),
                parse=content.parse,
                **({"attachments": content.attachments} if content.attachments else {}),
            )

        try:
            try:
                response = post(content)
            except SlackApiError as error:
                if not _refused_image(error, content):
                    raise
                content = _without_image_content(content)
                response = post(content)
        except SlackApiError as error:
            raise _slack_refusal(error.response.get("error"), "message") from error
        except (OSError, HTTPException) as error:
            if not _maybe_posted(error):
                raise
            raise DeliveryAmbiguous(
                f"Slack's answer was lost, so the message may have posted: {type(error).__name__}"
            ) from error
        timestamp = response.get("ts")
        if not timestamp:
            raise DeliveryError("Slack accepted the message but returned no timestamp to reply to.")
        return MessageHandle(
            external_ref={"channel": channel, "ts": timestamp},
            root_content=_opening_content(content) if in_reply_to is None else None,
        )

    def edit_root(self, *, team_id: int, target: AlertDestinationData, root: MessageHandle, state_line: str) -> None:
        # A chart URL expires, so an edit long after the opening message can lose it.
        self._update_root(team_id=team_id, target=target, root=root, state_line=state_line, drop_refused_image=True)

    def add_root_image(
        self,
        *,
        team_id: int,
        target: AlertDestinationData,
        root: MessageHandle,
        image: MessageImage,
        state_line: str | None,
    ) -> dict[str, Any] | None:
        """Puts `image` into the opening message's image slot, and returns the content to keep as the root.

        None when the message has no image slot, as a message from a source without images has none.
        A slot that already holds an image is left as it is, so a retried edit changes nothing.
        """
        if not root.root_content:
            raise DeliveryError("This Slack conversation has no opening message to edit.")
        slot = _image_slot(root.root_content)
        if slot is None:
            return None
        if slot.get("type") == "image":
            return root.root_content
        content = _root_with_image(root.root_content, image)
        # A refused image is the edit's whole point, so the edit fails rather than going out unchanged.
        self._update_root(
            team_id=team_id,
            target=target,
            root=MessageHandle(external_ref=root.external_ref, root_content=content),
            state_line=state_line,
            drop_refused_image=False,
        )
        return content

    def _update_root(
        self,
        *,
        team_id: int,
        target: AlertDestinationData,
        root: MessageHandle,
        state_line: str | None,
        drop_refused_image: bool,
    ) -> None:
        workspace_id = target.get("slack_workspace_id")
        channel = root.external_ref.get("channel")
        ts = root.external_ref.get("ts")
        if workspace_id is None or not channel or not ts or not root.root_content:
            raise DeliveryError("This Slack conversation has no opening message to edit.")
        # An edit timeout is not ambiguous: `chat.update` sets the same content again on a retry,
        # and dispatch counts a failed state edit without failing the send.
        slack = SlackIntegration(
            self._integration(team_id=team_id, workspace_id=workspace_id),
            source=EGRESS_SOURCE,
            timeout_seconds=SLACK_EDIT_TIMEOUT_SECONDS,
        )
        original = root.root_content
        if original.get("include_platform_context", True) is False:
            state_line = None
        attachments = original.get("attachments") or []
        text = f"{original['text']} ({state_line})" if state_line and original["text"] else original["text"]
        if attachments:
            if state_line:
                attachments = [
                    *attachments[:-1],
                    {
                        **attachments[-1],
                        # Screen readers read the fallback text rather than the blocks, so it carries the
                        # current state too.
                        "fallback": f"{attachments[-1].get('fallback', '')} ({state_line})",
                        "blocks": _with_state_line(attachments[-1].get("blocks", []), state_line),
                    },
                ]
            # The card is the attachment. `original["blocks"]` holds only the stand-in an older
            # reader would need, so the edit restores what the opening message actually posted.
            blocks: list[dict[str, Any]] = []
        else:
            blocks = _with_state_line(original["blocks"], state_line) if state_line else original["blocks"]
        content = SlackMessageContent(
            text=text, blocks=blocks, attachments=attachments, parse="none" if original.get("parse") == "none" else None
        )

        def update(content: SlackMessageContent) -> None:
            update_message(
                slack,
                channel,
                ts,
                content.blocks,
                content.text,
                parse=content.parse,
                **({"attachments": content.attachments} if content.attachments else {}),
            )

        try:
            try:
                update(content)
            except SlackApiError as error:
                if not drop_refused_image or not _refused_image(error, content):
                    raise
                update(_without_image_content(content))
        except SlackApiError as error:
            raise _slack_refusal(error.response.get("error"), "edit") from error

    def _integration(self, *, team_id: int, workspace_id: int) -> IntegrationRecord:
        # Scoped by team as well as by id. The destination names an integration, and nothing
        # between the destination and here checks that it still belongs to the sending team.
        try:
            return IntegrationManager.slack.oauth.get(team_id, workspace_id)
        except IntegrationNotFound as error:
            raise DestinationMisconfigured("The Slack workspace for this alert is not connected.") from error
