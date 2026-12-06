"""Shared alert lifecycle state machine.

Products (logs, billing, ...) each evaluate their own domain data, but the alert
lifecycle — firing, resolving, erroring, breaking, snoozing, cooldown suppression —
is the same machine everywhere. This module is that machine, following the
Prometheus/Alertmanager split: evaluation stays domain-specific in each product,
lifecycle decisions live here, and the contract between them is `CheckInput` in and
`AlertCheckOutcome` out.

Product semantics differ in deliberate, documented ways (e.g. logs never re-notifies
while an alert stays firing; billing re-notifies once per cooldown window). Those
differences are expressed as an `AlertPolicy` so each product is a configuration of
the same decision table rather than a fork of it.

This module is pure Python. It has no Django or product-model imports. Products own persistence:
they build a snapshot from their model, call the machine, and apply the outcome through
their product-local `apply_outcome` (the single legal mutator, enforced by semgrep —
see `.semgrep/rules/security/alert-state-must-go-through-state-machine.yaml`).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import Enum, StrEnum
from typing import Protocol

from products.alerts_platform.backend.facade.contracts import AlertEventKind, FiringEpisode, IncidentAction

MAX_CONSECUTIVE_FAILURES = 5


class AlertState(StrEnum):
    NOT_FIRING = "not_firing"
    FIRING = "firing"
    # Input-only: accepted from adopters whose models persist it, never produced here.
    PENDING_RESOLVE = "pending_resolve"
    NO_DATA = "no_data"
    ERRORED = "errored"
    SNOOZED = "snoozed"
    BROKEN = "broken"


class NotificationAction(Enum):
    NONE = "none"
    FIRE = "fire"
    RESOLVE = "resolve"
    ERROR = "error"
    BROKEN = "broken"
    NO_DATA = "no_data"


# What a source reports as a check's kind. A check that announced nothing is a CHECK even when it
# moved the alert; the row's two states carry the move. `AlertEventKind`'s other four values are
# the `EventKind` strings the logs destination config is keyed on.
NOTIFICATION_EVENT_KINDS: dict[NotificationAction, AlertEventKind] = {
    NotificationAction.NONE: AlertEventKind.CHECK,
    NotificationAction.FIRE: AlertEventKind.FIRING,
    NotificationAction.RESOLVE: AlertEventKind.RESOLVED,
    NotificationAction.ERROR: AlertEventKind.ERRORED,
    NotificationAction.BROKEN: AlertEventKind.BROKEN,
    NotificationAction.NO_DATA: AlertEventKind.NO_DATA,
}


class InvalidTransition(Exception):
    """Raised by control-plane transitions when the pre-condition isn't met."""


@dataclass(frozen=True)
class AlertPolicy:
    """Per-product lifecycle semantics. Defaults are the logs alerting behavior.

    Every flag encodes a real, observed divergence between products — do not add a
    flag speculatively, and do not change a default without checking every adopter.
    """

    # None keeps failures from escalating to BROKEN for products without that state.
    max_consecutive_failures: int | None = MAX_CONSECUTIVE_FAILURES
    # True (logs): BROKEN is terminal until an explicit user reset. False (billing):
    # a successful check on a BROKEN alert re-evaluates it from scratch — manual
    # check-now is billing's only un-break path.
    broken_is_terminal: bool = True
    # Whether transient errors (e.g. query timeouts) count toward BROKEN.
    transient_errors_count_toward_broken: bool = False
    # False: notify ERROR only on the first transition into ERRORED. True: every failure.
    notify_error_on_every_failure: bool = False
    # False: cooldown only suppresses the re-FIRE of an already-FIRING alert;
    # the first FIRE after a resolve is never suppressed.
    cooldown_gates_initial_fire: bool = True
    cooldown_gates_resolve: bool = True
    # True: an alert that stays breached re-notifies once per cooldown window.
    renotify_while_firing: bool = False
    # False for products that record recovery without sending a resolve notification.
    notify_resolve: bool = True
    # Some adopters expose evaluation failures as a visible ERRORED state.
    errors_set_errored_state: bool = False
    # True (billing): snooze only mutes while breached — a clear check resolves and
    # un-snoozes; a breached check parks the alert in SNOOZED without notifying.
    # False (logs): a snoozed alert stays snoozed untouched until snooze_until passes.
    clear_check_ends_snooze: bool = False
    # True: reaching BROKEN also disables the alert (outcome.disable is set).
    disable_when_broken: bool = False
    # True: a mute holds the announcement and the check still runs, so `enabled=False` and
    # BROKEN become the only states that stop one.
    mute_gates_notification_only: bool = False


