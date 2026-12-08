from collections.abc import Callable
from datetime import datetime
from typing import Any, Optional
from uuid import UUID

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from posthog.api.tagged_item import current_tag_names, replace_tags_on_object, set_tags_on_object
from posthog.models.tag import tagify

from products.cdp.backend.facade import api as cdp_facade
from products.messaging.backend.facade.templates import get_transactional_template_tracking
from products.workflows.backend.facade.contracts import (
    BroadcastLocked,
    TeamUtmDefaults,
    UtmDefaultsWriteResult,
    WorkflowEditState,
    WorkflowHasNoDraft,
    WorkflowStale,
    WorkflowWriteResult,
)
from products.workflows.backend.facade.enums import HogFlowScheduleStatus
from products.workflows.backend.models.hog_flow.hog_flow import (
    BILLABLE_ACTION_TYPES,
    RECHECKED_TRIGGER_TYPES,
    ROW_SCOPED_TRIGGER_TYPES,
    SANDBOX_EMAIL_ACTION_TYPE,
    HogFlow,
    exit_condition_that_runs,
)
from products.workflows.backend.models.hog_flow_revision import HogFlowRevision
from products.workflows.backend.models.hog_flow_schedule import SCHEDULED_TRIGGER_TYPES
from products.workflows.backend.services.ab_tests import launch_ab_tests, published_ab_test_configs
from products.workflows.backend.services.action_redirects import compute_action_redirects
from products.workflows.backend.services.batch_jobs import broadcast_is_locked, rate_limit_change_unpaces_batch
from products.workflows.backend.services.broadcast_shape import require_broadcast_shape
from products.workflows.backend.services.conversion_goals import record_conversion_goals
from products.workflows.backend.services.email_utm_defaults import (
    flow_has_active_schedule,
    is_apply_eligible,
    plan_flow_update,
)
from products.workflows.backend.services.hog_flow_content import DRAFT_CONTENT_FIELDS, snapshot_flow_content
from products.workflows.backend.services.hog_flow_reads import to_edit_state
from products.workflows.backend.services.hog_flow_secrets import (
    TemplateCache,
    rehydrate_flow_secrets,
    strip_content_secrets,
    strip_secrets_from_content,
)
from products.workflows.backend.services.sandbox_email.validation import require_sandbox_runtime
from products.workflows.backend.services.timing_reschedule import (
    get_all_timing_action_ids,
    get_timing_reschedule_action_ids,
)
from products.workflows.backend.services.workflow_proposals import (
    apply_approved_proposals_for_flow,
    unstage_workflow_proposals,
)
from products.workflows.backend.tasks.hog_flows import reschedule_hog_flow_timing


def field_values(flow: HogFlow) -> dict[str, object]:
    return {field.attname: getattr(flow, field.attname) for field in flow._meta.concrete_fields}


def _authorize_typed_secrets(flow: HogFlow, typed_inputs_by_action: dict[str, Any]) -> None:
    cdp_facade.authorize_typed_secret_inputs(
        team_id=flow.team_id,
        kind="hog_flow",
        object_id=str(flow.id),
        version=flow.version,
        inputs=(
            (typed_inputs_by_action.get(action_id), secrets)
            for action_id, secrets in (flow.encrypted_inputs or {}).items()
        ),
    )


def create_workflow(
    *,
    team_id: int,
    user_id: Optional[int],
    validated_data: dict,
    before_write: Optional[Callable[[], None]] = None,
    typed_inputs_by_action: Optional[dict[str, Any]] = None,
) -> WorkflowWriteResult:
    """`typed_inputs_by_action` holds the step inputs the request submitted, keyed by step id. Pass it to
    bind the secret values the person typed; None leaves every binding as it is."""
    with transaction.atomic():
        if before_write is not None:
            before_write()
        data = dict(validated_data)
        tags = data.pop("tags", None)
        if data.get("status") == HogFlow.State.ACTIVE:
            require_sandbox_runtime(data.get("actions"))
        require_broadcast_shape(
            team_id=team_id,
            origin_product=data.get("origin_product"),
            actions=data.get("actions"),
            edges=data.get("edges"),
            previous=None,
        )
        if "actions" in data:
            data["encrypted_inputs"] = strip_secrets_from_content(data, template_cache={})
        instance = HogFlow(team_id=team_id, created_by_id=user_id, **data)
        if instance.status == HogFlow.State.ACTIVE:
            instance.actions = launch_ab_tests(
                team_id=team_id,
                user_id=user_id,
                workflow_id=str(instance.id),
                workflow_name=instance.name or "Workflow",
                actions=instance.actions,
                edges=instance.edges,
            )
        instance.save(force_insert=True)
        if instance.status == HogFlow.State.ACTIVE:
            record_conversion_goals(instance.team_id, instance.pk, [instance.conversion])
        if tags:
            set_tags_on_object(tags, instance)
        HogFlowRevision.objects.create(
            team_id=team_id,
            hog_flow=instance,
            version=instance.version,
            content=snapshot_flow_content(instance),
            created_by_id=user_id,
        )
        if typed_inputs_by_action is not None:
            _authorize_typed_secrets(instance, typed_inputs_by_action)
    return WorkflowWriteResult(previous={}, current=field_values(instance))


