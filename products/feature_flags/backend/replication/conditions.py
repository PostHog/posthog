"""Stable release condition IDs, and the replica's filters built from its source.

A condition has two parts. Who is eligible (properties and variant) is the definition of the flag and replicates.
How many of them get the flag (the rollout percentage) belongs to each project. The sync matches the conditions of
the source and the replica by ID, so a replica keeps its rollout when the source reorders, edits or removes a
condition.
"""

import copy
import json
import uuid
from collections import Counter, defaultdict, deque
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any

from posthog.dataclasses import frozen

from products.feature_flags.backend.facade.enums import FeatureFlagReplicatedPart

ALL_REPLICATED_PARTS = frozenset(FeatureFlagReplicatedPart)


def ordered_parts(parts: Iterable[str]) -> list[str]:
    chosen = set(parts)
    return [part.value for part in FeatureFlagReplicatedPart if part in chosen]


# The filters keys that the release conditions part takes from the source, besides the groups. A source never
# aggregates by group, so replicating the key clears it on a replica that does.
CONDITION_FILTER_KEYS = ("aggregation_group_type_index", "early_exit")
# The payload key of a flag without variants.
BOOLEAN_PAYLOAD_KEY = "true"
# Rollout that a condition gets in a replica the first time it arrives, so nothing reaches more users in a project
# until someone there raises it.
NEW_CONDITION_ROLLOUT = 0


class AmbiguousConditionsError(ValueError):
    """A save changes more than one condition in a way that can't be matched to the stored conditions."""

    def __init__(self) -> None:
        super().__init__(
            "This flag replicates to other projects, and this save changes several release conditions at once. "
            "Change one condition at a time, or send condition_ids with the conditions."
        )


def new_condition_id() -> str:
    return str(uuid.uuid4())


def _definition(group: Mapping[str, Any]) -> tuple[str, Any]:
    # Who is eligible: the properties and the variant override, compared without the rollout. jsonb returns object
    # keys in its own order and a client sends its own, so the comparison sorts them. An empty variant means none.
    return (json.dumps(group.get("properties") or [], sort_keys=True, default=str), group.get("variant") or None)


def _property_keys(group: Mapping[str, Any]) -> set[str]:
    return {
        str(prop.get("key")) for prop in group.get("properties") or [] if isinstance(prop, Mapping) and "key" in prop
    }


def _looks_like_an_edit(new: Mapping[str, Any], stored: Mapping[str, Any]) -> bool:
    if _property_keys(new) & _property_keys(stored):
        return True
    variant = new.get("variant") or None
    return variant is not None and variant == (stored.get("variant") or None)


def _match_by_definition(
    groups: Sequence[Mapping[str, Any]], candidate_ids: Sequence[str], candidate_groups: Sequence[Mapping[str, Any]]
) -> tuple[list[str | None], list[tuple[str, Mapping[str, Any]]]]:
    """The ID of the first unclaimed candidate with the same properties and variant as each group, ``None`` when
    there is none, and the candidates left unclaimed, in order."""
    if len(candidate_ids) != len(candidate_groups):
        raise ValueError("Each release condition needs one condition ID.")
    waiting: defaultdict[tuple[str, Any], deque[int]] = defaultdict(deque)
    for index, group in enumerate(candidate_groups):
        waiting[_definition(group)].append(index)
    ids: list[str | None] = []
    for group in groups:
        indexes = waiting.get(_definition(group))
        ids.append(candidate_ids[indexes.popleft()] if indexes else None)
    unclaimed = sorted(index for indexes in waiting.values() for index in indexes)
    return ids, [(candidate_ids[index], candidate_groups[index]) for index in unclaimed]


def _claim_edits(
    groups: Sequence[Mapping[str, Any]],
    ids: list[str | None],
    unmatched: Sequence[int],
    stored: Sequence[tuple[str, Mapping[str, Any]]],
) -> None:
    """Give an unmatched condition the ID of the stored condition it edits, when one side has a single condition
    left. The edit is the condition on the other side that shares a property key or a variant with it. With none,
    every condition left is new or removed."""
    if not unmatched or not stored:
        return
    if len(unmatched) > 1 and len(stored) > 1:
        raise AmbiguousConditionsError()
    edits = [
        (index, stored_id)
        for index in unmatched
        for stored_id, stored_group in stored
        if _looks_like_an_edit(groups[index], stored_group)
    ]
    if len(edits) > 1:
        raise AmbiguousConditionsError()
    for index, stored_id in edits:
        ids[index] = stored_id


