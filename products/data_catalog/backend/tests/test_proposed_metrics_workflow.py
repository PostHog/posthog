import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta

import pytest
from unittest.mock import patch

import pytest_asyncio
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from products.data_catalog.backend.logic.metric_suggestions import SuggestionRun
from products.data_catalog.backend.logic.proposed_metrics_gate import ComputeListUnavailable
from products.data_catalog.backend.temporal.proposed_metrics.activities import list_proposed_metrics_teams
from products.data_catalog.backend.temporal.proposed_metrics.types import ProposedMetricsInput, SuggestTeamInput
from products.data_catalog.backend.temporal.proposed_metrics.workflows import DataCatalogProposedMetricsWorkflow

QUEUE = "test-data-catalog-proposed-metrics"


@pytest_asyncio.fixture
async def environment() -> AsyncIterator[WorkflowEnvironment]:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        yield env


@pytest.mark.parametrize(
    "team_ids,ran,expected",
    [
        (None, [1, 2, 3], {"teams": 3, "suggested": 1, "skipped": 1, "failed": 1, "draft_failures": 3}),
        # Team 7 is not on the compute list, so a start that names it does not run it.
        ([2, 7], [2], {"teams": 2, "suggested": 1, "skipped": 1, "failed": 0, "draft_failures": 3}),
    ],
)
@pytest.mark.asyncio
async def test_a_failed_team_does_not_stop_the_proposed_metrics_run_and_only_eligible_teams_run(
    environment: WorkflowEnvironment, team_ids: list[int] | None, ran: list[int], expected: dict[str, int]
) -> None:
    windows: set[tuple[datetime, datetime]] = set()
    teams_run: list[int] = []

    @activity.defn(name="data-catalog-proposed-metrics-list-teams")
    async def list_teams() -> list[int]:
        return [1, 2, 3]

    @activity.defn(name="data-catalog-proposed-metrics-suggest-for-team")
    async def suggest(input: SuggestTeamInput) -> SuggestionRun:
        windows.add((input.window_start, input.window_end))
        teams_run.append(input.team_id)
        if input.team_id == 1:
            raise ApplicationError("ClickHouse refused the query.", non_retryable=True)
        if input.team_id == 3:
            return SuggestionRun(skipped=True)
        return SuggestionRun(skipped=False, drafted=4, proposals=2, draft_failures=3)

    async with Worker(
        environment.client,
        task_queue=QUEUE,
        workflows=[DataCatalogProposedMetricsWorkflow],
        activities=[list_teams, suggest],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        result = await environment.client.execute_workflow(
            DataCatalogProposedMetricsWorkflow.run,
            ProposedMetricsInput(team_ids=team_ids),
            id=f"test-{uuid.uuid4()}",
            task_queue=QUEUE,
            execution_timeout=timedelta(days=1),
        )

    assert (result, teams_run) == (expected, ran)
    # Every team of one run reads the same window.
    [(start, end)] = windows
    assert end - start == timedelta(days=ProposedMetricsInput().lookback_days)


@pytest.mark.asyncio
async def test_an_unreadable_compute_list_fails_the_run_instead_of_taking_no_team() -> None:
    with patch(
        "products.data_catalog.backend.temporal.proposed_metrics.activities.teams_due_for_proposed_metrics",
        side_effect=ComputeListUnavailable("The payload is not an object with an organization_ids list."),
    ):
        with pytest.raises(ApplicationError) as raised:
            await ActivityEnvironment().run(list_proposed_metrics_teams)

    assert raised.value.non_retryable