LOGS_ALERT_POLICY = AlertPolicy()

# What a source on the platform runs when nothing about its alerts needs a lifecycle of its own.
# It differs from `LOGS_ALERT_POLICY` because production logs keeps its own mute semantics until it
# migrates.
PLATFORM_DEFAULT_ALERT_POLICY = replace(LOGS_ALERT_POLICY, mute_gates_notification_only=True)

PLATFORM_LOGS_ALERT_POLICY = PLATFORM_DEFAULT_ALERT_POLICY

# A warehouse sync alert watches a status that stays failed until a sync succeeds. So it announces
# a failure once, keeps quiet while the status stays failed, and resolves when a sync recovers.
# A mute holds only the message, so the state keeps tracking the status during quiet hours.
PLATFORM_WAREHOUSE_ALERT_POLICY = replace(
    LOGS_ALERT_POLICY,
    renotify_while_firing=False,
    notify_resolve=True,
    mute_gates_notification_only=True,
)

BILLING_ALERT_POLICY = AlertPolicy(
    broken_is_terminal=False,
    transient_errors_count_toward_broken=True,
    notify_error_on_every_failure=True,
    cooldown_gates_initial_fire=False,
    cooldown_gates_resolve=False,
    renotify_while_firing=True,
    clear_check_ends_snooze=True,
    disable_when_broken=True,
)


@dataclass(frozen=True)
class CheckInput:
    """Normalized result of one domain evaluation — all the machine needs to know."""

    threshold_breached: bool
    # Evaluation couldn't reach a verdict (e.g. source data not settled yet): state
    # and failure counter are left unchanged and no notification is emitted.
    is_inconclusive: bool = False
    error_message: str | None = None
    is_transient_error: bool = False
    # A mute the machine cannot see for itself, such as a schedule restriction the source
    # resolves against the team's timezone. Read only under `mute_gates_notification_only`, so a
    # source that sets it against another policy is silently unmuted.
    muted: bool = False
    no_data: bool = False
    notify_no_data: bool = False


@dataclass(frozen=True)
class AlertSnapshot:
    """The fields the machine reads to decide a transition."""

    state: AlertState
    cooldown: timedelta
    last_notified_at: datetime | None
    snooze_until: datetime | None
    consecutive_failures: int
    # N-of-M sliding window (CloudWatch-style). 1-of-1 means "fire on any breach".
    evaluation_periods: int = 1
    datapoints_to_alarm: int = 1
    # Breach flags of the most recent prior checks, newest first (excludes the current one).
    recent_events_breached: tuple[bool, ...] = ()
    firing_started_at: datetime | None = None
    # An ERRORED state hides whether the alert was firing, and a firing may have no recorded start.
    failed_while_firing: bool = False
    # An ERRORED state also hides that the group had no data, which a move back into NO_DATA must
    # not announce a second time.
    failed_without_data: bool = False


class StatefulSnapshot(Protocol):
    """What control-plane transitions need — satisfied by any product snapshot type."""

    @property
    def state(self) -> AlertState: ...

    @property
    def consecutive_failures(self) -> int: ...


@dataclass(frozen=True)
class AlertCheckOutcome:
    new_state: AlertState
    notification: NotificationAction
    consecutive_failures: int
    update_last_notified_at: bool
    error_message: str | None
    # Set when policy.disable_when_broken kicks in — the adapter must persist enabled=False.
    disable: bool = False
    # What a mute held back, so a muted fire is distinguishable from a check that said nothing.
    muted_notification: NotificationAction = NotificationAction.NONE


@dataclass(frozen=True)
class ControlPlaneOutcome:
    """Outcome of a user-initiated or serializer-driven transition.

    Shares `new_state` + `consecutive_failures` with `AlertCheckOutcome` so both
    can flow through a product's `apply_outcome` uniformly.
    """

    new_state: AlertState
    consecutive_failures: int


Outcome = AlertCheckOutcome | ControlPlaneOutcome

