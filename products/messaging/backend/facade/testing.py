import json
from typing import Any
from uuid import UUID

from products.cdp.backend.validation import build_html_wrap_design
from products.messaging.backend.facade.contracts import InvalidEmailDocument, RenderedEmailDocument
from products.messaging.backend.models import (
    MessageCategory,
    MessageCategoryType,
    MessageRecipientPreference,
    MessageTemplate,
)
from products.messaging.backend.services.document_operations import apply_document_operations

__all__ = [
    "EMAIL_DOCUMENT_RENDERER",
    "apply_document_operations",
    "create_message_category_for_test",
    "create_message_template_for_test",
    "create_recipient_preference_for_test",
    "fake_render_email_document",
    "get_message_template_draft_for_test",
]

# Patch this with `side_effect=fake_render_email_document`, so tests run without the bundled node renderer.
EMAIL_DOCUMENT_RENDERER = "products.messaging.backend.services.email_documents.render_email_document"


def fake_render_email_document(doc: dict[str, Any], *, team_id: int | None = None) -> RenderedEmailDocument:
    """Answers in the shape the email editor's renderer does, with html that names the document it came from."""
    if doc.get("type") != "doc" or not doc.get("content"):
        raise InvalidEmailDocument(["The document needs at least one block in content."])
    html = f"<html>{json.dumps(doc['content'], sort_keys=True)}</html>"
    design = {**build_html_wrap_design(html), "emailDocument": {"version": 1, "doc": doc, "html": html}}
    return RenderedEmailDocument(html=html, text=f"text of {len(doc['content'])} blocks", design=design)


def create_message_category_for_test(
    *, team_id: int, key: str, name: str, category_type: str = MessageCategoryType.MARKETING, deleted: bool = False
) -> UUID:
    return MessageCategory.objects.create(
        team_id=team_id, key=key, name=name, category_type=category_type, deleted=deleted
    ).id


def create_recipient_preference_for_test(*, team_id: int, identifier: str, preferences: dict[str, str]) -> UUID:
    return MessageRecipientPreference.objects.create(team_id=team_id, identifier=identifier, preferences=preferences).id


def create_message_template_for_test(
    *,
    team_id: int,
    name: str,
    content: dict[str, Any],
    deleted: bool = False,
    draft_content: dict | None = None,
    sensitive: bool = False,
    message_category_id: UUID | None = None,
    transactional_hog_flow_id: UUID | None = None,
    type: str = "email",
) -> UUID:
    return MessageTemplate.objects.create(
        team_id=team_id,
        name=name,
        type=type,
        content=content,
        deleted=deleted,
        draft_content=draft_content,
        sensitive=sensitive,
        message_category_id=message_category_id,
        transactional_hog_flow_id=transactional_hog_flow_id,
    ).id


def get_message_template_draft_for_test(team_id: int, template_id: UUID) -> dict | None:
    return MessageTemplate.objects.get(team_id=team_id, pk=template_id).draft_content
