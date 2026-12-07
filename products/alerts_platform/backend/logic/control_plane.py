"""Ends the firings a control-plane change leaves behind, and closes their incidents.

Disabling an alert, snoozing it, changing what it checks or deleting it ends any firing it is in, as
on the logs stack. An incident manager needs one resolve for every trigger, and no later check would
send it: discovery skips a disabled or snoozed alert, and a deleted one is gone. So the change writes
the end of each firing to history and sends the resolve itself. Only an incident destination acts on
it, so no message goes out, as the logs stack sends only its incident close.

A person who resolves one group is the exception. That resolve stands in for the check that would
have found the group clear, so it also sends that check's resolved message.
"""

from datetime import datetime
from uuid import UUID

from django.db import transaction

import structlog

from posthog.dataclasses import frozen
from posthog.models import Team

from products.alerts_platform.backend.facade.contracts import (
    AlertDeliveryRequest,
    AlertEventKind,
    ControlChangeKind,
    IncidentAction,
    PlatformAlertConfigurationEdit,
    SourceKind,
)
from products.alerts_platform.backend.facade.enums import PlatformAlertState
from products.alerts_platform.backend.facade.grouping import parts_for
from products.alerts_platform.backend.facade.lifecycle import NotificationAction
from products.alerts_platform.backend.facade.scheduling import is_utc_datetime_blocked, parse_blocked_windows_tuples
from products.alerts_platform.backend.logic import source_configs
from products.alerts_platform.backend.logic.platform_alert_events import PlatformAlertEventRow
from products.alerts_platform.backend.logic.platform_lifecycle import (
    REQUEST_INSERT_TIMEOUT_SECONDS,
    composed_instance,
    end_firing_instances,
    end_instance,
    event_row,
    record_history,
    record_history_after_commit,
)
from products.alerts_platform.backend.models import PlatformAlert, PlatformAlertConfiguration

logger = structlog.get_logger(__name__)

# The settings whose change makes a firing meaningless, as a threshold or filter change does on the
# logs stack. A rename or a quiet-hours change leaves it running.
_DECIDING_SETTINGS = ("source_config", "evaluation_periods", "datapoints_to_alarm")


def ending_reason(
    current: PlatformAlertConfigurationEdit, edit: PlatformAlertConfigurationEdit, *, regrouped: bool, snoozing: bool
) -> str | None:
    """Why an edit ends the alert's firings, or None. In the logs stack's order: a disable wins over a
    snooze, which wins over a change to what the alert checks."""
    if current.enabled and not edit.enabled:
        return "disabled"
    if snoozing:
        return "snoozed"
    if regrouped:
        return "regrouped"
    if any(getattr(current, field) != getattr(edit, field) for field in _DECIDING_SETTINGS):
        return "config_changed"
    return None


def change_kind(
    current: PlatformAlertConfigurationEdit,
    edit: PlatformAlertConfigurationEdit,
    *,
    regrouped: bool,
    snooze_changed: bool,
    snooze_until: datetime | None,
) -> ControlChangeKind | None:
    """The one control-plane change an edit records, or None. In the logs API's order, so an alert
    shows the same row whichever stack recorded it: a toggle wins over a snooze, which wins over a
    change to what the alert checks. A snooze the edit names is recorded even when it was already
    set, as the logs API records it."""
    if edit.enabled and not current.enabled:
        return ControlChangeKind.ENABLE
    if current.enabled and not edit.enabled:
        return ControlChangeKind.DISABLE
    if snooze_changed:
        return ControlChangeKind.UNSNOOZE if snooze_until is None else ControlChangeKind.SNOOZE
    if regrouped or any(getattr(current, field) != getattr(edit, field) for field in _DECIDING_SETTINGS):
        return ControlChangeKind.CONFIG_CHANGE
    return None


@frozen
class PendingClose:
    """The history rows and the resolve that ending an alert's firings owes, sent once they stand."""

    team_id: int
    source_kind: str
    configuration_id: UUID
    destination_alert_id: UUID
    rows: tuple[PlatformAlertEventRow, ...]
    # Set by a person's resolve, which announces as a check that found the group clear would.
    sends_messages: bool = False


def end_firings(configuration: PlatformAlertConfiguration, *, reason: str, now: datetime) -> PendingClose | None:
    """Moves every firing instance of a configuration locked by the caller to not firing.

    Call it before the change is saved, so the history rows state the settings the firing ran under.
    None when nothing was firing.
    """
    firing = end_firing_instances(configuration, now=now)
    if not firing:
        return None
    # Unique per change, because a delivery addresses its rows by this key.
    evaluation_key = f"control:{reason}:{now.isoformat()}"
    rows = tuple(
        event_row(
            configuration,
            alert=alert,
            evaluation_key=evaluation_key,
            kind=AlertEventKind.CHECK.value,
            previous_state=PlatformAlertState.FIRING.value,
            state=PlatformAlertState.NOT_FIRING.value,
            # The episode the trigger named, which is the incident a resolve has to name.
            episode_started_at=alert.firing_started_at,
            consecutive_failures=configuration.consecutive_failures,
            now=now,
        )
        for alert in firing
    )
    return PendingClose(
        team_id=configuration.team_id,
        source_kind=configuration.source_kind,
        configuration_id=configuration.id,
        destination_alert_id=configuration.destination_alert_id,
        rows=rows,
    )


