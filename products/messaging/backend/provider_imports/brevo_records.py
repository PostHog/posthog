"""Reads Brevo's blocked contacts and contact attributes into the shape PostHog stores them in.

Brevo's transactional blocklist names an address once per sender and reason. Each address keeps its strongest reason,
and every one of them blocks transactional email, as it does in Brevo.
"""

from collections.abc import Iterator, Mapping
from dataclasses import field
from datetime import UTC, datetime
from typing import Any

from django.utils.dateparse import parse_datetime

from posthog.dataclasses import frozen

from products.messaging.backend.models.message_suppression import SuppressionSource
from products.messaging.backend.provider_imports.base import ImportTooLarge
from products.messaging.backend.provider_imports.brevo_templates import property_name
from products.messaging.backend.provider_imports.emails import exact_email, normalized_email
from products.messaging.backend.services.brevo_client import BrevoAPIError, BrevoClient
from products.messaging.backend.services.imported_data import ImportedSuppression

BLOCKED_PAGE_SIZE = 100
# Brevo lists an address once per sender, so the step reads the whole list to keep each address's strongest reason.
# This keeps that list within a worker's memory.
MAX_BLOCKED_ENTRIES = 500_000
TOO_MANY_BLOCKED_MESSAGE = (
    "This Brevo account has more blocked contacts than PostHog can import at once. Contact support to import it."
)
# Attributes Brevo computes or shares across contacts rather than storing on each one.
SKIPPED_ATTRIBUTE_CATEGORIES = frozenset({"calculated", "global", "transactional"})

_SUPPRESSIONS: dict[str, tuple[SuppressionSource, str]] = {
    "hardBounce": (SuppressionSource.BOUNCE, "Imported from Brevo (hard bounce)"),
    "contactFlaggedAsSpam": (SuppressionSource.COMPLAINT, "Imported from Brevo (spam complaint)"),
    "adminBlocked": (SuppressionSource.MANUAL, "Imported from Brevo (blocked by your team)"),
}
# Brevo lists a contact who unsubscribed from its transactional email here, and stops that email to them. An opt-out
# only stops marketing email in PostHog, so the address is suppressed too.
_UNKNOWN_REASON_SUPPRESSION = (SuppressionSource.MANUAL, "Imported from Brevo (blocked)")
_UNSUBSCRIBED_SUPPRESSION = (SuppressionSource.MANUAL, "Imported from Brevo (unsubscribed from transactional email)")
# Every reason here blocks all email, so the strongest one names the row. A complaint wins because removing it asks for
# confirmation, and a hard bounce wins over a block by the team because the address can't receive mail at all.
_SUPPRESSION_RANK = {SuppressionSource.COMPLAINT: 3, SuppressionSource.BOUNCE: 2, SuppressionSource.MANUAL: 1}
_UNSUBSCRIBED_REASONS = frozenset({"unsubscribedViaEmail", "unsubscribedViaApi", "unsubscribedViaMA"})


def clean_text(value: Any) -> str:
    return value.replace("\x00", "").strip() if isinstance(value, str) else ""


def parse_timestamp(value: Any) -> datetime | None:
    try:
        parsed = parse_datetime(value) if isinstance(value, str) else None
    except ValueError:
        return None
    if parsed is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


@frozen(frozen=False)
class BlockedAddress:
    suppression: ImportedSuppression | None = None
    # Spelled as Brevo has them, because an opt-out matches the address a send names exactly.
    unsubscribed: set[str] = field(default_factory=set)
    # Brevo names a sender on a block that applies to that sender only, and none on one for the whole account.
    blocked_for_all_senders: bool = False


@frozen
class BlockedList:
    by_address: dict[str, BlockedAddress]
    invalid: int


# A blocked contact Brevo deletes mid-read moves every later one back a place, so a read that sees that starts over.
MAX_BLOCKED_READ_RESTARTS = 3


class _BlocklistMoved(Exception):
    pass


