from typing import TYPE_CHECKING

from .docs_feedback_workflow import DocsFeedbackWorkflow, take_docs_feedback_activity
from .docs_queue_workflow import DocsQueueWorkflow, is_run_in_flight_activity, launch_queued_requests_activity
from .merge_workflow import MergeCheckWorkflow, run_merge_check_activity, tell_docs_check_waiters_activity
from .publish_workflow import (
    PublishWorkflow,
    StartHeldRequestsWorkflow,
    publish_docs_pull_request_activity,
    settle_publication_activity,
    start_held_requests_activity,
)
from .pull_request_workflow import WriterPullRequestWorkflow, settle_pull_request_activity
from .reconcile_workflow import (
    DocsReconcileWorkflow,
    MergeReconcileWorkflow,
    reconcile_docs_activity,
    reconcile_merged_pull_requests_activity,
)

if TYPE_CHECKING:
    from posthog.temporal.common.registration import ActivityDefinition

WORKFLOWS = [
    PublishWorkflow,
    MergeCheckWorkflow,
    MergeReconcileWorkflow,
    DocsReconcileWorkflow,
    WriterPullRequestWorkflow,
    StartHeldRequestsWorkflow,
    DocsFeedbackWorkflow,
    DocsQueueWorkflow,
]
ACTIVITIES: list[ActivityDefinition] = [
    publish_docs_pull_request_activity,
    settle_publication_activity,
    run_merge_check_activity,
    tell_docs_check_waiters_activity,
    reconcile_merged_pull_requests_activity,
    reconcile_docs_activity,
    settle_pull_request_activity,
    start_held_requests_activity,
    take_docs_feedback_activity,
    launch_queued_requests_activity,
    is_run_in_flight_activity,
]
