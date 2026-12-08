from collections.abc import Collection, Sequence
from typing import Final
from uuid import UUID

from posthog.models import User

from products.alerts_platform.backend.facade.contracts import PlatformAlertReadCandidate, PlatformAlertReader
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action
from products.data_modeling.backend.alerts.wording import SAVED_QUERY_ID_LABEL
from products.data_modeling.backend.logic.saved_query_reads import allowed_saved_query_ids_for
from products.data_modeling.backend.models import DataWarehouseSavedQuery

SAVED_QUERY_IDS_KEY: Final = "saved_query_ids"


def views_readable_by_creators(
    *, team_id: int, organization_id: UUID, creator_ids: Collection[int], saved_query_ids: Collection[str]
) -> dict[int, frozenset[str]]:
    members = list(
        User.objects.filter(
            id__in=set(creator_ids), is_active=True, organization_membership__organization_id=organization_id
        ).values_list("id", flat=True)
    )
    if not members:
        return {}
    with authorization.authorization_session():
        in_project = authorization.check(
            [
                CheckRequest(resource=Resource.project(team_id), action=Action.VIEW, subject=Subject(user_id=member))
                for member in members
            ]
        )
        return {
            member: readable_views(team_id, member, saved_query_ids)
            for member, allowed in zip(members, in_project, strict=True)
            if allowed
        }


def readable_views(team_id: int, user_id: int, saved_query_ids: Collection[str]) -> frozenset[str]:
    allowed = allowed_saved_query_ids_for(
        team_id, Subject(user_id=user_id), ids=[UUID(key) for key in uuids(saved_query_ids)]
    )
    return frozenset(str(saved_query_id) for saved_query_id in allowed)


def readable_alerts(
    *, team_id: int, candidates: Sequence[PlatformAlertReadCandidate], reader: PlatformAlertReader
) -> frozenset[UUID]:
    shown = {candidate.id: _shown_views(candidate) for candidate in candidates}
    hidden = _hidden_views(team_id, reader.user_id, set().union(*shown.values()))
    return frozenset(alert_id for alert_id, views in shown.items() if views.isdisjoint(hidden))


def _shown_views(candidate: PlatformAlertReadCandidate) -> set[str]:
    scoped = {str(saved_query_id) for saved_query_id in candidate.source_config.get(SAVED_QUERY_IDS_KEY) or []}
    grouped = {labels[SAVED_QUERY_ID_LABEL] for labels in candidate.instance_labels if SAVED_QUERY_ID_LABEL in labels}
    return scoped | grouped


def _hidden_views(team_id: int, user_id: int, saved_query_ids: set[str]) -> frozenset[str]:
    live = {
        str(saved_query_id)
        for saved_query_id in DataWarehouseSavedQuery.objects.filter(team_id=team_id, id__in=uuids(saved_query_ids))
        .exclude(deleted=True)
        .values_list("id", flat=True)
    }
    return frozenset(live - readable_views(team_id, user_id, live))


def uuids(keys: Collection[str]) -> list[str]:
    return [key for key in keys if _is_uuid(key)]


def _is_uuid(value: str) -> bool:
    try:
        UUID(value)
    except ValueError:
        return False
    return True
