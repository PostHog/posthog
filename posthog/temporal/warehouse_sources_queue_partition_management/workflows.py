from datetime import timedelta

import temporalio.workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError

from posthog.temporal.common.base import PostHogWorkflow

with temporalio.workflow.unsafe.imports_passed_through():
    from posthog.temporal.warehouse_sources_queue_partition_management.activities import (
        manage_warehouse_sources_queue_partitions,
    )
    from posthog.temporal.warehouse_sources_queue_partition_management.types import (
        ManagePartitionsActivityInput,
        PartitionManagementInput,
    )

# A partition DDL gives up after a few seconds when a long read holds a lock on the parent table.
# A recurring reader, such as an hourly import of the queue tables, can hold that lock at the
# scheduled time every day. Later attempts in its gaps keep one collision from costing a whole day.
RUN_ATTEMPTS = 6
RUN_RETRY_DELAY = timedelta(minutes=20)


@temporalio.workflow.defn(name="warehouse-sources-queue-partition-management")
class WarehouseSourcesQueuePartitionManagementWorkflow(PostHogWorkflow):
    @staticmethod
    def parse_inputs(inputs: list[str]) -> PartitionManagementInput:
        return PartitionManagementInput.model_validate_json(inputs[0]) if inputs else PartitionManagementInput()

    @temporalio.workflow.run
    async def run(self, inputs: PartitionManagementInput) -> dict:
        attempts = RUN_ATTEMPTS if temporalio.workflow.patched("partition-run-retry-later-2026-12") else 1
        for attempt in range(1, attempts + 1):
            is_last_attempt = attempt == attempts
            result = await temporalio.workflow.execute_activity(
                manage_warehouse_sources_queue_partitions,
                ManagePartitionsActivityInput(alert_on_failure=is_last_attempt),
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            if result["success"]:
                return result
            if not is_last_attempt:
                await temporalio.workflow.sleep(RUN_RETRY_DELAY)

        # Non-retryable: the activity already posted any Slack alert, so a schedule retry would post it again.
        raise ApplicationError(
            f"Partition management finished with {len(result['errors'])} error(s) after {attempts} attempt(s)",
            result["errors"],
            non_retryable=True,
        )
