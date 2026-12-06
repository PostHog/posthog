"""Deletes the logs rows of the alerts the platform owns. Removed with the models in G3."""

from collections.abc import Sequence
from uuid import UUID

from django.db import transaction

from products.alerts_platform.backend.facade.enums import PlatformAlertOwner
from products.logs.backend.models import LogsAlertConfiguration


def delete_rows(team_id: int, legacy_ids: Sequence[UUID], apply: bool) -> int:
    rows = LogsAlertConfiguration.objects.filter(team_id=team_id, id__in=legacy_ids, owner=PlatformAlertOwner.PLATFORM)
    if not apply:
        return rows.count()
    # Not `delete_alert`, which also deletes the copy and its destinations.
    with transaction.atomic():
        _, deleted = rows.delete()
    return deleted.get(LogsAlertConfiguration._meta.label, 0)
