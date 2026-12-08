"""The push devices step every provider import shares: devices of the people the contacts step imported become push
subscriptions on the matching PostHog push channel.

A provider passes `fetch_push_devices` a function that reads the devices of some of those people and turns each one
into an `ImportedPushDevice`. Devices are stored the way the push token import API stores them, so a device
imported twice keeps one subscription.
"""

import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import field
from datetime import datetime
from enum import StrEnum
from functools import partial

from posthog.api.integration_push_tokens import (
    MAX_SUBSCRIPTIONS_PER_REQUEST,
    PushTokenImportFailureReason,
    import_push_tokens,
    push_channel_app_id,
)
from posthog.dataclasses import frozen
from posthog.integrations import IntegrationManager, IntegrationRecord
from posthog.models.person.util import get_persons_by_distinct_ids
from posthog.models.team.team import Team

from products.messaging.backend.models.message_preferences import ALL_MESSAGE_PREFERENCE_CATEGORY_ID
from products.messaging.backend.provider_imports.base import (
    ImportContext,
    ImportPage,
    ImportStepError,
    ImportStepSpec,
    SavedPage,
    StepCheckpoint,
)
from products.messaging.backend.services.imported_data import import_opt_outs_changed
from products.workflows.backend.facade.people_import import StagedContact, read_staged_contacts

PUSH_DEVICES_STEP = "push_devices"
CONTACTS_STEP = "contacts"
_PUSH_KINDS = ("apns", "firebase")
# The iOS SDKs hex-encode the 32-byte APNs device token. Any other token goes to Firebase, which also sends to iOS.
# An SMS step reads opt-outs under the number it sends to, so a distinct ID shaped like one reaches SMS too.
_PHONE_NUMBER = re.compile(r"^\+[0-9][0-9 ().-]{6,}$")
_APNS_TOKEN = re.compile(r"^(?:[0-9a-fA-F]{2}){32,}$")
# A page names this many apps it skipped devices of, so one odd workspace can't fill the step's warnings.
MAX_NAMED_APPS = 10
# A person merged many times can have thousands of IDs. Their opt-out goes on this many of them.
MAX_OPT_OUT_IDS_PER_PERSON = 100
MAX_CAPTURE_ATTEMPTS = 3
NO_PEOPLE_MESSAGE = "Contacts sent no people to PostHog, so there were no devices to add."

PUSH_DEVICE_COUNT_LABELS = (
    ("imported", "Devices added to people"),
    ("people_checked", "People checked for devices"),
    ("fid", "Skipped because they have a Firebase installation ID, which PostHog can't send to"),
    ("web", "Skipped because they're browsers, which PostHog push doesn't send to"),
    (
        "marketing_opt_outs",
        "People opted out of marketing push because they unsubscribed or turned off push. Their devices still get "
        "transactional push",
    ),
    ("topic_opt_outs", "People opted out of the topics they left under each of their PostHog IDs"),
    (
        # The key predates phone numbers and stays, because stored runs carry it.
        "push_off_email_id",
        "Skipped because the person turned off only push and one of their PostHog IDs is an email address or a phone "
        "number. Opting them out of push would stop marketing email or SMS too",
    ),
    ("disabled", "Skipped because push is turned off on the device"),
    ("no_channel", "Skipped because PostHog has no push channel for this kind of device"),
    ("other_app", "Skipped because they belong to an app no push channel is for"),
    ("several_channels", "Skipped because more than one push channel could take them"),
    ("wrong_token", "Skipped because the token doesn't fit the push channel"),
    ("no_person", "Skipped because the person isn't in PostHog"),
    ("person_processing_off", "Skipped because person processing is off for the person"),
    ("not_stored", "Didn't reach PostHog"),
)


class PushDevicesNotStored(ImportStepError):
    """Capture didn't store some devices of a part. The step retries from that part."""


class PushOptOut(StrEnum):
    NONE = ""
    ALL = "all"
    PUSH = "push"


class PushTokenKind(StrEnum):
    TOKEN = "token"
    # A Firebase installation ID. FCM sends only to registration tokens.
    FID = "fid"
    # A browser's push subscription, which FCM would take as a registration token and reject.
    WEB = "web"


@frozen
class ImportedPushDevice:
    """One device as a provider reports it, already matched to the PostHog person it belongs to."""

    distinct_id: str
    token: str = field(repr=False)
    kind: PushTokenKind = PushTokenKind.TOKEN
    # The app's bundle ID, which an Apple device must match on an Apple channel. An app name doesn't match.
    app_identifier: str = ""
    enabled: bool = True
    opted_out: PushOptOut = PushOptOut.NONE
    # The ids of the message categories the person left in the provider, each a topic or group they unsubscribed from.
    # A push step looks for the opt-out under whichever of their IDs its run has, so it goes on every one.
    left_categories: frozenset[str] = frozenset()


