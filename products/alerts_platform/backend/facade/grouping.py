"""How a grouped check turns per-group observations into the groups an outcome reports.

A source measures each group and builds its machine snapshot. Everything after that is the same for
every source, so it lives here once: run the machine per group, leave out a new group that decided
nothing, put firing groups first, and admit what `max_instances` has room for.
"""

import re
import json
import math
import hashlib
from collections.abc import Callable, Collection, Sequence
from dataclasses import field, replace
from datetime import datetime
from typing import Final
from uuid import UUID

from posthog.dataclasses import frozen

from products.alerts_platform.backend.facade.contracts import (
    AlertEventKind,
    Grouping,
    GroupingMode,
    GroupOutcome,
    InstanceCheckState,
    PlatformAlertCheckInput,
    PlatformAlertOutcome,
)
from products.alerts_platform.backend.facade.enums import OnMissingData
from products.alerts_platform.backend.facade.lifecycle import (
    NOTIFICATION_EVENT_KINDS,
    AlertCheckOutcome,
    AlertPolicy,
    AlertSnapshot,
    AlertState,
    CheckInput,
    NotificationAction,
    Outcome,
    decide_firing_episode,
    evaluate_alert_check,
)

# `PlatformAlert.grouping_key` holds at most this many characters, so a longer key is hashed.
MAX_GROUPING_KEY_LENGTH: Final = 255
_HASHED_PREFIX: Final = "sha256:"


def is_hashed_grouping_key(key: str) -> bool:
    """Whether `bounded_grouping_key` hashed this key, so the value it came from is gone."""
    return key.startswith(_HASHED_PREFIX)


# PostgreSQL text and JSONB reject NUL, and UTF-8 cannot encode a surrogate. Either one aborts the
# transaction that records the whole batch. Stdlib `re`, because re2 cannot see a lone surrogate.
UNSTORABLE: Final = re.compile("[\x00\ud800-\udfff]")


def bounded_grouping_key(key: str) -> str:
    """A key the column can store. Stable across checks, so a group keeps its row.

    A key stays as it is only when it fits, PostgreSQL can store it, and it cannot read as a hash.
    Every other key is hashed. A literal key in the hash namespace is hashed too, because otherwise
    it would share a row with the long key whose digest it spells.
    """
    if len(key) <= MAX_GROUPING_KEY_LENGTH and not is_hashed_grouping_key(key) and not UNSTORABLE.search(key):
        return key
    return f"{_HASHED_PREFIX}{hashlib.sha256(key.encode('utf-8', 'surrogatepass')).hexdigest()}"


# A label value can come from ingested data, such as a service name, so its size is the sender's
# choice. Every group's labels cross Temporal on the outcome, and a cap on the count and on each
# encoded size keeps a check's outcome inside `MAX_BATCH_PAYLOAD_BYTES` at `MAX_INSTANCES_CEILING`.
MAX_GROUP_LABELS: Final = 4
# In bytes of the JSON a payload carries, where a non-ASCII character is escaped to up to 12 bytes.
MAX_LABEL_BYTES: Final = 256
_TRUNCATED: Final = "…"


def _bounded_label(value: str) -> str:
    # A label is display only, so a character the database cannot store shows as a replacement.
    return clipped_to(UNSTORABLE.sub("\ufffd", value), MAX_LABEL_BYTES)


def clipped_to(value: str, max_bytes: int) -> str:
    """`value` cut to at most `max_bytes` of encoded JSON, with a marker where it was cut."""
    if encoded_length(value) <= max_bytes:
        return value
    budget = max_bytes - encoded_length(_TRUNCATED)
    kept: list[str] = []
    for char in value:
        budget -= encoded_length(char)
        if budget < 0:
            break
        kept.append(char)
    return "".join(kept) + _TRUNCATED


def encoded_length(value: str) -> int:
    return len(json.dumps(value)) - 2


def bounded_labels(labels: dict[str, str], *, first: Sequence[str] = ()) -> dict[str, str]:
    """The labels a group may carry: `MAX_GROUP_LABELS` of them, each name and value storable and cut to size.

    The names in `first` are kept before the rest, so a label routing reads survives the cut. The
    grouping key is derived from the full values, so a cut label never merges two groups.
    """
    kept = [name for name in dict.fromkeys(first) if name in labels][:MAX_GROUP_LABELS]
    chosen = set(kept)
    for name in labels:
        if len(kept) == MAX_GROUP_LABELS:
            break
        if name not in chosen:
            kept.append(name)
    return {_bounded_label(name): _bounded_label(labels[name]) for name in kept}


# One delivery activity sends every message it holds, to every destination, inside its timeout. An
# evaluation with more transitions than this is split into parts that each retry on their own.
MAX_TRANSITIONS_PER_DELIVERY: Final = 5


