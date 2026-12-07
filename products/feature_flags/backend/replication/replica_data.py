"""The serializer payload that makes a replica match its source."""

from collections.abc import Collection
from typing import Any

from products.feature_flags.backend.encrypted_flag_payloads import get_decrypted_flag_payloads
from products.feature_flags.backend.facade.enums import FeatureFlagReplicatedPart
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.replication.conditions import (
    ALL_REPLICATED_PARTS,
    adopt_condition_ids,
    build_replica_filters,
)


def readable_filters(flag: FeatureFlag) -> dict[str, Any]:
    """The flag's v1 filters, with encrypted payloads in plain text."""
    filters = flag.v1_filters()
    if flag.has_encrypted_payloads:
        # The serializer encrypts the payloads again on the write, as the copy does.
        filters = {
            **filters,
            "payloads": get_decrypted_flag_payloads(filters.get("payloads") or {}, should_decrypt=True),
        }
    return filters


def replicated_flag_data(
    source: FeatureFlag, replica: FeatureFlag | None, *, parts: Collection[str]
) -> tuple[dict[str, Any], list[str]]:
    """The write payload for ``replica``, or for a new replica when it is None, and the replica's condition IDs.

    A new replica takes every part of the source. An existing one takes only ``parts``."""
    if replica is None:
        parts = ALL_REPLICATED_PARTS
    source_filters = readable_filters(source)
    source_ids = list(source.condition_ids or [])
    replica_filters = readable_filters(replica) if replica is not None else {"groups": []}
    replica_groups = replica_filters.get("groups") or []
    replica_ids = replica.condition_ids if replica is not None else []
    if replica_ids is None or len(replica_ids) != len(replica_groups):
        # A flag that a replica takes over has no condition IDs yet.
        replica_ids = adopt_condition_ids(
            replica_groups, source_groups=source_filters.get("groups") or [], source_ids=source_ids
        )
    built = build_replica_filters(
        source_filters, source_ids, replica_filters=replica_filters, replica_ids=replica_ids, parts=parts
    )
    data: dict[str, Any] = {
        "key": source.key,
        "name": source.name,
        "filters": built.filters,
        "bucketing_identifier": source.bucketing_identifier,
        "is_remote_configuration": source.is_remote_configuration,
    }
    if FeatureFlagReplicatedPart.PAYLOADS in parts:
        data["has_encrypted_payloads"] = source.has_encrypted_payloads
    elif source.has_encrypted_payloads:
        # A payload of a new variant can come from the source, so the replica encrypts its payloads too.
        data["has_encrypted_payloads"] = True
    if replica is None:
        # A new replica starts off. Its owner turns it on when that project is ready.
        data.update({"active": False, "deleted": False})
    return data, built.condition_ids
