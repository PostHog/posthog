"""The filters and orderings the skill list endpoint offers."""

from typing import Any

from django.db.models import Q, QuerySet
from django.http import QueryDict

from posthog.models import Team

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import ResourceType
from products.authorization.backend.presentation.querysets import filter_queryset

from ..models.skills import LLMSkill
from .skill_services import get_active_skill_queryset, skill_names_owned_by

ALLOWED_LIST_ORDERINGS = frozenset(
    {
        "name",
        "-name",
        "created_at",
        "-created_at",
        "updated_at",
        "-updated_at",
        "version",
        "-version",
        "latest_version",
        "-latest_version",
        "version_count",
        "-version_count",
    }
)


def list_queryset(
    *, team: Team, user_access_control: UserAccessControl, params: dict[str, Any], query_params: QueryDict
) -> QuerySet[LLMSkill]:
    queryset = filter_queryset(
        get_active_skill_queryset(team),
        resource=Resource(type=ResourceType.LLM_SKILL, project_id=team.id),
        subject=Subject(user_id=user_access_control.user.pk),
    ).filter(is_latest=True)

    search = params.get("search", "").strip()
    if search:
        queryset = queryset.filter(Q(name__icontains=search) | Q(description__icontains=search))

    created_by_id = params.get("created_by_id")
    if created_by_id:
        queryset = queryset.filter(created_by_id=created_by_id)

    # Owners are keyed on the logical skill name, not on a version row, so the filter matches by
    # name across every version the queryset could surface.
    owner_id = params.get("owner_id")
    if owner_id:
        queryset = queryset.filter(name__in=skill_names_owned_by(team, owner_id))

    # Presence of the param — even as an empty string — is a filter: `?category=` returns only
    # uncategorized skills, `?category=scout` only scouts. Omitting it returns every category.
    if "category" in query_params:
        queryset = queryset.filter(category=params.get("category") or "")

    order_by = query_params.get("order_by", "-created_at")
    queryset = queryset.order_by(order_by if order_by in ALLOWED_LIST_ORDERINGS else "-created_at", "-id")
    return queryset


def readable_ordinary_skills(team: Team, user_access_control: UserAccessControl) -> QuerySet[LLMSkill]:
    return filter_queryset(
        LLMSkill.objects.filter(team=team, deleted=False, is_latest=True, category=""),
        resource=Resource(type=ResourceType.LLM_SKILL, project_id=team.id),
        subject=Subject(user_id=user_access_control.user.id),
    )


def skills_named(team: Team, user_access_control: UserAccessControl, names: list[str]) -> list[dict[str, str]]:
    queryset = readable_ordinary_skills(team, user_access_control).filter(name__in=names)
    rows = queryset.order_by("name").values_list("name", "description")
    return [{"name": name, "description": description} for name, description in rows]
