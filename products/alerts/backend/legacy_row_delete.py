"""Deletes the insight rows of the alerts the platform owns, and their thresholds. Removed with the models in G3."""

from collections import Counter
from collections.abc import Collection, Sequence
from uuid import UUID

from django.db import router, transaction
from django.db.models import Count

from products.alerts.backend.models.alert import AlertConfiguration, AlertSubscription, Threshold
from products.alerts.backend.models.investigation import InsightAlertInvestigation
from products.alerts_platform.backend.facade.enums import PlatformAlertOwner


def delete_rows(team_id: int, legacy_ids: Sequence[UUID], apply: bool) -> int:
    rows = AlertConfiguration.objects.filter(team_id=team_id, id__in=legacy_ids, owner=PlatformAlertOwner.PLATFORM)
    if not apply:
        return rows.count()
    with transaction.atomic():
        locked = list(rows.select_for_update().values_list("id", "threshold_id"))
        ids = [row_id for row_id, _ in locked]
        if not ids:
            return 0
        # Raw, so the `pre_delete` receiver writes no activity-log entry per subscription.
        subscriptions = AlertSubscription.objects.filter(alert_configuration_id__in=ids)
        subscriptions._raw_delete(router.db_for_write(AlertSubscription))
        # Investigations key on `configuration_id` and must survive the cascade.
        InsightAlertInvestigation.objects.unscoped().filter(alert_configuration_id__in=ids).update(
            alert_configuration=None
        )
        _, deleted = AlertConfiguration.objects.filter(team_id=team_id, id__in=ids).delete()
        _delete_unreferenced_thresholds(
            team_id, [threshold_id for _, threshold_id in locked if threshold_id is not None]
        )
    return deleted.get(AlertConfiguration._meta.label, 0)


def delete_orphaned_thresholds(*, team_ids: Collection[int] | None, batch_size: int, apply: bool) -> Counter[int]:
    """Deletes the thresholds no alert row uses, `batch_size` at a time, and counts them per team."""
    orphans = Threshold.objects.filter(alertconfiguration__isnull=True)
    if team_ids is not None:
        orphans = orphans.filter(team_id__in=team_ids)
    if not apply:
        return Counter(dict(orphans.values_list("team_id").annotate(count=Count("id")).order_by()))
    counts: Counter[int] = Counter()
    after: UUID | None = None
    while True:
        page = orphans.order_by("id")
        if after is not None:
            page = page.filter(id__gt=after)
        batch = list(page.values_list("id", "team_id")[:batch_size])
        if not batch:
            return counts
        after = batch[-1][0]
        by_team: dict[int, list[UUID]] = {}
        for threshold_id, team_id in batch:
            by_team.setdefault(team_id, []).append(threshold_id)
        with transaction.atomic():
            for team_id, threshold_ids in by_team.items():
                _delete_unreferenced_thresholds(team_id, threshold_ids)
        counts.update({team_id: len(threshold_ids) for team_id, threshold_ids in by_team.items()})


def _delete_unreferenced_thresholds(team_id: int, threshold_ids: Collection[UUID]) -> None:
    # Raw, so a row that took the threshold up since the read fails its insert instead of being cascaded.
    thresholds = Threshold.objects.filter(team_id=team_id, id__in=threshold_ids, alertconfiguration__isnull=True)
    thresholds._raw_delete(router.db_for_write(Threshold))