def resolve_instance(
    configuration: PlatformAlertConfiguration, alert: PlatformAlert, *, now: datetime
) -> PendingClose | None:
    """Moves one open instance of a configuration locked by the caller to not firing, for a person.

    Unlike `end_firings`, the row is a resolve, so the group's destinations get the resolved message
    a check that found the group clear would send, in the firing's thread, and an incident manager
    gets its close. A mute holds the message as it holds a check's, an alert set to send no resolve message
    sends none, and the close still goes out either way.
    None when the instance had no firing open, so there is nothing to announce. Its row is still
    recorded, after the caller's transaction commits.
    """
    found = composed_instance(configuration, alert)
    episode_started_at = alert.firing_started_at
    was_firing = alert.state == PlatformAlertState.FIRING or episode_started_at is not None
    # Quiet hours hold the message as a check's evaluation holds it, the same way a mute does.
    muted = (found.snooze_until is not None and found.snooze_until > now) or _in_quiet_hours(configuration, now)
    # An alert set to send no resolve message stores this row as a check's resolve is stored for it.
    sends_resolved = configuration.send_resolved
    announces = was_firing and not muted and sends_resolved
    end_instance(configuration, alert, notified=announces, now=now)
    row = event_row(
        configuration,
        alert=alert,
        evaluation_key=f"control:resolved:{now.isoformat()}",
        kind=(AlertEventKind.RESOLVED if announces else AlertEventKind.CHECK).value,
        previous_state=found.state,
        state=PlatformAlertState.NOT_FIRING.value,
        episode_started_at=episode_started_at,
        labels=alert.labels,
        consecutive_failures=configuration.consecutive_failures,
        muted_notification=NotificationAction.RESOLVE.value if was_firing and muted and sends_resolved else "",
        now=now,
    )
    pending = PendingClose(
        team_id=configuration.team_id,
        source_kind=configuration.source_kind,
        configuration_id=configuration.id,
        destination_alert_id=configuration.destination_alert_id,
        rows=(row,),
        sends_messages=announces,
    )
    if not was_firing:
        record_history_after_commit(pending.team_id, pending.rows)
        return None
    return pending


def _in_quiet_hours(configuration: PlatformAlertConfiguration, now: datetime) -> bool:
    if not configuration.schedule_restriction:
        return False
    tz_name = Team.objects.filter(id=configuration.team_id).values_list("timezone", flat=True).first() or "UTC"
    try:
        return is_utc_datetime_blocked(now, tz_name, parse_blocked_windows_tuples(configuration.schedule_restriction))
    except Exception:
        # A restriction that cannot be read must not hold back the resolve, as on the check path.
        logger.exception("Unparseable schedule restriction on a platform alert", configuration_id=str(configuration.id))
        return False


def announce_after_commit(pending: PendingClose | None) -> None:
    """Writes the history and starts the resolve's delivery once the change commits."""
    if pending is not None:
        transaction.on_commit(
            lambda: _announce(pending, inline=False, send_receive_timeout=REQUEST_INSERT_TIMEOUT_SECONDS),
            robust=True,
        )


def announce_now(pending: PendingClose | None, *, in_request: bool = True) -> None:
    """Writes the history and sends the resolve before returning, for a change about to remove the
    destinations a later delivery would look up.

    In a request the history insert is bounded, so a stalled ClickHouse cannot hold a web worker.
    Outside one it waits, because nothing retries a close that a timed-out insert dropped."""
    if pending is not None:
        timeout = REQUEST_INSERT_TIMEOUT_SECONDS if in_request else None
        _announce(pending, inline=True, send_receive_timeout=timeout)


def _announce(pending: PendingClose, *, inline: bool, send_receive_timeout: int | None) -> None:
    # A delivery reads its rows back from history, so the rows go first.
    record_history(pending.team_id, pending.rows, send_receive_timeout=send_receive_timeout)
    delivery = _resolve_delivery(pending)
    if delivery is None:
        return
    # Imported here because this module loads in processes that never send, and the sender loads the
    # Temporal client and every transport.
    from products.alerts_platform.backend.temporal.web_start import (  # noqa: PLC0415 - keeps Temporal and the transports off the import path
        deliver,
        deliver_inline,
    )

    if inline:
        deliver_inline(delivery)
    else:
        deliver(delivery)


def _resolve_delivery(pending: PendingClose) -> AlertDeliveryRequest | None:
    spec = source_configs.spec(SourceKind(pending.source_kind))
    if spec is None:
        return None
    event_ids_by_kind = dict(spec.event_ids_by_kind or {}) if pending.sends_messages else {}
    sends_messages = AlertEventKind.RESOLVED.value in event_ids_by_kind
    if not sends_messages and spec.incident_event_ids is None:
        return None
    grouping_keys = [row.grouping_key for row in pending.rows]
    return AlertDeliveryRequest(
        source=SourceKind(pending.source_kind),
        team_id=pending.team_id,
        configuration_id=str(pending.configuration_id),
        evaluation_key=pending.rows[0].evaluation_key,
        # The id the alert's destinations are matched on, as on every check's delivery.
        destination_alert_id=str(pending.destination_alert_id),
        event_ids_by_kind=event_ids_by_kind,
        incident_actions=(
            dict.fromkeys(grouping_keys, IncidentAction.RESOLVE) if spec.incident_event_ids is not None else {}
        ),
        sends_messages=sends_messages,
        event_ids_by_incident_action=dict(spec.incident_event_ids or {}),
        source_alert_url=spec.alert_url(pending.team_id, pending.destination_alert_id) if spec.alert_url else None,
        owned_by_platform=True,
        parts=parts_for(len(grouping_keys)),
    )
