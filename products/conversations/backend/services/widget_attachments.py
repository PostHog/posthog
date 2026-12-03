"""Customer file uploads through the public widget API.

Anyone who holds a widget token can call the upload endpoint, so an upload is not a public file
yet. It is stored pending, which the media route does not serve, and bound to its uploader. Only
a message from the same uploader makes it a ticket attachment. A widget response gives the file's
URL only to a viewer with a verified identity.
"""

import uuid
import hashlib
from typing import Any

from django.core.cache import cache

import structlog

from posthog.dataclasses import frozen
from posthog.models.team import Team
from posthog.models.uploaded_media import UploadedMedia, is_inline_safe_content_type, sniff_image_content_type
from posthog.token_bucket import BucketDecision, BucketUnavailable, Budget, consume

from products.conversations.backend.services.attachments import (
    CONVERSATIONS_ATTACHMENT_MEDIA_PURPOSE,
    build_content_with_images,
    sanitize_attachment_filename,
    save_uploaded_media,
)

logger = structlog.get_logger(__name__)

WIDGET_ATTACHMENT_MAX_BYTES = 10 * 1024 * 1024
WIDGET_MAX_ATTACHMENTS_PER_MESSAGE = 5
# How long an upload waits for its message. The abandoned-upload sweep deletes the file later.
WIDGET_ATTACHMENT_CLAIM_SECONDS = 60 * 60

PDF_CONTENT_TYPE = "application/pdf"
_PDF_MAGIC = b"%PDF-"

# Unverified uploaders can create a new session for each request, so a limit for each session
# would not hold. They share one budget for the team, separate from verified uploaders, so a
# flood of unverified uploads cannot stop a verified customer from attaching a file.
UNVERIFIED_TEAM_UPLOAD_BUDGET = Budget(burst=30, per_hour=30)
VERIFIED_UPLOADER_BUDGET = Budget(burst=10, per_hour=30)

# The Comment.item_context key that lists a widget message's attachments, so a response can
# show them without their URLs.
WIDGET_ATTACHMENTS_CONTEXT_KEY = "widget_attachments"


class WidgetAttachmentUnavailable(Exception):
    """An attachment ID is unknown, expired, already used, or belongs to another uploader."""


@frozen
class WidgetUploader:
    key: str
    verified: bool


@frozen
class StagedWidgetAttachment:
    id: str
    media_id: str
    name: str
    content_type: str
    size: int


@frozen
class WidgetMessageBody:
    content: str
    rich_content: dict[str, Any] | None
    attachments: list[dict[str, str]]


def _digest(kind: str, value: str) -> str:
    return hashlib.sha256(f"{kind}:{value}".encode()).hexdigest()


def widget_uploader(*, widget_session_id: str, verified_distinct_id: str | None) -> WidgetUploader:
    """Who an upload belongs to. A verified identity takes priority, as in the other widget endpoints."""
    if verified_distinct_id is not None:
        return WidgetUploader(key=_digest("identity", verified_distinct_id), verified=True)
    return WidgetUploader(key=_digest("session", widget_session_id), verified=False)


def sniff_widget_attachment_content_type(content: bytes) -> str | None:
    """The content type to store, read from the bytes, or None for a file type the widget does not accept."""
    image_content_type = sniff_image_content_type(content)
    if image_content_type is not None:
        return image_content_type
    if content.startswith(_PDF_MAGIC):
        return PDF_CONTENT_TYPE
    return None


def take_widget_upload_budget(team: Team, uploader: WidgetUploader) -> bool:
    if uploader.verified:
        decision = consume(f"conversations_widget_upload:verified:{team.id}:{uploader.key}", VERIFIED_UPLOADER_BUDGET)
    else:
        decision = consume(f"conversations_widget_upload:unverified:{team.id}", UNVERIFIED_TEAM_UPLOAD_BUDGET)
    match decision:
        case BucketDecision():
            return decision.allowed
        case BucketUnavailable():
            # Without the limiter, only an uploader that the team's backend signed for can upload.
            return uploader.verified


def _staged_cache_key(team_id: int, attachment_id: str) -> str:
    return f"conversations:widget_attachment:{team_id}:{attachment_id}"


