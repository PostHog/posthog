import re
from collections.abc import Callable, Iterator, Mapping
from itertools import islice

from django.db.models import QuerySet

from pydantic import JsonValue

from products.feature_flags.backend.facade.config import ConfigFormatError, require_v1_config
from products.feature_flags.backend.models.feature_flag import FeatureFlag

DEPENDENCY_BATCH_SIZE = 100


class DependencyConfigFormatError(ConfigFormatError):
    def __init__(self, error: ConfigFormatError, *, flag_id: int) -> None:
        super().__init__(error.config_format)
        self.flag_id = flag_id


class UnservedDependencyError(ValueError):
    """A dependency names a flag that a flags cache builder drops with every flag that depends on it."""

    def __init__(self, flag_id: int) -> None:
        super().__init__(f"the flags cache drops flag {flag_id}")
        self.flag_id = flag_id


def cache_builders_keep(filters: object, *, evaluable: bool) -> bool:
    """Whether both flags cache builders keep a row that stores this config version 1 document.

    The builders are ``_omit_unsupported_flags`` in flags_cache.py and ``omit_unsupported_flags`` in
    rust/feature-flags/src/flags/cache_builder.rs. Both drop a document that is not an object, whatever the row's
    lifecycle. Both drop an active, undeleted row whose release conditions they cannot read. The Rust builder
    reads ``groups`` only as a list of objects and ``properties`` only as null or a list of objects. The Python
    builder also reads any falsy value as an empty list, so this check follows the Rust builder.

    The Rust builder also drops a row when another typed field fails to decode, such as a property filter with no
    ``type``. This check does not cover those fields.
    """
    if not isinstance(filters, Mapping):
        return False
    if not evaluable:
        return True
    groups = filters.get("groups", [])
    return isinstance(groups, list) and all(
        isinstance(group, Mapping) and _is_property_list(group.get("properties")) for group in groups
    )


def _is_property_list(properties: object) -> bool:
    return properties is None or (
        isinstance(properties, list) and all(isinstance(prop, Mapping) for prop in properties)
    )


def dependency_references(filters: object) -> Iterator[JsonValue]:
    # Unlike facade.references.flag_dependency_properties, this walk skips malformed
    # stored groups and properties so format checks do not change their validation policy.
    if not isinstance(filters, Mapping):
        return
    groups = filters.get("groups")
    if not isinstance(groups, list):
        return
    for group in groups:
        if not isinstance(group, dict):
            continue
        properties = group.get("properties")
        if not isinstance(properties, list):
            continue
        for prop in properties:
            if isinstance(prop, dict) and prop.get("type") == "flag":
                yield prop.get("key")


def parse_flag_reference(reference: object) -> int | None:
    """The flag id a stored reference names, read as the flags service reads it: digits with an optional plus sign.

    Python's int() also accepts spaces and underscores, which the flags service rejects.
    """
    if isinstance(reference, bool):
        return None
    if isinstance(reference, int):
        return reference
    # An id longer than 18 digits fits no flag, and a longer string would make int() raise.
    if isinstance(reference, str) and re.fullmatch(r"\+?[0-9]{1,18}", reference):
        return int(reference)
    return None


def dependency_ids(filters: Mapping[str, JsonValue]) -> Iterator[int]:
    for reference in dependency_references(filters):
        flag_id = parse_flag_reference(reference)
        if flag_id is not None:
            yield flag_id


def validate_dependency_formats(
    filters: Mapping[str, JsonValue],
    *,
    project_id: int,
    readable: Callable[[QuerySet[FeatureFlag]], QuerySet[FeatureFlag]] | None = None,
) -> None:
    """Check formats for writes that enable or restore a flag without filters.

    Raise ``UnservedDependencyError`` for a reachable target that a flags cache builder drops.
    The builders do not read the dependencies of a disabled or deleted target. A target reachable only through
    one is checked for its config version and not for whether the builders keep it.
    Skip dependency IDs with no matching row in the project and properties that are not
    v1 flag references. The calling write path decides how to handle those cases.
    Resolve IDs in project scope before inspecting any target configuration.
    `readable` narrows the targets to the flags the caller can read. A target it excludes is skipped with the
    flags behind it, because an error would name its ID.
    """
    require_v1_config(filters)
    pending = set(dependency_ids(filters))
    unread: set[int] = set()
    visited: set[int] = set()
    while pending or unread:
        # Draining `pending` first means a target in `unread` has no path that the builders read.
        read = bool(pending)
        queue = pending if read else unread
        batch = set(islice(queue, DEPENDENCY_BATCH_SIZE))
        queue.difference_update(batch)
        visited.update(batch)
        targets = FeatureFlag.objects.filter(id__in=batch, team__project_id=project_id)
        rows = (readable(targets) if readable else targets).values_list("id", "filters", "active", "deleted")
        for target_id, target_filters, active, deleted in rows:
            try:
                require_v1_config(target_filters)
            except ConfigFormatError as exc:
                raise DependencyConfigFormatError(exc, flag_id=target_id) from exc
            evaluable = active and not deleted
            if read and not cache_builders_keep(target_filters, evaluable=evaluable):
                raise UnservedDependencyError(target_id)
            (pending if read and evaluable else unread).update(dependency_ids(target_filters))
        pending.difference_update(visited)
        unread.difference_update(visited)