def delivery_parts(outcome: PlatformAlertOutcome, incident_grouping_keys: Collection[str] = ()) -> int:
    """How many delivery activities an outcome's transitions need.

    Counts the rows the delivery reads back: every group that announced, every group whose firing
    opened or closed, and a failure.
    """
    transitions = sum(
        1
        for group in outcome.groups
        if group.kind != AlertEventKind.CHECK or group.grouping_key in incident_grouping_keys
    )
    if outcome.failure is not None and outcome.failure.kind != AlertEventKind.CHECK:
        transitions += 1
    return parts_for(transitions)


def parts_for(transitions: int) -> int:
    """How many delivery activities this many transitions need."""
    return max(1, math.ceil(transitions / MAX_TRANSITIONS_PER_DELIVERY))


@frozen
class GroupObservation:
    """What a source measured for one group. `prior_breached` is newest first, as the machine reads it.

    `prior_missing` is aligned with it: True for an earlier check the source is sure returned nothing
    for the group. A source that cannot tell leaves it empty, and offers no option that reads it.
    """

    grouping_key: str
    current_breached: bool
    prior_breached: tuple[bool, ...] = ()
    value: float | None = None
    labels: dict[str, str] = field(default_factory=dict)
    prior_missing: tuple[bool, ...] = ()
    # The alert treats the group's missing data as its own state, so `current_breached` says nothing.
    no_data: bool = False


@frozen
class GroupVerdict:
    observation: GroupObservation
    snapshot: AlertSnapshot
    outcome: AlertCheckOutcome
    group: GroupOutcome


@frozen
class GroupDecision:
    """The admitted groups, firing first, the resting instances evicted to admit them, and how many
    new groups the cap turned away."""

    verdicts: tuple[GroupVerdict, ...]
    overflowed: int
    evicted: frozenset[str] = frozenset()

    def as_outcome(
        self,
        *,
        configuration_id: UUID,
        evaluation_key: str,
        grouping: Grouping,
        query_duration_ms: int | None,
        results_cut: bool,
    ) -> PlatformAlertOutcome:
        """The outcome of a grouped check that ran. A query that ran reset the failure count.

        `results_cut` says the source dropped results before they were observed. Groups it dropped
        may also have been turned away, so a non-zero overflow is then only a lower bound.
        """
        return PlatformAlertOutcome(
            configuration_id=configuration_id,
            evaluation_key=evaluation_key,
            consecutive_failures=0,
            groups=tuple(verdict.group for verdict in self.verdicts),
            grouping=grouping,
            query_duration_ms=query_duration_ms,
            overflowed=self.overflowed,
            overflow_is_lower_bound=results_cut and self.overflowed > 0,
            evicted=tuple(sorted(self.evicted)),
        )


def muted_value(outcome: Outcome) -> str:
    """The stored form of what a mute held back: empty when nothing was held."""
    muted = getattr(outcome, "muted_notification", NotificationAction.NONE)
    return "" if muted == NotificationAction.NONE else muted.value


def not_breaching(grouping_key: str) -> GroupObservation:
    return GroupObservation(grouping_key=grouping_key, current_breached=False)


_NO_DATA_OPTIONS: Final = frozenset({OnMissingData.NO_DATA, OnMissingData.NOTIFY_NO_DATA})
_JUDGES_EMPTY_UNGROUPED: Final = frozenset({OnMissingData.BREACHING, *_NO_DATA_OPTIONS})


def _missing_keys(check: PlatformAlertCheckInput) -> list[str]:
    """The groups a check judges when it does not return them.

    Under Breaching, an ungrouped alert's one group is judged even with no open instance, because an
    empty result is exactly what a heartbeat alert fires on. Under the no-data options a healthy group
    that stops reporting moves to NO_DATA too, so every group with an instance is judged. A group the
    platform no longer tracks cannot be.
    """
    if check.on_missing_data in _NO_DATA_OPTIONS:
        keys = [instance.grouping_key for instance in check.instances]
    else:
        keys = check.open_keys()
    if (
        check.on_missing_data in _JUDGES_EMPTY_UNGROUPED
        and check.grouping.mode == GroupingMode.SINGLE
        and "" not in keys
    ):
        keys.append("")
    return keys


def _missing_as_breaching(observation: GroupObservation) -> GroupObservation:
    """The observation with every earlier check the group was missing from counted as breaching.

    Applied to returned groups as well as missing ones, so an alert that fires on N of M checks reads
    the same window whether or not the group is back now.
    """
    prior = observation.prior_breached
    missing = observation.prior_missing
    width = max(len(prior), len(missing))
    return replace(
        observation,
        prior_breached=tuple(
            (index < len(prior) and prior[index]) or (index < len(missing) and missing[index]) for index in range(width)
        ),
    )


