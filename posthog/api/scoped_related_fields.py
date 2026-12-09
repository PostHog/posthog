from typing import Any

from django.core.exceptions import FieldDoesNotExist
from django.db.models import Manager, Model, QuerySet

from rest_framework import serializers
from rest_framework.utils.model_meta import RelationInfo


class TeamScopedPrimaryKeyRelatedField(serializers.PrimaryKeyRelatedField):
    """Auto-filters queryset by context['team_id']. Fails safe to .none()."""

    scope_field = "team_id"

    def get_queryset(self):
        queryset = getattr(self, "queryset", None)
        if queryset is None:
            return None
        qs = queryset.all() if isinstance(queryset, (QuerySet, Manager)) else queryset
        team_id = self.context.get("team_id")
        if team_id:
            return qs.filter(**{self.scope_field: team_id})
        return qs.none()


class ProjectScopedPrimaryKeyRelatedField(TeamScopedPrimaryKeyRelatedField):
    scope_field = "team__project_id"


class OrgScopedPrimaryKeyRelatedField(serializers.PrimaryKeyRelatedField):
    """Auto-filters queryset by organization from context. Fails safe to .none()."""

    scope_field = "team__organization"

    def get_queryset(self):
        queryset = getattr(self, "queryset", None)
        if queryset is None:
            return None
        qs = queryset.all() if isinstance(queryset, (QuerySet, Manager)) else queryset
        get_org = self.context.get("get_organization")
        if get_org:
            try:
                org = get_org()
            except AttributeError:
                return qs.none()
            return qs.filter(**{self.scope_field: org})
        return qs.none()


def is_team_owned(model: type[Model]) -> bool:
    try:
        model._meta.get_field("team_id")
    except FieldDoesNotExist:
        return False
    return True


class TeamScopedRelationsMixin:
    """For a ModelSerializer: builds each implicit primary key relation to a team-owned model as a
    `TeamScopedPrimaryKeyRelatedField`, so an id of another team fails the same way as an id that no team has.

    The scope is the team that the model's manager resolves for `team_id`. For a model on `RootTeamManager`,
    such as a dashboard or an insight, a legacy child environment gets its project's root team, which is
    the team its other lookups of these objects read too.

    Declared fields are not affected. Declare those with a scoped field directly.
    """

    def build_relational_field(
        self, field_name: str, relation_info: RelationInfo
    ) -> tuple[type[serializers.Field], dict[str, Any]]:
        field_class, field_kwargs = super().build_relational_field(field_name, relation_info)  # type: ignore[misc]
        if field_class is serializers.PrimaryKeyRelatedField and is_team_owned(relation_info.related_model):
            field_class = TeamScopedPrimaryKeyRelatedField
        return field_class, field_kwargs
