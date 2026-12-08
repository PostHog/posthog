import re
from collections.abc import Callable, Iterator, Mapping
from itertools import islice

from django.db.models import QuerySet

from pydantic import JsonValue

from products.feature_flags.backend.facade.config import ConfigFormatError, require_v1_config
from products.feature_flags.backend.models.feature_flag import FeatureFlag

DEPENDENCY_BATCH_SIZE = 100


class TooManyDependenciesError(Exception):
    pass


class DependencyConfigFormatError(ConfigFormatError):
    def __init__(self, error: ConfigFormatError, *, flag_id: int) -> None:
        super().__init__(error.config_format)
        self.flag_id = flag_id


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


def reaches_more_flags_than(
    filters: Mapping[str, JsonValue], limit: int, *, project_id: int, exclude_id: int | None = None
) -> bool:
    """Whether the dependencies of `filters` reach more than `limit` flags in the project.

    The count includes flags the caller cannot read and the flags behind them. It also includes references that match
    no flag. Each lookup therefore adds at least one ID to the count. The count runs at most `limit` lookups.
    `exclude_id` is the flag that holds `filters`, which a cycle can reach again.
    """
    pending = set(dependency_ids(filters)) - {exclude_id}
    visited: set[int] = set()
    while pending:
        batch = set(islice(pending, DEPENDENCY_BATCH_SIZE))
        pending.difference_update(batch)
        visited.update(batch)
        if len(visited) > limit:
            return True
        targets = FeatureFlag.objects.filter(id__in=batch, team__project_id=project_id)
        for target_filters in targets.values_list("filters", flat=True):
            pending.update(dependency_ids(target_filters or {}))
        pending.difference_update(visited | {exclude_id})
    return False


def validate_dependency_formats(
    filters: Mapping[str, JsonValue],
    *,
    project_id: int,
    readable: Callable[[QuerySet[FeatureFlag]], QuerySet[FeatureFlag]] | None = None,
    transitive: bool = True,
    limit: int | None = None,
    exclude_id: int | None = None,
) -> None:
    """Check formats for group-only conditions and writes that enable or restore a flag without filters.

    Skip dependency IDs with no matching row in the project and properties that are not
    v1 flag references. The calling write path decides how to handle those cases.
    Resolve IDs in project scope before inspecting any target configuration.
    `readable` narrows the targets to the flags the caller can read. A target it excludes is skipped with the
    flags behind it, because an error would name its ID.
    Without `transitive`, the walk checks only the direct dependencies.
    The walk raises TooManyDependenciesError once it has looked up more than `limit` IDs.
    `exclude_id` is the flag that holds `filters`, which a cycle can reach again.
    """
    require_v1_config(filters)
    pending = set(dependency_ids(filters)) - {exclude_id}
    visited: set[int] = set()
    while pending:
        batch = set(islice(pending, DEPENDENCY_BATCH_SIZE))
        pending.difference_update(batch)
        visited.update(batch)
        if limit is not None and len(visited) > limit:
            raise TooManyDependenciesError
        targets = FeatureFlag.objects.filter(id__in=batch, team__project_id=project_id)
        for target_id, target_filters in (readable(targets) if readable else targets).values_list("id", "filters"):
            try:
                require_v1_config(target_filters)
            except ConfigFormatError as exc:
                raise DependencyConfigFormatError(exc, flag_id=target_id) from exc
            if transitive:
                pending.update(dependency_ids(target_filters or {}))
        pending.difference_update(visited | {exclude_id})
