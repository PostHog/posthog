"""What a notification says, built from the rows the evaluation recorded.

Every fact comes from an `AnnouncedTransition`, which the platform projects from a
`PlatformAlertEvent`, so a message states what its own check decided however long after the check
it is rendered. A source can word parts of it in its own vocabulary through a registered describer.
A provider turns this into its own body shape.
"""

import hashlib
from dataclasses import field
from datetime import datetime
from typing import Any, Final

from posthog.dataclasses import frozen
from posthog.utils import absolute_uri, pluralize

from products.alerts_platform.backend.delivery.describers import describe, resolve_image
from products.alerts_platform.backend.facade.contracts import (
    AlertEventKind,
    AnnouncedTransition,
    EvaluationAnnouncement,
    IncidentAction,
    MessageDetail,
    MessageImage,
    MessageLink,
    SourceKind,
)
from products.alerts_platform.backend.logic.rule_metadata import render_annotations

_HEADLINES: Final[dict[AlertEventKind, str]] = {
    AlertEventKind.FIRING: "{kind} alert '{name}' is firing",
    AlertEventKind.RESOLVED: "{kind} alert '{name}' is resolved",
    AlertEventKind.ERRORED: "{kind} alert '{name}' could not be checked",
    AlertEventKind.BROKEN: "{kind} alert '{name}' is turned off",
    AlertEventKind.NO_DATA: "{kind} alert '{name}' has no data",
    AlertEventKind.VERDICT_CHANGED: "{kind} alert '{name}' has a new verdict",
    AlertEventKind.APPEARED: "{kind} alert '{name}' found something new",
}

# The symbols the legacy messages use, so a pilot team sees the same state at a glance on both paths.
_SYMBOLS: Final[dict[AlertEventKind, str]] = {
    AlertEventKind.FIRING: "🔴",
    AlertEventKind.RESOLVED: "🟢",
    AlertEventKind.ERRORED: "🟡",
    AlertEventKind.BROKEN: "⚠️",
    AlertEventKind.NO_DATA: "⚪",
    AlertEventKind.VERDICT_CHANGED: "🔄",
    AlertEventKind.APPEARED: "🆕",
}

UNTRACKED_GROUPS_LABEL: Final = "Untracked groups"

_SOURCE_LABELS: Final[dict[SourceKind, str]] = {
    SourceKind.LOGS: "Log",
    SourceKind.INSIGHT: "Insight",
    SourceKind.BILLING: "Billing",
    SourceKind.WAREHOUSE_SOURCE: "Warehouse sync",
    SourceKind.WAREHOUSE_DESTINATION: "Warehouse destination",
    SourceKind.METRICS: "Metric",
    SourceKind.TRACES: "Trace",
    SourceKind.ERROR_TRACKING: "Error tracking",
}

# What a held row says, when cooldown or mute kept its announcement and only its incident moved.
INCIDENT_KINDS: Final[dict[IncidentAction, AlertEventKind]] = {
    IncidentAction.TRIGGER: AlertEventKind.FIRING,
    IncidentAction.RESOLVE: AlertEventKind.RESOLVED,
}


