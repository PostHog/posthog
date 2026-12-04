"""Reads the devices of imported people from Customer.io, for the shared push devices step."""

import time
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from products.messaging.backend.provider_imports.push_devices import ImportedPushDevice, PushTokenKind
from products.messaging.backend.services.customerio_client import CustomerIOAPIError, CustomerIOClient
from products.workflows.backend.facade.people_import import StagedContact

# Customer.io returns the devices of up to 100 people a request.
PEOPLE_PER_REQUEST = 100
# Customer.io allows 10 App API requests a second.
REQUEST_INTERVAL_SECONDS = 0.125
RATE_LIMIT_ATTEMPTS = 4
RATE_LIMIT_BACKOFF_SECONDS = 2


def read_customerio_devices(client: CustomerIOClient, people: Sequence[StagedContact]) -> list[ImportedPushDevice]:
    """The devices of `people`, found by the Customer.io ID the contacts step kept, or else by email."""
    by_id: dict[str, str] = {}
    by_email: dict[str, str] = {}
    for person in people:
        if customer_id := person.properties.get("customerio_id", "").strip():
            by_id[customer_id] = person.distinct_id
        elif email := person.properties.get("email", "").strip():
            by_email[email.lower()] = person.distinct_id
    return [*_read(client, "id", by_id), *_read(client, "email", by_email)]


def _read(
    client: CustomerIOClient, id_type: Literal["id", "email"], distinct_ids: Mapping[str, str]
) -> list[ImportedPushDevice]:
    keys = list(distinct_ids)
    devices: list[ImportedPushDevice] = []
    for start in range(0, len(keys), PEOPLE_PER_REQUEST):
        for customer in _customers(client, keys[start : start + PEOPLE_PER_REQUEST], id_type):
            identifiers = customer.get("identifiers")
            if not isinstance(identifiers, dict):
                continue
            key = str(identifiers.get(id_type) or "")
            distinct_id = distinct_ids.get(key.lower() if id_type == "email" else key)
            if distinct_id is None:
                continue
            for device in customer.get("devices") or []:
                if imported := _device(distinct_id, device):
                    devices.append(imported)
    return devices


def _customers(client: CustomerIOClient, ids: list[str], id_type: Literal["id", "email"]) -> list[dict[str, Any]]:
    attempt = 0
    while True:
        time.sleep(REQUEST_INTERVAL_SECONDS)
        try:
            return client.get_customers_with_devices(ids, id_type)
        except CustomerIOAPIError as e:
            attempt += 1
            if e.status_code != 429 or attempt == RATE_LIMIT_ATTEMPTS:
                raise
            time.sleep(RATE_LIMIT_BACKOFF_SECONDS * 2 ** (attempt - 1))


def _device(distinct_id: str, device: Any) -> ImportedPushDevice | None:
    if not isinstance(device, dict) or not isinstance(device.get("id"), str) or not device["id"].strip():
        return None
    attributes = device.get("attributes")
    if not isinstance(attributes, dict):
        attributes = {}
    return ImportedPushDevice(
        distinct_id=distinct_id,
        token=device["id"].strip(),
        kind=PushTokenKind.FID if str(attributes.get("token_type", "")).lower() == "fid" else PushTokenKind.TOKEN,
        app_identifier=str(attributes.get("app_identifier") or "").strip(),
    )
