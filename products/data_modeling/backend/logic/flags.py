import dataclasses
from typing import TYPE_CHECKING

from posthog.ph_client import feature_enabled_or_false

if TYPE_CHECKING:
    from posthog.models.team import Team

    from products.data_modeling.backend.facade.contracts import ViewEngine

MANAGED_VIEWSETS_FEATURE_FLAG = "managed-viewsets"
CONNECTION_MODELS_FEATURE_FLAG = "data-modeling-connection-materialization"


def is_managed_viewset_enabled(team: "Team") -> bool:
    return feature_enabled_or_false(
        MANAGED_VIEWSETS_FEATURE_FLAG,
        str(team.uuid),
        groups={
            "organization": str(team.organization_id),
            "project": str(team.id),
        },
        group_properties={
            "organization": {
                "id": str(team.organization_id),
            },
            "project": {
                "id": str(team.id),
            },
        },
        send_feature_flag_events=False,
    )


def is_connection_models_enabled(team_id: int) -> bool:
    return feature_enabled_or_false(
        CONNECTION_MODELS_FEATURE_FLAG,
        str(team_id),
        groups={"project": str(team_id)},
        group_properties={"project": {"id": str(team_id)}},
        send_feature_flag_events=False,
    )


def with_connection_models_flag(engine: "ViewEngine", team_id: int) -> "ViewEngine":
    if not engine.runs_hogql_on_connection:
        return engine
    return dataclasses.replace(engine, connection_models_enabled=is_connection_models_enabled(team_id))
