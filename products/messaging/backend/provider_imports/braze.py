"""Imports hard bounces, unsubscribes, users and their segments, push devices and email templates from Braze.

A Braze REST API key works on one instance and carries a fixed set of permissions that only the Braze dashboard shows,
so the person picks the instance, and the check before the run tries each endpoint the selected steps read and names
every permission the key lacks. The run keeps the key only until it ends.

Braze lists users only through a segment export, which it prepares as a file in the background, so Contacts exports
each segment and takes everyone it finds. Braze's API shares no spam reports, no list of subscription groups, and no
campaign or Canvas content, so those stay behind or arrive only through the users who have them.
"""

from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Any

from posthog.dataclasses import frozen
from posthog.egress.braze.transport import BRAZE_INSTANCES

from products.messaging.backend.models.message_preferences import ALL_MESSAGE_PREFERENCE_CATEGORY_ID
from products.messaging.backend.models.message_suppression import SuppressionSource
from products.messaging.backend.models.provider_import_run import ImportProviderKey
from products.messaging.backend.provider_imports.base import (
    ImportContext,
    ImportCredentials,
    ImportCredentialsInvalid,
    ImportCredentialsMissing,
    ImportItem,
    ImportPage,
    ImportProvider,
    ImportProviderUnavailable,
    ImportSettingChoice,
    ImportSettingSpec,
    ImportStepBlocked,
    ImportStepSpec,
    ImportTooLarge,
    SavedPage,
    StepCheckpoint,
    UnknownImportStep,
)
from products.messaging.backend.provider_imports.braze_push_devices import (
    BRAZE_ID_PROPERTY,
    EXTERNAL_ID_PROPERTY,
    read_braze_devices,
)
from products.messaging.backend.provider_imports.braze_templates import (
    ConvertedTemplate,
    LiquidConverter,
    convert_template,
)
from products.messaging.backend.provider_imports.contacts import (
    CONTACT_COUNT_LABELS,
    ContactCollector,
    ContactList,
    new_people_page,
    new_people_step,
    save_contact_lists,
)
from products.messaging.backend.provider_imports.emails import exact_email, normalized_email
from products.messaging.backend.provider_imports.push_devices import fetch_push_devices, push_devices_step
from products.messaging.backend.services.braze_client import (
    MAX_IDS_PER_REQUEST,
    BrazeAccessDenied,
    BrazeAPIError,
    BrazeClient,
    BrazeExportNotReady,
    BrazeExportTooLarge,
    BrazeKeyRejected,
    BrazeLinkRefused,
    BrazeRateLimited,
)
from products.messaging.backend.services.imported_data import (
    ImportedCategory,
    ImportedSuppression,
    import_categories,
    import_opt_outs,
    import_suppressions,
    taken_template_keys,
)
from products.messaging.backend.services.message_templates import create_template, with_editor_design
from products.workflows.backend.facade.people_import import MAX_SOURCE_NAME_LENGTH

