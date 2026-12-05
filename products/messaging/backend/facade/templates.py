"""The email template library: saved templates a workflow email step can start from."""

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from django.core.exceptions import ObjectDoesNotExist, ValidationError

from posthog.api.tagged_item import current_tag_names
from posthog.dataclasses import frozen

from products.messaging.backend.facade.contracts import MessageTemplateListFilter, TemplateNotSendable
from products.messaging.backend.models.message_category import MessageCategoryType
from products.messaging.backend.models.message_template import MessageTemplate
from products.messaging.backend.services import message_templates as templates_service
from products.messaging.backend.services.categories import check_category_sendable
from products.messaging.backend.services.lazy_list import LazyList
from products.workflows.backend.facade.api import WorkflowNotFound, get_workflow_summary


class MessageTemplateMissing(Exception):
    """The team has no template with that id that is not deleted, or the id is not a UUID."""


class MessageCategoryNotInTeam(Exception):
    """The team has no category with that id."""


@frozen
class MessageTemplateRow:
    id: UUID
    name: str
    description: str
    created_at: datetime
    updated_at: datetime
    content: dict[str, Any]
    created_by_id: int | None
    type: str
    message_category_id: UUID | None
    deleted: bool
    transactional_hog_flow_id: UUID | None
    draft_content: dict[str, Any] | None
    sensitive: bool
    click_tracking_enabled: bool | None
    # Tag names, sorted. Keeps its default last, so every field without one stays above it.
    tags: tuple[str, ...] = ()

    @property
    def has_draft(self) -> bool:
        return self.draft_content is not None


@frozen
class MessageTemplateBasicRow:
    """A template without its content or draft, for lists that show names and metadata only."""

    id: UUID
    name: str
    description: str
    created_at: datetime
    updated_at: datetime
    created_by_id: int | None
    type: str
    message_category_id: UUID | None
    deleted: bool
    transactional_hog_flow_id: UUID | None
    sensitive: bool
    click_tracking_enabled: bool | None
    has_draft: bool
    tags: tuple[str, ...]


def _to_contract(row: MessageTemplate, *, with_tags: bool = True) -> MessageTemplateRow:
    return MessageTemplateRow(
        id=row.id,
        name=row.name,
        description=row.description,
        created_at=row.created_at,
        updated_at=row.updated_at,
        content=row.content,
        created_by_id=row.created_by_id,
        type=row.type,
        message_category_id=row.message_category_id,
        deleted=row.deleted,
        transactional_hog_flow_id=row.transactional_hog_flow_id,
        draft_content=row.draft_content,
        sensitive=row.sensitive,
        click_tracking_enabled=row.click_tracking_enabled,
        tags=tuple(sorted(current_tag_names(row))) if with_tags else (),
    )


def _to_basic_contract(row: MessageTemplate) -> MessageTemplateBasicRow:
    return MessageTemplateBasicRow(
        id=row.id,
        name=row.name,
        description=row.description,
        created_at=row.created_at,
        updated_at=row.updated_at,
        created_by_id=row.created_by_id,
        type=row.type,
        message_category_id=row.message_category_id,
        deleted=row.deleted,
        transactional_hog_flow_id=row.transactional_hog_flow_id,
        sensitive=row.sensitive,
        click_tracking_enabled=row.click_tracking_enabled,
        has_draft=row.has_draft,  # type: ignore[attr-defined]
        tags=tuple(sorted(current_tag_names(row))),
    )


def list_templates(team_id: int, filters: MessageTemplateListFilter) -> Sequence[MessageTemplateRow]:
    """The team's templates that are not deleted and match `filters`, newest first.

    Sizing is a COUNT, and a slice reads one page.
    """
    return LazyList(templates_service.team_templates(team_id, filters), _to_contract)


def list_basic_templates(team_id: int, filters: MessageTemplateListFilter) -> Sequence[MessageTemplateBasicRow]:
    """Like `list_templates`, but the content and the draft never leave the database."""
    return LazyList(templates_service.team_basic_templates(team_id, filters), _to_basic_contract)


def get_template(team_id: int, template_id: UUID | str, *, with_tags: bool = True) -> MessageTemplateRow:
    """The team's template that is not deleted. Without `with_tags`, `tags` stays empty and no tag query runs."""
    try:
        return _to_contract(templates_service.team_template(team_id, template_id), with_tags=with_tags)
    except (MessageTemplate.DoesNotExist, ValidationError, ValueError, TypeError) as e:
        raise MessageTemplateMissing() from e


