"""Customer.io sync setup: the App API import, the inbound webhook, the outbound Track API, and the CSV import."""

from dataclasses import field
from typing import IO, Any

from posthog.dataclasses import frozen

from products.messaging.backend.services import customerio_config, customerio_webhook


class CustomerIOConfigConflict(Exception):
    """An integration of that kind already exists. The message tells the caller to delete it first."""


class CustomerIOConfigIncomplete(Exception):
    """The request lacks a credential the change needs. The message names it."""


@frozen
class SyncConfigState:
    app_integration_id: int | None
    app_import_result: dict[str, Any] | None
    csv_import_result: dict[str, Any] | None
    webhook_enabled: bool
    has_webhook_secret: bool
    track_enabled: bool
    has_track_credentials: bool


@frozen
class WebhookConfigState:
    webhook_enabled: bool
    has_webhook_secret: bool


@frozen
class TrackConfigState:
    track_enabled: bool
    has_track_credentials: bool


def save_customerio_app_key(team_id: int, app_api_key: str | None, created_by_id: int | None) -> None:
    """Store the App API key on first use, or check that one is stored when none is sent.

    Raises CustomerIOConfigIncomplete without a key, and CustomerIOConfigConflict when a stored key exists and a new
    one is sent.
    """
    try:
        customerio_config.save_app_api_key(team_id, app_api_key, created_by_id)
    except customerio_config.ConfigIncomplete as e:
        raise CustomerIOConfigIncomplete(str(e)) from e
    except customerio_config.ConfigConflict as e:
        raise CustomerIOConfigConflict(str(e)) from e


def import_from_customerio(team_id: int, created_by_id: int | None) -> dict[str, Any]:
    """Import topics and global unsubscribes from the App API with the stored key.

    Returns the import result as the API serves it. Raises CustomerIOConfigIncomplete when no key is stored.
    """
    try:
        return customerio_config.import_from_customerio(team_id, created_by_id)
    except customerio_config.ConfigIncomplete as e:
        raise CustomerIOConfigIncomplete(str(e)) from e


def get_sync_config_state(team_id: int) -> SyncConfigState:
    return SyncConfigState(**customerio_config.sync_config_state(team_id))


def remove_app_config(team_id: int) -> None:
    customerio_config.remove_app_config(team_id)


def save_webhook_config(
    team_id: int, signing_secret: str | None, enabled: bool, created_by_id: int | None
) -> WebhookConfigState:
    """Store the signing secret on first use, and turn the inbound webhook on or off."""
    try:
        saved = customerio_config.save_webhook_config(team_id, signing_secret, enabled, created_by_id)
    except customerio_config.ConfigIncomplete as e:
        raise CustomerIOConfigIncomplete(str(e)) from e
    except customerio_config.ConfigConflict as e:
        raise CustomerIOConfigConflict(str(e)) from e
    return WebhookConfigState(webhook_enabled=saved.enabled, has_webhook_secret=saved.has_credentials)


def remove_webhook_config(team_id: int) -> None:
    customerio_config.remove_webhook_config(team_id)


def save_track_config(
    team_id: int, site_id: str | None, api_key: str | None, region: str, enabled: bool, created_by_id: int | None
) -> TrackConfigState:
    """Store the Track API credentials on first use, and turn outbound sync on or off."""
    try:
        saved = customerio_config.save_track_config(team_id, site_id, api_key, region, enabled, created_by_id)
    except customerio_config.ConfigIncomplete as e:
        raise CustomerIOConfigIncomplete(str(e)) from e
    except customerio_config.ConfigConflict as e:
        raise CustomerIOConfigConflict(str(e)) from e
    return TrackConfigState(track_enabled=saved.enabled, has_track_credentials=saved.has_credentials)


def remove_track_config(team_id: int) -> None:
    customerio_config.remove_track_config(team_id)


def import_preferences_csv(team_id: int, csv_file: IO[bytes], created_by_id: int | None) -> dict[str, Any]:
    """Import recipient preferences from a Customer.io CSV export. Returns the result as the API serves it."""
    return customerio_config.import_preferences_csv(team_id, csv_file, created_by_id)


@frozen
class WebhookSigningSecret:
    secret: str | None = field(repr=False)
    integration_id: int


def webhook_signing_secret(team_id: int) -> WebhookSigningSecret | None:
    """The inbound webhook's signing secret, or None when the team has not enabled the webhook."""
    found = customerio_webhook.signing_secret(team_id)
    if found is None:
        return None
    secret, integration_id = found
    return WebhookSigningSecret(secret=secret, integration_id=integration_id)


def record_global_unsubscribe(team_id: int, email: str) -> None:
    """Opt the recipient out of all marketing, unless they already are."""
    customerio_webhook.global_unsubscribe(team_id, email)


def record_global_resubscribe(team_id: int, email: str) -> None:
    """Clear the recipient's global opt-out, when they have one."""
    customerio_webhook.global_resubscribe(team_id, email)


def record_topic_preferences(team_id: int, email: str, topics: dict[str, Any]) -> None:
    """Map Customer.io topics onto the imported categories and store the changed statuses."""
    customerio_webhook.apply_topic_preferences(team_id, email, topics)
