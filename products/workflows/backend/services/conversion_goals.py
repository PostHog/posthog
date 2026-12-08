import json
import hashlib
from collections.abc import Iterable
from datetime import datetime
from typing import Any, Optional
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from posthog.hogql.compiler.bytecode_signing import current_signing_keys, verify_bytecode

from products.workflows.backend.facade.contracts import (
    ConversionGoalBackfill,
    ConversionGoalSigner,
    ConversionGoalSigning,
    UnsignedConversionGoal,
)
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.hog_flow_conversion_goal import HogFlowConversionGoal
from products.workflows.backend.models.hog_flow_revision import HogFlowRevision


def pin_conversion_goal(conversion: Any) -> Optional[dict]:
    """Builds the goal a run saves when it starts under this conversion: the same shape Node's `pinConversionGoal`
    (nodejs/src/cdp/services/hogflows/conversion-watcher.ts) writes to `conversion_watchers.goal`."""
    if not isinstance(conversion, dict):
        return None
    filters = conversion.get("filters")
    bytecode = conversion.get("bytecode")
    properties = bytecode if isinstance(filters, list) and filters and isinstance(bytecode, list) else None
    events = []
    events_sigs: list[Any] = []
    for event_config in conversion.get("events") or []:
        event_filters = event_config.get("filters") if isinstance(event_config, dict) else None
        if not isinstance(event_filters, dict):
            continue
        # An entry that targets neither events nor actions compiles to always-true bytecode, so runs drop it too.
        if not (event_filters.get("events") or event_filters.get("actions")):
            continue
        event_bytecode = event_filters.get("bytecode")
        if isinstance(event_bytecode, list) and event_bytecode:
            events.append(event_bytecode)
            events_sigs.append(event_filters.get("bytecode_sig"))
    goal: dict[str, Any] = {}
    # The signatures travel with the bytecode, so the matcher can check what it runs.
    if properties:
        goal["properties"] = properties
        if conversion.get("bytecode_sig"):
            goal["properties_sig"] = conversion["bytecode_sig"]
    if events:
        goal["events"] = events
        if any(events_sigs):
            goal["events_sigs"] = events_sigs
    return goal or None


# Signatures are not part of what a goal matches, so a goal pinned before signing has the same hash.
GOAL_SIGNATURE_KEYS = ("properties_sig", "events_sigs")


def goal_event_names(conversion: Any) -> Optional[list[str]]:
    """The event names a pinned goal of this conversion can match, or None when it can match any. Mirrors
    `rejectsEventName` in nodejs/src/cdp/utils/hog-function-filtering.ts."""
    if not isinstance(conversion, dict) or pin_conversion_goal(conversion) is None:
        return None
    if isinstance(conversion.get("filters"), list) and conversion["filters"]:
        return None
    names: set[str] = set()
    for event_config in conversion.get("events") or []:
        event_filters = event_config.get("filters") if isinstance(event_config, dict) else None
        if not isinstance(event_filters, dict) or not (event_filters.get("events") or event_filters.get("actions")):
            continue
        # A run drops entries without bytecode when it saves its goal, so they cannot match any event.
        bytecode = event_filters.get("bytecode")
        if not isinstance(bytecode, list) or not bytecode:
            continue
        if event_filters.get("actions") or not isinstance(event_filters.get("events"), list):
            return None
        for event_filter in event_filters["events"]:
            if not isinstance(event_filter, dict) or event_filter.get("type") != "events":
                return None
            if event_filter.get("id") is None:
                return None
            names.add(str(event_filter["id"]))
    return sorted(names)


