"""The feature flags whose release conditions filter on account custom properties."""

from collections import defaultdict

from posthog.dataclasses import frozen

from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import ResourceType
from products.authorization.backend.presentation.querysets import filter_queryset
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.types import PropertyFilterType


@frozen
class AccountPropertyFlagReference:
    id: int
    key: str
    active: bool


def flags_referencing_account_properties(
    team_id: int, *, subject: Subject, definition_id: str | None = None
) -> dict[str, list[AccountPropertyFlagReference]]:
    """Map each account custom property definition id to the team's flags that filter on it.

    Deleted flags are left out. Inactive flags stay in, because turning one on makes the
    condition matter again. Only flags that ``subject`` can view are returned. Pass
    ``definition_id`` to read the flags of one definition only.
    """
    account_filter: dict[str, str] = {"type": PropertyFilterType.ACCOUNT_CUSTOM_PROPERTY}
    if definition_id is not None:
        account_filter["key"] = definition_id
    flags = list(
        FeatureFlag.objects.filter(
            team_id=team_id, deleted=False, filters__contains={"groups": [{"properties": [account_filter]}]}
        ).only("id", "key", "active", "filters")
    )
    # Most teams have no such flag, so the access rules are read only when one matches.
    if not flags:
        return {}
    visible_ids = set(
        filter_queryset(
            FeatureFlag.objects.filter(id__in=[flag.id for flag in flags]),
            resource=Resource(type=ResourceType.FEATURE_FLAG, project_id=team_id),
            subject=subject,
        ).values_list("id", flat=True)
    )

    references: dict[str, list[AccountPropertyFlagReference]] = defaultdict(list)
    for flag in sorted(flags, key=lambda flag: flag.key):
        if flag.id not in visible_ids:
            continue
        reference = AccountPropertyFlagReference(id=flag.id, key=flag.key, active=flag.active)
        for key in _account_property_keys(flag.filters):
            if definition_id is None or key == definition_id:
                references[key].append(reference)
    return dict(references)


def _account_property_keys(filters: object) -> list[str]:
    keys: dict[str, None] = {}
    groups = filters.get("groups") if isinstance(filters, dict) else None
    for group in groups if isinstance(groups, list) else []:
        properties = group.get("properties") if isinstance(group, dict) else None
        for prop in properties if isinstance(properties, list) else []:
            if isinstance(prop, dict) and prop.get("type") == PropertyFilterType.ACCOUNT_CUSTOM_PROPERTY:
                keys[str(prop.get("key"))] = None
    return list(keys)