def destroy_workflow(*, team_id: int, hog_flow_id: UUID) -> None:
    HogFlow.objects.get(team_id=team_id, pk=hog_flow_id).delete()


def trigger_has_audience(trigger: Optional[dict]) -> bool:
    """Whether a dispatch of this workflow fans out to persons matched by the trigger's filters.

    Only the batch trigger does. A schedule trigger fires one person-less run, so there is no
    audience to preview and no blast-radius token to demand.
    """
    return (trigger or {}).get("type") == "batch"


def publish_confirm_value(*, hog_flow_id: UUID, draft_updated_at: Optional[datetime]) -> str:
    draft_stamp = draft_updated_at.isoformat() if draft_updated_at else ""
    return f"{hog_flow_id}:{draft_stamp}"


def _enables_on_sandbox_sender(before_update: HogFlow, validated_data: dict, *, route_to_draft: bool) -> bool:
    if before_update.status == HogFlow.State.ACTIVE or validated_data.get("status") != HogFlow.State.ACTIVE:
        return False
    # A staged write puts the submitted steps in the draft, so the stored steps are the ones that go live.
    actions = before_update.actions if route_to_draft else validated_data.get("actions", before_update.actions)
    return any(
        isinstance(action, dict) and action.get("type") == SANDBOX_EMAIL_ACTION_TYPE
        for action in (actions if isinstance(actions, list) else [])
    )


def publish_moves_to_sandbox_sender(*, status: str, live_actions: Any, draft: Any) -> bool:
    """Whether publishing the staged draft of an enabled workflow puts email steps on the PostHog test sender
    that the live workflow does not already send from it."""
    if status != "active" or not isinstance(draft, dict):
        return False

    def sandbox_ids(actions: Any) -> set[str]:
        return {
            str(action.get("id"))
            for action in (actions if isinstance(actions, list) else [])
            if isinstance(action, dict) and action.get("type") == SANDBOX_EMAIL_ACTION_TYPE
        }

    return bool(sandbox_ids(draft.get("actions")) - sandbox_ids(live_actions))


def _without_bytecode_contracts(node: Any) -> Any:
    # Every recompile writes the current runtime's stamp beside each filter and input bytecode. A flow
    # stored before stamping, or under an older runtime, gets a new stamp on its next save even when
    # nobody changed it, so the revision comparison must not count the stamp as content. A stamp only
    # ever sits next to a `bytecode` key, so a same-named key inside a person's own JSON value stays
    # content and still versions the flow.
    if isinstance(node, dict):
        derived = "bytecode" in node
        return {
            key: _without_bytecode_contracts(value)
            for key, value in node.items()
            if not (derived and key == "bytecode_contract")
        }
    if isinstance(node, list):
        return [_without_bytecode_contracts(item) for item in node]
    return node


def _parse_stamp(raw: Optional[str]) -> Optional[datetime]:
    stamp = parse_datetime(raw) if raw else None
    # A timezone-less timestamp parses naive; comparing it to the tz-aware stored updated_at would
    # raise TypeError (500). Assume UTC so callers can send a bare ISO string.
    if stamp is not None and timezone.is_naive(stamp):
        stamp = timezone.make_aware(stamp)
    return stamp


def _save_live(
    instance: HogFlow,
    validated_data: dict,
    template_cache: Optional[TemplateCache] = None,
    *,
    user_id: Optional[int] = None,
    **overrides: object,
) -> None:
    # Move secret function inputs out of the live `actions` into
    # encrypted_inputs when the write carries actions (a metadata-only update must not touch stored
    # secrets), then save the whole row.
    data = {**validated_data, **overrides}
    require_broadcast_shape(
        team_id=instance.team_id,
        origin_product=instance.origin_product,
        actions=data.get("actions", instance.actions),
        edges=data.get("edges", instance.edges),
        previous=(instance.actions, instance.edges),
    )
    if "actions" in data:
        data["encrypted_inputs"] = strip_secrets_from_content(
            data, template_cache=template_cache if template_cache is not None else {}
        )
    previous_conversion = instance.conversion
    was_active = instance.status == HogFlow.State.ACTIVE
    published = published_ab_test_configs(instance.actions)
    for attr, value in data.items():
        setattr(instance, attr, value)
    if instance.status == HogFlow.State.ACTIVE:
        require_sandbox_runtime(instance.actions)
        instance.actions = launch_ab_tests(
            team_id=instance.team_id,
            user_id=user_id,
            workflow_id=str(instance.id),
            workflow_name=instance.name or "Workflow",
            actions=instance.actions,
            edges=instance.edges,
            published=published,
        )
    instance.save()
    # Runs start only while a workflow is active. The outgoing goal is stamped too: runs that started under it
    # keep it after this save replaces it or pauses the workflow.
    if was_active or instance.status == HogFlow.State.ACTIVE:
        record_conversion_goals(instance.team_id, instance.pk, [previous_conversion, instance.conversion])


TRANSACTIONAL_STEP_TYPES: dict[str, str] = {
    HogFlow.OriginProduct.TRANSACTIONAL_EMAILS: "function_email",
    HogFlow.OriginProduct.TRANSACTIONAL_PUSH: "function_push",
}


def _fallback_click_tracking(live_configs: list[dict[str, Any]]) -> bool | None:
    values = [
        config["click_tracking_enabled"]
        for config in live_configs
        if isinstance(config.get("click_tracking_enabled"), bool)
    ]
    if False in values:
        return False
    if values and len(values) == len(live_configs):
        return True
    return None