def stage_widget_attachment(
    team: Team, uploader: WidgetUploader, file_name: str | None, content_type: str, content: bytes
) -> StagedWidgetAttachment | None:
    """Store an upload as a pending file bound to its uploader. Returns None when storage fails.

    The returned ID is random and is not the media ID, because the public URL follows from the media ID.
    """
    name = sanitize_attachment_filename(file_name)
    media = save_uploaded_media(team, name, content_type, content, validate_images=False, pending=True)
    if media is None:
        return None
    staged = StagedWidgetAttachment(
        id=str(uuid.uuid4()),
        media_id=str(media.id),
        name=name,
        content_type=content_type,
        size=len(content),
    )
    cache.set(
        _staged_cache_key(team.id, staged.id),
        {
            "media_id": staged.media_id,
            "uploader": uploader.key,
            "name": staged.name,
            "content_type": staged.content_type,
            "size": staged.size,
        },
        timeout=WIDGET_ATTACHMENT_CLAIM_SECONDS,
    )
    return staged


def resolve_staged_attachments(
    team: Team, uploader: WidgetUploader, attachment_ids: list[str]
) -> list[StagedWidgetAttachment]:
    """Look up the uploads a message names. Raises WidgetAttachmentUnavailable unless all belong to the uploader."""
    staged: list[StagedWidgetAttachment] = []
    for attachment_id in attachment_ids:
        entry = cache.get(_staged_cache_key(team.id, attachment_id))
        if not isinstance(entry, dict) or entry.get("uploader") != uploader.key:
            raise WidgetAttachmentUnavailable(attachment_id)
        staged.append(
            StagedWidgetAttachment(
                id=attachment_id,
                media_id=entry["media_id"],
                name=entry["name"],
                content_type=entry["content_type"],
                size=entry["size"],
            )
        )
    return staged


def activate_staged_attachments(team: Team, staged: list[StagedWidgetAttachment]) -> list[dict[str, str]]:
    """Make the uploads servable and return them as message attachments.

    Call this in the transaction that creates the message. The conditional update is what stops
    two messages from taking the same upload: the second one matches no pending row and raises,
    which rolls its transaction back.
    """
    if not staged:
        return []
    media_ids = [item.media_id for item in staged]
    activated = UploadedMedia.objects.filter(
        team_id=team.id, id__in=media_ids, pending=True, purpose=CONVERSATIONS_ATTACHMENT_MEDIA_PURPOSE
    ).update(pending=False)
    if activated != len(media_ids):
        raise WidgetAttachmentUnavailable(", ".join(item.id for item in staged))
    cache.delete_many([_staged_cache_key(team.id, item.id) for item in staged])
    urls = {
        str(media.id): media.get_absolute_url()
        for media in UploadedMedia.objects.filter(team_id=team.id, id__in=media_ids)
    }
    return [{"name": item.name, "content_type": item.content_type, "url": urls[item.media_id]} for item in staged]


def build_widget_message(text: str, attachments: list[dict[str, str]]) -> tuple[str, dict[str, Any] | None]:
    """The stored content and rich_content of a widget message.

    Only rich_content carries the attachment URLs. The plain content names the files, because
    the ticket list preview copies it and every widget session can read that preview.
    """
    if not attachments:
        return text, None
    images = [attachment for attachment in attachments if is_inline_safe_content_type(attachment["content_type"])]
    files = [attachment for attachment in attachments if attachment not in images]
    _, rich_content = build_content_with_images(text, None, images, files)
    names = "\n".join(attachment["name"] for attachment in attachments)
    return "\n\n".join(part for part in (text, names) if part), rich_content


def widget_attachments_context(attachments: list[dict[str, str]]) -> dict[str, Any]:
    return {WIDGET_ATTACHMENTS_CONTEXT_KEY: attachments} if attachments else {}


def widget_message_body(
    content: str | None,
    rich_content: dict[str, Any] | None,
    item_context: dict[str, Any] | None,
    *,
    show_attachment_urls: bool,
) -> WidgetMessageBody:
    """What a widget response shows of a message. An unverified viewer gets the file names only."""
    files = (item_context or {}).get(WIDGET_ATTACHMENTS_CONTEXT_KEY)
    if not isinstance(files, list) or not files:
        return WidgetMessageBody(content=content or "", rich_content=rich_content, attachments=[])
    if show_attachment_urls:
        return WidgetMessageBody(content=content or "", rich_content=rich_content, attachments=files)

    lines = [line for raw_line in (content or "").split("\n") if (line := raw_line.strip())]
    return WidgetMessageBody(
        content=content or "",
        rich_content={
            "type": "doc",
            "content": [{"type": "paragraph", "content": [{"type": "text", "text": line}]} for line in lines],
        },
        attachments=[{"name": attachment["name"], "content_type": attachment["content_type"]} for attachment in files],
    )