# States that mean the alert is inside a firing. PENDING_RESOLVE is one: the condition has
# cleared but the resolution is not announced yet, so the firing has not ended.
FIRING_STATES = (AlertState.FIRING, AlertState.PENDING_RESOLVE)


def _stay(snapshot: AlertSnapshot) -> AlertCheckOutcome:
    return AlertCheckOutcome(
        new_state=snapshot.state,
        notification=NotificationAction.NONE,
        consecutive_failures=snapshot.consecutive_failures,
        update_last_notified_at=False,
        error_message=None,
    )


# A mute is about the alert's condition, not its health.
_MUTABLE_NOTIFICATIONS = frozenset({NotificationAction.FIRE, NotificationAction.RESOLVE, NotificationAction.NO_DATA})


def _muted(outcome: AlertCheckOutcome) -> AlertCheckOutcome:
    """Holds an announcement without changing what the check decided.

    `update_last_notified_at` is held with it, so the cooldown keeps measuring real
    notifications and an unmuted alert is not gated by a send that never happened.
    """
    if outcome.notification not in _MUTABLE_NOTIFICATIONS:
        return outcome
    return replace(
        outcome,
        notification=NotificationAction.NONE,
        update_last_notified_at=False,
        muted_notification=outcome.notification,
    )


def _firing_is_unannounced(snapshot: AlertSnapshot) -> bool:
    """Whether the firing the alert is in was never announced, so one is still owed.

    Derived rather than stored, because the two timestamps already say it: a firing that was
    announced has a notification at or after its start. A mute, a cooldown or any other gate
    leaves `last_notified_at` behind the start, which is exactly the set of fires still owed.

    A firing that began before the platform recorded starts has no start to compare, and reads as
    announced. Reading it the other way re-fires it on every later check, forever.
    """
    if snapshot.firing_started_at is None:
        return False
    return snapshot.last_notified_at is None or snapshot.last_notified_at < snapshot.firing_started_at


def decide_firing_episode(
    snapshot: AlertSnapshot, outcome: Outcome, now: datetime, *, policy: AlertPolicy
) -> FiringEpisode | None:
    """The firing this check concerns, or None when no firing is involved at all.

    A check that leaves the state where it found it keeps the same firing, so an alert rides
    through a failed or inconclusive check without starting a second one.

    The rule lives here rather than in a product's persistence layer, because only a policy says
    whether two states belong to one firing. Under `clear_check_ends_snooze` a breached alert
    parks in SNOOZED with the firing still running underneath the mute, so a caller reading the
    two state strings cannot tell that state from a resolve.
    """
    was_firing = _inside_firing(
        snapshot.state,
        policy,
        firing_started_at=snapshot.firing_started_at,
        failed_while_firing=snapshot.failed_while_firing,
    )
    is_firing = _firing_after(was_firing, outcome.new_state, policy)
    if is_firing:
        # A firing that began before the platform recorded starts keeps an unknown one rather
        # than taking `now`, because a start later than `last_notified_at` would read as never
        # announced.
        started_at = snapshot.firing_started_at if was_firing else now
        return FiringEpisode(started_at=started_at, ended=False)
    if not was_firing:
        return None
    return FiringEpisode(started_at=snapshot.firing_started_at, ended=True)


def _inside_firing(
    state: AlertState,
    policy: AlertPolicy,
    *,
    firing_started_at: datetime | None = None,
    failed_while_firing: bool = False,
) -> bool:
    if state == AlertState.NO_DATA:
        return firing_started_at is not None
    if state == AlertState.ERRORED:
        # Errors never move firing state, so an alert that errored while firing is still inside
        # that firing, and the check that recovers it must end the firing or continue it.
        return failed_while_firing
    return state in FIRING_STATES or (policy.clear_check_ends_snooze and state == AlertState.SNOOZED)


def _firing_after(was_firing: bool, new_state: AlertState, policy: AlertPolicy) -> bool:
    if new_state in (AlertState.NO_DATA, AlertState.ERRORED):
        return was_firing
    # A move into SNOOZED parks a firing only under clear_check_ends_snooze, and never starts one.
    return _inside_firing(new_state, policy) and (new_state != AlertState.SNOOZED or was_firing)