def _keep_live_sensitivity(before: HogFlow, validated_data: dict) -> dict:
    # A transactional message's protection follows its template, and only the template sync writes it.
    # Every other write, such as publishing a restored version, keeps the live setting.
    step_type = TRANSACTIONAL_STEP_TYPES.get(before.origin_product or "")
    if step_type is None or "actions" not in validated_data:
        return validated_data
    live_steps = [
        action for action in before.actions or [] if isinstance(action, dict) and action.get("type") == step_type
    ]
    live_configs = [action.get("config") or {} for action in live_steps]
    live_by_id: dict[str, dict[str, Any]] = {
        action["id"]: action.get("config") or {} for action in live_steps if isinstance(action.get("id"), str)
    }
    if live_configs:
        sensitive = any(config.get("sensitive") is True for config in live_configs)
        fallback_click_tracking = _fallback_click_tracking(live_configs) if step_type == "function_email" else None
    elif step_type == "function_email":
        template_tracking = get_transactional_template_tracking(before.team_id, before.id)
        if template_tracking is None:
            return validated_data
        sensitive = template_tracking.sensitive
        fallback_click_tracking = template_tracking.click_tracking_enabled
    else:
        sensitive = False
        fallback_click_tracking = None
    actions = []
    for action in validated_data["actions"] or []:
        if isinstance(action, dict) and action.get("type") == step_type:
            config = {**(action.get("config") or {}), "sensitive": sensitive}
            if step_type == "function_email":
                action_id = action.get("id")
                if isinstance(action_id, str) and action_id in live_by_id:
                    step_live = live_by_id[action_id].get("click_tracking_enabled")
                    click_tracking: bool | None = step_live if isinstance(step_live, bool) else None
                else:
                    click_tracking = fallback_click_tracking
                if click_tracking is None:
                    config.pop("click_tracking_enabled", None)
                else:
                    config["click_tracking_enabled"] = click_tracking
            actions.append({**action, "config": config})
        else:
            actions.append(action)
    return {**validated_data, "actions": actions}


def save_validated_workflow(
    *,
    team_id: int,
    hog_flow_id: UUID,
    validated_data: dict | None = None,
    validate: Callable[[WorkflowEditState], dict[str, Any] | None] | None = None,
    user_id: Optional[int] = None,
) -> None:
    """Write a workflow's validated fields to the live row, with no draft routing, revision bump or
    follow-ups. For callers outside a request: enabling a workflow and the bytecode refresh."""
    # The save writes every column. Lock the read so that a concurrent write, such as a staff email
    # sending pause or template sync, either lands before validation or waits for this save.
    with transaction.atomic():
        locked = HogFlow.objects.select_for_update().get(team_id=team_id, pk=hog_flow_id)
        data = validate(to_edit_state(locked)) if validate is not None else validated_data
        if data is None:
            return
        _save_live(locked, _track_disabled_from_active(locked, data), user_id=user_id)


def _track_disabled_from_active(before: HogFlow, validated_data: dict) -> dict:
    # Every status write goes through here, so no way of stopping a live workflow (disable or archive,
    # from the API, MCP or a canvas) leaves later MCP content edits landing on the live config.
    # Restoring an archived workflow keeps the mark; only going live again clears it.
    target_status = validated_data.get("status")
    if target_status is None or target_status == before.status:
        return validated_data
    disabled_from_active = target_status != HogFlow.State.ACTIVE and (
        before.status == HogFlow.State.ACTIVE or before.disabled_from_active
    )
    return {**validated_data, "disabled_from_active": disabled_from_active}


def _derive_from_locked_graph(
    locked: HogFlow, validated_data: dict, requested_exit_condition: Optional[str] = None
) -> dict:
    # HogFlowSerializer.validate derives trigger, billable_action_types and exit_condition from the
    # actions it read before the row lock. A write without actions keeps the locked row's actions, and a
    # concurrent graph write can change those actions before the lock. Derive these fields again from the
    # locked actions, so that the save does not pair the new graph with fields derived from the old graph.
    if "actions" in validated_data:
        return validated_data
    actions = locked.actions or []
    derived = dict(validated_data)
    trigger_action = next((action for action in actions if action.get("type") == "trigger"), None)
    if "trigger" in derived and trigger_action is not None:
        derived["trigger"] = trigger_action.get("config")
    if "exit_condition" in derived:
        # validate forces exit_only_at_end when the trigger it read is row-scoped. Apply that rule to the
        # locked trigger instead. When only the old trigger forced the value, keep the locked row's value.
        locked_type = (derived.get("trigger") or {}).get("type")
        read_type = (validated_data.get("trigger") or {}).get("type")
        if locked_type in ROW_SCOPED_TRIGGER_TYPES:
            derived["exit_condition"] = HogFlow.ExitCondition.ONLY_AT_END
        elif requested_exit_condition is not None:
            # validate may have rewritten the value the request set for the read trigger. Apply the rule to
            # the requested value against the locked trigger instead, so the request is not lost.
            derived["exit_condition"] = exit_condition_that_runs(locked_type, requested_exit_condition)
        elif read_type in ROW_SCOPED_TRIGGER_TYPES or (
            locked_type in RECHECKED_TRIGGER_TYPES and read_type not in RECHECKED_TRIGGER_TYPES
        ):
            # The read trigger may have rewritten the value, and the locked trigger can run any exit
            # condition, so keep the locked row's value instead.
            del derived["exit_condition"]
        else:
            derived["exit_condition"] = exit_condition_that_runs(locked_type, derived["exit_condition"])
    if "billable_action_types" in derived:
        derived["billable_action_types"] = sorted(
            {action.get("type", "") for action in actions if action.get("type") in BILLABLE_ACTION_TYPES}
        )
    return derived


