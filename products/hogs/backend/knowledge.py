from importlib import import_module
from typing import Any

from django.core.exceptions import ValidationError as DjangoValidationError

from rest_framework.exceptions import ValidationError

from posthog.models import Team, User

from products.access_control.backend.facade.contracts import ObjectAccessRef
from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.actions.backend.facade import api as actions
from products.actions.backend.facade.contracts import ActionNotFound
from products.dashboards.backend.facade import api as dashboards
from products.product_analytics.backend.facade.api import viewable_insights
from products.product_analytics.backend.facade.models import Insight

POSTHOG_KINDS = {
    "dashboard": "dashboard",
    "insight": "insight",
    "feature_flag": "flag",
    "experiment": "experiment",
    "cohort": "cohort",
    "survey": "survey",
    "notebook": "notebook",
    "action": "action",
    "event_definition": "event",
}


def resolve_insight(team: Team, owner: User, short_id: str) -> dict[str, str] | None:
    insight_ids = list(
        Insight.objects.filter(team_id=team.pk, short_id=short_id, deleted=False, saved=True).values_list(
            "id", flat=True
        )
    )
    insight = next(iter(viewable_insights(team=team, user=owner, insight_ids=insight_ids)), None)
    return {"short_id": insight.short_id, "name": insight.name or insight.short_id} if insight else None


def require_insight(team: Team, owner: User, short_id: str) -> dict[str, str]:
    insight = resolve_insight(team, owner, short_id)
    if insight is None:
        raise ValidationError("Choose a saved insight in this project.")
    return insight


def resolve_source(team: Team, owner: User, kind: str, key: str) -> dict[str, str] | None:
    entity = next((name for name, value in POSTHOG_KINDS.items() if value == kind), None)
    if entity is None:
        return None
    access = UserAccessControl(user=owner, team=team)
    if entity == "insight":
        insight = resolve_insight(team, owner, key)
        row: Any = insight
        label = insight["name"] if insight else None
    elif entity in {"dashboard", "action"}:
        try:
            row = (
                dashboards.get_dashboard(team_id=team.pk, dashboard_id=int(key))
                if entity == "dashboard"
                else actions.get_action(team_id=team.pk, action_id=int(key), include_deleted=False)
            )
        except (ValueError, ActionNotFound):
            return None
        if row is None or not access.check_access_level_for_ref(
            ObjectAccessRef(resource=entity, id=str(row.id), team_id=row.team_id, created_by_id=row.created_by_id),
            "viewer",
        ):
            return None
        label = row.name
    else:
        config = import_module("posthog.api.search").ENTITY_MAP[entity]
        model = config["klass"]
        filters = {"team_id": team.pk, **config.get("filters", {})}
        if any(field.name == "deleted" for field in model._meta.fields):
            filters["deleted"] = False
        filters["short_id" if entity == "notebook" else "pk"] = key
        try:
            row = access.filter_queryset_by_access_level(model._default_manager.filter(**filters)).first()
        except (ValueError, DjangoValidationError):
            return None
        label = (
            (getattr(row, "name", None) or getattr(row, "title", None) or getattr(row, "key", None)) if row else None
        )
    return {"connection": "posthog", "kind": kind, "key": key, "label": label or key} if row else None
