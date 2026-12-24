"""Documents that a team member sends on a widget ticket.

A widget customer has no mailbox and no login, only a session ID that the client picks. So a
document for a widget ticket is stored with a private purpose, which the public media route
refuses to serve. A team member downloads it through the ticket API. A widget response gives a
short-lived URL only to a viewer with a verified identity. Other viewers get the file name.

A ticket serves a document only while a message on that ticket links it, and only when the
author of that message uploaded the document. Both facts come from columns the server sets, so
no client-written metadata decides who gets a document, and every API that writes a ticket
message follows the same rule.
"""

import re
import copy
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from urllib.parse import urlparse

from django.core.cache import cache
from django.utils import timezone
from django.utils.http import content_disposition_header

import structlog

from posthog.dataclasses import frozen
from posthog.models.comment import Comment
from posthog.models.uploaded_media import (
    MEDIA_PURPOSE_CONVERSATIONS_PRIVATE_ATTACHMENT,
    MEDIA_PURPOSE_CONVERSATIONS_UNSENT_PRIVATE_ATTACHMENT,
    UploadedMedia,
)
from posthog.storage import object_storage
from posthog.storage.object_storage import ObjectStorageError
from posthog.utils import absolute_uri

from products.conversations.backend.services.messages import TICKET_MESSAGE_SCOPE
from products.conversations.backend.services.widget_attachments import WidgetMessageBody

logger = structlog.get_logger(__name__)

# A new upload is unsent. The sweep makes it sent once a message links it, or deletes it.
TEAM_DOCUMENT_PURPOSES = (
    MEDIA_PURPOSE_CONVERSATIONS_PRIVATE_ATTACHMENT,
    MEDIA_PURPOSE_CONVERSATIONS_UNSENT_PRIVATE_ATTACHMENT,
)

# A widget shows a message for as long as the chat is open, so the link must outlive one poll.
WIDGET_DOWNLOAD_URL_SECONDS = 15 * 60
# The ticket API redirects to this URL at once, so it only has to survive the redirect.
TEAM_DOWNLOAD_URL_SECONDS = 60
# How long an upload can wait in a reply draft before the sweep deletes it.
UNSENT_DOCUMENT_MAX_AGE = timedelta(hours=24)
UNSENT_DOCUMENT_SWEEP_BATCH_SIZE = 500
# Where the pass over sent documents continues on the next run. It starts over when the key is lost.
_SENT_DOCUMENT_SWEEP_CURSOR_KEY = "conversations:sent_document_sweep_cursor"
_SENT_DOCUMENT_SWEEP_CURSOR_SECONDS = 24 * 60 * 60

_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_DOWNLOAD_PATH = (
    rf"/api/(?:projects|environments)/(?P<team_id>\d+)/conversations/tickets/"
    rf"(?P<ticket_id>{_UUID})/attachments/(?P<media_id>{_UUID})/?"
)
_DOWNLOAD_PATH_RE = re.compile(_DOWNLOAD_PATH)
# The label excludes "[", so a line of opening brackets cannot make the match quadratic.
_MARKDOWN_LINK_RE = re.compile(rf"\[(?P<label>[^\[\]\n]*)\]\((?:https?://[^\s)/]+)?{_DOWNLOAD_PATH}\)")
_BARE_LINK_RE = re.compile(rf"(?:https?://[^\s)/]+)?{_DOWNLOAD_PATH}")
_DOWNLOAD_PATH_MARKER = "/attachments/"


@frozen
class _LinkMark:
    """A link mark and the text node that carries it."""

    node: dict[str, Any]
    mark: dict[str, Any]

    @property
    def href(self) -> object:
        return self.mark["attrs"].get("href")


def team_attachment_url(team_id: int, ticket_id: str, media_id: str) -> str:
    return absolute_uri(f"/api/projects/{team_id}/conversations/tickets/{ticket_id}/attachments/{media_id}/")