def _refresh_action_redirects(target: HogFlow, old: HogFlow, new_actions: Optional[list]) -> None:
    # Skip-forward for deleted steps: refresh the redirect map whenever a live graph write is about
    # to land, while both the old graph (`old`, the locked pre-write row) and the new actions are in
    # hand. Must run before the save so the map persists in the same write, transaction,
    # and worker reload as the graph it describes.
    # No status gate: disabling a flow doesn't purge its parked runs (the worker only cancels them
    # if they wake while the flow is still disabled), so a step deleted during a disable/re-enable
    # window needs its redirect recorded just like one deleted live.
    if new_actions is None:
        return
    target.action_redirects = compute_action_redirects(
        old.actions or [], old.edges or [], new_actions, old.action_redirects
    )


def _changes_content(before: HogFlow, validated_data: dict, template_cache: Optional[TemplateCache] = None) -> bool:
    # The serializer injects derived fields (trigger, billable_action_types) into every validated
    # payload, so a status/metadata-only write compares equal here.
    raw_old = snapshot_flow_content(before)
    raw_new = {
        **raw_old,
        **{field: validated_data[field] for field in DRAFT_CONTENT_FIELDS if field in validated_data},
    }
    # Compare secret-free on both sides. `raw_new` still carries the plaintext secrets validation
    # recovered into `actions` (stripping happens later in the save), while `before` is the persisted
    # stripped snapshot; without this a secret-bearing flow would bump on every actions-carrying save.
    if template_cache is None:
        template_cache = {}
    old_content = _without_bytecode_contracts(strip_content_secrets(raw_old, template_cache))
    new_content = _without_bytecode_contracts(strip_content_secrets(raw_new, template_cache))
    return new_content != old_content


def _stage_revision_bump(
    instance: HogFlow, before: HogFlow, validated_data: dict, template_cache: Optional[TemplateCache] = None
) -> bool:
    # Revision history: only live-content changes get a version. Compared pre-save so the bumped
    # version lands in the same UPDATE (and worker reload) as the content it describes.
    if not _changes_content(before, validated_data, template_cache):
        return False
    instance.version = (before.version or 0) + 1
    return True


def _bump_for_secret_change(instance: HogFlow, before: HogFlow, bumped: bool, *, binding: bool = False) -> bool:
    # A change to secret inputs alone has no secret-free content diff, but the plugin server learns a
    # secret's origins only from sends of the version its binding names, so the version must still
    # advance. Behind the binding flag, so the version history is unchanged while it is off. Runs
    # after the save, inside its transaction, which the worker reload waits for. `binding` is True
    # when the caller already read the flag as on for this save: a second read could see a refreshed
    # flag and write the binding without the version it names.
    if bumped or not cdp_facade.secret_inputs_changed(before.encrypted_inputs, instance.encrypted_inputs, by_step=True):
        return bumped
    if not binding and not cdp_facade.binds_secret_origins(instance.team):
        return False
    instance.version = (before.version or 0) + 1
    HogFlow.objects.filter(pk=instance.pk, team_id=instance.team_id).update(version=instance.version)
    return True


def _refuse_change_to_sent_broadcast(locked: HogFlow, validated_data: dict) -> None:
    # Name, tags and status still change, so a sent broadcast can be renamed, stopped, archived and restored.
    if not broadcast_is_locked(locked):
        return
    # Every save rewrites a stored exit condition the trigger never runs, so that rewrite is no edit.
    runs = exit_condition_that_runs((locked.trigger or {}).get("type"), locked.exit_condition)
    if validated_data.get("exit_condition") == runs:
        validated_data = {**validated_data, "exit_condition": locked.exit_condition}
    if _changes_content(locked, validated_data):
        raise BroadcastLocked()


def _append_revisions(
    team_id: int,
    user_id: Optional[int],
    instance: HogFlow,
    before: HogFlow,
    template_cache: Optional[TemplateCache] = None,
) -> None:
    # Must run inside the same transaction as the content write it snapshots. On the first
    # tracked write, also snapshot the outgoing live content so the state before any tracked
    # change is always available to roll back to (there's no backfill).
    if not HogFlowRevision.objects.filter(team_id=team_id, hog_flow=instance).exists():
        HogFlowRevision.objects.create(
            team_id=team_id,
            hog_flow=instance,
            version=before.version,
            content=snapshot_flow_content(before, template_cache),
            created_by=None,
        )
    HogFlowRevision.objects.create(
        team_id=team_id,
        hog_flow=instance,
        version=instance.version,
        content=snapshot_flow_content(instance, template_cache),
        created_by_id=user_id,
    )


