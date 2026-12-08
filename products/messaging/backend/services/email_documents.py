from typing import Any

from rest_framework import exceptions, serializers

from products.messaging.backend.email_document import document_of, document_size_problem, render_email_document
from products.messaging.backend.facade.contracts import (
    EmailDocumentRenderBusy,
    InvalidEmailDocument,
    RenderedEmailDocument,
)
from products.messaging.backend.services.design_operations import EMAIL_DOCUMENT_DESIGN_KEY
from products.messaging.backend.services.document_operations import DOCUMENT_OPERATION_TYPES, apply_document_operations


def _old_editor_part(design: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in design.items() if key != EMAIL_DOCUMENT_DESIGN_KEY}


def _wrapped_html(design: dict[str, Any]) -> Any:
    try:
        return design["body"]["rows"][0]["columns"][0]["contents"][0]["values"]["html"]
    except (KeyError, IndexError, TypeError):
        return None


def _keeps_own_plain_text(doc: dict[str, Any]) -> bool:
    attrs = doc.get("attrs")
    return isinstance(attrs, dict) and attrs.get("ownPlainText") is True


def current_document(email: dict[str, Any]) -> dict[str, Any] | None:
    """The editor document the email opens with, as `emailDocumentFromValue` in the editor decides. None when the
    design has no document, or something else changed the email after the document was saved."""
    design = email.get("design")
    doc = document_of(design)
    if doc is None or not isinstance(design, dict):
        return None
    document = design[EMAIL_DOCUMENT_DESIGN_KEY]
    saved_html = document["html"] if isinstance(document.get("html"), str) else _wrapped_html(design)
    if email.get("html") and saved_html != email["html"]:
        return None
    return doc


def _rendered(email: dict[str, Any], doc: dict[str, Any], error_key: str, team_id: int) -> RenderedEmailDocument:
    """The document as the editor saves it. A renderer fault raises EmailDocumentRenderError, a server error."""
    try:
        rendered = render_email_document(doc, team_id=team_id)
    except InvalidEmailDocument as e:
        raise serializers.ValidationError({error_key: f"The email document can't open in the editor: {e}"})
    except EmailDocumentRenderBusy as e:
        raise exceptions.Throttled(
            wait=e.retry_after, detail="Too many emails are being saved in this project right now. Try again shortly."
        )
    own_text = email.get("text") if _keeps_own_plain_text(doc) else None
    if isinstance(own_text, str) and own_text:
        return RenderedEmailDocument(html=rendered.html, text=own_text, design=rendered.design)
    return rendered


def render_document_email(
    email: dict[str, Any], previous_email: dict[str, Any] | None, *, error_key: str, team_id: int
) -> bool:
    """Fills in html, text and design from the email's document when the save carries a document and leaves html out,
    as an agent writing in the editor's format does. Returns whether it did. The editor always sends html, and an
    empty one is a plain-text email, so that stays as it is.

    Against the stored email: the same document sent back keeps the stored email, and the same document next to an
    edited old-editor design is an edit to that design, so it's left to the old editor's save path."""
    doc = document_of(email.get("design"))
    # The editor's saves skip rendering, but a document too deep to copy would break every later edit of the email.
    raw_document = (
        (email.get("design") or {}).get(EMAIL_DOCUMENT_DESIGN_KEY) if isinstance(email.get("design"), dict) else None
    )
    raw_doc = raw_document.get("doc") if isinstance(raw_document, dict) else None
    depth_problem = document_size_problem(raw_doc, check_size=False) if isinstance(raw_doc, dict | list) else None
    if depth_problem:
        raise serializers.ValidationError({error_key: depth_problem})
    if doc is None or "html" in email:
        return False
    previous_design = (previous_email or {}).get("design")
    if isinstance(previous_design, dict) and document_of(previous_design) == doc:
        old_editor_part = _old_editor_part(email["design"])
        if old_editor_part and old_editor_part != _old_editor_part(previous_design):
            return False
        keeps_own_text = _keeps_own_plain_text(doc) and isinstance(email.get("text"), str) and email["text"]
        email["design"] = previous_design
        email["html"] = (previous_email or {}).get("html") or ""
        if not keeps_own_text:
            email["text"] = (previous_email or {}).get("text") or ""
        return True
    rendered = _rendered(email, doc, error_key, team_id)
    email.update(html=rendered.html, text=rendered.text, design=rendered.design)
    return True


def edit_document_email(
    email: dict[str, Any], operations: list[dict[str, Any]], *, team_id: int
) -> RenderedEmailDocument | None:
    """The email after document operations, rendered as the editor would save it, or None when the operations are
    old-editor ones. Raises a ValidationError keyed on `operations` when the two kinds are mixed, or when the email has
    no current document to edit."""
    kinds = {op["op"] in DOCUMENT_OPERATION_TYPES for op in operations}
    if len(kinds) > 1:
        raise serializers.ValidationError(
            {"operations": "Use either document operations or old-editor operations in one request, not both."}
        )
    if kinds != {True}:
        return None
    if email.get("html") == "":
        raise serializers.ValidationError(
            {
                "operations": "This email is sent as plain text only, so its design isn't used. Send a new document "
                "in place of the design to send it with a design again."
            }
        )
    doc = current_document(email)
    if doc is None:
        raise serializers.ValidationError(
            {
                "operations": "This email has no current editor document to edit, so it can only be edited with the "
                "old-editor operations, or replaced as a whole with a new document."
            }
        )
    return _rendered(email, apply_document_operations(doc, operations), "operations", team_id)