def _blocked_pages(client: BrevoClient) -> Iterator[list[dict[str, Any]]]:
    """Each page of the blocklist, oldest first. Each page after the first starts at the last entry already read, to
    check it's still in place."""
    offset = 0
    previous: dict[str, Any] | None = None
    while True:
        start = offset - 1 if previous is not None else offset
        body = client.get("/smtp/blockedContacts", {"sort": "asc", "limit": BLOCKED_PAGE_SIZE, "offset": start})
        entries = body.get("contacts") or []
        if not isinstance(entries, list):
            raise BrevoAPIError("Brevo sent an unexpected response for /smtp/blockedContacts.")
        fresh = entries
        if previous is not None:
            if not entries or entries[0] != previous:
                raise _BlocklistMoved()
            fresh = entries[1:]
        if fresh:
            yield [entry for entry in fresh if isinstance(entry, dict)]
            offset += len(fresh)
            previous = fresh[-1]
        if len(entries) < BLOCKED_PAGE_SIZE:
            return


def read_blocked_contacts(client: BrevoClient) -> BlockedList:
    for _ in range(MAX_BLOCKED_READ_RESTARTS + 1):
        try:
            return _read_blocked_contacts(client)
        except _BlocklistMoved:
            continue
    raise BrevoAPIError("Brevo's blocked contacts kept changing while PostHog read them. Import again later.")


def _read_blocked_contacts(client: BrevoClient) -> BlockedList:
    by_address: dict[str, BlockedAddress] = {}
    read = invalid = 0
    for page in _blocked_pages(client):
        read += len(page)
        if read > MAX_BLOCKED_ENTRIES:
            raise ImportTooLarge(TOO_MANY_BLOCKED_MESSAGE)
        for entry in page:
            reason = entry.get("reason")
            code = str(reason.get("code") or "") if isinstance(reason, dict) else ""
            email = normalized_email(entry.get("email"))
            if email is None:
                invalid += 1
                continue
            blocked = by_address.setdefault(email, BlockedAddress())
            if code in _UNSUBSCRIBED_REASONS:
                if exact := exact_email(entry.get("email")):
                    blocked.unsubscribed.add(exact)
            # Brevo's reason is optional, and an address it lists without one is still blocked.
            source, text = (
                _UNSUBSCRIBED_SUPPRESSION
                if code in _UNSUBSCRIBED_REASONS
                else _SUPPRESSIONS.get(code, _UNKNOWN_REASON_SUPPRESSION)
            )
            # A hard bounce means the address takes no mail at all, whichever sender Brevo names on it.
            blocked.blocked_for_all_senders = (
                blocked.blocked_for_all_senders or code == "hardBounce" or not clean_text(entry.get("senderEmail"))
            )
            current = blocked.suppression
            if current is None or _SUPPRESSION_RANK[source] > _SUPPRESSION_RANK[current.source]:
                # Brevo lists an address here only when it blocks transactional email to it.
                blocked.suppression = ImportedSuppression(
                    identifier=email,
                    source=source,
                    reason=text,
                    suppressed_at=parse_timestamp(entry.get("blockedAt")),
                    blocks_transactional=True,
                )
    return BlockedList(by_address=by_address, invalid=invalid)


def read_blocked_domains(client: BrevoClient) -> list[str]:
    domains = client.get("/smtp/blockedDomains").get("domains") or []
    return [name for domain in domains if (name := clean_text(domain).lower())]


@frozen
class Attribute:
    category: str
    # Brevo stores a category attribute as a number, and shows the label it maps to.
    labels: Mapping[int, str]


def read_attributes(client: BrevoClient) -> dict[str, Attribute]:
    attributes = client.get("/contacts/attributes").get("attributes") or []
    return {
        str(attribute.get("name")): Attribute(
            category=str(attribute.get("category") or ""),
            labels={
                option["value"]: str(option.get("label") or option["value"])
                for option in attribute.get("enumeration") or []
                if isinstance(option, dict) and isinstance(option.get("value"), int)
            },
        )
        for attribute in attributes
        if isinstance(attribute, dict) and attribute.get("name")
    }


def contact_properties(contact: Mapping[str, Any], attributes: Mapping[str, Attribute]) -> dict[str, Any]:
    values = contact.get("attributes")
    if not isinstance(values, dict):
        return {}
    properties: dict[str, Any] = {}
    for name, value in values.items():
        attribute = attributes.get(str(name))
        if attribute is not None and attribute.category in SKIPPED_ATTRIBUTE_CATEGORIES:
            continue
        if attribute is not None and isinstance(value, int) and value in attribute.labels:
            value = attribute.labels[value]
        elif isinstance(value, list):
            value = ", ".join(str(item) for item in value if isinstance(item, str | int | float))
        properties.setdefault(property_name(str(name)), value)
    return properties