def _write_draft(instance: HogFlow, locked: HogFlow, validated_data: dict) -> None:
    # The draft is always a full content snapshot (live config as the base, staged draft on top,
    # this edit's validated fields last) so publish is a plain copy with no merge logic.
    draft = {**snapshot_flow_content(locked), **(locked.draft or {})}
    previous = (draft.get("actions"), draft.get("edges"))
    for field in DRAFT_CONTENT_FIELDS:
        if field in validated_data:
            draft[field] = validated_data[field]
    require_broadcast_shape(
        team_id=locked.team_id,
        origin_product=locked.origin_product,
        actions=draft.get("actions"),
        edges=draft.get("edges"),
        previous=previous,
    )

    # Keep secrets out of the draft snapshot too. When this edit carried the full action set (its
    # secrets recovered in-place), split them into the draft's own encrypted column and strip the
    # snapshot; otherwise the draft's secrets are unchanged. Publish/restore re-attach from here.
    draft_encrypted_inputs = locked.draft_encrypted_inputs
    if "actions" in validated_data:
        draft_encrypted_inputs = strip_secrets_from_content(draft, template_cache={})

    instance.draft = draft
    instance.draft_updated_at = timezone.now()
    instance.draft_encrypted_inputs = draft_encrypted_inputs
    instance.save(update_fields=["draft", "draft_updated_at", "draft_encrypted_inputs"])

    # An edit over an approved draft may undo the suggestion, and publish reads approved as shipped.
    unstage_workflow_proposals(team_id=instance.team_id, hog_flow_id=instance.pk)


def _reschedule_timing_edits(team_id: int, before: HogFlow, after: HogFlow) -> None:
    """Kick off a reschedule sweep of parked runs when a go-live config change could move
    their wake times earlier or change what they resolve to (issue #66380): shortened
    delays, moved wait windows, edited wait conditions, and deleted timing steps (whose
    parked runs should skip forward or exit now, not at their old wake time).

    Called wherever the LIVE config changes - a direct save (the builder path, where save
    is go-live), the graph endpoint, or publish - and never for draft writes, which don't
    touch what runs execute. Deliberately called AFTER the writing transaction, so the diff and
    the enqueue never extend the select_for_update row-lock hold. on_commit outside an atomic
    block runs the enqueue immediately, and in tests (where an outer transaction wraps the
    request) it defers to that commit.
    """
    if after.status != HogFlow.State.ACTIVE:
        return
    if before.status != HogFlow.State.ACTIVE:
        # Re-enable: runs parked during the prior active period survive a disable (cancelled
        # lazily, at wake, only while the flow is inactive), and timing edits made while
        # inactive never swept - so converge every timing step rather than diffing against a
        # baseline that may predate any number of unswept edits.
        action_ids = get_all_timing_action_ids(after.actions)
    else:
        action_ids = get_timing_reschedule_action_ids(before.actions, after.actions)
    if not action_ids:
        return
    hog_flow_id = str(after.id)
    transaction.on_commit(
        lambda: reschedule_hog_flow_timing.delay(team_id=team_id, hog_flow_id=hog_flow_id, action_ids=action_ids)
    )


def _pause_schedules_on_audience_change(before: HogFlow, after: HogFlow) -> int:
    """Pause every active schedule when the audience a batch dispatch fans out to changes.

    The scheduler reads the live trigger at fire time, so each firing broadcasts to whatever
    the trigger says then, not to what someone confirmed when the schedule was created. Two
    edits break that confirmation: a person-less trigger becoming `batch`, and a batch
    trigger's filters being widened. Both leave a recurring send whose recipient count nobody
    was shown, so the cadence stops until it is created again through the audience preview.

    Called wherever the LIVE trigger changes (direct save, graph edit, publish), never for
    draft writes, which don't change what the scheduler reads. Returns how many it paused.
    """
    if not trigger_has_audience(after.trigger):
        return 0
    if trigger_has_audience(before.trigger) and (before.trigger or {}).get("filters") == (after.trigger or {}).get(
        "filters"
    ):
        return 0
    return after.schedules.filter(status=HogFlowScheduleStatus.ACTIVE).update(
        status=HogFlowScheduleStatus.PAUSED, next_run_at=None, updated_at=timezone.now()
    )


def _delete_schedules_on_unscheduled_trigger(before: HogFlow, after: HogFlow) -> None:
    """Delete every schedule when the live trigger stops being a scheduled type.

    The scheduler keeps a schedule row through a switch to another trigger and arms it again when
    the trigger switches back. By then the author has usually added a new schedule, so each
    occurrence fires twice. Deleting the row on the switch leaves one schedule per cadence.

    Called wherever the LIVE trigger changes (direct save, graph edit, publish), never for draft
    writes, because a staged trigger change must not stop a schedule that still fires.

    It runs inside the write transaction, while the workflow row is locked, so a concurrent switch
    back cannot add a schedule between the trigger write and the delete. It also requires a
    scheduled trigger before the write, so a save that does not touch the trigger keeps a schedule
    that a staged draft depends on.
    """
    if (before.trigger or {}).get("type") not in SCHEDULED_TRIGGER_TYPES:
        return
    if (after.trigger or {}).get("type") in SCHEDULED_TRIGGER_TYPES:
        return
    after.schedules.all().delete()


