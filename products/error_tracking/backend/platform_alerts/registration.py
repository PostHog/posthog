"""Plugs error tracking alerts into the alerts platform, which imports no source. Called from `ready()`."""

from collections.abc import Collection
from uuid import UUID

from products.alerts_platform.backend.facade.contracts import SourceConfigSpec, SourceKind
from products.alerts_platform.backend.facade.delivery import register_source_describer, register_subscriber_access
from products.alerts_platform.backend.facade.source_configs import register_source_config
from products.error_tracking.backend.platform_alerts.wording import describe_transition


def load_alert_config() -> SourceConfigSpec:
    from products.error_tracking.backend.platform_alerts.source_config import (  # noqa: PLC0415 - keeps pydantic models off the startup path
        ERROR_TRACKING_ALERT_CONFIG,
    )

    return ERROR_TRACKING_ALERT_CONFIG


def subscribers_with_error_tracking_access(
    *, team_id: int, configuration_id: UUID, user_ids: Collection[int]
) -> list[int]:
    # AppConfig.ready() only registers the callback, so defer its model and access-control imports.
    from posthog.models import Team  # noqa: PLC0415

    from products.access_control.backend.facade.user_access_control import UserAccessControl  # noqa: PLC0415
    from products.authorization.backend.facade import api as authorization  # noqa: PLC0415
    from products.authorization.backend.facade.contracts import Resource, Subject  # noqa: PLC0415
    from products.authorization.backend.facade.enums import Action, ResourceType  # noqa: PLC0415

    controls = UserAccessControl.for_user_ids(user_ids=user_ids, team=Team.objects.get(id=team_id))
    resource = Resource(type=ResourceType.ERROR_TRACKING, project_id=team_id)
    with authorization.authorization_session():
        for control in controls.values():
            authorization.reuse_current_rules(control)
        return [
            user_id
            for user_id in controls
            if authorization.check(resource=resource, action=Action.VIEW, subject=Subject(user_id=user_id))
        ]


def register() -> None:
    # Native delivery only, so no legacy event emitter and no legacy webhook body.
    register_source_describer(SourceKind.ERROR_TRACKING, describe_transition)
    register_source_config(SourceKind.ERROR_TRACKING, load_alert_config)
    register_subscriber_access(SourceKind.ERROR_TRACKING, subscribers_with_error_tracking_access)