@frozen
class AlertMessage:
    """One notification, before a provider formats it.

    `headline`, `details`, `context` and the links are the copy, and a provider that renders text
    uses only those. `symbol` marks the state for a reader, and a provider whose body is data
    leaves it out. The other fields are the facts the copy was written from. `incident_action` is
    set only on a message for an incident manager destination.
    """

    headline: str
    symbol: str
    details: tuple[MessageDetail, ...]
    configuration_id: str
    alert_name: str
    source: SourceKind
    alert_url: str
    transition: AnnouncedTransition
    context: tuple[str, ...] = ()
    data_link: MessageLink | None = None
    image: MessageImage | None = None
    slack_elements: tuple[dict[str, Any], ...] = ()
    incident_action: IncidentAction | None = None
    # The incident key the source's own stack opened incidents under, for a firing the platform took over.
    source_incident_key: str | None = None
    # The project the alert belongs to, which a reader with alerts in several projects needs.
    project: MessageLink | None = None
    # The group's labels with the rule's over them, and the rule's annotations with templates filled in.
    labels: dict[str, str] = field(default_factory=dict)
    annotations: dict[str, str] = field(default_factory=dict)
    # The rule's labels, then its annotations, each by name. Kept apart from `details`, so a rule
    # entry can never stand in for a fact the platform measured.
    rule_details: tuple[MessageDetail, ...] = ()

    @property
    def title(self) -> str:
        """The headline with its state symbol, for a provider a person reads."""
        return f"{self.symbol} {self.headline}"

    @property
    def all_details(self) -> tuple[MessageDetail, ...]:
        return (*self.details, *self.rule_details)

    @property
    def links(self) -> tuple[MessageLink, ...]:
        """The source's data first, because that is where a responder starts."""
        view_alert = MessageLink(label="View alert", url=self.alert_url)
        return (self.data_link, view_alert) if self.data_link is not None else (view_alert,)


def transition_delivery_key(message: AlertMessage) -> str:
    """One key per transition a check recorded, for a provider that refuses a second send under one key.

    A retried delivery builds the same key, so it reaches nobody twice. The email campaign column
    and the notification idempotency column hold 128 characters, which a long evaluation or group
    key would exceed, so the key is a digest.
    """
    transition = message.transition
    parts = (
        message.configuration_id,
        transition.grouping_key,
        transition.kind.value,
        transition.occurred_at.isoformat(),
    )
    return f"alert-platform-{hashlib.sha256('|'.join(parts).encode()).hexdigest()[:32]}"


DELIVERY_TEST_NOTE: Final = "Test alert from PostHog. No action is needed."
DELIVERY_TEST_LABEL: Final = "posthog_delivery_test"


def build_delivery_test_message(
    *,
    source: SourceKind,
    configuration_id: str,
    alert_name: str,
    alert_url: str,
    occurred_at: datetime,
    project: MessageLink | None = None,
) -> AlertMessage:
    """A firing message that says it is a test, worded like the test a source's HogFunctions get."""
    name = f"[TEST] {alert_name}"
    return AlertMessage(
        headline=_HEADLINES[AlertEventKind.FIRING].format(kind=_SOURCE_LABELS[source], name=name),
        symbol=_SYMBOLS[AlertEventKind.FIRING],
        details=(),
        context=(DELIVERY_TEST_NOTE,),
        configuration_id=configuration_id,
        alert_name=name,
        source=source,
        alert_url=alert_url,
        # Its own group, so a receiver that keys incidents by group never folds a test into a real firing.
        labels={DELIVERY_TEST_LABEL: "true"},
        transition=AnnouncedTransition(
            grouping_key=f"delivery-test:{occurred_at.isoformat()}",
            kind=AlertEventKind.FIRING,
            episode_started_at=occurred_at,
            value=None,
            labels={},
            condition={},
            source_config={},
            error_message=None,
            occurred_at=occurred_at,
            configuration_id=configuration_id,
        ),
        project=project,
    )


def state_symbol(kind: AlertEventKind) -> str:
    """The symbol a message about `kind` leads with, so an edited root matches its own messages."""
    return _SYMBOLS[kind]


def alert_url(project_id: int, configuration_id: str) -> str:
    # pinned: the platform alert page route in products/alerts_platform/manifest.tsx.
    return absolute_uri(f"/project/{project_id}/platform-alerts/{configuration_id}")


def _number(value: float) -> str:
    """A count reads as 300 rather than 300.0, and a rate keeps the digits it needs."""
    return f"{value:g}"


def _threshold(condition: dict[str, Any]) -> str | None:
    operator = condition.get("threshold_operator")
    count = condition.get("threshold_count")
    if operator is None or count is None:
        return None
    return f"{operator} {count}"