def update_workflow(
    *,
    team_id: int,
    user_id: Optional[int],
    hog_flow_id: UUID,
    validated_data: dict,
    route_to_draft: bool,
    base_updated_at: Optional[str],
    base_live_updated_at: Optional[str],
    includes_staged_draft: bool,
    validated_status: str,
    validated_disabled_from_active: Optional[bool] = None,
    keeps_live_sensitivity: bool = True,
    requested_exit_condition: Optional[str] = None,
    before_write: Optional[Callable[[], None]] = None,
    sandbox_sender_warned: Optional[bool] = None,
    typed_inputs_by_action: Optional[dict[str, Any]] = None,
) -> WorkflowWriteResult:
    """`typed_inputs_by_action` is as in `create_workflow`. A write staged in the draft binds nothing."""
    # Optimistic concurrency: a client may send the `updated_at` it last loaded as `base_updated_at`.
    # If the stored row is strictly newer, another channel (a second UI tab, MCP, or the API) wrote in
    # between, so we reject with 409 rather than silently clobbering it. Strictly-newer (not equality)
    # avoids false positives from timestamp round-tripping - equal means the client is already current.
    # Callers that omit `base_updated_at` keep the previous last-writer-wins behavior.
    base_stamp = _parse_stamp(base_updated_at)
    # Tags are metadata on their own rows: they apply live, never to the draft, and never version the workflow.
    validated_data = dict(validated_data)
    tags = validated_data.pop("tags", None)

    with transaction.atomic():
        before_update = HogFlow.objects.select_for_update().get(pk=hog_flow_id, team_id=team_id)
        # Validation ran before this lock, and a draft validates leniently. If the status or the draft
        # protection moved since and the payload does not set it, content would land on a live workflow.
        if "status" not in validated_data and (
            before_update.status != validated_status
            or (
                validated_disabled_from_active is not None
                and before_update.disabled_from_active != validated_disabled_from_active
            )
        ):
            raise WorkflowStale()
        # A status write with no actions was checked against the graph it saw. If the status moved since, another
        # write changed the graph, and it may hold an A/B step this status would launch without experiment checks.
        if "status" in validated_data and "actions" not in validated_data and before_update.status != validated_status:
            raise WorkflowStale()
        # A batch launched since validation may have taken a raised cap from the stored rate limit.
        if "email_sending_rate_limit" in validated_data and rate_limit_change_unpaces_batch(
            team_id=team_id,
            hog_flow_id=hog_flow_id,
            current=before_update.email_sending_rate_limit,
            new=validated_data["email_sending_rate_limit"],
        ):
            raise WorkflowStale()
        # The write target is a second read, so `before_update` keeps the pre-write state.
        instance = HogFlow.objects.get(pk=hog_flow_id, team_id=team_id)
        # The editor sends the tags with every save, so only write them when they change.
        tags_changed = tags is not None and {tagify(tag) for tag in tags} != current_tag_names(before_update)

        # Draft edits race against other draft edits, not against the live row (which they don't
        # touch), so the staleness baseline is the draft's own timestamp once a draft exists.
        guard_timestamp = before_update.updated_at
        if route_to_draft and before_update.draft_updated_at:
            guard_timestamp = before_update.draft_updated_at
        # The web builder sends "includes_staged_draft" (raw body, like "stage_draft") when a save on
        # a non-active workflow carries the staged draft merged into it. The draft is only cleared on
        # that explicit signal, so an API caller that resends live content never loses a draft.
        clears_staged_draft = (
            not route_to_draft
            and before_update.status != HogFlow.State.ACTIVE
            and before_update.draft is not None
            and includes_staged_draft
        )
        if clears_staged_draft:
            # A revision restore writes the draft without moving the live stamp, so fence on the newer one.
            if before_update.draft_updated_at and (
                guard_timestamp is None or before_update.draft_updated_at > guard_timestamp
            ):
                guard_timestamp = before_update.draft_updated_at
        if base_stamp and guard_timestamp and guard_timestamp > base_stamp:
            raise WorkflowStale()
        # The caller checked the steps before it asked, and showed no test sender warning. Steps that
        # moved onto the test sender since then must not go live behind that check.
        if sandbox_sender_warned is False and _enables_on_sandbox_sender(
            before_update, validated_data, route_to_draft=route_to_draft
        ):
            raise WorkflowStale()
        if before_write is not None:
            before_write()

        if route_to_draft:
            _refuse_change_to_sent_broadcast(before_update, validated_data)
            _write_draft(instance, before_update, validated_data)
            # Metadata in the same payload still applies live. Content (and the fields validate()
            # derives from it - trigger, billable_action_types) must not leak onto the live row:
            # they were computed from the draft's graph.
            remaining = {
                k: v
                for k, v in validated_data.items()
                if k not in DRAFT_CONTENT_FIELDS and k != "billable_action_types"
            }
            # A tag change is a live metadata write too, so it takes the same fence and advances the live stamp.
            if remaining or tags_changed:
                # The draft-stamp guard above doesn't protect this live write: a concurrent
                # live-metadata edit bumps updated_at but not draft_updated_at, so a staged save
                # would silently overwrite it. Clients that write metadata alongside a staged
                # draft send the live stamp they loaded as a second fence.
                base_live = _parse_stamp(base_live_updated_at)
                if base_live and before_update.updated_at and before_update.updated_at > base_live:
                    raise WorkflowStale()
                _save_live(instance, _track_disabled_from_active(before_update, remaining), user_id=user_id)
        else:
            validated_data = _derive_from_locked_graph(before_update, validated_data, requested_exit_condition)
            if keeps_live_sensitivity:
                validated_data = _keep_live_sensitivity(before_update, validated_data)
            validated_data = _track_disabled_from_active(before_update, validated_data)
            _refuse_change_to_sent_broadcast(before_update, validated_data)
            _refresh_action_redirects(instance, before_update, validated_data.get("actions"))
            bump = _stage_revision_bump(instance, before_update, validated_data)
            if clears_staged_draft:
                _save_live(
                    instance,
                    validated_data,
                    user_id=user_id,
                    draft=None,
                    draft_updated_at=None,
                    draft_encrypted_inputs=None,
                )
                unstage_workflow_proposals(team_id=instance.team_id, hog_flow_id=instance.pk)
            else:
                _save_live(instance, validated_data, user_id=user_id)
            if _bump_for_secret_change(instance, before_update, bump, binding=typed_inputs_by_action is not None):
                _append_revisions(team_id, user_id, instance, before_update)
            if typed_inputs_by_action is not None:
                _authorize_typed_secrets(instance, typed_inputs_by_action)
            _delete_schedules_on_unscheduled_trigger(before_update, instance)

        if tags_changed:
            replace_tags_on_object(tags, instance)

    paused = 0
    if not route_to_draft:
        _reschedule_timing_edits(team_id, before_update, instance)
        paused = _pause_schedules_on_audience_change(before_update, instance)
    return WorkflowWriteResult(
        previous=field_values(before_update), current=field_values(instance), schedules_paused=paused
    )


