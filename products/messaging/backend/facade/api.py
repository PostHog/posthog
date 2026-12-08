from collections.abc import Callable
from typing import Any
from uuid import UUID

from products.messaging.backend import email_document
from products.messaging.backend.facade.contracts import (
    EmailDocumentError,
    EmailDocumentRenderBusy,
    EmailDocumentRenderError,
    EmailTemplateContent,
    EmailTemplateSummary,
    InvalidEmailDocument,
    RenderedEmailDocument,
    UnlayerNotConfiguredError,
    UnlayerRenderError,
)
from products.messaging.backend.remote_config import (
    PUSH_APP_ID_CONFIG_KEYS,
    build_push_config as build_push_app_ids,
)
from products.messaging.backend.services import design_operations, design_validation, email_documents, message_templates
from products.messaging.backend.unlayer import render_design_html as render_unlayer_design

__all__ = [
    "EmailDocumentError",
    "EmailDocumentRenderBusy",
    "EmailDocumentRenderError",
    "EmailTemplateContent",
    "EmailTemplateSummary",
    "InvalidEmailDocument",
    "RenderedEmailDocument",
    "UnlayerNotConfiguredError",
    "UnlayerRenderError",
    "apply_design_operations",
    "build_push_config",
    "edit_document_email",
    "email_document_size_problem",
    "find_template_ids_containing",
    "find_template_team_ids_containing",
    "get_template_email_content",
    "has_email_document",
    "is_push_integration_kind",
    "list_email_templates",
    "render_design_html",
    "render_document_email",
    "render_email_document",
    "rewrite_template_content",
    "validate_design",
]


def build_push_config(team_id: int) -> dict[str, list[str]]:
    """The `push` key of the SDK remote config: the app ids the team accepts device registrations for."""
    return build_push_app_ids(team_id)


def is_push_integration_kind(kind: str) -> bool:
    return kind in PUSH_APP_ID_CONFIG_KEYS


def apply_design_operations(design: dict, operations: list[dict]) -> dict:
    """Raises a DRF ValidationError keyed on `operations` when an operation does not apply."""
    return design_operations.apply_design_operations(design, operations)


def validate_design(design: dict) -> list[str]:
    return design_validation.validate_design(design)


def render_design_html(design: dict[str, Any]) -> str:
    """Raises UnlayerNotConfiguredError or UnlayerRenderError."""
    return render_unlayer_design(design)


def has_email_document(design: dict[str, Any] | None) -> bool:
    """Whether an email's design holds an editor document."""
    return email_document.document_of(design) is not None


def email_document_size_problem(value: dict[str, Any], *, check_size: bool = True) -> str | None:
    """Why an email document, or a node or patch for one, is too big or too deep to take, or None when it isn't."""
    return email_document.document_size_problem(value, check_size=check_size)


def render_email_document(doc: dict[str, Any], *, team_id: int) -> RenderedEmailDocument:
    """Render an email editor document as the editor saves it.

    Raises InvalidEmailDocument, EmailDocumentRenderBusy when the project or the server runs too many renders already,
    or EmailDocumentRenderError.
    """
    return email_document.render_email_document(doc, team_id=team_id)


def render_document_email(
    email: dict[str, Any], previous_email: dict[str, Any] | None, *, error_key: str, team_id: int
) -> bool:
    """Fill in an email's html, text and design from its editor document when it was saved without html.

    Updates `email` in place and returns whether it did. Raises a DRF ValidationError keyed on `error_key`, or a DRF
    Throttled when too many renders run already.
    """
    return email_documents.render_document_email(email, previous_email, error_key=error_key, team_id=team_id)


def edit_document_email(
    email: dict[str, Any], operations: list[dict[str, Any]], *, team_id: int
) -> RenderedEmailDocument | None:
    """The email after document operations on its current editor document, or None for old-editor operations.

    Raises a DRF ValidationError keyed on `operations`, a DRF Throttled when too many renders run already, or
    EmailDocumentRenderError when the renderer itself fails.
    """
    return email_documents.edit_document_email(email, operations, team_id=team_id)


def get_template_email_content(team_id: int, template_id: UUID) -> dict | None:
    return message_templates.get_email_content(team_id, template_id)


def list_email_templates(team_id: int, *, limit: int) -> list[EmailTemplateSummary]:
    return message_templates.list_email_summaries(team_id, limit=limit)


def find_template_ids_containing(text: str, *, team_ids: list[int] | None, template_id: str | None) -> list[UUID]:
    return message_templates.find_ids_containing(text, team_ids=team_ids, template_id=template_id)


def find_template_team_ids_containing(text: str) -> set[int]:
    return message_templates.find_team_ids_containing(text)


def rewrite_template_content(
    template_id: UUID, rewrite: Callable[[Any], tuple[Any, int]], *, team_ids: list[int] | None, dry_run: bool
) -> int:
    """Apply `rewrite` to a template's content under a row lock. Returns the number of occurrences it replaced."""
    return message_templates.rewrite_content(template_id, rewrite, team_ids=team_ids, dry_run=dry_run)