def decide_incident_action(
    previous_state: AlertState,
    new_state: AlertState,
    *,
    policy: AlertPolicy,
    firing_started_at: datetime | None = None,
    failed_while_firing: bool = False,
) -> IncidentAction | None:
    """Whether a transition opens or closes the incident a paging destination holds for the alert.

    Read from the states and never from the notification. Cooldown and mute hold back the
    announcement while the state still moves, and an incident manager needs one resolve for every
    trigger it received, so a held resolve must still close the incident. The firing rule is
    `decide_firing_episode`'s, so a policy that parks a firing alert in SNOOZED keeps its incident
    open there. The group's `firing_started_at` before the transition tells a NO_DATA group that was
    firing from one that was not, and `failed_while_firing` does the same for an ERRORED group.
    """
    was_firing = _inside_firing(
        previous_state, policy, firing_started_at=firing_started_at, failed_while_firing=failed_while_firing
    )
    is_firing = _firing_after(was_firing, new_state, policy)
    if is_firing and not was_firing:
        return IncidentAction.TRIGGER
    if was_firing and not is_firing:
        return IncidentAction.RESOLVE
    return None


def evaluate_alert_check(
    snapshot: AlertSnapshot,
    check: CheckInput,
    now: datetime,
    *,
    policy: AlertPolicy,
) -> AlertCheckOutcome:
    """Decide the transition for one scheduled/manual check.

    N-of-M sliding-window trigger for firing, immediate resolution on the first OK
    window, cooldown suppression per policy, and error escalation to BROKEN.

    Under default (logs-style) snooze semantics, a future `snooze_until` only
    suppresses evaluation when state is also SNOOZED — adopters must set both
    together on snooze (as logs' apply_snooze path does); a stray future
    `snooze_until` on a non-SNOOZED alert is not honored here.

    Under `mute_gates_notification_only` a future `snooze_until` needs no companion state,
    because it no longer decides whether the check runs. The check runs either way and the
    announcement is held.
    """
    if snapshot.state == AlertState.BROKEN and policy.broken_is_terminal:
        # Terminal until a user reset — schedulers already exclude BROKEN alerts,
        # this is belt-and-braces against a race.
        return _stay(snapshot)

    snoozing = snapshot.snooze_until is not None and snapshot.snooze_until > now

    if policy.mute_gates_notification_only:
        muted = snoozing or check.muted
    else:
        muted = False
        if snapshot.state == AlertState.SNOOZED and snoozing and not policy.clear_check_ends_snooze:
            return _stay(snapshot)

    if check.error_message is not None:
        # Not muted: a failure announces ERROR or BROKEN, which describe the alert's health rather
        # than its condition, and BROKEN stops further checks so a held announcement would never
        # be released.
        return evaluate_alert_failure(
            snapshot,
            error_message=check.error_message,
            is_transient_error=check.is_transient_error,
            policy=policy,
        )

    if check.is_inconclusive:
        return AlertCheckOutcome(
            new_state=snapshot.state,
            notification=NotificationAction.NONE,
            consecutive_failures=snapshot.consecutive_failures,
            update_last_notified_at=False,
            error_message=None,
        )

    if check.no_data:
        return _no_data(snapshot, check, muted=muted)

    if snoozing and check.threshold_breached and policy.clear_check_ends_snooze:
        # Breach while muted: park in SNOOZED without notifying, whatever the prior state.
        return AlertCheckOutcome(
            new_state=AlertState.SNOOZED,
            notification=NotificationAction.NONE,
            consecutive_failures=0,
            update_last_notified_at=False,
            error_message=None,
        )

    if snapshot.state == AlertState.SNOOZED:
        # clear_check_ends_snooze: a snoozed alert was breached when parked, so a clear
        # check resolves it (FIRING-like). Otherwise the snooze simply expired and the
        # alert re-evaluates from scratch.
        effective_state = AlertState.FIRING if policy.clear_check_ends_snooze else AlertState.NOT_FIRING
    elif snapshot.state in (AlertState.ERRORED, AlertState.BROKEN):
        # BROKEN is only reachable here when the policy allows checks to un-break.
        effective_state = AlertState.NOT_FIRING
    elif snapshot.state == AlertState.NO_DATA:
        # Data is back, so the group continues from where it was when the data stopped: a firing
        # resolves or carries on as the same firing, and a quiet group fires as a new one. A firing
        # a mute kept unannounced re-enters as not firing, so it announces itself, as below.
        resumes_firing = snapshot.firing_started_at is not None and not (
            policy.mute_gates_notification_only and not muted and _firing_is_unannounced(snapshot)
        )
        effective_state = AlertState.FIRING if resumes_firing else AlertState.NOT_FIRING
    elif policy.mute_gates_notification_only and not muted and _firing_is_unannounced(snapshot):
        # Re-evaluating from scratch is what makes a condition that survived the mute announce
        # itself, and is what the SNOOZED arm does for an expired snooze. Last in the chain, so a
        # state that names its own re-entry keeps it: under `clear_check_ends_snooze` a parked
        # breach reads as unannounced and still has to re-enter as FIRING to resolve.
        effective_state = AlertState.NOT_FIRING
    else:
        effective_state = snapshot.state

    window = [check.threshold_breached, *snapshot.recent_events_breached][: snapshot.evaluation_periods]
    breach_count = sum(1 for b in window if b)
    breached = breach_count >= snapshot.datapoints_to_alarm

    notification = NotificationAction.NONE

    if effective_state == AlertState.NOT_FIRING:
        if breached:
            new_state = AlertState.FIRING
            notification = NotificationAction.FIRE
        else:
            new_state = AlertState.NOT_FIRING

    elif effective_state in FIRING_STATES:
        if breached:
            new_state = AlertState.FIRING
            if policy.renotify_while_firing:
                notification = NotificationAction.FIRE
        else:
            new_state = AlertState.NOT_FIRING
            if policy.notify_resolve:
                notification = NotificationAction.RESOLVE

    else:
        new_state = AlertState.NOT_FIRING

    update_last_notified_at = False
    if notification != NotificationAction.NONE:
        if notification == NotificationAction.FIRE:
            # Raw state, not effective_state: a snooze-expiry refire counts as an
            # initial fire, so it's only gated when the policy gates initial fires.
            gated = policy.cooldown_gates_initial_fire or snapshot.state == AlertState.FIRING
        else:
            gated = policy.cooldown_gates_resolve
        if gated and _is_within_cooldown(snapshot.last_notified_at, snapshot.cooldown, now):
            notification = NotificationAction.NONE
        else:
            update_last_notified_at = True

    outcome = AlertCheckOutcome(
        new_state=new_state,
        notification=notification,
        consecutive_failures=0,
        update_last_notified_at=update_last_notified_at,
        error_message=None,
    )
    return _muted(outcome) if muted else outcome