def _decided_nothing(outcome: AlertCheckOutcome) -> bool:
    return (
        outcome.new_state == AlertState.NOT_FIRING
        and outcome.notification == NotificationAction.NONE
        and outcome.muted_notification == NotificationAction.NONE
    )


def _stayed_in_no_data(snapshot: AlertSnapshot, outcome: AlertCheckOutcome) -> bool:
    # A failed check does not write instance state, so a group that read ERRORED still holds no_data.
    return (
        (snapshot.state == AlertState.NO_DATA or snapshot.failed_without_data)
        and outcome.new_state == AlertState.NO_DATA
        and outcome.notification == NotificationAction.NONE
        and outcome.muted_notification == NotificationAction.NONE
    )


def decide_groups(
    check: PlatformAlertCheckInput,
    observations: Sequence[GroupObservation],
    *,
    snapshot_of: Callable[[InstanceCheckState, tuple[bool, ...]], AlertSnapshot],
    policy: AlertPolicy,
    now: datetime,
    muted: bool = False,
    absent: Callable[[str], GroupObservation | None] = not_breaching,
) -> GroupDecision:
    """Each observed group run through the machine against its own instance.

    A new group that decided nothing is left out, so a quiet group costs no row. A missing group that
    stays in NO_DATA is left out too, so it is not seen again, its `last_seen_at` ages, and a dead
    group gives up its slot to eviction and the reaper. An open group the
    check did not return is judged through `absent`, as not breaching unless a source says what it
    measured, so a group that vanished resolves. `absent` returns None for a group the source cannot
    judge from its absence yet, which holds it whatever the alert's `on_missing_data` says. Only an
    observation `absent` returned goes through `on_missing_data`.
    """
    existing = {instance.grouping_key for instance in check.instances}
    # One observation per key. Two results can share a label, and a breaching one must not be lost.
    by_key: dict[str, GroupObservation] = {}
    for observation in observations:
        kept = by_key.get(observation.grouping_key)
        if kept is None or (observation.current_breached and not kept.current_breached):
            by_key[observation.grouping_key] = observation
    judged_missing: set[str] = set()
    for key in _missing_keys(check):
        if key in by_key or (missing := absent(key)) is None:
            continue
        if check.on_missing_data == OnMissingData.KEEP_LAST_STATE:
            continue
        if check.on_missing_data == OnMissingData.BREACHING:
            missing = replace(missing, current_breached=True)
        elif check.on_missing_data in _NO_DATA_OPTIONS:
            missing = replace(missing, no_data=True)
        by_key[key] = missing
        judged_missing.add(key)
    if check.on_missing_data == OnMissingData.BREACHING:
        by_key = {key: _missing_as_breaching(observation) for key, observation in by_key.items()}
    judged: list[tuple[GroupObservation, AlertSnapshot, AlertCheckOutcome]] = []
    for observation in by_key.values():
        snapshot = snapshot_of(check.instance(observation.grouping_key), observation.prior_breached)
        outcome = evaluate_alert_check(
            snapshot,
            CheckInput(
                threshold_breached=observation.current_breached,
                muted=muted,
                no_data=observation.no_data,
                notify_no_data=check.on_missing_data == OnMissingData.NOTIFY_NO_DATA,
            ),
            now,
            policy=policy,
        )
        if observation.grouping_key not in existing and _decided_nothing(outcome):
            continue
        if observation.grouping_key in judged_missing and _stayed_in_no_data(snapshot, outcome):
            continue
        judged.append((observation, snapshot, outcome))

    # Firing groups first, so a cap keeps the groups that announce something.
    judged.sort(key=lambda item: item[2].new_state == AlertState.NOT_FIRING)
    # Routing sees only the labels a group keeps, so route labels go first, then the grouping keys.
    kept_first = (*sorted(check.routed_label_names), *check.grouping.keys)
    admission = check.admit([observation.grouping_key for observation, _, _ in judged], now=now)
    verdicts = tuple(
        GroupVerdict(
            observation=observation,
            snapshot=snapshot,
            outcome=outcome,
            group=GroupOutcome(
                grouping_key=observation.grouping_key,
                kind=NOTIFICATION_EVENT_KINDS[outcome.notification],
                new_state=outcome.new_state.value,
                notified=outcome.update_last_notified_at,
                firing_episode=decide_firing_episode(snapshot, outcome, now, policy=policy),
                value=observation.value,
                labels=bounded_labels(observation.labels, first=kept_first),
                muted_notification=muted_value(outcome),
            ),
        )
        for observation, snapshot, outcome in judged
        if observation.grouping_key in admission.admitted
    )
    return GroupDecision(verdicts=verdicts, overflowed=admission.overflowed, evicted=admission.evicted)
