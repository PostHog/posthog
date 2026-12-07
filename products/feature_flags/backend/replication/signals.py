"""Starts a sync when a save changes the replicated fields of a source flag, and detaches its replicas when a save
deletes it.

The pre_save snapshot and post_save comparison follow flag_version_sync. They run only for a flag that replicates:
a source has condition IDs and no source of its own, so every other flag save skips the extra read.
"""

from collections.abc import Collection
from typing import Any

from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from products.feature_flags.backend.field_snapshots import capture_fields_before_save
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.replication.conditions import replicated_definition
from products.feature_flags.backend.replication.replicas import detach_replicas_of_sources
from products.feature_flags.backend.replication.sources import replicated_parts_of

_BEFORE_SAVE_ATTR = "_replicated_definition_before_save"
_DEFINITION_FIELDS = frozenset(
    {"key", "name", "bucketing_identifier", "filters", "condition_ids", "deleted", "is_remote_configuration"}
)


@receiver(pre_save, sender=FeatureFlag)
def capture_replicated_definition_before_save(
    sender: type[FeatureFlag],
    instance: FeatureFlag,
    raw: bool = False,
    update_fields: frozenset[str] | None = None,
    **kwargs: Any,
) -> None:
    if not instance.is_replication_source:
        instance.__dict__.pop(_BEFORE_SAVE_ATTR, None)
        return
    capture_fields_before_save(
        instance,
        FeatureFlag.objects_including_soft_deleted,
        _DEFINITION_FIELDS,
        attr=_BEFORE_SAVE_ATTR,
        update_fields=update_fields,
        raw=raw,
    )


def _definition(values: dict[str, Any], parts: Collection[str]) -> dict[str, Any]:
    return replicated_definition(
        key=values["key"],
        name=values["name"],
        bucketing_identifier=values["bucketing_identifier"],
        filters=values["filters"] or {},
        parts=parts,
        condition_ids=values["condition_ids"],
        is_remote_configuration=values["is_remote_configuration"],
    )


@receiver(post_save, sender=FeatureFlag)
def sync_replicas_on_source_change(
    sender: type[FeatureFlag], instance: FeatureFlag, created: bool = False, raw: bool = False, **kwargs: Any
) -> None:
    before = instance.__dict__.pop(_BEFORE_SAVE_ATTR, None)
    if raw or created or before is None or not instance.is_replication_source:
        return
    if instance.deleted:
        detach_replicas_of_sources([instance.pk])
        return
    # The flag starts replicating in this save, and the save already syncs each project it adds.
    if "condition_ids" in before and before["condition_ids"] is None:
        return
    after = {field: getattr(instance, field) for field in before}
    # A save of only some of the fields can't be compared, so it syncs.
    if set(before) >= _DEFINITION_FIELDS - {"deleted"}:
        # Only the parts that the replicas keep in sync, as the save's own check compares. A change to another part
        # needs no access to the targets, so a sync as its editor would fail on every target it can't write.
        parts = replicated_parts_of(instance)
        if _definition(before, parts) == _definition(after, parts):
            return

    from products.feature_flags.backend.tasks import (
        sync_feature_flag_replicas,  # noqa: PLC0415 — keeps the task module, which loads the flag API, off the signal import path
    )

    flag_id = instance.pk
    acting_user_id = instance.last_modified_by_id
    transaction.on_commit(lambda: sync_feature_flag_replicas.delay(flag_id, acting_user_id=acting_user_id))
