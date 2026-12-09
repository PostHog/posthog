"""Reads the devices of imported people from Braze, for the shared push devices step."""

import re
from collections.abc import Mapping, Sequence
from typing import Any

from products.messaging.backend.provider_imports.push_devices import ImportedPushDevice, PushOptOut
from products.messaging.backend.services.braze_client import MAX_IDS_PER_REQUEST, BrazeClient
from products.workflows.backend.facade.people_import import StagedContact

EXTERNAL_ID_PROPERTY = "braze_external_id"
BRAZE_ID_PROPERTY = "braze_id"
_FIELDS = ("external_id", "braze_id", "email_subscribe", "push_subscribe", "push_tokens")
# Kindle and web push go through services PostHog doesn't send to.
_PLATFORMS = frozenset({"ios", "android"})
# Braze names a device's app by the name in its dashboard. Only a name shaped like a bundle ID can match an Apple
# channel, and any other name leaves the channel to be chosen as for a device with no app.
_BUNDLE_ID = re.compile(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")


def read_braze_devices(client: BrazeClient, people: Sequence[StagedContact]) -> list[ImportedPushDevice]:
    """The devices of `people`, found by the Braze external ID or Braze ID the contacts step kept."""
    by_external_id: dict[str, str] = {}
    by_braze_id: dict[str, str] = {}
    for person in people:
        if external_id := person.properties.get(EXTERNAL_ID_PROPERTY, "").strip():
            by_external_id[external_id] = person.distinct_id
        elif braze_id := person.properties.get(BRAZE_ID_PROPERTY, "").strip():
            by_braze_id[braze_id] = person.distinct_id
    devices: list[ImportedPushDevice] = []
    external_ids = list(by_external_id)
    for start in range(0, len(external_ids), MAX_IDS_PER_REQUEST):
        users = client.users_by_external_ids(external_ids[start : start + MAX_IDS_PER_REQUEST], _FIELDS)
        devices.extend(_devices(users, "external_id", by_external_id))
    # Braze reads one Braze ID a request.
    for braze_id in by_braze_id:
        devices.extend(_devices(client.user_by_braze_id(braze_id, _FIELDS), "braze_id", by_braze_id))
    return devices


def _devices(users: list[dict[str, Any]], id_field: str, distinct_ids: Mapping[str, str]) -> list[ImportedPushDevice]:
    devices: list[ImportedPushDevice] = []
    for user in users:
        distinct_id = distinct_ids.get(str(user.get(id_field) or ""))
        if distinct_id is None:
            continue
        opted_out = _push_opt_out(user)
        for token in user.get("push_tokens") or []:
            if device := _device(distinct_id, token, opted_out=opted_out):
                devices.append(device)
    return devices


def _push_opt_out(user: Mapping[str, Any]) -> PushOptOut:
    """Braze keeps one subscription state per channel: `opted_in`, `subscribed` or `unsubscribed`.

    Someone unsubscribed from push gets no marketing push. Unsubscribed from email too, they get no marketing at all,
    which matches the opt-out the contacts step gives their email.
    """
    if str(user.get("push_subscribe") or "").lower() != "unsubscribed":
        return PushOptOut.NONE
    if str(user.get("email_subscribe") or "").lower() == "unsubscribed":
        return PushOptOut.ALL
    return PushOptOut.PUSH


def _device(distinct_id: str, token: Any, *, opted_out: PushOptOut) -> ImportedPushDevice | None:
    if not isinstance(token, dict) or str(token.get("platform") or "").lower() not in _PLATFORMS:
        return None
    value = token.get("token")
    if not isinstance(value, str) or not value.strip():
        return None
    app = str(token.get("app") or "").strip()
    return ImportedPushDevice(
        distinct_id=distinct_id,
        token=value.strip(),
        app_identifier=app if _BUNDLE_ID.fullmatch(app) else "",
        # Braze reports whether the device shows notifications in the foreground, and leaves it out when it doesn't know.
        enabled=token.get("notifications_enabled") is not False,
        opted_out=opted_out,
    )
