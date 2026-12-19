"""Access checks for a data quality caller, made through the authorization SDK."""

from collections.abc import Callable
from typing import TYPE_CHECKING
from uuid import UUID

from posthog.constants import AvailableFeature

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.data_modeling.backend.facade import api as data_modeling_facade
from products.warehouse_sources.backend.facade import api as warehouse_facade

from ..facade.enums import SubjectType

if TYPE_CHECKING:
    from posthog.models import Team


def can_access(team: "Team", subject: Subject | None, resource_type: ResourceType, action: Action) -> bool:
    """Whether ``subject`` may take ``action`` on the ``resource_type`` resources of ``team``."""
    return authorization.check(
        resource=Resource(type=resource_type, project_id=team.pk), action=action, subject=subject
    )


def can_edit_organization(team: "Team", subject: Subject | None) -> bool:
    return authorization.check(
        resource=Resource.organization(team.organization_id), action=Action.EDIT, subject=subject
    )


def access_controls_supported(team: "Team") -> bool:
    return team.organization.is_feature_available(AvailableFeature.ACCESS_CONTROL)


_ALLOWED_IDS_ATTR = "_data_quality_allowed_subject_ids"


def allowed_table_ids(team: "Team", subject: Subject | None, action: Action = Action.VIEW) -> frozenset[UUID]:
    return _remembered_on_team(
        team,
        (SubjectType.TABLE, subject, action),
        lambda: warehouse_facade.allowed_table_ids_for(team.id, subject, action=action),
    )


def allowed_view_ids(team: "Team", subject: Subject | None, action: Action = Action.VIEW) -> frozenset[UUID]:
    return _remembered_on_team(
        team,
        (SubjectType.VIEW, subject, action),
        lambda: data_modeling_facade.allowed_saved_query_ids_for(team.id, subject, action=action),
    )


def _remembered_on_team(
    team: "Team", key: tuple[SubjectType, Subject | None, Action], compute: Callable[[], frozenset[UUID]]
) -> frozenset[UUID]:
    remembered: dict[tuple[SubjectType, Subject | None, Action], frozenset[UUID]] | None = getattr(
        team, _ALLOWED_IDS_ATTR, None
    )
    if remembered is None:
        remembered = {}
        setattr(team, _ALLOWED_IDS_ATTR, remembered)
    if key not in remembered:
        remembered[key] = compute()
    return remembered[key]