# The key check runs on the request path, so it gets a short timeout and doesn't wait out a rate limit or retry.
CREDENTIAL_CHECK_TIMEOUT_SECONDS = 10
INSTANCE_SETTING = "instance"
MISSING_KEY_MESSAGE = "Enter your Braze REST API key. PostHog doesn't keep it between imports."
EXPIRED_KEY_MESSAGE = "PostHog deleted the Braze REST API key when this import ended. Start a new import."
INVALID_KEY_MESSAGE = (
    "Braze doesn't know this REST API key on {instance}. Check that you copied all of it, that it hasn't been deleted, "
    "and that {instance} is the instance on your Braze API Keys page."
)
MISSING_PERMISSIONS_MESSAGE = (
    "This Braze REST API key is missing these permissions: {permissions}. Create a key with them in Braze under "
    "Settings, APIs and Identifiers, or leave out {steps}."
)
LOST_ACCESS_MESSAGE = (
    "Braze stopped accepting this REST API key during the import. Check that it's still active and has the "
    "permissions it started with, then import again."
)
RATE_LIMITED_MESSAGE = "Braze kept asking PostHog to slow down. Import again later."
NO_DOWNLOAD_MESSAGE = (
    "Braze sends this workspace's exports to your own cloud storage, which PostHog can't read, so Contacts can't run. "
    "Upload your users as a CSV file instead."
)
EXPORT_NOT_READY_MESSAGE = "Braze didn't finish exporting your segments in time. Import again later."
EXPORT_TOO_LARGE_MESSAGE = (
    "A Braze segment export is larger than one import takes. Upload your users as a CSV file instead."
)
IMPORT_TAG = "imported-from-braze"
CATEGORY_KEY_PREFIX = "braze_"
TEMPLATE_KEY_PREFIX = "braze-"
TEMPLATE_KEY_MAX_LENGTH = 256
# Braze runs up to 100 exports at once for a whole company, so the import leaves room for the customer's own.
EXPORTS_AT_ONCE = 20
MAX_SEGMENTS = 300
# Braze keeps no email events from before it existed, so this covers everything it has.
FIRST_DATE = "2011-01-01"
EMAIL_PAGE_SIZE = 500
TEMPLATE_PAGE_SIZE = 100
CONTENT_BLOCK_PAGE_SIZE = 1000
SUBSCRIPTION_PAGE_SIZE = 100
CONTACT_OPT_OUT_STEPS = ("suppressions", "opt_outs")
_EXPORT_FIELDS = (
    "external_id",
    "braze_id",
    "email",
    "first_name",
    "last_name",
    "country",
    "home_city",
    "language",
    "time_zone",
    "email_subscribe",
    "custom_attributes",
)
_STANDARD_PROPERTIES = {
    "external_id": EXTERNAL_ID_PROPERTY,
    "braze_id": BRAZE_ID_PROPERTY,
    "first_name": "first_name",
    "last_name": "last_name",
    "country": "country",
    "home_city": "home_city",
    "language": "language",
    "time_zone": "time_zone",
}
_ACCESS_CHECK_ID = "posthog-access-check"


@frozen
class _Probe:
    permission: str
    method: str
    path: str
    params: Mapping[str, Any] | None = None
    body: Mapping[str, Any] | None = None
    # The probe asks for an ID that doesn't exist, so Braze's 400 or 404 for it means the key may read.
    asks_for_missing_id: bool = True


def _probes(today: date) -> Mapping[str, tuple[_Probe, ...]]:
    """Small requests that show whether the key has each permission a step needs. A request for an ID that doesn't
    exist reads nothing. Braze documents a 403 for a missing permission, and the check assumes Braze answers it before
    it looks at the ID, which no real workspace has confirmed yet."""
    # The same end date as the run sends, so a refusal of it shows here. Braze wants the start before the end.
    one_day = {"start_date": today.isoformat(), "end_date": (today + timedelta(days=1)).isoformat(), "limit": 1}
    return {
        "suppressions": (
            _Probe(
                permission="email.hard_bounces",
                method="GET",
                path="/email/hard_bounces",
                params=one_day,
                asks_for_missing_id=False,
            ),
        ),
        "opt_outs": (
            _Probe(
                permission="email.unsubscribe",
                method="GET",
                path="/email/unsubscribes",
                params=one_day,
                asks_for_missing_id=False,
            ),
        ),
        "contacts": (
            _Probe(permission="segments.list", method="GET", path="/segments/list", params={"page": 0}),
            _Probe(
                permission="users.export.segment",
                method="POST",
                path="/users/export/segment",
                body={"segment_id": _ACCESS_CHECK_ID, "fields_to_export": ["external_id"]},
            ),
            _Probe(
                permission="subscription.groups.get",
                method="GET",
                path="/subscription/user/status",
                params={"email[]": "access-check@example.com", "limit": 1},
            ),
        ),
        "push_devices": (
            _Probe(
                permission="users.export.ids",
                method="POST",
                path="/users/export/ids",
                body={"external_ids": [_ACCESS_CHECK_ID], "fields_to_export": ["external_id"]},
            ),
        ),
        "templates": (
            _Probe(permission="templates.email.list", method="GET", path="/templates/email/list", params={"limit": 1}),
            _Probe(
                permission="templates.email.info",
                method="GET",
                path="/templates/email/info",
                params={"email_template_id": _ACCESS_CHECK_ID},
            ),
            _Probe(permission="content_blocks.list", method="GET", path="/content_blocks/list", params={"limit": 1}),
            _Probe(
                permission="content_blocks.info",
                method="GET",
                path="/content_blocks/info",
                params={"content_block_id": _ACCESS_CHECK_ID},
            ),
        ),
    }


_STEP_LABELS = {
    "suppressions": "Hard bounces",
    "opt_outs": "Email unsubscribes",
    "contacts": "Contacts",
    "push_devices": push_devices_step("Braze").label,
    "templates": "Email templates",
}


