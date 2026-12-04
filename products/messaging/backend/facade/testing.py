from typing import Any
from uuid import UUID

from posthog.models.scoping import team_scope

from products.messaging.backend.models import (
    MessageCategory,
    MessageCategoryType,
    MessageRecipientPreference,
    MessageTemplate,
    TransactionalEmailKey,
)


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


def create_code_email_for_test(*, team_id: int, key: str, workflow_id: UUID) -> UUID:
    with team_scope(team_id):
        return TransactionalEmailKey.objects.create(team_id=team_id, key=key, hog_flow_id=workflow_id).id
