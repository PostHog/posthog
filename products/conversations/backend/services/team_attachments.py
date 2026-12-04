"""Documents that a team member sends on a widget ticket.

A widget customer has no mailbox and no login, only a session ID that the client picks. So a
document for a widget ticket is stored with a private purpose, which the public media route
refuses to serve. A team member downloads it through the ticket API. A widget response gives a
short-lived URL only to a viewer with a verified identity. Other viewers get the file name.
"""

import re
import copy
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlparse

from django.utils.http import content_disposition_header

from posthog.dataclasses import frozen
from posthog.models.comment import Comment
from posthog.models.team import Team
from posthog.models.uploaded_media import MEDIA_PURPOSE_CONVERSATIONS_PRIVATE_ATTACHMENT, UploadedMedia
from posthog.storage import object_storage
from posthog.utils import absolute_uri

from products.conversations.backend.services.messages import TICKET_MESSAGE_SCOPE
from products.conversations.backend.services.widget_attachments import WidgetMessageBody

# The Comment.item_context key that lists the private documents a team message links to.
TEAM_ATTACHMENTS_CONTEXT_KEY = "team_attachments"

# A widget shows a message for as long as the chat is open, so the link must outlive one poll.
WIDGET_DOWNLOAD_URL_SECONDS = 15 * 60
# The ticket API redirects to this URL at once, so it only has to survive the redirect.
TEAM_DOWNLOAD_URL_SECONDS = 60

_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_DOWNLOAD_PATH = (
    rf"/api/(?:projects|environments)/(?P<team_id>\d+)/conversations/tickets/"
    rf"(?P<ticket_id>{_UUID})/attachments/(?P<media_id>{_UUID})/?"
)
_DOWNLOAD_PATH_RE = re.compile(_DOWNLOAD_PATH)
_MARKDOWN_LINK_RE = re.compile(rf"\[(?P<label>[^\]\n]*)\]\((?:https?://[^\s)/]+)?{_DOWNLOAD_PATH}\)")
_BARE_LINK_RE = re.compile(rf"(?:https?://[^\s)/]+)?{_DOWNLOAD_PATH}")


def team_attachment_url(team_id: int, ticket_id: str, media_id: str) -> str:
    return absolute_uri(f"/api/projects/{team_id}/conversations/tickets/{ticket_id}/attachments/{media_id}/")


def _linked_media_id(href: object, *, team_id: int, ticket_id: str) -> str | None:
    if not isinstance(href, str):
        return None
    match = _DOWNLOAD_PATH_RE.fullmatch(urlparse(href).path)
    if match is None or int(match["team_id"]) != team_id or match["ticket_id"].lower() != ticket_id.lower():
        return None
    return match["media_id"].lower()


@frozen
class _LinkMark:
    """A link mark and the text node that carries it."""

    node: dict[str, Any]
    mark: dict[str, Any]

    @property
    def href(self) -> object:
        return self.mark["attrs"].get("href")


def _link_marks(node: object) -> Iterator[_LinkMark]:
    """Each link mark anywhere in a rich content document."""
    if not isinstance(node, dict):
        return
    for mark in node.get("marks") or []:
        if isinstance(mark, dict) and mark.get("type") == "link" and isinstance(mark.get("attrs"), dict):
            yield _LinkMark(node=node, mark=mark)
    for child in node.get("content") or []:
        yield from _link_marks(child)


def claim_team_attachments(
    team: Team, ticket_id: str, rich_content: object, *, uploader_id: int | None
) -> list[dict[str, str]]:
    """The private documents a new message on this ticket links to, as item_context entries.

    A document counts only when the author of the message uploaded it and no message on another
    ticket lists it. Without these checks, a team member could link a document from a ticket
    they cannot read and have the widget hand it out.
    """
    if uploader_id is None:
        return []
    media_ids = {
        media_id
        for link in _link_marks(rich_content)
        if (media_id := _linked_media_id(link.href, team_id=team.id, ticket_id=ticket_id))
    }
    if not media_ids:
        return []
    claimed: list[dict[str, str]] = []
    for media in UploadedMedia.objects.filter(
        team_id=team.id,
        id__in=media_ids,
        purpose=MEDIA_PURPOSE_CONVERSATIONS_PRIVATE_ATTACHMENT,
        pending=False,
        created_by_id=uploader_id,
    ).order_by("created_at", "id"):
        listed_elsewhere = (
            Comment.objects.filter(
                team_id=team.id,
                scope=TICKET_MESSAGE_SCOPE,
                item_context__contains={TEAM_ATTACHMENTS_CONTEXT_KEY: [{"id": str(media.id)}]},
            )
            .exclude(item_id=ticket_id)
            .exists()
        )
        if not listed_elsewhere:
            claimed.append(
                {
                    "id": str(media.id),
                    "name": media.file_name or "attachment",
                    "content_type": media.content_type or "application/octet-stream",
                }
            )
    return claimed