def _assign_sent_ids(
    groups: Sequence[Mapping[str, Any]],
    *,
    stored_groups: Sequence[Mapping[str, Any]],
    stored_ids: Sequence[str],
    sent_ids: Sequence[str | None],
) -> list[str | None]:
    if len(stored_ids) != len(stored_groups):
        raise ValueError("Each release condition needs one condition ID.")
    stored_by_id = dict(zip(stored_ids, stored_groups))
    # Each definition is serialized once, so a save with many conditions stays linear.
    definitions = [_definition(group) for group in groups]
    stored_definitions = {stored_id: _definition(group) for stored_id, group in stored_by_id.items()}
    stored_ids_by_definition: defaultdict[tuple[str, Any], deque[str]] = defaultdict(deque)
    for stored_id in stored_ids:
        stored_ids_by_definition[stored_definitions[stored_id]].append(stored_id)
    ids: list[str | None] = [None] * len(groups)
    claimed: set[str] = set()

    def claim(index: int, condition_id: str) -> None:
        ids[index] = condition_id
        claimed.add(condition_id)

    for index, sent_id in enumerate(sent_ids):
        if sent_id in stored_definitions and stored_definitions[sent_id] == definitions[index]:
            claim(index, sent_id)
    # A client that reorders conditions can send the IDs in their old order. A condition identical to a stored
    # one takes that condition's ID, so a stale ID can't move a rollout to another condition.
    for index, definition in enumerate(definitions):
        if ids[index] is None:
            candidates = stored_ids_by_definition[definition]
            while candidates and candidates[0] in claimed:
                candidates.popleft()
            if candidates:
                claim(index, candidates.popleft())
    stale: list[int] = []
    for index, sent_id in enumerate(sent_ids):
        if ids[index] is not None or sent_id not in stored_by_id:
            continue
        if sent_id in claimed:
            stale.append(index)
        else:
            claim(index, sent_id)
    left = [(stored_id, stored_by_id[stored_id]) for stored_id in stored_ids if stored_id not in claimed]
    _claim_edits(groups, ids, stale, left)
    return ids


def assign_condition_ids(
    groups: Sequence[Mapping[str, Any]],
    *,
    stored_groups: Sequence[Mapping[str, Any]],
    stored_ids: Sequence[str] | None,
    sent_ids: Sequence[str | None] | None = None,
) -> list[str]:
    """One ID per condition of ``groups``, in order.

    ``sent_ids`` are the IDs a client sent with the conditions, ``None`` for a new one. A sent ID is ignored when
    another condition is identical to the stored condition with that ID. Without them, a condition takes the ID
    of the stored condition with the same properties and variant. When one side has a single condition left, the
    condition on the other side that shares a property key or a variant with it is its edit and keeps the ID.
    Raises AmbiguousConditionsError when that doesn't settle it, or when a save removes some of the stored
    conditions that have the same properties and variant, because every per-project rollout of those conditions
    could drop to 0% or move to another of them.
    """
    if (
        sent_ids is not None
        and stored_ids
        and any(condition_id is not None for condition_id in sent_ids)
        and not set(sent_ids) & set(stored_ids)
    ):
        # None of the sent IDs is stored, so the client lost them. Matching by content keeps the rollouts. Only null
        # IDs mean new conditions, so those don't count as lost.
        sent_ids = None
    if sent_ids is not None:
        if len(sent_ids) != len(groups):
            raise ValueError("Send one condition ID for each release condition.")
        if stored_ids is None:
            return [new_condition_id() for _ in groups]
        stored_id_set = set(stored_ids)
        known = [condition_id for condition_id in sent_ids if condition_id in stored_id_set]
        if len(set(known)) != len(known):
            raise ValueError("Each release condition needs its own condition ID.")
        ids = _assign_sent_ids(groups, stored_groups=stored_groups, stored_ids=stored_ids, sent_ids=sent_ids)
        return [condition_id or new_condition_id() for condition_id in ids]

    if stored_ids is None:
        return [new_condition_id() for _ in groups]
    new_counts = Counter(_definition(group) for group in groups)
    stored_counts = Counter(_definition(group) for group in stored_groups)
    if any(0 < new_counts[definition] < count for definition, count in stored_counts.items()):
        raise AmbiguousConditionsError()
    ids, stored = _match_by_definition(groups, stored_ids, stored_groups)
    _claim_edits(groups, ids, [index for index, condition_id in enumerate(ids) if condition_id is None], stored)
    return [condition_id or new_condition_id() for condition_id in ids]


def adopt_condition_ids(
    replica_groups: Sequence[Mapping[str, Any]],
    *,
    source_groups: Sequence[Mapping[str, Any]],
    source_ids: Sequence[str],
) -> list[str]:
    """IDs for the conditions of an existing flag that a replica takes over.

    A condition with the same properties and variant as a source condition takes its ID, so it keeps its rollout.
    Any other condition gets an ID the source doesn't have, so the sync removes it, and the source conditions
    without a match arrive at 0%.
    """
    ids, _ = _match_by_definition(replica_groups, source_ids, source_groups)
    return [condition_id or new_condition_id() for condition_id in ids]


@frozen
class ReplicaConditions:
    filters: dict[str, Any]
    condition_ids: list[str]


