"""The logs hooks the alerts platform calls, registered from `ready()`.

Each hook imports the logs models on its first call, because `ready()` runs in every process.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any
from uuid import UUID

if TYPE_CHECKING:
    from products.alerts_platform.backend.facade.contracts import PlatformAlertConfigurationView


def logs_alert_creator(*, team_id: int, alert_id: UUID) -> int | None:
    from products.logs.backend.models import LogsAlertConfiguration  # noqa: PLC0415 - keeps models off the startup path

    row = LogsAlertConfiguration.objects.filter(team_id=team_id, id=alert_id).values("created_by_id").first()
    if row is not None:
        return row["created_by_id"]
    copy = _owned_copy(team_id, alert_id)
    return copy.created_by_id if copy is not None else None


def logs_alert_viewer(*, team_id: int, alert_id: UUID, user_id: int) -> bool:
    from products.authorization.backend.facade import api as authorization  # noqa: PLC0415
    from products.authorization.backend.facade.contracts import Resource, Subject  # noqa: PLC0415
    from products.authorization.backend.facade.enums import Action, ResourceType  # noqa: PLC0415
    from products.logs.backend.models import LogsAlertConfiguration  # noqa: PLC0415 - keeps models off the startup path

    exists = LogsAlertConfiguration.objects.filter(team_id=team_id, id=alert_id).exists()
    if not exists and _owned_copy(team_id, alert_id) is None:
        return False
    # Logs alerts take their access from the logs product as a whole, as the logs alert API does.
    return authorization.check(
        resource=Resource(type=ResourceType.LOGS, project_id=team_id),
        action=Action.VIEW,
        subject=Subject(user_id=user_id),
    )


def _owned_copy(team_id: int, alert_id: UUID) -> PlatformAlertConfigurationView | None:
    """The platform's copy of a logs alert whose row G2 deleted."""
    from products.alerts_platform.backend.facade.api import owned_copies_by_legacy_id  # noqa: PLC0415
    from products.alerts_platform.backend.facade.contracts import SourceKind  # noqa: PLC0415

    copies = owned_copies_by_legacy_id(
        team_id=team_id, source_kind=SourceKind.LOGS, legacy_configuration_ids=[alert_id]
    )
    return copies.get(alert_id)


def logs_counts_withheld(*, team_id: int, source_configs: Sequence[dict[str, Any]]) -> bool:
    from products.access_control.backend.facade import api as access_control_api  # noqa: PLC0415
    from products.logs.backend.pipeline_log_access import reads_pipeline_logs  # noqa: PLC0415
    from products.logs.backend.platform_source_config import filters_of  # noqa: PLC0415

    # A destination can reach a member whose property access hides pipeline logs.
    return any(
        reads_pipeline_logs(filters_of(source_config)) for source_config in source_configs
    ) and access_control_api.team_has_property_access_rules(team_id=team_id)
