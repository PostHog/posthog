"""Which hidden properties a destination receives, and who may change it.

A property access rule set to "No access" hides a property from some members. A destination with an allow
list does not receive the hidden properties missing from it: the CDP workers in `nodejs/` strip them
(`HiddenPropertiesStripper`). So a member who can't see a property can still build, test and read the logs
of a destination, as long as it doesn't receive anything hidden from them.
"""

from datetime import timedelta
from typing import TYPE_CHECKING, Any, Optional

from django.utils import timezone

import structlog
import posthoganalytics

from posthog.hogql.property_access_types import RestrictedProperty

from posthog.taxonomy.property_definition_api import PropertyDefinitionTypeName

from products.access_control.backend.facade import api as access_control_api
from products.cdp.backend.models.hog_functions.hog_function import HogFunction, HogFunctionType

if TYPE_CHECKING:
    from posthog.models import Team, User

logger = structlog.get_logger(__name__)

FEATURE_FLAG = "cdp-hidden-property-stripping"

# The workers reload the rules and the functions when Django tells them to, and read them again every 5 minutes
# in case a message is lost. Until then they can still send, and log, what the old setting let through.
WORKER_RELOAD_MARGIN = timedelta(minutes=5)

# Types the CDP workers strip for. Every other type either runs outside them (site destinations and apps run
# in the browser, legacy destinations run inline) or writes data, as transformations and webhooks do.
STRIPPED_TYPES = frozenset({HogFunctionType.DESTINATION, HogFunctionType.INTERNAL_DESTINATION})

# `PropertyDefinition.Type` values, as the API names them.
PROPERTY_TYPE_NAMES = {
    1: PropertyDefinitionTypeName.EVENT.value,
    2: PropertyDefinitionTypeName.PERSON.value,
    3: PropertyDefinitionTypeName.GROUP.value,
    4: PropertyDefinitionTypeName.SESSION.value,
}

PropertyKey = tuple[str, str, Optional[int]]


def to_allowed_entry(restriction: RestrictedProperty) -> dict[str, Any]:
    return {
        "name": restriction.name,
        "type": PROPERTY_TYPE_NAMES[restriction.property_type],
        "group_type_index": restriction.group_type_index,
    }


def _key(entry: dict[str, Any]) -> PropertyKey:
    return (entry["name"], entry["type"], entry.get("group_type_index"))


def normalize_allowed(entries: Optional[list[dict[str, Any]]]) -> Optional[list[dict[str, Any]]]:
    """One entry per property, in a stable order, so comparing two lists compares what they allow."""
    if entries is None:
        return None
    unique = {_key(entry): entry for entry in entries}
    return [
        {"name": name, "type": type, "group_type_index": index}
        for name, type, index in sorted(unique, key=lambda key: (key[1], -1 if key[2] is None else key[2], key[0]))
    ]


def hidden_from_user(team_id: int, user: "User") -> set[RestrictedProperty]:
    return access_control_api.get_restricted_properties_with_group_type_index_for_team(team_id=team_id, user=user)


def receives_hidden_properties(
    allowed: Optional[list[dict[str, Any]]], hidden_from_member: set[RestrictedProperty]
) -> bool:
    """Whether a destination with this allow list may receive a property hidden from the member."""
    if not hidden_from_member:
        return False
    if allowed is None:
        return True
    allowed_keys = {_key(entry) for entry in allowed}
    return any(_key(to_allowed_entry(restriction)) in allowed_keys for restriction in hidden_from_member)


def default_allowed(team_id: int, hidden_from_member: set[RestrictedProperty]) -> Optional[list[dict[str, Any]]]:
    """The allow list of a destination the member creates: every hidden property they can see themselves.

    A member who sees every property gets no allow list, so their destination receives everything, as before.
    """
    if not hidden_from_member:
        return None
    visible = access_control_api.get_hidden_properties_for_team(team_id=team_id) - hidden_from_member
    return normalize_allowed([to_allowed_entry(restriction) for restriction in visible])


def stripping_enabled(team: "Team") -> bool:
    try:
        return bool(
            posthoganalytics.feature_enabled(
                FEATURE_FLAG,
                str(team.uuid),
                groups={"organization": str(team.organization_id), "project": str(team.id)},
                group_properties={"organization": {"id": str(team.organization_id)}, "project": {"id": str(team.id)}},
                send_feature_flag_events=False,
            )
        )
    except Exception:
        # Off is the safe answer: members who can't see some properties stay blocked, as before.
        logger.exception("cdp_hidden_property_stripping_flag_failed", team_id=team.id)
        return False


def hidden_properties_rules_changed(team_id: int) -> None:
    """A rule changed, so logs written until the workers reload it can hold values that are hidden now."""
    HogFunction.objects.filter(team_id=team_id, allowed_hidden_properties__isnull=False).update(
        hidden_properties_changed_at=timezone.now() + WORKER_RELOAD_MARGIN
    )
