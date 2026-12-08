"""The feature flags whose release conditions filter on account custom properties."""

from collections import defaultdict

from posthog.dataclasses import frozen

from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import ResourceType
from products.authorization.backend.presentation.querysets import filter_queryset
from products.feature_flags.backend.models.feature_flag import FeatureFlag

ACCOUNT_CUSTOM_PROPERTY_FILTER_TYPE = "account_custom_property"


@frozen
class AccountPropertyFlagReference:
    id: int
    key: str
    name: str
    active: bool


def flags_referencing_account_properties(
    team_id: int, *, subject: Subject | None, definition_id: str | None = None
) -> dict[str, list[AccountPropertyFlagReference]]:
    """Map each account custom property definition id to the team's flags that filter on it.

    Deleted flags are left out. Inactive flags stay in, because turning one on makes the
    condition matter again. ``subject`` limits the result to flags that the subject can view.
    Pass ``None`` only for a caller that shows no flag details. Pass ``definition_id`` to read
    the flags of one definition only.
    """
    queryset = FeatureFlag.objects.filter(
        team_id=team_id,
        deleted=False,
        filters__contains={"groups": [{"properties": [{"type": ACCOUNT_CUSTOM_PROPERTY_FILTER_TYPE}]}]},
    ).order_by("key")
    if definition_id is not None:
        queryset = queryset.filter(
            filters__contains={
                "groups": [{"properties": [{"type": ACCOUNT_CUSTOM_PROPERTY_FILTER_TYPE, "key": definition_id}]}]
            }
        )
    if subject is not None:
        queryset = filter_queryset(
            queryset, resource=Resource(type=ResourceType.FEATURE_FLAG, project_id=team_id), subject=subject
        )

    references: dict[str, list[AccountPropertyFlagReference]] = defaultdict(list)
    for flag in queryset.only("id", "key", "name", "active", "filters"):
        reference = AccountPropertyFlagReference(id=flag.id, key=flag.key, name=flag.name, active=flag.active)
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
            if isinstance(prop, dict) and prop.get("type") == ACCOUNT_CUSTOM_PROPERTY_FILTER_TYPE:
                keys[str(prop.get("key"))] = None
    return list(keys)