def _breach_details(transition: AnnouncedTransition) -> tuple[MessageDetail, ...]:
    details: list[MessageDetail] = []
    if transition.value is not None:
        details.append(MessageDetail(label="Value", value=_number(transition.value)))
    threshold = _threshold(transition.condition)
    if threshold is not None:
        details.append(MessageDetail(label="Threshold", value=threshold))
    window_minutes = transition.condition.get("window_minutes")
    if window_minutes:
        details.append(MessageDetail(label="Window", value=pluralize(window_minutes, "minute")))
    return tuple(details)


def _failure_details(transition: AnnouncedTransition, consecutive_failures: int) -> tuple[MessageDetail, ...]:
    details: list[MessageDetail] = []
    if transition.error_message:
        details.append(MessageDetail(label="Error", value=transition.error_message))
    if consecutive_failures:
        details.append(MessageDetail(label="Failed checks", value=str(consecutive_failures)))
    return tuple(details)


def build_message(
    announcement: EvaluationAnnouncement,
    transition: AnnouncedTransition,
    *,
    team_id: int,
    incident_action: IncidentAction | None = None,
    source_alert_url: str | None = None,
    overflowed: int = 0,
    source_incident_key: str | None = None,
    project: MessageLink | None = None,
) -> AlertMessage:
    """The message for one transition.

    The announcement carries what the whole evaluation decided, the transition what one group
    did. One message per transition: what a message says about several groups at once is a copy
    decision nobody has made, and it arrives with fan-in rather than being guessed at here.
    """
    kind = transition.kind
    if kind == AlertEventKind.CHECK and incident_action is not None:
        kind = INCIDENT_KINDS[incident_action]
    headline = _HEADLINES.get(kind)
    if headline is None:
        # `announcement` returns a check row only for a group whose incident moved, so a check
        # here without an incident action means that filter is gone.
        raise ValueError(f"{transition.kind} announces nothing and has no message")

    # Platform rows live on the project's root team, so its id is the project id.
    project_id = team_id
    description = describe(announcement.source, project_id=project_id, transition=transition)
    failure_kinds = (AlertEventKind.ERRORED, AlertEventKind.BROKEN)
    if transition.kind in failure_kinds:
        details = list(_failure_details(transition, announcement.consecutive_failures))
    elif transition.kind in (AlertEventKind.VERDICT_CHANGED, AlertEventKind.NO_DATA):
        # The row records no measurement, so the breach details would state the threshold without a value.
        details = list(description.details)
    else:
        details = list(description.details or _breach_details(transition))
    if overflowed:
        untracked = pluralize(overflowed, "more group")
        if announcement.overflow_is_lower_bound:
            untracked = f"At least {untracked}"
        details.append(
            MessageDetail(
                label=UNTRACKED_GROUPS_LABEL,
                value=f"{untracked} not tracked because this alert is at its group limit",
            )
        )
    labels = {**transition.labels, **announcement.rule.labels}
    annotations = render_annotations(announcement.rule.annotations, labels=labels, value=transition.value)
    return AlertMessage(
        headline=description.headline
        if description.headline and transition.kind not in failure_kinds
        else headline.format(kind=_SOURCE_LABELS[announcement.source], name=announcement.alert_name),
        symbol=_SYMBOLS[kind],
        details=tuple(details),
        configuration_id=announcement.configuration_id,
        alert_name=announcement.alert_name,
        source=announcement.source,
        alert_url=source_alert_url or alert_url(project_id, announcement.configuration_id),
        transition=transition,
        context=description.context,
        data_link=description.data_link,
        image=resolve_image(announcement.source, team_id=team_id, transition=transition),
        slack_elements=description.slack_elements,
        incident_action=incident_action,
        source_incident_key=source_incident_key,
        project=project,
        labels=labels,
        annotations=annotations,
        rule_details=tuple(
            MessageDetail(label=name, value=value)
            for entries in (announcement.rule.labels, annotations)
            for name, value in sorted(entries.items())
        ),
    )
