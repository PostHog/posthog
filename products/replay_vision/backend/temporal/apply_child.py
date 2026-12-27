"""Starting one apply-scanner run from a parent workflow, shared by the sweep and backfill workflows."""

import temporalio.workflow as wf
from temporalio.common import SearchAttributePair, TypedSearchAttributes, WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from posthog.temporal.common.search_attributes import (
    POSTHOG_SCANNER_ID_KEY,
    POSTHOG_SESSION_RECORDING_ID_KEY,
    POSTHOG_TEAM_ID_KEY,
)

with wf.unsafe.imports_passed_through():
    from django.conf import settings

from products.replay_vision.backend.core.constants import (
    APPLY_SCANNER_EXECUTION_TIMEOUT,
    APPLY_SCANNER_WORKFLOW_NAME,
    build_apply_scanner_workflow_id,
)
from products.replay_vision.backend.temporal.types import ApplyScannerInputs


async def start_apply_scanner_child(inputs: ApplyScannerInputs) -> None:
    """Start the (scanner, session) run as an abandoned child, skipping one that is already running.

    Every argument here is part of the parent's command history, so a change to one needs a `workflow.patched` gate.
    """
    try:
        await wf.start_child_workflow(
            APPLY_SCANNER_WORKFLOW_NAME,
            inputs,
            id=build_apply_scanner_workflow_id(inputs.scanner_id, inputs.session_id),
            task_queue=settings.REPLAY_VISION_TASK_QUEUE,
            id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
            parent_close_policy=wf.ParentClosePolicy.ABANDON,
            execution_timeout=APPLY_SCANNER_EXECUTION_TIMEOUT,
            search_attributes=TypedSearchAttributes(
                search_attributes=[
                    SearchAttributePair(key=POSTHOG_TEAM_ID_KEY, value=inputs.team_id),
                    SearchAttributePair(key=POSTHOG_SESSION_RECORDING_ID_KEY, value=inputs.session_id),
                    SearchAttributePair(key=POSTHOG_SCANNER_ID_KEY, value=str(inputs.scanner_id)),
                ]
            ),
        )
    except WorkflowAlreadyStartedError:
        pass