@frozen
class PushChannels:
    """The team's push channels that can take devices, by the app each one sends to."""

    apns: Mapping[str, IntegrationRecord]
    firebase: Mapping[str, IntegrationRecord]

    def __bool__(self) -> bool:
        return bool(self.apns or self.firebase)


@frozen
class _PersonChoices:
    opted_out: PushOptOut = PushOptOut.NONE
    left_categories: frozenset[str] = frozenset()


@frozen
class _Routed:
    channel: IntegrationRecord | None
    # Why the device has no channel, as a key of PUSH_DEVICE_COUNT_LABELS.
    skipped: str = ""


def push_devices_step(provider_label: str) -> ImportStepSpec:
    return ImportStepSpec(
        key=PUSH_DEVICES_STEP,
        label="Push devices",
        description=(
            f"Adds the mobile devices of each person Contacts imported to their person in PostHog, so workflows can "
            f"send them push notifications. Needs a Firebase or Apple push channel in PostHog with the same "
            f"Firebase project or Apple push key you use in {provider_label}, and Contacts selected too. People who "
            f"unsubscribed are opted out of marketing push, and their devices still get transactional push. People "
            f"who left a topic are opted out of it. Devices PostHog can't send to are skipped and counted."
        ),
        count_labels=PUSH_DEVICE_COUNT_LABELS,
        needs=(CONTACTS_STEP,),
        counts_as_events=True,
        # Workflows can start sending push to these devices, so the person chooses it.
        opt_in=True,
    )


def no_channel_message(provider_label: str) -> str:
    return (
        f"Skipped, because PostHog has no push channel. In Workflows, open Channels and add the same Firebase project "
        f"or Apple push key you use in {provider_label}, then import push devices again."
    )


def push_channels(team_id: int) -> PushChannels:
    apns: dict[str, IntegrationRecord] = {}
    firebase: dict[str, IntegrationRecord] = {}
    for integration in IntegrationManager.kinds(*_PUSH_KINDS).list(team_id):
        app_id = push_channel_app_id(integration)
        if not app_id:
            continue
        # A sandbox and a production APNs channel of one app store devices under the same key, so either one does.
        (apns if integration.kind == "apns" else firebase).setdefault(app_id, integration)
    return PushChannels(apns=apns, firebase=firebase)


def fetch_push_devices(
    context: ImportContext,
    checkpoint: StepCheckpoint | None,
    *,
    provider_label: str,
    read_devices: Callable[[Sequence[StagedContact]], list[ImportedPushDevice]],
) -> Iterator[ImportPage]:
    """One page for each stored part of the people the contacts step of this run sent.

    `read_devices` fetches the devices of one part's people from the provider. Only these people get devices, so the
    step never creates a person. The parts stay stored until the run ends.
    """
    channels = push_channels(context.team_id)
    if not channels:
        message = no_channel_message(provider_label)
        yield ImportPage(processed=0, save=lambda: SavedPage(imported=0, warnings=(message,), skipped=True))
        return
    # A provider can save its contacts over several pages, and each page stores its own list of everyone it sent.
    plans = [plan for plan in context.people_imports.get(CONTACTS_STEP, ()) if plan.send_events and plan.chunks]
    if not plans:
        yield ImportPage(processed=0, save=lambda: SavedPage(imported=0, warnings=(NO_PEOPLE_MESSAGE,)))
        return
    parts = [(plan, part) for plan in plans for part in range(plan.chunks)]
    for index in range(int(checkpoint.get("part", 0)) if checkpoint else 0, len(parts)):
        plan, part = parts[index]
        people = read_staged_contacts(plan.storage_prefix, part)
        devices = read_devices(people)
        # A page saves in a transaction while its devices already go to capture, so the opt-outs are a page of their
        # own. They commit before any device is sent, so a page that fails after capture leaves no device without its
        # person's opt-out. A retry reads the provider again and saves those opt-outs again too.
        yield ImportPage(processed=0, save=partial(save_push_opt_outs, context, devices), checkpoint={"part": index})
        yield ImportPage(
            processed=len(people),
            save=partial(save_push_devices, context, channels, devices, people_checked=len(people)),
            checkpoint={"part": index + 1} if index + 1 < len(parts) else None,
        )