def _key_help() -> str:
    needs = ". ".join(
        f"{_STEP_LABELS[step]}: {', '.join(probe.permission for probe in probes)}"
        for step, probes in _probes(date.today()).items()
    )
    return (
        "Create a REST API key in Braze under Settings, APIs and Identifiers. It needs the permissions of the steps "
        f"you pick. {needs}. PostHog only reads from your workspace, deletes the key as soon as the import ends, and "
        "asks for it again next time."
    )


class BrazeImportProvider(ImportProvider):
    key = ImportProviderKey.BRAZE.value
    label = ImportProviderKey.BRAZE.label
    retains_credentials = False
    api_key_label = "Braze REST API key"
    api_key_help = _key_help()
    not_imported = (
        "Canvases, campaigns, segment filters, SMS, in-app messages, Content Cards, catalogs, event history and "
        "templates built in the drag-and-drop editor stay in Braze, because its API doesn't share them. Spam reports "
        "stay too, and so do users in no segment and web push subscriptions."
    )
    next_steps = (
        "Export your spam reports from Braze and upload them as suppressions, because Braze's API doesn't share them.",
        "Add your sending domain in PostHog and publish its DNS records. Leave your Braze records in place while you "
        "move.",
        "Open each template with notes and fix what they mention. Braze templates have no sender, so choose one, then "
        "send yourself a test.",
        "Rebuild each Canvas and campaign you still need as a workflow or broadcast in PostHog, using the imported "
        "templates and cohorts.",
        "If your app sends email or push through Braze's API, change it to send through PostHog, one message at a "
        "time.",
        "Once nothing sends through Braze, delete the REST API key you created for this import.",
    )
    settings = (
        ImportSettingSpec(
            key=INSTANCE_SETTING,
            label="Braze instance",
            help="The instance your workspace is on, as shown with your REST endpoint on Braze's API Keys page.",
            choices=tuple(
                ImportSettingChoice(value=instance, label=f"{instance} ({host})")
                for instance, host in BRAZE_INSTANCES.items()
            ),
        ),
    )
    steps = (
        ImportStepSpec(
            key="suppressions",
            label=_STEP_LABELS["suppressions"],
            description="Adds the addresses Braze recorded a hard bounce for to your PostHog suppression list.",
            count_labels=(
                ("bounced", "Hard bounces, which block all email"),
                ("already_present", "Already in PostHog, left as they are"),
                ("invalid", "Skipped because the address isn't valid"),
            ),
        ),
        ImportStepSpec(
            key="opt_outs",
            label=_STEP_LABELS["opt_outs"],
            description="Opts the addresses that unsubscribed from email in Braze out of all marketing email.",
            count_labels=(
                ("opted_out", "Newly opted out"),
                ("already_present", "Already in PostHog, left as they are"),
                ("invalid", "Skipped because the address isn't valid"),
            ),
        ),
        # Needs the opt-out steps in the same run and before it, so no imported user can be sent email they left or
        # that bounced in Braze.
        ImportStepSpec(
            key="contacts",
            label=_STEP_LABELS["contacts"],
            description=(
                "Exports each Braze segment and matches its users to people in PostHog by email, filling in the "
                "attributes and custom attributes PostHog doesn't have. Fills a cohort with everyone who hasn't "
                "unsubscribed from email, and one for each segment. Creates a message category for each email "
                "subscription group and opts users out of the groups they left. Users without an email, or in no "
                "segment, are skipped. To bring everyone, create a segment with no filters in Braze first. Needs "
                "Hard bounces and Email unsubscribes selected too."
            ),
            count_labels=(
                *CONTACT_COUNT_LABELS,
                ("no_email", "Skipped because they have no email"),
                ("unsubscribed", "Unsubscribed from email, not in a cohort"),
                ("group_opt_outs", "People who left a subscription group"),
                ("segments_left_out", "Segments past the limit, not imported"),
            ),
            requires=CONTACT_OPT_OUT_STEPS,
            requires_fresh=True,
            needs=CONTACT_OPT_OUT_STEPS,
            counts_as_events=True,
        ),
        new_people_step("Braze"),
        push_devices_step("Braze"),
        ImportStepSpec(
            key="templates",
            label=_STEP_LABELS["templates"],
            description=(
                "Copies each email template into your PostHog library, converted to PostHog's Liquid, with the "
                "content of each Content Block it includes put in its place. Notes anything to review, such as "
                "Connected Content. Templates you already have here stay as they are."
            ),
            count_labels=(
                ("created", "New templates"),
                ("needs_review", "New templates to review"),
                ("already_present", "Already in PostHog, left as they are"),
                ("not_imported", "Couldn't be imported"),
            ),
        ),
    )

    def check_credentials(
        self, team_id: int, api_key: str | None, settings: Mapping[str, str], steps: Sequence[str]
    ) -> ImportCredentials:
        if not api_key:
            raise ImportCredentialsMissing(MISSING_KEY_MESSAGE)
        instance = settings[INSTANCE_SETTING]
        if not api_key.isascii() or not api_key.strip():
            raise ImportCredentialsInvalid(INVALID_KEY_MESSAGE.format(instance=instance))
        client = BrazeClient(
            instance, api_key, timeout=CREDENTIAL_CHECK_TIMEOUT_SECONDS, max_rate_limit_waits=0, max_transient_retries=0
        )
        probes = _probes(datetime.now(UTC).date())
        missing: dict[str, list[str]] = {}
        with _translated_errors(instance):
            for step in steps:
                for probe in probes.get(step, ()):
                    if not _allowed(client, probe):
                        missing.setdefault(probe.permission, []).append(step)
        if missing:
            blocked = dict.fromkeys(_STEP_LABELS[step] for permissions in missing.values() for step in permissions)
            raise ImportCredentialsInvalid(
                MISSING_PERMISSIONS_MESSAGE.format(permissions=", ".join(missing), steps=_joined(list(blocked)))
            )
        return ImportCredentials(api_key=api_key)

    def run_step(self, step: str, context: ImportContext, checkpoint: StepCheckpoint | None) -> Iterator[ImportPage]:
        if not context.api_key:
            raise ImportCredentialsMissing(EXPIRED_KEY_MESSAGE)
        instance = context.settings[INSTANCE_SETTING]
        client = BrazeClient(instance, context.api_key)
        with _translated_errors(instance):
            match step:
                case "suppressions":
                    yield from _fetch_hard_bounces(client, context, checkpoint)
                case "opt_outs":
                    yield from _fetch_unsubscribes(client, context, checkpoint)
                case "contacts":
                    yield from _fetch_contacts(client, context, instance)
                case "new_people":
                    yield ImportPage(processed=0, save=new_people_page)
                case "push_devices":
                    yield from fetch_push_devices(
                        context, checkpoint, provider_label=self.label, read_devices=partial(read_braze_devices, client)
                    )
                case "templates":
                    yield from _fetch_templates(client, context, checkpoint)
                case _:
                    raise UnknownImportStep(f"Braze has no import step named {step}.")