def _no_data(snapshot: AlertSnapshot, check: CheckInput, *, muted: bool) -> AlertCheckOutcome:
    """A group whose data the source is sure is missing moves to NO_DATA, and announces it once.

    Neither cooldown nor `last_notified_at` is touched, because both measure announcements about the
    condition, and whether a firing was announced is read from `last_notified_at`. Nothing records
    whether a move into NO_DATA was announced, so a mute holds the move itself, and the first check
    after the mute ends moves the group and announces it.

    A firing without a recorded start stays where it is. NO_DATA marks an open firing only by its
    start, and the incident of such a firing is the source's, which a resolve finds only while the
    start stays unknown.
    """
    if snapshot.firing_started_at is None and (snapshot.state in FIRING_STATES or snapshot.failed_while_firing):
        held = snapshot.state if snapshot.state in FIRING_STATES else AlertState.FIRING
        return replace(_stay(snapshot), new_state=held, consecutive_failures=0)
    entering = snapshot.state != AlertState.NO_DATA and not snapshot.failed_without_data
    if entering and check.notify_no_data and muted:
        return replace(_stay(snapshot), consecutive_failures=0, muted_notification=NotificationAction.NO_DATA)
    outcome = AlertCheckOutcome(
        new_state=AlertState.NO_DATA,
        notification=NotificationAction.NO_DATA if entering and check.notify_no_data else NotificationAction.NONE,
        consecutive_failures=0,
        update_last_notified_at=False,
        error_message=None,
    )
    return _muted(outcome) if muted else outcome