def route_device(device: ImportedPushDevice, channels: PushChannels) -> _Routed:
    """The channel a device goes to, or why it goes to none."""
    if device.kind == PushTokenKind.FID:
        return _Routed(channel=None, skipped="fid")
    if device.kind == PushTokenKind.WEB or "://" in device.token:
        return _Routed(channel=None, skipped="web")
    if not device.enabled:
        return _Routed(channel=None, skipped="disabled")
    if _APNS_TOKEN.match(device.token):
        if not channels.apns:
            return _Routed(channel=None, skipped="no_channel")
        if device.app_identifier:
            channel = channels.apns.get(device.app_identifier)
            return _Routed(channel=channel) if channel else _Routed(channel=None, skipped="other_app")
        return _only(channels.apns)
    if not channels.firebase:
        return _Routed(channel=None, skipped="no_channel")
    # A Firebase channel knows its project, not the bundle IDs or package names of the apps in it, so the app a
    # device names can't be checked against it.
    return _only(channels.firebase)


def _only(channels: Mapping[str, IntegrationRecord]) -> _Routed:
    if len(channels) > 1:
        return _Routed(channel=None, skipped="several_channels")
    return _Routed(channel=next(iter(channels.values())))


def save_push_opt_outs(context: ImportContext, devices: Sequence[ImportedPushDevice]) -> SavedPage:
    choices = _choices(devices)
    ids = _person_ids(context.team_id, choices)
    marketing = _import_opt_outs(
        context,
        {
            distinct_id: (opted_out_ids, (ALL_MESSAGE_PREFERENCE_CATEGORY_ID,))
            for distinct_id, opted_out_ids in _opt_outs(choices, ids).items()
        },
    )
    topics = _import_opt_outs(
        context,
        {
            distinct_id: (ids[distinct_id], choice.left_categories)
            for distinct_id, choice in choices.items()
            if choice.left_categories
        },
    )
    counts = {"marketing_opt_outs": marketing, "topic_opt_outs": topics}
    return SavedPage(imported=0, counts={key: count for key, count in counts.items() if count})


def save_push_devices(
    context: ImportContext,
    channels: PushChannels,
    devices: Sequence[ImportedPushDevice],
    *,
    people_checked: int,
) -> SavedPage:
    counts: Counter[str] = Counter(people_checked=people_checked)
    choices = _choices(devices)
    opt_outs = _opt_outs(choices, _person_ids(context.team_id, choices))
    other_apps: set[str] = set()
    by_channel: dict[str, tuple[IntegrationRecord, list[dict[str, str]]]] = {}
    seen: set[tuple[str, str]] = set()
    for device in devices:
        if (device.distinct_id, device.token) in seen:
            continue
        seen.add((device.distinct_id, device.token))
        if opt_outs.get(device.distinct_id) == ():
            counts["push_off_email_id"] += 1
            continue
        routed = route_device(device, channels)
        if routed.channel is None:
            counts[routed.skipped] += 1
            if routed.skipped == "other_app":
                other_apps.add(device.app_identifier)
            continue
        app_id = push_channel_app_id(routed.channel) or ""
        _, subscriptions = by_channel.setdefault(app_id, (routed.channel, []))
        subscriptions.append({"distinct_id": device.distinct_id, "device_token": device.token})

    api_token = Team.objects.only("api_token").get(id=context.team_id).api_token
    # Each device's event ID comes from the run, the person and the device, and its timestamp from the run, so a
    # retried part sends the same events and ingestion drops the copies.
    import_id = uuid.uuid5(uuid.UUID(context.run_id), PUSH_DEVICES_STEP)
    failures: Counter[str] = Counter()
    not_stored = 0
    for channel, subscriptions in by_channel.values():
        for start in range(0, len(subscriptions), MAX_SUBSCRIPTIONS_PER_REQUEST):
            not_stored += _import_batch(
                channel,
                subscriptions[start : start + MAX_SUBSCRIPTIONS_PER_REQUEST],
                api_token,
                counts,
                failures,
                import_id=import_id,
                timestamp=context.run_started_at,
            )
    if not_stored:
        # The save rolls back, so the step's checkpoint stays on this part and its retry sends the part again.
        raise PushDevicesNotStored(
            f"{not_stored:,} {'device' if not_stored == 1 else 'devices'} didn't reach PostHog. The step tries again "
            "from where it stopped."
        )
    counts.update(failures)
    return SavedPage(
        imported=counts["imported"],
        counts={key: count for key, count in counts.items() if count},
        warnings=_other_app_warnings(other_apps, channels),
    )


