"""The push devices step every provider import shares: devices of the people the contacts step imported become push
subscriptions on the matching PostHog push channel.

A provider passes `fetch_push_devices` a function that reads the devices of some of those people and turns each one
into an `ImportedPushDevice`. Devices are stored the way the push token import API stores them, so a device
imported twice keeps one subscription.
"""

import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import field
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
from posthog.models.team.team import Team

from products.messaging.backend.provider_imports.base import (
    ImportContext,
    ImportPage,
    ImportStepSpec,
    SavedPage,
    StepCheckpoint,
)
from products.workflows.backend.facade.people_import import StagedContact, read_staged_contacts

PUSH_DEVICES_STEP = "push_devices"
CONTACTS_STEP = "contacts"
_PUSH_KINDS = ("apns", "firebase")
# The iOS SDKs hex-encode the 32-byte APNs device token. Any other token goes to Firebase, which also sends to iOS.
_APNS_TOKEN = re.compile(r"^(?:[0-9a-fA-F]{2}){32,}$")
# A page names this many apps it skipped devices of, so one odd workspace can't fill the step's warnings.
MAX_NAMED_APPS = 10
NO_PEOPLE_MESSAGE = "Contacts sent no people to PostHog, so there were no devices to add."

PUSH_DEVICE_COUNT_LABELS = (
    ("imported", "Devices added to people"),
    ("people_checked", "People checked for devices"),
    ("fid", "Skipped because they have a Firebase installation ID, which PostHog can't send to"),
    ("unsubscribed", "Skipped because the person unsubscribed from push"),
    ("disabled", "Skipped because push is turned off on the device"),
    ("no_channel", "Skipped because PostHog has no push channel for this kind of device"),
    ("other_app", "Skipped because they belong to an app no push channel is for"),
    ("several_channels", "Skipped because more than one push channel could take them"),
    ("wrong_token", "Skipped because the token doesn't fit the push channel"),
    ("no_person", "Skipped because the person isn't in PostHog"),
    ("not_stored", "Didn't reach PostHog"),
)


class PushTokenKind(StrEnum):
    TOKEN = "token"
    # A Firebase installation ID. FCM sends only to registration tokens.
    FID = "fid"


@frozen
class ImportedPushDevice:
    """One device as a provider reports it, already matched to the PostHog person it belongs to."""

    distinct_id: str
    token: str = field(repr=False)
    kind: PushTokenKind = PushTokenKind.TOKEN
    # The app's bundle ID, which an Apple device must match on an Apple channel. An app name doesn't match.
    app_identifier: str = ""
    # False when notifications are off for the app on this device.
    enabled: bool = True
    # True when the person unsubscribed from push in the provider.
    opted_out: bool = False


@frozen
class PushChannels:
    """The team's push channels that can take devices, by the app each one sends to."""

    apns: Mapping[str, IntegrationRecord]
    firebase: Mapping[str, IntegrationRecord]

    def __bool__(self) -> bool:
        return bool(self.apns or self.firebase)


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
            f"Firebase project or Apple push key you use in {provider_label}, and Contacts selected too. Devices "
            f"PostHog can't send to are skipped and counted."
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
        yield ImportPage(
            processed=len(people),
            save=partial(save_push_devices, context, channels, read_devices(people), people_checked=len(people)),
            checkpoint={"part": index + 1} if index + 1 < len(parts) else None,
        )


def route_device(device: ImportedPushDevice, channels: PushChannels) -> _Routed:
    """The channel a device goes to, or why it goes to none."""
    if device.kind == PushTokenKind.FID:
        return _Routed(channel=None, skipped="fid")
    if device.opted_out:
        return _Routed(channel=None, skipped="unsubscribed")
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


def save_push_devices(
    context: ImportContext,
    channels: PushChannels,
    devices: Sequence[ImportedPushDevice],
    *,
    people_checked: int,
) -> SavedPage:
    counts: Counter[str] = Counter(people_checked=people_checked)
    other_apps: set[str] = set()
    by_channel: dict[str, tuple[IntegrationRecord, list[dict[str, str]]]] = {}
    seen: set[tuple[str, str]] = set()
    for device in devices:
        if (device.distinct_id, device.token) in seen:
            continue
        seen.add((device.distinct_id, device.token))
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
    failures: Counter[str] = Counter()
    for channel, subscriptions in by_channel.values():
        for start in range(0, len(subscriptions), MAX_SUBSCRIPTIONS_PER_REQUEST):
            result = import_push_tokens(
                channel,
                subscriptions[start : start + MAX_SUBSCRIPTIONS_PER_REQUEST],
                api_token,
                # The person must exist, so a device never creates one the contacts step didn't import.
                create_missing_persons=False,
            )
            counts["imported"] += result.imported
            for failure in result.failed:
                failures[_FAILURE_COUNTS[failure.reason]] += 1
    counts.update(failures)
    return SavedPage(
        imported=counts["imported"],
        counts={key: count for key, count in counts.items() if count},
        warnings=_other_app_warnings(other_apps, channels),
    )


_FAILURE_COUNTS: Mapping[PushTokenImportFailureReason, str] = defaultdict(
    lambda: "not_stored",
    {
        PushTokenImportFailureReason.UNKNOWN_PERSON: "no_person",
        PushTokenImportFailureReason.TOKEN_MISMATCH: "wrong_token",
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