def _linked_media_id(href: object, *, team_id: int, ticket_id: str) -> str | None:
    if not isinstance(href, str):
        return None
    match = _DOWNLOAD_PATH_RE.fullmatch(urlparse(href).path)
    if match is None or int(match["team_id"]) != team_id or match["ticket_id"].lower() != ticket_id.lower():
        return None
    return match["media_id"].lower()


def _link_marks(node: object) -> Iterator[_LinkMark]:
    """Each link mark anywhere in a rich content document."""
    if not isinstance(node, dict):
        return
    for mark in node.get("marks") or []:
        if isinstance(mark, dict) and mark.get("type") == "link" and isinstance(mark.get("attrs"), dict):
            yield _LinkMark(node=node, mark=mark)
    for child in node.get("content") or []:
        yield from _link_marks(child)


def _linked_media_ids(rich_content: object, *, team_id: int, ticket_id: str) -> set[str]:
    return {
        media_id
        for link in _link_marks(rich_content)
        if (media_id := _linked_media_id(link.href, team_id=team_id, ticket_id=ticket_id))
    }


def _documents(team_id: int, media_ids: set[str], *, uploader_id: int | None) -> list[UploadedMedia]:
    """The private documents among these IDs that this team member uploaded."""
    if not media_ids or uploader_id is None:
        return []
    return list(
        UploadedMedia.objects.filter(
            team_id=team_id,
            id__in=media_ids,
            purpose__in=TEAM_DOCUMENT_PURPOSES,
            created_by_id=uploader_id,
            pending=False,
            serving_disabled_at__isnull=True,
        )
    )


def get_ticket_team_attachment(team_id: int, ticket_id: str, media_id: str) -> UploadedMedia | None:
    """The private document, while a message on this ticket by its uploader links it."""
    media_id = media_id.lower()
    media = UploadedMedia.objects.filter(
        team_id=team_id,
        id=media_id,
        purpose__in=TEAM_DOCUMENT_PURPOSES,
        pending=False,
        serving_disabled_at__isnull=True,
    ).first()
    if media is None or media.created_by_id is None:
        return None
    messages = Comment.objects.filter(
        team_id=team_id,
        scope=TICKET_MESSAGE_SCOPE,
        item_id=ticket_id,
        deleted=False,
        created_by_id=media.created_by_id,
        rich_content__icontains=media_id,
    ).only("rich_content")
    if any(media_id in _linked_media_ids(m.rich_content, team_id=team_id, ticket_id=ticket_id) for m in messages):
        return media
    return None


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
    if _DOWNLOAD_PATH_MARKER not in content:
        return content
    content = _MARKDOWN_LINK_RE.sub(lambda match: match["label"] or names.get(match["media_id"].lower(), ""), content)
    return _BARE_LINK_RE.sub(lambda match: names.get(match["media_id"].lower(), ""), content)


def widget_team_message_body(
    content: str | None,
    rich_content: dict[str, Any] | None,
    *,
    team_id: int,
    ticket_id: str,
    author_id: int | None,
    show_attachment_urls: bool,
) -> WidgetMessageBody | None:
    """What a widget response shows of a team message that links private documents, or None without any.

    With show_attachment_urls each document link becomes a short-lived download URL. Without it
    the link is removed and the file name stays as text. A link to a document that the author
    did not upload is removed for every viewer.
    """
    linked_ids = _linked_media_ids(rich_content, team_id=team_id, ticket_id=ticket_id)
    if not linked_ids:
        return None
    documents = sorted(
        _documents(team_id, linked_ids, uploader_id=author_id), key=lambda media: (media.created_at, str(media.id))
    )
    names = {str(media.id): media.file_name or "attachment" for media in documents}

    urls: dict[str, str] = {}
    if show_attachment_urls:
        for media in documents:
            if url := download_url(media, seconds=WIDGET_DOWNLOAD_URL_SECONDS):
                urls[str(media.id)] = url

    shown_rich_content = copy.deepcopy(rich_content)
    for link in list(_link_marks(shown_rich_content)):
        media_id = _linked_media_id(link.href, team_id=team_id, ticket_id=ticket_id)
        if media_id is None:
            continue
        if media_id in urls:
            link.mark["attrs"]["href"] = urls[media_id]
        else:
            link.node["marks"] = [other for other in link.node["marks"] if other is not link.mark]

    attachments: list[dict[str, str]] = []
    for media in documents:
        attachment = {"name": names[str(media.id)], "content_type": media.content_type or "application/octet-stream"}
        if str(media.id) in urls:
            attachment["url"] = urls[str(media.id)]
        attachments.append(attachment)

    return WidgetMessageBody(
        content=_plain_content(content or "", names), rich_content=shown_rich_content, attachments=attachments
    )