def _variant_keys(filters: Mapping[str, Any]) -> list[str]:
    multivariate = filters.get("multivariate")
    variants = multivariate.get("variants") if isinstance(multivariate, Mapping) else None
    if not variants:
        return [BOOLEAN_PAYLOAD_KEY]
    return [str(variant.get("key")) for variant in variants if isinstance(variant, Mapping)]


def _kept_payloads(source_filters: Mapping[str, Any], replica_filters: Mapping[str, Any]) -> dict[str, Any]:
    """The replica's own payloads for the variants it already has, and the source's payload for a variant that is
    new to it."""
    source_payloads = source_filters.get("payloads") or {}
    replica_payloads = replica_filters.get("payloads") or {}
    known = set(_variant_keys(replica_filters))
    payloads: dict[str, Any] = {}
    for key in _variant_keys(source_filters):
        payload = replica_payloads.get(key) if key in known else source_payloads.get(key)
        if payload is not None:
            payloads[key] = copy.deepcopy(payload)
    return payloads


def build_replica_filters(
    source_filters: Mapping[str, Any],
    source_ids: Sequence[str],
    *,
    replica_filters: Mapping[str, Any],
    replica_ids: Sequence[str] | None,
    parts: Collection[str],
) -> ReplicaConditions:
    """The replica's filters after a sync: the source's variants, and the source's conditions and payloads when
    ``parts`` has them. A condition keeps the replica's rollout, and a condition new to it arrives at 0%. A part
    left out keeps the replica's own value.

    Raises ValueError when either side has a different number of IDs than conditions, because a zip would drop
    conditions without notice."""
    source_groups = source_filters.get("groups") or []
    replica_groups = replica_filters.get("groups") or []
    if len(source_ids) != len(source_groups) or (replica_ids is not None and len(replica_ids) != len(replica_groups)):
        raise ValueError("Each release condition needs one condition ID.")

    filters = {
        **copy.deepcopy(dict(replica_filters)),
        "multivariate": copy.deepcopy(source_filters.get("multivariate")),
    }
    condition_ids = list(replica_ids or [])
    if FeatureFlagReplicatedPart.CONDITIONS in parts:
        replica_rollouts: dict[str, Any] = {}
        for condition_id, group in zip(replica_ids or [], replica_groups):
            if isinstance(group, Mapping):
                replica_rollouts[condition_id] = group.get("rollout_percentage")
        groups = []
        for condition_id, group in zip(source_ids, source_groups):
            replica_group = copy.deepcopy(dict(group))
            replica_group["rollout_percentage"] = replica_rollouts.get(condition_id, NEW_CONDITION_ROLLOUT)
            groups.append(replica_group)
        filters["groups"] = groups
        for key in CONDITION_FILTER_KEYS:
            filters[key] = copy.deepcopy(source_filters.get(key))
        condition_ids = list(source_ids)
    else:
        # The replica keeps its own conditions but takes the source's variants, so an override of a variant the
        # source removed would point at nothing, and evaluation would ignore it without notice.
        variants = set(_variant_keys(filters))
        for group in filters.get("groups") or []:
            if isinstance(group, dict) and group.get("variant") and group["variant"] not in variants:
                group["variant"] = None
    if FeatureFlagReplicatedPart.PAYLOADS in parts:
        filters["payloads"] = copy.deepcopy(source_filters.get("payloads"))
    else:
        filters["payloads"] = _kept_payloads(source_filters, replica_filters)
    return ReplicaConditions(filters=filters, condition_ids=condition_ids)


def replicated_definition(
    *,
    key: str,
    name: str | None,
    bucketing_identifier: str | None,
    filters: Mapping[str, Any],
    parts: Collection[str],
    condition_ids: Sequence[str] | None,
    is_remote_configuration: bool | None,
) -> dict[str, Any]:
    """The part of a flag that replicates with these ``parts``. A change to it starts a sync, and a change to
    anything else doesn't.

    With the conditions, it holds the condition IDs because a replica keeps each rollout on the condition with the
    same ID, so new IDs alone change who gets the flag in a replica."""
    definition: dict[str, Any] = {
        "key": key,
        "name": name or "",
        "bucketing_identifier": bucketing_identifier,
        "multivariate": filters.get("multivariate"),
        "is_remote_configuration": bool(is_remote_configuration),
    }
    if FeatureFlagReplicatedPart.CONDITIONS in parts:
        definition["condition_ids"] = list(condition_ids) if condition_ids is not None else None
        # The serializer writes null keys, such as each condition's aggregation_group_type_index, that a stored
        # document can lack, so a null key counts as a missing one. An empty variant means none.
        definition["groups"] = [
            {k: v for k, v in group.items() if k != "rollout_percentage" and v not in (None, "")}
            for group in filters.get("groups") or []
            if isinstance(group, Mapping)
        ]
        definition.update({filter_key: filters.get(filter_key) for filter_key in CONDITION_FILTER_KEYS})
    if FeatureFlagReplicatedPart.PAYLOADS in parts:
        definition["payloads"] = filters.get("payloads")
    return definition
