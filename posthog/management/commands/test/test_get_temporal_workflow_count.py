from types import SimpleNamespace

from unittest.mock import AsyncMock, patch

from django.core.management import call_command

from prometheus_client import CollectorRegistry


class FakeTemporalClient:
    def __init__(self, counts: dict[str, int]) -> None:
        self.counts = counts

    async def count_workflows(self, query: str) -> SimpleNamespace:
        return SimpleNamespace(count=self.counts[query])


def test_get_temporal_workflow_count_keeps_filtered_and_unfiltered_groups_apart(settings) -> None:
    settings.PROM_PUSHGATEWAY_ADDRESS = "pushgateway.example.com"
    client = FakeTemporalClient(
        {
            '`TaskQueue`="tasks-task-queue" AND `ExecutionStatus`="Running"': 7,
            '`TaskQueue`="tasks-task-queue" AND `ExecutionStatus`="Running" AND `WorkflowType`="process-task"': 3,
        }
    )
    gateway_groups: dict[tuple[str, tuple[tuple[str, str], ...]], CollectorRegistry] = {}

    def fake_push_to_gateway(
        gateway: str, job: str, registry: CollectorRegistry, grouping_key: dict[str, str] | None = None
    ) -> None:
        gateway_groups[(job, tuple(sorted((grouping_key or {}).items())))] = registry

    with (
        patch(
            "posthog.management.commands.get_temporal_workflow_count.connect",
            new=AsyncMock(return_value=client),
        ),
        patch("posthog.management.commands.get_temporal_workflow_count.push_to_gateway", new=fake_push_to_gateway),
    ):
        for extra_args in ([], ["--workflow-type", "process-task"]):
            call_command(
                "get_temporal_workflow_count",
                "--task-queue",
                "tasks-task-queue",
                "--gauge",
                "tasks_task_queue_running_workflows",
                *extra_args,
            )

    unfiltered_group = ("get_temporal_workflow_count_tasks-task-queue", ())
    filtered_group = (
        "get_temporal_workflow_count_by_type",
        (("task_queue", "tasks-task-queue"), ("workflow_type", "process-task")),
    )
    assert set(gateway_groups) == {unfiltered_group, filtered_group}
    assert (
        gateway_groups[unfiltered_group].get_sample_value(
            "tasks_task_queue_running_workflows", {"task_queue": "tasks-task-queue", "status": "running"}
        )
        == 7
    )
    assert (
        gateway_groups[filtered_group].get_sample_value(
            "tasks_task_queue_running_workflows",
            {"task_queue": "tasks-task-queue", "status": "running", "workflow_type": "process-task"},
        )
        == 3
    )