def _allowed(client: BrazeClient, probe: _Probe) -> bool:
    try:
        if probe.method == "POST":
            client.post(probe.path, probe.body or {})
        else:
            client.get(probe.path, probe.params)
    except BrazeAccessDenied:
        return False
    except BrazeAPIError as e:
        if not probe.asks_for_missing_id or e.status_code not in (400, 404):
            raise
    return True


@contextmanager
def _translated_errors(instance: str) -> Iterator[None]:
    try:
        yield
    except BrazeKeyRejected as e:
        raise ImportCredentialsInvalid(INVALID_KEY_MESSAGE.format(instance=instance)) from e
    except BrazeAccessDenied as e:
        raise ImportCredentialsInvalid(LOST_ACCESS_MESSAGE) from e
    except BrazeRateLimited as e:
        raise ImportProviderUnavailable(RATE_LIMITED_MESSAGE) from e
    except BrazeExportNotReady as e:
        raise ImportProviderUnavailable(EXPORT_NOT_READY_MESSAGE) from e
    except BrazeExportTooLarge as e:
        raise ImportTooLarge(EXPORT_TOO_LARGE_MESSAGE) from e
    except BrazeLinkRefused as e:
        raise ImportStepBlocked(str(e)) from e
    except BrazeAPIError as e:
        raise ImportProviderUnavailable(str(e)) from e


