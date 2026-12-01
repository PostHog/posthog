from collections.abc import Callable
from datetime import datetime
from typing import Any, Optional
from uuid import UUID

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from posthog.api.tagged_item import current_tag_names, replace_tags_on_object, set_tags_on_object
from posthog.models.tag import tagify

from products.messaging.backend.facade.templates import get_transactional_template_tracking
from products.workflows.backend.facade.contracts import (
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
from products.workflows.backend.services.action_redirects import compute_action_redirects
from products.workflows.backend.services.batch_jobs import rate_limit_change_unpaces_batch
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


def create_workflow(
    *,
    team_id: int,
    user_id: Optional[int],
    validated_data: dict,
    before_write: Optional[Callable[[], None]] = None,
) -> WorkflowWriteResult:
    with transaction.atomic():
        if before_write is not None:
            before_write()
        data = dict(validated_data)
        tags = data.pop("tags", None)
        if data.get("status") == HogFlow.State.ACTIVE:
            require_sandbox_runtime(data.get("actions"))
        if "actions" in data:
            data["encrypted_inputs"] = strip_secrets_from_content(data, template_cache={})
        instance = HogFlow.objects.create(team_id=team_id, created_by_id=user_id, **data)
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
    if stamp is not None and timezone.is_naive(stamp):
        stamp = timezone.make_aware(stamp)
    return stamp


def _save_live(
    instance: HogFlow, validated_data: dict, template_cache: Optional[TemplateCache] = None, **overrides: object
) -> None:
    data = {**validated_data, **overrides}
    if "actions" in data:
        data["encrypted_inputs"] = strip_secrets_from_content(
            data, template_cache=template_cache if template_cache is not None else {}
        )
    previous_conversion = instance.conversion
    was_active = instance.status == HogFlow.State.ACTIVE
    for attr, value in data.items():
        setattr(instance, attr, value)
    if instance.status == HogFlow.State.ACTIVE:
        require_sandbox_runtime(instance.actions)
    instance.save()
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
) -> None:
    """Write a workflow's validated fields to the live row, with no draft routing, revision bump or
    follow-ups. For callers outside a request: enabling a workflow and the bytecode refresh."""
    with transaction.atomic():
        locked = HogFlow.objects.select_for_update().get(team_id=team_id, pk=hog_flow_id)
        data = validate(to_edit_state(locked)) if validate is not None else validated_data
        if data is None:
            return
        _save_live(locked, _track_disabled_from_active(locked, data))


def _track_disabled_from_active(before: HogFlow, validated_data: dict) -> dict:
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
    if "actions" in validated_data:
        return validated_data
    actions = locked.actions or []
    derived = dict(validated_data)
    trigger_action = next((action for action in actions if action.get("type") == "trigger"), None)
    if "trigger" in derived and trigger_action is not None:
        derived["trigger"] = trigger_action.get("config")
    if "exit_condition" in derived:
        locked_type = (derived.get("trigger") or {}).get("type")
        read_type = (validated_data.get("trigger") or {}).get("type")
        if locked_type in ROW_SCOPED_TRIGGER_TYPES:
            derived["exit_condition"] = HogFlow.ExitCondition.ONLY_AT_END
        elif requested_exit_condition is not None:
            derived["exit_condition"] = exit_condition_that_runs(locked_type, requested_exit_condition)
        elif read_type in ROW_SCOPED_TRIGGER_TYPES or (
            locked_type in RECHECKED_TRIGGER_TYPES and read_type not in RECHECKED_TRIGGER_TYPES
        ):
            del derived["exit_condition"]
        else:
            derived["exit_condition"] = exit_condition_that_runs(locked_type, derived["exit_condition"])
    if "billable_action_types" in derived:
        derived["billable_action_types"] = sorted(
            {action.get("type", "") for action in actions if action.get("type") in BILLABLE_ACTION_TYPES}
        )
    return derived


def _refresh_action_redirects(target: HogFlow, old: HogFlow, new_actions: Optional[list]) -> None:
    if new_actions is None:
        return
    target.action_redirects = compute_action_redirects(
        old.actions or [], old.edges or [], new_actions, old.action_redirects
    )


def _stage_revision_bump(
    instance: HogFlow, before: HogFlow, validated_data: dict, template_cache: Optional[TemplateCache] = None
) -> bool:
    raw_old = snapshot_flow_content(before)
    raw_new = {
        **raw_old,
        **{field: validated_data[field] for field in DRAFT_CONTENT_FIELDS if field in validated_data},
    }
    if template_cache is None:
        template_cache = {}
    old_content = _without_bytecode_contracts(strip_content_secrets(raw_old, template_cache))
    new_content = _without_bytecode_contracts(strip_content_secrets(raw_new, template_cache))
    if new_content == old_content:
        return False
    instance.version = (before.version or 0) + 1
    return True