def goal_hash(goal: dict) -> str:
    matched = {key: value for key, value in goal.items() if key not in GOAL_SIGNATURE_KEYS}
    return hashlib.sha256(json.dumps(matched, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def record_conversion_goals(
    team_id: int, hog_flow_id: UUID, conversions: Iterable[Any], *, live_at: Optional[datetime] = None
) -> int:
    """Store the goals of these conversions for the workflow as live now, moving the time forward on goals it
    already has. With an explicit `live_at`, only goals it lacks are stored, so an older time never replaces a
    newer one. Returns how many goals it tried to store."""
    goals: dict[str, tuple[dict, Optional[list[str]]]] = {}
    for conversion in conversions:
        goal = pin_conversion_goal(conversion)
        if goal is not None:
            goals[goal_hash(goal)] = (goal, goal_event_names(conversion))
    if not goals:
        return 0
    rows = [
        HogFlowConversionGoal(
            team_id=team_id,
            hog_flow_id=hog_flow_id,
            goal_hash=key,
            goal=goal,
            event_names=event_names,
            last_live_at=live_at or timezone.now(),
        )
        for key, (goal, event_names) in goals.items()
    ]
    if live_at is None:
        keys = current_signing_keys()
        signed_rows = [row for row in rows if goal_is_signed(team_id, row.goal, keys)]
        unsigned_rows = [row for row in rows if not goal_is_signed(team_id, row.goal, keys)]
        # A goal stored before signing gains its signatures when the workflow is saved again. A goal that does not
        # fully verify shares its hash with the signed one, so it only moves the time and never strips signatures.
        for batch, update_fields in ((signed_rows, ["last_live_at", "goal"]), (unsigned_rows, ["last_live_at"])):
            if batch:
                HogFlowConversionGoal.objects.unscoped().bulk_create(
                    batch,
                    update_conflicts=True,
                    unique_fields=["hog_flow", "goal_hash"],
                    update_fields=update_fields,
                )
    else:
        HogFlowConversionGoal.objects.unscoped().bulk_create(rows, ignore_conflicts=True)
    return len(goals)


def backfill_conversion_goals(*, team_id: Optional[int], batch_size: int, live_run: bool) -> ConversionGoalBackfill:
    """Record the goals of every workflow's live conversion and of its revisions, for runs that started before
    saves recorded goals. Running it again changes nothing. Without `live_run` it only counts."""
    flows = HogFlow.objects.filter(conversion__isnull=False)
    # Only the conversion key, so Postgres sends the goal rather than each whole snapshot.
    revisions = HogFlowRevision.objects.unscoped().filter(content__conversion__isnull=False)
    if team_id is not None:
        flows = flows.filter(team_id=team_id)
        revisions = revisions.filter(team_id=team_id)

    # A goal stopped being live no later than its workflow's last change, unless it is the current goal of an
    # active workflow.
    now = timezone.now()
    read = {"workflows": 0, "revisions": 0}
    goals = 0
    for source, queryset, flow_field, conversion_field, updated_field, status_field in (
        ("workflows", flows, "pk", "conversion", "updated_at", "status"),
        ("revisions", revisions, "hog_flow_id", "content__conversion", "hog_flow__updated_at", None),
    ):
        last_pk = None
        while True:
            page = queryset.order_by("pk")
            if last_pk is not None:
                page = page.filter(pk__gt=last_pk)
            fields = ["pk", "team_id", flow_field, conversion_field, updated_field]
            batch = list(page.values_list(*fields, status_field or updated_field)[:batch_size])
            if not batch:
                break
            last_pk = batch[-1][0]
            for _, row_team_id, hog_flow_id, conversion, updated_at, status in batch:
                read[source] += 1
                live_at = now if status_field and status == HogFlow.State.ACTIVE else updated_at
                if live_run:
                    with transaction.atomic():
                        # Lock the workflow first, as a save does, so the two cannot deadlock on each other.
                        if not HogFlow.objects.select_for_update().filter(pk=hog_flow_id, team_id=row_team_id).exists():
                            continue
                        goals += record_conversion_goals(row_team_id, hog_flow_id, [conversion], live_at=live_at)
                elif pin_conversion_goal(conversion) is not None:
                    goals += 1
    return ConversionGoalBackfill(workflows_read=read["workflows"], revisions_read=read["revisions"], goals_found=goals)


def goal_is_signed(team_id: int, goal: Any, keys: list[str] | None = None) -> bool:
    if not isinstance(goal, dict):
        return False
    pairs = []
    if goal.get("properties"):
        pairs.append((goal["properties"], goal.get("properties_sig")))
    signatures = goal.get("events_sigs") or []
    for index, bytecode in enumerate(goal.get("events") or []):
        pairs.append((bytecode, signatures[index] if index < len(signatures) else None))
    return all(verify_bytecode(team_id, bytecode, signature, keys) for bytecode, signature in pairs)


def sign_stored_conversion_goals(
    *, team_id: int | None, hog_flow_id: str | None, signed_goals: ConversionGoalSigner, dry_run: bool
) -> ConversionGoalSigning:
    """Sign the stored goals that runs pinned, of every revision and status. Re-saving a workflow signs only
    the goals of its current and previous conversion. A goal is signed only when `signed_goals` compiles one of
    its workflow's conversions again into the same goal, so stored bytecode is never signed as it is."""
    signed = 0
    left_unsigned: list[UnsignedConversionGoal] = []

    def sign_flow(flow_id: UUID, team_of_rows: int, goal_rows: list[HogFlowConversionGoal]) -> None:
        nonlocal signed
        flow = HogFlow.objects.filter(id=flow_id, team_id=team_of_rows).first()
        if flow is None:
            left_unsigned.extend(
                UnsignedConversionGoal(team_id=row.team_id, hog_flow_id=flow_id, goal_id=row.id) for row in goal_rows
            )
            return
        revisions = HogFlowRevision.objects.unscoped().filter(
            hog_flow_id=flow_id, team_id=team_of_rows, content__conversion__isnull=False
        )
        goals = signed_goals(flow.team_id, [flow.conversion, *revisions.values_list("content__conversion", flat=True)])
        for row in goal_rows:
            goal = goals.get(row.goal_hash)
            if goal is None or not goal_is_signed(row.team_id, goal, current_signing_keys()):
                left_unsigned.append(UnsignedConversionGoal(team_id=row.team_id, hog_flow_id=flow_id, goal_id=row.id))
                continue
            signed += 1
            if not dry_run:
                HogFlowConversionGoal.objects.unscoped().filter(pk=row.pk).update(goal=goal)

    rows = HogFlowConversionGoal.objects.unscoped().order_by("hog_flow_id", "team_id")
    if hog_flow_id:
        rows = rows.filter(hog_flow_id=hog_flow_id)
    elif team_id:
        rows = rows.filter(team_id=team_id)
    # Rows arrive grouped by workflow, so each group is signed as soon as it ends and only one is held in memory.
    group_key: tuple[UUID, int] | None = None
    group: list[HogFlowConversionGoal] = []
    for row in rows.iterator():
        # Only the current key counts, so a goal signed with a key being retired is signed again.
        if goal_is_signed(row.team_id, row.goal, current_signing_keys()):
            continue
        key = (row.hog_flow_id, row.team_id)
        if key != group_key:
            if group_key is not None:
                sign_flow(*group_key, group)
            group_key, group = key, []
        group.append(row)
    if group_key is not None:
        sign_flow(*group_key, group)
    return ConversionGoalSigning(signed=signed, left_unsigned=tuple(left_unsigned))