def team_attachments_context(attachments: list[dict[str, str]]) -> dict[str, Any]:
    return {TEAM_ATTACHMENTS_CONTEXT_KEY: attachments} if attachments else {}


def get_ticket_team_attachment(team_id: int, ticket_id: str, media_id: str) -> UploadedMedia | None:
    """The private document, when a message on this ticket lists it."""
    listed = Comment.objects.filter(
        team_id=team_id,
        scope=TICKET_MESSAGE_SCOPE,
        item_id=ticket_id,
        deleted=False,
        item_context__contains={TEAM_ATTACHMENTS_CONTEXT_KEY: [{"id": media_id.lower()}]},
    ).exists()
    if not listed:
        return None
    return UploadedMedia.objects.filter(
        team_id=team_id,
        id=media_id,
        purpose=MEDIA_PURPOSE_CONVERSATIONS_PRIVATE_ATTACHMENT,
        pending=False,
        serving_disabled_at__isnull=True,
    ).first()


def download_url(media: UploadedMedia, *, seconds: int) -> str | None:
    """A URL that serves the document as a download and stops working after the given time."""
    if not media.media_location:
        return None
    return object_storage.get_presigned_url(
        media.media_location,
        expiration=seconds,
        # A generic type and a forced download, so a browser never renders the document.
        content_type="application/octet-stream",
        content_disposition=content_disposition_header(True, media.file_name or "attachment"),
    )


def _plain_content(content: str, names: dict[str, str]) -> str:
    content = _MARKDOWN_LINK_RE.sub(lambda match: match["label"] or names.get(match["media_id"].lower(), ""), content)
    return _BARE_LINK_RE.sub(lambda match: names.get(match["media_id"].lower(), ""), content)


def widget_team_message_body(
    content: str | None,
    rich_content: dict[str, Any] | None,
    item_context: dict[str, Any] | None,
    *,
    team_id: int,
    ticket_id: str,
    show_attachment_urls: bool,
) -> WidgetMessageBody | None:
    """What a widget response shows of a team message with private documents, or None without any.

    With show_attachment_urls each document link becomes a short-lived download URL. Without it
    the link is removed and the file name stays as text.
    """
    files = (item_context or {}).get(TEAM_ATTACHMENTS_CONTEXT_KEY)
    if not isinstance(files, list) or not files:
        return None
    names = {str(file["id"]).lower(): str(file["name"]) for file in files}

    urls: dict[str, str] = {}
    if show_attachment_urls:
        for media in UploadedMedia.objects.filter(
            team_id=team_id,
            id__in=names.keys(),
            purpose=MEDIA_PURPOSE_CONVERSATIONS_PRIVATE_ATTACHMENT,
            pending=False,
            serving_disabled_at__isnull=True,
        ):
            if url := download_url(media, seconds=WIDGET_DOWNLOAD_URL_SECONDS):
                urls[str(media.id)] = url

    shown_rich_content = copy.deepcopy(rich_content)
    for link in list(_link_marks(shown_rich_content)):
        media_id = _linked_media_id(link.href, team_id=team_id, ticket_id=ticket_id)
        if media_id is None or media_id not in names:
            continue
        if media_id in urls:
            link.mark["attrs"]["href"] = urls[media_id]
        else:
            link.node["marks"] = [other for other in link.node["marks"] if other is not link.mark]

    return WidgetMessageBody(
        content=_plain_content(content or "", names),
        rich_content=shown_rich_content,
        attachments=[
            {
                "name": str(file["name"]),
                "content_type": str(file["content_type"]),
                **({"url": urls[file_id]} if (file_id := str(file["id"]).lower()) in urls else {}),
            }
            for file in files
        ],
    )