def _append_revisions(
    team_id: int,
    user_id: Optional[int],
    instance: HogFlow,
    before: HogFlow,
    template_cache: Optional[TemplateCache] = None,
) -> None:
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
    draft = {**snapshot_flow_content(locked), **(locked.draft or {})}
    for field in DRAFT_CONTENT_FIELDS:
        if field in validated_data:
            draft[field] = validated_data[field]

    draft_encrypted_inputs = locked.draft_encrypted_inputs
    if "actions" in validated_data:
        draft_encrypted_inputs = strip_secrets_from_content(draft, template_cache={})

    instance.draft = draft
    instance.draft_updated_at = timezone.now()
    instance.draft_encrypted_inputs = draft_encrypted_inputs
    instance.save(update_fields=["draft", "draft_updated_at", "draft_encrypted_inputs"])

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
) -> WorkflowWriteResult:
    base_stamp = _parse_stamp(base_updated_at)
    validated_data = dict(validated_data)
    tags = validated_data.pop("tags", None)

    with transaction.atomic():
        before_update = HogFlow.objects.select_for_update().get(pk=hog_flow_id, team_id=team_id)
        if "status" not in validated_data and (
            before_update.status != validated_status
            or (
                validated_disabled_from_active is not None
                and before_update.disabled_from_active != validated_disabled_from_active
            )
        ):
            raise WorkflowStale()
        if "email_sending_rate_limit" in validated_data and rate_limit_change_unpaces_batch(
            team_id=team_id,
            hog_flow_id=hog_flow_id,
            current=before_update.email_sending_rate_limit,
            new=validated_data["email_sending_rate_limit"],
        ):
            raise WorkflowStale()
        instance = HogFlow.objects.get(pk=hog_flow_id, team_id=team_id)
        tags_changed = tags is not None and {tagify(tag) for tag in tags} != current_tag_names(before_update)

        guard_timestamp = before_update.updated_at
        if route_to_draft and before_update.draft_updated_at:
            guard_timestamp = before_update.draft_updated_at
        clears_staged_draft = (
            not route_to_draft
            and before_update.status != HogFlow.State.ACTIVE
            and before_update.draft is not None
            and includes_staged_draft
        )
        if clears_staged_draft:
            if before_update.draft_updated_at and (
                guard_timestamp is None or before_update.draft_updated_at > guard_timestamp
            ):
                guard_timestamp = before_update.draft_updated_at
        if base_stamp and guard_timestamp and guard_timestamp > base_stamp:
            raise WorkflowStale()
        if sandbox_sender_warned is False and _enables_on_sandbox_sender(
            before_update, validated_data, route_to_draft=route_to_draft
        ):
            raise WorkflowStale()
        if before_write is not None:
            before_write()

        if route_to_draft:
            _write_draft(instance, before_update, validated_data)
            remaining = {
                k: v
                for k, v in validated_data.items()
                if k not in DRAFT_CONTENT_FIELDS and k != "billable_action_types"
            }
            if remaining or tags_changed:
                base_live = _parse_stamp(base_live_updated_at)
                if base_live and before_update.updated_at and before_update.updated_at > base_live:
                    raise WorkflowStale()
                _save_live(instance, _track_disabled_from_active(before_update, remaining))
        else:
            validated_data = _derive_from_locked_graph(before_update, validated_data, requested_exit_condition)
            if keeps_live_sensitivity:
                validated_data = _keep_live_sensitivity(before_update, validated_data)
            validated_data = _track_disabled_from_active(before_update, validated_data)
            _refresh_action_redirects(instance, before_update, validated_data.get("actions"))
            bump = _stage_revision_bump(instance, before_update, validated_data)
            if clears_staged_draft:
                _save_live(instance, validated_data, draft=None, draft_updated_at=None, draft_encrypted_inputs=None)
                unstage_workflow_proposals(team_id=instance.team_id, hog_flow_id=instance.pk)
            else:
                _save_live(instance, validated_data)
            if bump:
                _append_revisions(team_id, user_id, instance, before_update)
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

        base_stamp = _parse_stamp(base_updated_at)
        guard_timestamp = locked.updated_at
        if route_to_draft and locked.draft_updated_at:
            guard_timestamp = locked.draft_updated_at
        if base_stamp and guard_timestamp and guard_timestamp > base_stamp:
            raise WorkflowStale()

        if route_to_draft and locked.draft:
            base_actions = list(locked.draft.get("actions") or [])
            base_edges = list(locked.draft.get("edges") or [])
        else:
            base_actions = list(locked.actions or [])
            base_edges = list(locked.edges or [])

        validated_data = edit(to_edit_state(locked), base_actions, base_edges)

        before_update = HogFlow.objects.get(pk=hog_flow_id, team_id=team_id)
        validated_data = _keep_live_sensitivity(before_update, validated_data)
        if route_to_draft:
            _write_draft(locked, locked, validated_data)
        else:
            if changes_graph:
                _refresh_action_redirects(locked, before_update, validated_data.get("actions"))
            bump = _stage_revision_bump(locked, before_update, validated_data)
            _save_live(locked, validated_data)
            if bump:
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
            actions = rehydrate_flow_secrets(plan.actions, locked.encrypted_inputs or {})
            validated_data = validate_live(to_edit_state(locked), actions)
            bump = _stage_revision_bump(locked, before_update, validated_data, template_cache)
            _save_live(locked, validated_data, template_cache)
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
        if sandbox_sender_warned is False and publish_moves_to_sandbox_sender(
            status=locked.status, live_actions=locked.actions, draft=locked.draft
        ):
            raise WorkflowStale()

        before_update = HogFlow.objects.get(pk=hog_flow_id, team_id=team_id)
        validated_data = _keep_live_sensitivity(before_update, validate(to_edit_state(locked), dict(locked.draft)))
        _refresh_action_redirects(locked, before_update, validated_data.get("actions"))
        bump = _stage_revision_bump(locked, before_update, validated_data)
        _save_live(locked, validated_data)
        if bump:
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
        locked.save(update_fields=["draft", "draft_updated_at", "draft_encrypted_inputs", "updated_at"])
        unstage_workflow_proposals(team_id=locked.team_id, hog_flow_id=locked.pk)
    return WorkflowWriteResult(previous=field_values(before_update), current=field_values(locked))
