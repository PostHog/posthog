"""The people an email or in-app destination names by user id, resolved when a delivery sends.

A member or role is resolved at each send. Only users who can still see the project and pass the
source's own access rule receive a notification. A source without a rule reaches nobody this way.
"""

from collections.abc import Collection
from uuid import UUID

from posthog.models import Team, User

from products.access_control.backend.facade.api import organization_role_member_user_ids
from products.alerts_platform.backend.facade.contracts import (
    AlertDestinationData,
    DestinationType,
    SourceKind,
    SubscriberAccess,
)

_access: dict[SourceKind, SubscriberAccess] = {}


def register(source: SourceKind, access: SubscriberAccess) -> None:
    # One owner per source. A second registrant would silently replace who may hear about its alerts.
    registered = _access.get(source)
    if registered is not None and registered is not access:
        raise RuntimeError(f"A different subscriber access rule is already registered for {source} alerts.")
    _access[source] = access


def resolve(
    source: SourceKind, *, team: Team, configuration_id: UUID, data: AlertDestinationData
) -> AlertDestinationData | None:
    """The destination with its users resolved, or None when none of them may hear about the alert.

    Error tracking destinations with only stored addresses no longer send.
    """
    if data["type"] == DestinationType.EMAIL:
        if "email_user_ids" in data or "email_role_ids" in data:
            users = _selected_users_with_access(
                source,
                team=team,
                configuration_id=configuration_id,
                user_ids=data.get("email_user_ids", []),
                role_ids=data.get("email_role_ids", []),
            )
            addresses = sorted({email for _, email in users if email})
            return {"type": DestinationType.EMAIL, "email_addresses": addresses} if addresses else None
        if source == SourceKind.ERROR_TRACKING:
            return None
    if data["type"] == DestinationType.IN_APP:
        users = _selected_users_with_access(
            source,
            team=team,
            configuration_id=configuration_id,
            user_ids=data.get("in_app_user_ids", []),
            role_ids=data.get("in_app_role_ids", []) if source == SourceKind.ERROR_TRACKING else [],
        )
        if not users:
            return None
        target = data.copy()
        target["in_app_user_ids"] = sorted(user_id for user_id, _ in users)
        target.pop("in_app_role_ids", None)
        return target
    return data


def _selected_users_with_access(
    source: SourceKind, *, team: Team, configuration_id: UUID, user_ids: list[int], role_ids: list[str]
) -> list[tuple[int, str]]:
    selected = set(user_ids)
    if role_ids:
        selected.update(organization_role_member_user_ids(organization_id=team.organization_id, role_ids=role_ids))
    return _users_with_access(source, team=team, configuration_id=configuration_id, user_ids=selected)


def eligible_subscriber_user_ids(
    source: SourceKind, *, team: Team, configuration_id: UUID, user_ids: list[int]
) -> list[int]:
    return sorted(
        user_id
        for user_id, _ in _users_with_access(source, team=team, configuration_id=configuration_id, user_ids=user_ids)
    )


def _users_with_access(
    source: SourceKind, *, team: Team, configuration_id: UUID, user_ids: Collection[int]
) -> list[tuple[int, str]]:
    access = _access.get(source)
    if access is None or not user_ids:
        return []
    # By uuid, so the project's member and role rules are evaluated for these users only.
    uuids = [str(uuid) for uuid in User.objects.filter(id__in=user_ids).values_list("uuid", flat=True)]
    candidates = list(team.all_users_with_access(user_uuids=uuids).values_list("id", "email"))
    if not candidates:
        return []
    allowed = set(access(team_id=team.id, configuration_id=configuration_id, user_ids=[uid for uid, _ in candidates]))
    return [(user_id, email) for user_id, email in candidates if user_id in allowed]