def edit_workflow_content(
    *,
    team_id: int,
    user_id: Optional[int],
    hog_flow_id: UUID,
    stage_if_protected: bool,
    base_updated_at: Optional[str],
    edit: Callable[[WorkflowEditState, list[dict], list[dict]], dict],
    changes_graph: bool,
) -> WorkflowWriteResult:
    """Apply a surgical edit under the row lock. `edit` receives the locked workflow, and the actions and
    edges it builds on (the staged draft's when the edit stages), and returns the validated fields to write."""
    with transaction.atomic():
        locked = HogFlow.objects.select_for_update().get(pk=hog_flow_id, team_id=team_id)

        route_to_draft = stage_if_protected and (
            locked.status == HogFlow.State.ACTIVE or locked.disabled_from_active is True
        )

        # Optimistic concurrency, mirroring update_workflow: the surgical endpoints are the only MCP
        # paths that write graph content, so they carry the base_updated_at staleness contract.
        # Draft edits race against other draft edits, so the baseline is the draft's timestamp
        # once one exists.
        base_stamp = _parse_stamp(base_updated_at)
        guard_timestamp = locked.updated_at
        if route_to_draft and locked.draft_updated_at:
            guard_timestamp = locked.draft_updated_at
        if base_stamp and guard_timestamp and guard_timestamp > base_stamp:
            raise WorkflowStale()

        # Draft edits compose on the staged draft, not on live - a second patch must see the first.
        if route_to_draft and locked.draft:
            base_actions = list(locked.draft.get("actions") or [])
            base_edges = list(locked.draft.get("edges") or [])
        else:
            base_actions = list(locked.actions or [])
            base_edges = list(locked.edges or [])

        validated_data = edit(to_edit_state(locked), base_actions, base_edges)

        before_update = HogFlow.objects.get(pk=hog_flow_id, team_id=team_id)
        validated_data = _keep_live_sensitivity(before_update, validated_data)
        _refuse_change_to_sent_broadcast(locked, validated_data)
        if route_to_draft:
            _write_draft(locked, locked, validated_data)
        else:
            # An email edit can't delete steps or change timing config, so only graph edits refresh redirects.
            if changes_graph:
                _refresh_action_redirects(locked, before_update, validated_data.get("actions"))
            bump = _stage_revision_bump(locked, before_update, validated_data)
            _save_live(locked, validated_data, user_id=user_id)
            if _bump_for_secret_change(locked, before_update, bump):
                _append_revisions(team_id, user_id, locked, before_update)
            if changes_graph:
                _delete_schedules_on_unscheduled_trigger(before_update, locked)

    paused = 0
    if changes_graph and not route_to_draft:
        _reschedule_timing_edits(team_id, before_update, locked)
        paused = _pause_schedules_on_audience_change(before_update, locked)
    return WorkflowWriteResult(
        previous=field_values(before_update),
        current=field_values(locked),
        routed_to_draft=route_to_draft,
        schedules_paused=paused,
    )


