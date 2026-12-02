from collections.abc import Sequence
from typing import Any
from uuid import UUID

from django.db import transaction
from django.db.models import Q, QuerySet

from products.access_control.backend.facade.api import (
    list_user_role_ids,
    organization_role_names,
    role_belongs_to_organization,
)
from products.customer_analytics.backend.facade import contracts
from products.customer_analytics.backend.facade.enums import AccountViewEngine
from products.customer_analytics.backend.logic.account_views import validate_account_view_content
from products.customer_analytics.backend.models.account_view import AccountView
from products.customer_analytics.backend.models.account_view_template import AccountViewTemplate


class InvalidAccountViewTemplateRole(ValueError):
    pass


def _to_contracts(
    templates: Sequence[AccountViewTemplate], *, organization_id: UUID
) -> list[contracts.AccountViewTemplate]:
    role_names = organization_role_names(
        organization_id=organization_id,
        role_ids={template.role_id for template in templates if template.role_id is not None},
    )
    return [
        contracts.AccountViewTemplate(
            id=template.id,
            name=template.name,
            description=template.description,
            engine=AccountViewEngine(template.engine),
            content=template.content,
            # A deleted role keeps its id, so its templates stay hidden from non-admins instead of going project-wide.
            role=contracts.AccountViewTemplateRole(id=template.role_id, name=role_names.get(template.role_id, ""))
            if template.role_id is not None
            else None,
            created_by=template.created_by_id,
            created_at=template.created_at,
            updated_at=template.updated_at,
        )
        for template in templates
    ]


def _check_role(role_id: UUID | None, *, organization_id: UUID) -> None:
    if role_id is not None and not role_belongs_to_organization(role_id=role_id, organization_id=organization_id):
        raise InvalidAccountViewTemplateRole("Choose a role of this organization.")


def _filter_visible(
    templates: QuerySet[AccountViewTemplate], *, organization_id: UUID, visible_to_user_id: int | None
) -> QuerySet[AccountViewTemplate]:
    if visible_to_user_id is None:
        return templates
    user_role_ids = list_user_role_ids(user_id=visible_to_user_id, organization_id=organization_id)
    return templates.filter(Q(role_id__isnull=True) | Q(role_id__in=user_role_ids))


def list_account_view_templates(
    *,
    team_id: int,
    organization_id: UUID,
    visible_to_user_id: int | None,
    engine: AccountViewEngine | None,
) -> list[contracts.AccountViewTemplate]:
    templates = AccountViewTemplate.objects.for_team(team_id).order_by("name", "created_at")
    if engine is not None:
        templates = templates.filter(engine=engine)
    templates = _filter_visible(templates, organization_id=organization_id, visible_to_user_id=visible_to_user_id)
    return _to_contracts(list(templates), organization_id=organization_id)


def get_account_view_template(
    *, team_id: int, organization_id: UUID, template_id: UUID, visible_to_user_id: int | None = None
) -> contracts.AccountViewTemplate | None:
    templates = AccountViewTemplate.objects.for_team(team_id).filter(id=template_id)
    template = _filter_visible(
        templates, organization_id=organization_id, visible_to_user_id=visible_to_user_id
    ).first()
    return _to_contracts([template], organization_id=organization_id)[0] if template is not None else None


def create_account_view_template(
    *,
    team_id: int,
    organization_id: UUID,
    user_id: int | None,
    name: str,
    description: str,
    engine: AccountViewEngine,
    content: dict[str, Any],
    role_id: UUID | None,
) -> contracts.AccountViewTemplate:
    _check_role(role_id, organization_id=organization_id)
    validated_content, _ = validate_account_view_content(content, engine=engine)
    template = AccountViewTemplate.objects.for_team(team_id).create(
        team_id=team_id,
        name=name,
        description=description,
        engine=engine,
        content=validated_content,
        role_id=role_id,
        created_by_id=user_id,
    )
    return _to_contracts([template], organization_id=organization_id)[0]


@transaction.atomic
def update_account_view_template(
    *,
    team_id: int,
    organization_id: UUID,
    template_id: UUID,
    name: str | None = None,
    description: str | None = None,
    content: dict[str, Any] | None = None,
    set_role: bool = False,
    role_id: UUID | None = None,
) -> contracts.AccountViewTemplate | None:
    template = AccountViewTemplate.objects.for_team(team_id).filter(id=template_id).first()
    if template is None:
        return None
    update_fields = ["updated_at"]
    if name is not None:
        template.name = name
        update_fields.append("name")
    if description is not None:
        template.description = description
        update_fields.append("description")
    if content is not None:
        template.content, text_content = validate_account_view_content(
            content, engine=AccountViewEngine(template.engine)
        )
        update_fields.append("content")
        AccountView.objects.for_team(team_id).filter(source_template_id=template.id, synced_with_template=True).update(
            text_content=text_content
        )
    if set_role:
        _check_role(role_id, organization_id=organization_id)
        template.role_id = role_id
        update_fields.append("role_id")
    template.save(update_fields=update_fields)
    return _to_contracts([template], organization_id=organization_id)[0]


@transaction.atomic
def delete_account_view_template(*, team_id: int, template_id: UUID) -> bool:
    template = AccountViewTemplate.objects.for_team(team_id).select_for_update().filter(id=template_id).first()
    if template is None:
        return False
    # Synced views keep the content they showed. The foreign key then clears `source_template` on every view.
    AccountView.objects.for_team(team_id).filter(source_template_id=template.id, synced_with_template=True).update(
        content=template.content, synced_with_template=False
    )
    template.delete()
    return True