def evaluate_alert_failure(
    snapshot: AlertSnapshot,
    *,
    error_message: str,
    is_transient_error: bool = False,
    policy: AlertPolicy,
) -> AlertCheckOutcome:
    """Decide the transition for a failed evaluation (query error, upstream outage, ...).

    Callable directly by products whose evaluators raise instead of returning an
    error CheckInput; `evaluate_alert_check` routes here for the rest.

    Errors never move firing state — only threshold checks do (CloudWatch's
    INSUFFICIENT_DATA doesn't clear ALARM). A FIRING alert rides through a failed
    check so recovery continues the episode instead of re-firing it. The failure
    counter carries the escalation-to-BROKEN signal; the persisted state is kept.
    """
    if is_transient_error and not policy.transient_errors_count_toward_broken:
        # Transient errors (cluster blips, `unknown`) hit whole cohorts at once, so
        # notifying broadcasts noise to every destination. Skip the cycle entirely —
        # keep state and counter untouched; the next check retries naturally.
        return AlertCheckOutcome(
            new_state=snapshot.state,
            notification=NotificationAction.NONE,
            consecutive_failures=snapshot.consecutive_failures,
            update_last_notified_at=False,
            error_message=error_message,
        )

    consecutive_failures = snapshot.consecutive_failures + 1

    if policy.max_consecutive_failures is not None and consecutive_failures >= policy.max_consecutive_failures:
        return AlertCheckOutcome(
            new_state=AlertState.BROKEN,
            notification=NotificationAction.BROKEN,
            consecutive_failures=consecutive_failures,
            update_last_notified_at=False,
            error_message=error_message,
            disable=policy.disable_when_broken,
        )

    # Notify once per error streak (0 -> 1), not on every failed check. Using the
    # counter (not the state) means a SNOOZED auto-expiry can't re-trigger it.
    if policy.notify_error_on_every_failure or snapshot.consecutive_failures == 0:
        notification = NotificationAction.ERROR
    else:
        notification = NotificationAction.NONE

    new_state = AlertState.ERRORED if policy.errors_set_errored_state else snapshot.state
    return AlertCheckOutcome(
        new_state=new_state,
        notification=notification,
        consecutive_failures=consecutive_failures,
        update_last_notified_at=False,
        error_message=error_message,
    )


def apply_user_reset(snapshot: StatefulSnapshot) -> ControlPlaneOutcome:
    if snapshot.state != AlertState.BROKEN:
        raise InvalidTransition(f"Only broken alerts can be reset. Current state is {snapshot.state.value}.")
    return ControlPlaneOutcome(new_state=AlertState.NOT_FIRING, consecutive_failures=0)


def apply_broken_config(snapshot: StatefulSnapshot) -> ControlPlaneOutcome:
    """A configuration that cannot be evaluated at all, whatever the data says.

    The failure counter survives, because it records checks that ran and failed. A user who
    fixes the configuration resets it through `apply_user_reset`.
    """
    return ControlPlaneOutcome(
        new_state=AlertState.BROKEN,
        consecutive_failures=snapshot.consecutive_failures,
    )


def apply_disable(snapshot: StatefulSnapshot) -> ControlPlaneOutcome:
    # Preserve consecutive_failures so re-enable without reset doesn't silently
    # wipe forensic state.
    return ControlPlaneOutcome(
        new_state=AlertState.NOT_FIRING,
        consecutive_failures=snapshot.consecutive_failures,
    )


def apply_enable(snapshot: StatefulSnapshot) -> ControlPlaneOutcome:
    return ControlPlaneOutcome(new_state=AlertState.NOT_FIRING, consecutive_failures=0)


def apply_snooze(snapshot: StatefulSnapshot) -> ControlPlaneOutcome:
    return ControlPlaneOutcome(
        new_state=AlertState.SNOOZED,
        consecutive_failures=snapshot.consecutive_failures,
    )


def apply_unsnooze(snapshot: StatefulSnapshot) -> ControlPlaneOutcome:
    return ControlPlaneOutcome(new_state=AlertState.NOT_FIRING, consecutive_failures=0)


def apply_threshold_change(snapshot: StatefulSnapshot, *, preserve_snoozed_state: bool = True) -> ControlPlaneOutcome:
    if preserve_snoozed_state and snapshot.state == AlertState.SNOOZED:
        return ControlPlaneOutcome(
            new_state=AlertState.SNOOZED,
            consecutive_failures=snapshot.consecutive_failures,
        )
    return ControlPlaneOutcome(new_state=AlertState.NOT_FIRING, consecutive_failures=0)


def _is_within_cooldown(
    last_notified_at: datetime | None,
    cooldown: timedelta,
    now: datetime,
) -> bool:
    if cooldown <= timedelta(0) or last_notified_at is None:
        return False
    return now < last_notified_at + cooldown