@frozen
class TemplateTestCategory:
    """How a test of a saved template is classified, the same way its live send is."""

    sensitive: bool
    message_category_id: UUID | None
    message_category_type: str | None


def _workflow_exists(team_id: int, hog_flow_id: UUID) -> bool:
    try:
        get_workflow_summary(team_id=team_id, workflow_id=str(hog_flow_id))
    except WorkflowNotFound:
        return False
    return True


def get_template_test_category(team_id: int, template_id: UUID | str) -> TemplateTestCategory:
    """Raises `MessageTemplateMissing` for a template the team doesn't have or deleted, `TemplateNotSendable` for
    one that isn't an email, and `MarketingTemplate` for a transactional template in a marketing category. A template
    whose workflow was deleted is no longer transactional, so its test sends in its saved category, while its live
    send is refused until it is made transactional again."""
    try:
        template = templates_service.team_template_with_any_category(team_id, template_id)
    except (MessageTemplate.DoesNotExist, ValidationError, ValueError, TypeError) as e:
        raise MessageTemplateMissing() from e
    if template.type not in ("email", ""):
        raise TemplateNotSendable("The template isn't an email template.")
    category = (
        template.message_category
        if template.message_category and template.message_category.team_id == team_id
        else None
    )
    category_type = category.category_type if category else None
    if template.transactional_hog_flow_id and _workflow_exists(team_id, template.transactional_hog_flow_id):
        if category_type is not None:
            check_category_sendable(category_type)
        category_type = MessageCategoryType.TRANSACTIONAL.value
    return TemplateTestCategory(
        sensitive=template.sensitive,
        message_category_id=category.id if category else None,
        message_category_type=category_type,
    )


@frozen
class TransactionalTemplateTracking:
    sensitive: bool
    click_tracking_enabled: bool | None


def get_transactional_template_tracking(team_id: int, hog_flow_id: UUID) -> TransactionalTemplateTracking | None:
    """Return sensitivity and click tracking for the live template linked to a transactional workflow, or None."""
    row = (
        MessageTemplate.objects.filter(team_id=team_id, transactional_hog_flow_id=hog_flow_id, deleted=False)
        .values_list("sensitive", "click_tracking_enabled")
        .first()
    )
    if row is None:
        return None
    return TransactionalTemplateTracking(sensitive=bool(row[0]), click_tracking_enabled=row[1])


def drop_stale_email_document(email: dict[str, object], previous_email: dict[str, object] | None) -> None:
    """Updates the email in place, as `without_stale_email_document` in the templates service describes."""
    cleaned = dict(templates_service.without_stale_email_document(email, previous_email))
    email.clear()
    email.update(cleaned)


def team_category_id(team_id: int, category_id: Any) -> UUID:
    """The id of the team's category with that pk, deleted or not.

    Raises MessageCategoryNotInTeam when there is none. A value that is not a UUID raises Django's
    ValidationError, and a value of the wrong type raises TypeError or ValueError.
    """
    try:
        return templates_service.category_id_for_team(team_id, category_id)
    except ObjectDoesNotExist as e:
        raise MessageCategoryNotInTeam() from e


def create_template(team_id: int, created_by_id: int | None, fields: dict[str, Any]) -> MessageTemplateRow:
    """Create a template from validated fields. `message_category` holds a category id or None."""
    return _to_contract(templates_service.create_template(team_id, created_by_id, fields))


def update_template(team_id: int, template_id: UUID, fields: dict[str, Any]) -> MessageTemplateRow:
    """Set the given fields and save the whole row. `message_category` holds a category id or None."""
    return _to_contract(templates_service.update_template(team_id, template_id, fields))


def save_template_draft(team_id: int, template_id: UUID, draft: dict[str, Any] | None) -> MessageTemplateRow:
    """Replace only the template's unpublished draft. `None` discards it."""
    return _to_contract(templates_service.save_draft(team_id, template_id, draft))


def edit_template_content(
    team_id: int, template_id: UUID, edit: Callable[[dict[str, Any]], dict[str, Any]]
) -> MessageTemplateRow:
    """Lock the template, replace its content with `edit(content)` and save, in one transaction.

    `edit` gets a copy of the stored content. An exception from it rolls the change back.
    """
    return _to_contract(templates_service.edit_content_locked(team_id, template_id, edit))