def _joined(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _email_pages(
    client: BrazeClient, path: str, checkpoint: StepCheckpoint | None, extra: Mapping[str, str] | None = None
) -> Iterator[tuple[list[dict[str, Any]], StepCheckpoint | None]]:
    # The end date stays the same for the whole step, so a retried page reads the same list.
    # Braze reads the end date as midnight UTC, so today's bounces and unsubscribes need tomorrow's date.
    tomorrow = (datetime.now(UTC).date() + timedelta(days=1)).isoformat()
    end = str(checkpoint["end"]) if checkpoint and checkpoint.get("end") else tomorrow
    offset = int(checkpoint.get("offset", 0)) if checkpoint else 0
    params = {"start_date": FIRST_DATE, "end_date": end, **(extra or {})}
    for page in client.offset_pages(path, "emails", params, limit=EMAIL_PAGE_SIZE, offset=offset):
        next_checkpoint: StepCheckpoint | None = (
            {"end": end, "offset": page.next_offset} if page.next_offset is not None else None
        )
        yield page.items, next_checkpoint


def _fetch_hard_bounces(
    client: BrazeClient, context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    for items, next_checkpoint in _email_pages(client, "/email/hard_bounces", checkpoint):
        yield ImportPage(
            processed=len(items), save=partial(_save_hard_bounces, context, items), checkpoint=next_checkpoint
        )


def _save_hard_bounces(context: ImportContext, entries: list[dict[str, Any]]) -> SavedPage:
    imported: dict[str, ImportedSuppression] = {}
    invalid = 0
    for entry in entries:
        email = normalized_email(entry.get("email"))
        if email is None:
            invalid += 1
            continue
        imported[email] = ImportedSuppression(
            identifier=email,
            source=SuppressionSource.BOUNCE,
            reason="Imported from Braze (hard bounce)",
            suppressed_at=_bounce_time(entry.get("hard_bounced_at")),
        )
    result = import_suppressions(context.team_id, imported.values(), context.created_by_id)
    return SavedPage(
        imported=result.total_added,
        counts={
            "bounced": result.added.get(SuppressionSource.BOUNCE, 0),
            "already_present": result.already_present,
            "invalid": invalid,
        },
    )


def _bounce_time(value: Any) -> datetime | None:
    # Braze writes it as "2024-03-01 18:22:05 +0000".
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d %H:%M:%S %z")
    except ValueError:
        return None


def _fetch_unsubscribes(
    client: BrazeClient, context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    # Oldest first, so an unsubscribe that happens during the step lands on a later page instead of moving the others.
    for items, next_checkpoint in _email_pages(client, "/email/unsubscribes", checkpoint, {"sort_direction": "asc"}):
        yield ImportPage(
            processed=len(items), save=partial(_save_unsubscribes, context, items), checkpoint=next_checkpoint
        )


def _save_unsubscribes(context: ImportContext, entries: list[dict[str, Any]]) -> SavedPage:
    unsubscribed = {
        email: [ALL_MESSAGE_PREFERENCE_CATEGORY_ID] for entry in entries if (email := exact_email(entry.get("email")))
    }
    changed = import_opt_outs(context.team_id, unsubscribed, context.created_by_id)
    return SavedPage(
        imported=changed,
        counts={
            "opted_out": changed,
            "already_present": len(unsubscribed) - changed,
            "invalid": sum(1 for entry in entries if exact_email(entry.get("email")) is None),
        },
    )


@frozen
class _Segment:
    id: str
    name: str


class _ExportedUsers:
    """The users of every segment export, each kept once by email, and the segments each one is in."""

    def __init__(self, segments: Sequence[_Segment]) -> None:
        self.collector = ContactCollector()
        self.members: dict[str, dict[int, dict[str, str]]] = {segment.id: {} for segment in segments}
        self.non_members: set[str] = set()
        self.addresses: dict[str, str] = {}
        # Each user's row by Braze ID, or None for a user that was skipped. A user in several segments is read once
        # per segment, and only the first read counts toward the skip reasons and the contact totals.
        self._seen: dict[str, dict[str, str] | None] = {}
        self.read = 0
        self.no_email = 0

    def add(self, segment_id: str, user: Mapping[str, Any]) -> None:
        self.read += 1
        user_key = str(user.get("braze_id") or "")
        if user_key in self._seen:
            if (known := self._seen[user_key]) is not None:
                self.members[segment_id][id(known)] = known
            return
        row = self._first_read(user)
        if user_key:
            self._seen[user_key] = row
        if row is not None:
            self.members[segment_id][id(row)] = row

    def _first_read(self, user: Mapping[str, Any]) -> dict[str, str] | None:
        if not str(user.get("email") or "").strip():
            self.no_email += 1
            return None
        row = self.collector.add(user.get("email"), _properties(user))
        if row is None:
            return None
        self.addresses.setdefault(row["email"].lower(), exact_email(user.get("email")) or row["email"])
        if str(user.get("email_subscribe") or "").lower() == "unsubscribed":
            self.non_members.add(row["email"].lower())
        return row


def _fetch_contacts(client: BrazeClient, context: ImportContext, instance: str) -> Iterator[ImportPage]:
    # Each segment's cohort fills in one go, so the step reads every segment before it saves, and a retry reads them
    # again.
    segments = [
        _Segment(id=str(row["id"]), name=str(row.get("name") or row["id"]).strip() or str(row["id"]))
        for row in client.segments()
    ]
    left_out = segments[MAX_SEGMENTS:]
    segments = segments[:MAX_SEGMENTS]
    users = _ExportedUsers(segments)
    for start in range(0, len(segments), EXPORTS_AT_ONCE):
        batch = segments[start : start + EXPORTS_AT_ONCE]
        urls = [client.start_segment_export(segment.id, _EXPORT_FIELDS) for segment in batch]
        if any(url is None for url in urls):
            # Another try gets the same answer, so the step stops instead of starting new exports.
            raise ImportStepBlocked(NO_DOWNLOAD_MESSAGE)
        for segment, url in zip(batch, urls):
            assert url is not None
            with client.exported_users(url) as exported:
                for user in exported:
                    users.add(segment.id, user)
    collector, members, non_members, addresses = users.collector, users.members, users.non_members, users.addresses
    read, no_email = users.read, users.no_email
    groups = _subscription_groups(client, list(addresses.values()))
    frozen_non_members = frozenset(non_members)
    everyone = ContactList(
        cohort_name=f"Braze users ({instance})",
        cohort_description=f"Imported from Braze users on {instance}.",
        source=f"your Braze users on {instance}",
        rows=collector.everyone,
        empty_note="No users with an email in any segment.",
        non_members=frozen_non_members,
        repeats_merged=collector.repeats_merged,
        invalid_skipped=collector.invalid_skipped,
    )
    lists = [
        ContactList(
            cohort_name=f"{segment.name[:MAX_SOURCE_NAME_LENGTH]} (from Braze)",
            cohort_description=f"Imported from Braze segment {segment.id} on {instance}.",
            source=f'the Braze segment "{segment.name}"',
            rows=tuple(members[segment.id].values()),
            empty_note="No users with an email.",
            non_members=frozen_non_members,
        )
        for segment in sorted(segments, key=lambda segment: segment.name.lower())
    ]
    yield ImportPage(
        processed=read,
        save=partial(
            _save_contacts,
            context,
            everyone,
            lists,
            collector.other_spellings,
            tuple(address for lowered, address in addresses.items() if lowered in non_members),
            groups,
            _ContactCounts(no_email=no_email, unsubscribed=len(non_members), segments_left_out=len(left_out)),
            tuple(segment.name for segment in left_out),
        ),
    )


@frozen
class _ContactCounts:
    no_email: int
    unsubscribed: int
    segments_left_out: int


@frozen
class _Groups:
    names: Mapping[str, str]
    left: Mapping[str, frozenset[str]]


def _subscription_groups(client: BrazeClient, addresses: list[str]) -> _Groups:
    """The email subscription groups Braze has a status for among these users, and the groups each user left.

    Braze lists no subscription groups, so the only ones PostHog finds are those its users have a status in.
    """
    names: dict[str, str] = {}
    left: dict[str, set[str]] = {}
    by_lowered = {address.lower(): address for address in addresses}
    for start in range(0, len(addresses), MAX_IDS_PER_REQUEST):
        params = {"email[]": addresses[start : start + MAX_IDS_PER_REQUEST]}
        for user in _subscription_users(client, params):
            if not isinstance(user, dict):
                continue
            address = by_lowered.get(str(user.get("email") or "").strip().lower())
            for group in user.get("subscription_groups") or []:
                if not isinstance(group, dict) or str(group.get("channel") or "").lower() != "email":
                    continue
                group_id = str(group.get("id") or "").strip()
                if not group_id:
                    continue
                names.setdefault(group_id, str(group.get("name") or group_id).strip() or group_id)
                if address and str(group.get("status") or "").lower() == "unsubscribed":
                    left.setdefault(address, set()).add(group_id)
    return _Groups(names=names, left={address: frozenset(groups) for address, groups in left.items()})


def _subscription_users(client: BrazeClient, params: Mapping[str, Any]) -> Iterator[Any]:
    # The limit counts users, and every user that shares an address comes back, so 50 addresses can take several pages.
    offset = 0
    while True:
        query = {**params, "limit": SUBSCRIPTION_PAGE_SIZE, **({"offset": offset} if offset else {})}
        users = client.get("/subscription/user/status", query).get("users")
        if not isinstance(users, list):
            return
        yield from users
        offset += len(users)
        if len(users) < SUBSCRIPTION_PAGE_SIZE:
            return


def _save_contacts(
    context: ImportContext,
    everyone: ContactList,
    lists: list[ContactList],
    other_spellings: tuple[str, ...],
    unsubscribed: tuple[str, ...],
    groups: _Groups,
    counts: _ContactCounts,
    left_out: tuple[str, ...],
) -> SavedPage:
    categories = import_categories(
        context.team_id,
        [
            ImportedCategory(key=_category_key(group_id), name=name[:128], description="Imported from Braze.")
            for group_id, name in groups.names.items()
        ],
        context.created_by_id,
        context.category_matches,
    )
    opt_outs: dict[str, set[str]] = {}
    for address, group_ids in groups.left.items():
        category_ids = {
            categories.ids_by_key[key] for key in map(_category_key, group_ids) if key in categories.ids_by_key
        }
        if category_ids:
            opt_outs.setdefault(address, set()).update(category_ids)
    group_opt_outs = len(opt_outs)
    for address in unsubscribed:
        opt_outs.setdefault(address, set()).add(ALL_MESSAGE_PREFERENCE_CATEGORY_ID)
    saved = save_contact_lists(context, everyone, lists, other_spellings, opt_outs)
    warnings = list(saved.warnings)
    if left_out:
        shown = ", ".join(left_out[:5]) + (f" and {len(left_out) - 5} more" if len(left_out) > 5 else "")
        warnings.append(
            f"One import exports {MAX_SEGMENTS} segments, the oldest first, so these weren't imported: {shown}. Their "
            "users came over only if another segment has them."
        )
    return replace(
        saved,
        counts={
            **saved.counts,
            "no_email": counts.no_email,
            "unsubscribed": counts.unsubscribed,
            "group_opt_outs": group_opt_outs,
            "segments_left_out": counts.segments_left_out,
        },
        warnings=tuple(warnings),
        category_matches={**saved.category_matches, **categories.matches},
    )


def _category_key(group_id: str) -> str:
    return f"{CATEGORY_KEY_PREFIX}{group_id}"[:64]


def _properties(user: Mapping[str, Any]) -> dict[str, Any]:
    properties: dict[str, Any] = {
        name: user[field] for field, name in _STANDARD_PROPERTIES.items() if user.get(field) not in (None, "")
    }
    custom = user.get("custom_attributes")
    if isinstance(custom, dict):
        for name, value in custom.items():
            properties.setdefault(str(name), value)
    return properties


def _fetch_templates(
    client: BrazeClient, context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    blocks = _ContentBlocks(client)
    offset = int(checkpoint.get("offset", 0)) if checkpoint else 0
    for page in client.offset_pages("/templates/email/list", "templates", {}, limit=TEMPLATE_PAGE_SIZE, offset=offset):
        listed = [row for row in page.items if row.get("email_template_id")]
        # A retried page reads only the templates it didn't save before.
        taken = taken_template_keys(context.team_id, [_template_key(row) for row in listed])
        # Converting reads the Content Blocks a template includes from Braze, so it happens here rather than in the
        # save, which runs in a transaction.
        converter = LiquidConverter(blocks.content)
        templates = [
            _Template(listed=row, converted=None)
            if _template_key(row) in taken
            else _read_template(client, row, converter)
            for row in listed
        ]
        yield ImportPage(
            processed=len(page.items),
            save=partial(_save_templates, context, templates),
            checkpoint={"offset": page.next_offset} if page.next_offset is not None else None,
        )


class _ContentBlocks:
    """Content Blocks by name, read from Braze the first time a template includes one."""

    def __init__(self, client: BrazeClient) -> None:
        self._client = client
        self._ids: dict[str, str] | None = None
        self._content: dict[str, str | None] = {}

    def content(self, name: str) -> str | None:
        if name not in self._content:
            block_id = self._block_ids().get(name)
            self._content[name] = self._read(block_id) if block_id else None
        return self._content[name]

    def _block_ids(self) -> dict[str, str]:
        if self._ids is None:
            self._ids = {}
            for page in self._client.offset_pages(
                "/content_blocks/list", "content_blocks", {}, limit=CONTENT_BLOCK_PAGE_SIZE
            ):
                for row in page.items:
                    if row.get("name") and row.get("content_block_id"):
                        self._ids.setdefault(str(row["name"]), str(row["content_block_id"]))
        return self._ids

    def _read(self, block_id: str) -> str | None:
        try:
            content = self._client.get("/content_blocks/info", {"content_block_id": block_id}).get("content")
        except BrazeAPIError as e:
            if e.status_code in (400, 404):
                return None
            raise
        return content if isinstance(content, str) else None


@frozen
class _Template:
    listed: dict[str, Any]
    # None when PostHog didn't read it: the key is taken, or Braze wouldn't share it, as `problem` says.
    converted: ConvertedTemplate | None
    braze_description: str = ""
    problem: str = ""


def _read_template(client: BrazeClient, listed: dict[str, Any], converter: LiquidConverter) -> _Template:
    try:
        info = client.get("/templates/email/info", {"email_template_id": str(listed["email_template_id"])})
    except BrazeAccessDenied:
        raise
    except BrazeAPIError as e:
        if e.status_code in (400, 404):
            return _Template(
                listed=listed,
                converted=None,
                problem="Braze can't share this template, for example one built in the drag-and-drop editor. Copy it "
                "from Braze by hand.",
            )
        raise
    converted = convert_template(
        info.get("subject"), info.get("body"), info.get("plaintext_body"), info.get("preheader"), converter
    )
    return _Template(listed=listed, converted=converted, braze_description=str(info.get("description") or "").strip())


def _template_key(listed: Mapping[str, Any]) -> str:
    return f"{TEMPLATE_KEY_PREFIX}{listed.get('email_template_id')}"[:TEMPLATE_KEY_MAX_LENGTH]


def _save_templates(context: ImportContext, templates: list[_Template]) -> SavedPage:
    keys = [_template_key(template.listed) for template in templates]
    taken = taken_template_keys(context.team_id, keys)
    items: list[ImportItem] = []
    counts: Counter[str] = Counter()
    for template, key in zip(templates, keys):
        name = str(template.listed.get("template_name") or key).strip()[:400] or key
        if key in taken:
            counts["already_present"] += 1
            items.append(
                ImportItem(
                    label=name,
                    status="skipped",
                    notes=(
                        f"A template with the key {key} is already in PostHog, or was deleted there, so it stays as "
                        "it is.",
                    ),
                )
            )
            continue
        converted = template.converted
        if converted is None:
            counts["not_imported"] += 1
            items.append(ImportItem(label=name, status="failed", notes=(template.problem,)))
            continue
        if not converted.has_content:
            counts["not_imported"] += 1
            items.append(ImportItem(label=name, status="failed", notes=("This template has no content in Braze.",)))
            continue
        taken.add(key)
        email: dict[str, Any] = with_editor_design({"subject": converted.subject, "html": converted.html})
        if converted.text:
            email["text"] = converted.text
        if converted.preheader:
            # The send puts the preheader into the HTML as it is.
            email["preheader"] = converted.preheader.replace("<", "&lt;")
        notes = (*converted.notes, "Braze templates have no sender. Choose one before you send it.")
        description = ["Imported from Braze."]
        if braze_description := template.braze_description:
            shown = braze_description[:500]
            description.append(f"Braze description: {shown}{'' if shown[-1] in '.!?' else '.'}")
        created = create_template(
            context.team_id,
            context.created_by_id,
            {
                "name": name,
                "key": key,
                "description": " ".join((*description, *notes)),
                "type": "email",
                "content": {"templating": "liquid", "email": email},
                "tags": [IMPORT_TAG],
            },
        )
        counts["needs_review" if converted.notes else "created"] += 1
        items.append(
            ImportItem(label=name, status="created", url=f"/workflows/library/templates/{created.id}", notes=notes)
        )
    return SavedPage(imported=counts["created"] + counts["needs_review"], counts=dict(counts), items=tuple(items))
