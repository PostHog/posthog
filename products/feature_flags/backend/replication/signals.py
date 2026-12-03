"""Starts a sync when a save changes the replicated fields of a source flag.

The pre_save snapshot and post_save comparison follow flag_version_sync. They run only for a flag that replicates:
a source has condition IDs and no source of its own, so every other flag save skips the extra read.
"""

from typing import Any

from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from products.feature_flags.backend.field_snapshots import capture_fields_before_save
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.replication.conditions import ALL_REPLICATED_PARTS, replicated_definition
from products.feature_flags.backend.replication.replicas import end_replication_of_deleted_flags

_BEFORE_SAVE_ATTR = "_replicated_definition_before_save"
_DEFINITION_FIELDS = frozenset(
    {"key", "name", "bucketing_identifier", "filters", "condition_ids", "deleted", "is_remote_configuration"}
)


def _is_source(flag: FeatureFlag) -> bool:
    return flag.condition_ids is not None and flag.replica_of_id is None


@receiver(pre_save, sender=FeatureFlag)
def capture_replicated_definition_before_save(
    sender: type[FeatureFlag],
    instance: FeatureFlag,
    raw: bool = False,
    update_fields: frozenset[str] | None = None,
    **kwargs: Any,
) -> None:
    if not _is_source(instance):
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


def _definition(values: dict[str, Any]) -> dict[str, Any]:
    return {
        **replicated_definition(
            key=values["key"],
            name=values["name"],
            bucketing_identifier=values["bucketing_identifier"],
            filters=values["filters"] or {},
            # Every part: the sync skips each replica that the change doesn't reach.
            parts=ALL_REPLICATED_PARTS,
        ),
        "condition_ids": values["condition_ids"],
        # The sync writes it to every replica, so a change to it alone starts a sync too.
        "is_remote_configuration": values["is_remote_configuration"],
    }


@receiver(post_save, sender=FeatureFlag)
def sync_replicas_on_source_change(
    sender: type[FeatureFlag], instance: FeatureFlag, created: bool = False, raw: bool = False, **kwargs: Any
) -> None:
    before = instance.__dict__.pop(_BEFORE_SAVE_ATTR, None)
    if raw or created or before is None or instance.deleted or not _is_source(instance):
        return
    after = {field: getattr(instance, field) for field in before}
    if set(before) >= {"key", "name", "bucketing_identifier", "filters", "condition_ids"} and _definition(
        before
    ) == _definition(after):
        return

    from products.feature_flags.backend.tasks import (
        sync_feature_flag_replicas,  # noqa: PLC0415 — keeps the task module, which loads the flag API, off the signal import path
    )

    flag_id = instance.pk
    acting_user_id = instance.last_modified_by_id
    transaction.on_commit(lambda: sync_feature_flag_replicas.delay(flag_id, acting_user_id=acting_user_id))


@receiver(post_save, sender=FeatureFlag)
def end_replication_on_delete(
    sender: type[FeatureFlag], instance: FeatureFlag, created: bool = False, raw: bool = False, **kwargs: Any
) -> None:
    # A detached replica and a target not synced yet have no condition IDs but keep a replication row, so every
    # delete checks the rows. Deletes are rare, so the read costs little.
    if raw or created or not instance.deleted:
        return
    end_replication_of_deleted_flags([instance.pk])