def _uploader_message_links(media: UploadedMedia, *, include_deleted: bool) -> bool:
    if media.created_by_id is None:
        return False
    messages = Comment.objects.filter(
        team_id=media.team_id,
        scope=TICKET_MESSAGE_SCOPE,
        created_by_id=media.created_by_id,
        rich_content__icontains=str(media.id),
    )
    if not include_deleted:
        messages = messages.filter(deleted=False)
    return messages.exists()


def _delete_document(media: UploadedMedia) -> bool:
    if media.media_location:
        try:
            object_storage.delete(media.media_location)
        except ObjectStorageError:
            logger.warning("conversations_document_delete_failed", team_id=media.team_id, media_id=media.id)
            return False
    media.delete()
    return True


def _sweep_unlinked_sent_documents() -> int:
    """Delete sent documents that no message links any more, one batch of the table per run.

    An edit can remove the link from a message. The ticket purge finds a document through the
    message text, so it would never find that document. A deleted message still counts as a
    link, because the purge reads deleted messages and removes the document with the ticket.
    """
    cursor = cache.get(_SENT_DOCUMENT_SWEEP_CURSOR_KEY)
    sent = UploadedMedia.objects.filter(
        purpose=MEDIA_PURPOSE_CONVERSATIONS_PRIVATE_ATTACHMENT, serving_disabled_at__isnull=True
    ).order_by("id")
    if cursor:
        sent = sent.filter(id__gt=cursor)
    batch = list(sent[:UNSENT_DOCUMENT_SWEEP_BATCH_SIZE])
    swept = 0
    for media in batch:
        if not _uploader_message_links(media, include_deleted=True) and _delete_document(media):
            swept += 1
    if len(batch) < UNSENT_DOCUMENT_SWEEP_BATCH_SIZE:
        cache.delete(_SENT_DOCUMENT_SWEEP_CURSOR_KEY)
    else:
        cache.set(_SENT_DOCUMENT_SWEEP_CURSOR_KEY, str(batch[-1].id), timeout=_SENT_DOCUMENT_SWEEP_CURSOR_SECONDS)
    return swept


def sweep_unsent_team_documents() -> int:
    """Delete private documents that no message links. Returns the number of files removed.

    An upload has no ticket message yet, so a ticket purge cannot find it. A document becomes
    sent here when a message by its uploader links it. A document that staff took down is
    kept, so the takedown can be audited.
    """
    cutoff = timezone.now() - UNSENT_DOCUMENT_MAX_AGE
    unsent = UploadedMedia.objects.filter(
        purpose=MEDIA_PURPOSE_CONVERSATIONS_UNSENT_PRIVATE_ATTACHMENT,
        created_at__lt=cutoff,
        serving_disabled_at__isnull=True,
    ).order_by("created_at")[:UNSENT_DOCUMENT_SWEEP_BATCH_SIZE]
    # The sent pass runs first, so a document that this run marks as sent is not checked twice.
    swept = _sweep_unlinked_sent_documents()
    for media in unsent:
        if _uploader_message_links(media, include_deleted=False):
            UploadedMedia.objects.filter(id=media.id).update(purpose=MEDIA_PURPOSE_CONVERSATIONS_PRIVATE_ATTACHMENT)
        elif _delete_document(media):
            swept += 1
    if swept:
        logger.info("conversations_team_documents_swept", swept=swept)
    return swept