def apply_email_utm_defaults(
    *,
    team_id: int,
    user_id: Optional[int],
    hog_flow_id: UUID,
    defaults: TeamUtmDefaults,
    enable_where_off: bool,
    validate_live: Callable[[WorkflowEditState, list[dict]], dict],
    template_cache: TemplateCache,
) -> Optional[UtmDefaultsWriteResult]:
    """Rewrite the UTM keys that still follow the team defaults, in the live steps and the staged draft.
    Returns None when nothing changes or the workflow is gone, archived or already sent. Pass one
    `template_cache` across a batch, so workflows that share a template look it up once."""
    with transaction.atomic():
        locked = HogFlow.objects.select_for_update().filter(pk=hog_flow_id, team_id=team_id).first()
        if locked is None or not is_apply_eligible(locked, flow_has_active_schedule(team_id, hog_flow_id)):
            return None
        plan = plan_flow_update(locked.actions or [], locked.draft, defaults, enable_where_off)
        if plan is None:
            return None
        before_update = HogFlow.objects.get(pk=hog_flow_id, team_id=team_id)
        if plan.draft_actions is not None:
            locked.draft = {**(locked.draft or {}), "actions": plan.draft_actions}
            locked.draft_updated_at = timezone.now()
            locked.save(update_fields=["draft", "draft_updated_at"])
            unstage_workflow_proposals(team_id=team_id, hog_flow_id=locked.pk)
        if plan.actions is not None:
            # Stored actions carry no secrets, and a lenient validation would save them without any.
            actions = rehydrate_flow_secrets(plan.actions, locked.encrypted_inputs or {})
            validated_data = validate_live(to_edit_state(locked), actions)
            bump = _stage_revision_bump(locked, before_update, validated_data, template_cache)
            _save_live(locked, validated_data, template_cache, user_id=user_id)
            if bump:
                _append_revisions(team_id, user_id, locked, before_update, template_cache)

    return UtmDefaultsWriteResult(
        write=WorkflowWriteResult(previous=field_values(before_update), current=field_values(locked)), plan=plan
    )


def publish_draft(
    *,
    team_id: int,
    user_id: Optional[int],
    hog_flow_id: UUID,
    previewed_value: str,
    validate: Callable[[WorkflowEditState, dict], dict],
    sandbox_sender_warned: Optional[bool] = None,
) -> WorkflowWriteResult:
    """Promote the staged draft to the live config. `validate` receives the locked workflow and the draft
    content, and returns the validated fields to write. `sandbox_sender_warned` is False when the caller
    showed no test sender warning, so a publish that would now move steps onto the test sender is refused.
    None skips that check."""
    with transaction.atomic():
        locked = HogFlow.objects.select_for_update().get(pk=hog_flow_id, team_id=team_id)
        if not locked.draft:
            raise WorkflowHasNoDraft()
        if previewed_value != publish_confirm_value(hog_flow_id=locked.id, draft_updated_at=locked.draft_updated_at):
            raise WorkflowStale()
        # A live write since the preview can turn a publish that warned of nothing into one that moves steps
        # onto the test sender, so the rule runs again on the locked row.
        if sandbox_sender_warned is False and publish_moves_to_sandbox_sender(
            status=locked.status, live_actions=locked.actions, draft=locked.draft
        ):
            raise WorkflowStale()

        before_update = HogFlow.objects.get(pk=hog_flow_id, team_id=team_id)
        # The draft goes back through the normal serializer so publish revalidates strictly and
        # recompiles bytecode - a stored blob is never trusted to be execution-ready.
        validated_data = _keep_live_sensitivity(before_update, validate(to_edit_state(locked), dict(locked.draft)))
        _refuse_change_to_sent_broadcast(locked, validated_data)
        _refresh_action_redirects(locked, before_update, validated_data.get("actions"))
        bump = _stage_revision_bump(locked, before_update, validated_data)
        # Validation recovered the draft's secrets (from the merged live+draft encrypted maps), and
        # the save re-splits them into the live encrypted_inputs column. The draft's own secret
        # column is then cleared alongside the draft.
        _save_live(locked, validated_data, user_id=user_id)
        if _bump_for_secret_change(locked, before_update, bump):
            _append_revisions(team_id, user_id, locked, before_update)
        locked.draft = None
        locked.draft_updated_at = None
        locked.draft_encrypted_inputs = None
        locked.save(update_fields=["draft", "draft_updated_at", "draft_encrypted_inputs"])
        apply_approved_proposals_for_flow(locked)
        _delete_schedules_on_unscheduled_trigger(before_update, locked)

    _reschedule_timing_edits(team_id, before_update, locked)
    paused = _pause_schedules_on_audience_change(before_update, locked)
    return WorkflowWriteResult(
        previous=field_values(before_update), current=field_values(locked), schedules_paused=paused
    )


def discard_draft(*, team_id: int, hog_flow_id: UUID) -> WorkflowWriteResult:
    """Throw away the staged draft. Idempotent: discarding when nothing is staged is a no-op."""
    with transaction.atomic():
        locked = HogFlow.objects.select_for_update().get(pk=hog_flow_id, team_id=team_id)
        before_update = HogFlow.objects.get(pk=hog_flow_id, team_id=team_id)
        locked.draft = None
        locked.draft_updated_at = None
        locked.draft_encrypted_inputs = None
        # updated_at (auto_now) is deliberately bumped: without a fresh live stamp the
        # resource_edited broadcast carries the old updated_at - older than the draft stamp
        # concurrent editors loaded, so they'd ignore the discard, and their next draft save
        # would pass the staleness guard (which falls back to the live stamp once the draft is
        # gone) and silently resurrect the discarded draft.
        locked.save(update_fields=["draft", "draft_updated_at", "draft_encrypted_inputs", "updated_at"])
        unstage_workflow_proposals(team_id=locked.team_id, hog_flow_id=locked.pk)
    return WorkflowWriteResult(previous=field_values(before_update), current=field_values(locked))
