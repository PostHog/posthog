from typing import TYPE_CHECKING

from .agent_egress import AgentEgressProbeWorkflow
from .bake_dev_stack_image.activation import ActivateDevStackImageWorkflow, activate_dev_stack_image
from .bake_dev_stack_image.activities import bake_and_publish_dev_stack_image
from .bake_dev_stack_image.workflow import BakeDevStackImageWorkflow
from .build_image.activities import build_and_publish_image, mark_image_build_failed, scan_image_spec
from .build_image.workflow import BuildSandboxImageWorkflow
from .create_snapshot.activities import (
    cleanup_sandbox as snapshot_cleanup_sandbox,
    clone_repository as snapshot_clone_repository,
    create_sandbox as snapshot_create_sandbox,
    create_snapshot as snapshot_create_snapshot,
    get_snapshot_context,
    setup_repository as snapshot_setup_repository,
)
from .create_snapshot.workflow import CreateSnapshotForRepositoryWorkflow
from .gateway_usage import TaskRunGatewayUsageWorkflow, reconcile_gateway_usage
from .orphaned_objects.workflow import DeleteOrphanedTaskObjectsWorkflow, delete_orphaned_task_objects
from .process_task.activities import (
    await_agent_server_ready,
    checkout_branch_in_sandbox,
    cleanup_sandbox,
    clone_repository_in_sandbox,
    collect_agent_shadow_result,
    complete_run_stream,
    complete_signal_spend,
    create_resume_snapshot,
    create_sandbox_for_repository,
    emit_progress_activity,
    enforce_self_driving_run_quota,
    execute_task_in_sandbox,
    forward_pending_user_message,
    get_sandbox_exit_reason,
    get_task_processing_context,
    inject_fresh_tokens_on_resume,
    invalidate_resume_snapshot,
    launch_agent_server,
    mark_repo_ready,
    materialize_context_layer_in_sandbox,
    persist_agent_memory,
    post_slack_update,
    prepare_sandbox_for_repository,
    read_sandbox_logs,
    refresh_sandbox_credentials,
    relay_agent_design_signals,
    relay_sandbox_events,
    relay_sandbox_events_deferred_completion,
    restore_sandbox_connection_state,
    run_wizard,
    send_followup_to_sandbox,
    start_agent_server,
    start_dev_stack_preview,
    switch_model_from_message,
    track_workflow_event,
    update_task_run_status,
    wait_dev_stack_preview,
)
from .process_task.activities.agent_egress import (
    await_agent_egress_git,
    await_agent_egress_github_api,
    cleanup_agent_egress,
    initialize_agent_egress_git_grant,
    prepare_agent_egress,
    probe_agent_egress,
    renew_agent_egress,
)
from .process_task.activities.feature_flags import is_slack_app_agent_design_enabled_for_task_activity
from .process_task.activities.get_pr_babysit_snapshot import get_pr_babysit_snapshot
from .process_task.activities.get_pr_context import get_pr_context
from .process_task.activities.mark_pr_ready import mark_pr_ready
from .process_task.activities.slack_agent_design import (
    append_slack_agent_design_steps,
    start_slack_agent_design_stream,
    stop_slack_agent_design_stream,
)
from .process_task.slack_agent_design_relay import SlackAgentDesignRelayWorkflow
from .process_task.workflow import ProcessTaskWorkflow
from .slack_relay import PostHogCodeAgentRelayWorkflow, relay_slack_message

if TYPE_CHECKING:
    from posthog.temporal.common.registration import ActivityDefinition

WORKFLOWS = [
    AgentEgressProbeWorkflow,
    TaskRunGatewayUsageWorkflow,
    ProcessTaskWorkflow,
    SlackAgentDesignRelayWorkflow,
    CreateSnapshotForRepositoryWorkflow,
    PostHogCodeAgentRelayWorkflow,
    BuildSandboxImageWorkflow,
    BakeDevStackImageWorkflow,
    ActivateDevStackImageWorkflow,
    DeleteOrphanedTaskObjectsWorkflow,
]

ACTIVITIES: list[ActivityDefinition] = [
    await_agent_egress_git,
    await_agent_egress_github_api,
    prepare_agent_egress,
    initialize_agent_egress_git_grant,
    renew_agent_egress,
    probe_agent_egress,
    cleanup_agent_egress,
    reconcile_gateway_usage,
    delete_orphaned_task_objects,
    # process_task activities
    get_task_processing_context,
    prepare_sandbox_for_repository,
    create_sandbox_for_repository,
    inject_fresh_tokens_on_resume,
    restore_sandbox_connection_state,
    invalidate_resume_snapshot,
    refresh_sandbox_credentials,
    clone_repository_in_sandbox,
    checkout_branch_in_sandbox,
    materialize_context_layer_in_sandbox,
    execute_task_in_sandbox,
    run_wizard,
    forward_pending_user_message,
    relay_agent_design_signals,
    relay_sandbox_events,
    relay_sandbox_events_deferred_completion,
    get_sandbox_exit_reason,
    create_resume_snapshot,
    persist_agent_memory,
    send_followup_to_sandbox,
    switch_model_from_message,
    start_agent_server,
    launch_agent_server,
    await_agent_server_ready,
    collect_agent_shadow_result,
    mark_repo_ready,
    read_sandbox_logs,
    cleanup_sandbox,
    complete_run_stream,
    emit_progress_activity,
    enforce_self_driving_run_quota,
    track_workflow_event,
    post_slack_update,
    start_dev_stack_preview,
    wait_dev_stack_preview,
    update_task_run_status,
    complete_signal_spend,
    get_pr_context,
    get_pr_babysit_snapshot,
    mark_pr_ready,
    relay_slack_message,
    is_slack_app_agent_design_enabled_for_task_activity,
    start_slack_agent_design_stream,
    append_slack_agent_design_steps,
    stop_slack_agent_design_stream,
    # create_snapshot activities
    get_snapshot_context,
    snapshot_create_sandbox,
    snapshot_clone_repository,
    snapshot_setup_repository,
    snapshot_create_snapshot,
    snapshot_cleanup_sandbox,
    # build_image activities
    scan_image_spec,
    build_and_publish_image,
    mark_image_build_failed,
    # bake_dev_stack_image activities
    bake_and_publish_dev_stack_image,
    activate_dev_stack_image,
]