def _import_batch(
    channel: IntegrationRecord,
    batch: list[dict[str, str]],
    api_token: str,
    counts: Counter[str],
    failures: Counter[str],
    *,
    import_id: uuid.UUID,
    timestamp: datetime | None,
) -> int:
    """Stores one batch, sending again what capture didn't store. Returns how many devices it never stored."""
    for _ in range(MAX_CAPTURE_ATTEMPTS):
        result = import_push_tokens(
            channel,
            batch,
            api_token,
            # The person must exist, so a device never creates one the contacts step didn't import.
            create_missing_persons=False,
            import_id=import_id,
            timestamp=timestamp,
        )
        counts["imported"] += result.imported
        failures.update(
            _FAILURE_COUNTS[failure.reason]
            for failure in result.failed
            if failure.reason != PushTokenImportFailureReason.NOT_STORED
        )
        batch = [
            batch[failure.index]
            for failure in result.failed
            if failure.reason == PushTokenImportFailureReason.NOT_STORED
        ]
        if not batch:
            break
    return len(batch)


def _choices(devices: Sequence[ImportedPushDevice]) -> dict[str, _PersonChoices]:
    """By distinct ID, what each person turned off. Their devices can disagree, and unsubscribing from all wins."""
    choices: dict[str, _PersonChoices] = {}
    for device in devices:
        if not device.opted_out and not device.left_categories:
            continue
        current = choices.get(device.distinct_id, _PersonChoices())
        choices[device.distinct_id] = _PersonChoices(
            opted_out=device.opted_out
            if device.opted_out == PushOptOut.ALL or not current.opted_out
            else current.opted_out,
            left_categories=current.left_categories | device.left_categories,
        )
    return choices


def _person_ids(team_id: int, distinct_ids: Iterable[str]) -> dict[str, tuple[str, ...]]:
    """Every ID of the person behind each distinct ID, starting with that ID."""
    wanted = list(distinct_ids)
    if not wanted:
        return {}
    all_ids: dict[str, tuple[str, ...]] = {}
    for person in get_persons_by_distinct_ids(team_id, wanted, distinct_id_limit=MAX_OPT_OUT_IDS_PER_PERSON):
        ids = tuple(person.distinct_ids)
        for distinct_id in ids:
            all_ids[distinct_id] = ids
    return {distinct_id: tuple(dict.fromkeys((distinct_id, *all_ids.get(distinct_id, ())))) for distinct_id in wanted}


def _opt_outs(choices: Mapping[str, _PersonChoices], ids: Mapping[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
    """By distinct ID of each person who unsubscribed, every ID of theirs to opt out of marketing push.

    An empty tuple means the person turned off only push and has an email address or a phone number as an ID, which
    marketing email or SMS would find too.
    """
    return {
        distinct_id: ()
        if choice.opted_out == PushOptOut.PUSH and any(_reaches_another_channel(i) for i in ids[distinct_id])
        else ids[distinct_id]
        for distinct_id, choice in choices.items()
        if choice.opted_out
    }


def _reaches_another_channel(distinct_id: str) -> bool:
    return "@" in distinct_id or bool(_PHONE_NUMBER.match(distinct_id))


def _import_opt_outs(context: ImportContext, people: Mapping[str, tuple[tuple[str, ...], Iterable[str]]]) -> int:
    """Opts each person out of their categories under each of their IDs, and returns how many people gained one."""
    by_identifier: dict[str, set[str]] = defaultdict(set)
    for ids, categories in people.values():
        for identifier in ids:
            by_identifier[identifier].update(categories)
    changed = import_opt_outs_changed(context.team_id, by_identifier, context.created_by_id)
    return sum(1 for ids, _ in people.values() if changed.intersection(ids))


_FAILURE_COUNTS: Mapping[PushTokenImportFailureReason, str] = defaultdict(
    lambda: "not_stored",
    {
        PushTokenImportFailureReason.UNKNOWN_PERSON: "no_person",
        PushTokenImportFailureReason.TOKEN_MISMATCH: "wrong_token",
        PushTokenImportFailureReason.PERSON_PROCESSING_DISABLED: "person_processing_off",
    },
)


def _other_app_warnings(other_apps: set[str], channels: PushChannels) -> tuple[str, ...]:
    if not other_apps:
        return ()
    named = sorted(other_apps)[:MAX_NAMED_APPS]
    more = f" and {len(other_apps) - len(named):,} more" if len(other_apps) > len(named) else ""
    return (
        f"Apple devices of these apps were skipped, because no Apple push channel in PostHog is for them: "
        f"{', '.join(named)}{more}. Your Apple push channels are for {', '.join(sorted(channels.apns))}. Add a channel "
        "for each app, then import push devices again.",
    )
