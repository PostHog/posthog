"""Backfill existing prepared data-import tables into Gigahog after dual-warehouse activation."""

from __future__ import annotations

import json
import uuid
import typing
import asyncio
import datetime as dt
import dataclasses

from django.conf import settings
from django.db import close_old_connections

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError

from posthog.models import Team
from posthog.sync import database_sync_to_async
from posthog.temporal.common.base import PostHogWorkflow
from posthog.temporal.common.logger import get_logger

from products.managed_warehouse.backend.backfill_trino import hoglake_sidecar_ready_for, trino_backend_for
from products.managed_warehouse.backend.facade.contracts import CPUnavailableError
from products.managed_warehouse.backend.temporal.ducklake_register_data_imports_workflow import (
    DuckLakeRegisterDataImportsInputs,
    DuckLakeRegisterDataImportsWorkflow,
    build_register_data_imports_workflow_id,
)
from products.warehouse_sources.backend.facade.ducklake import list_prepared_import_schemas

LOGGER = get_logger(__name__)


@dataclasses.dataclass(frozen=True)
class BackfillGigahogImportsInputs:
    organization_id: str
    team_ids: list[int] | None = None
    max_concurrency: int = 4

    @property
    def properties_to_log(self) -> dict[str, typing.Any]:
        return {
            "organization_id": self.organization_id,
            "team_ids": self.team_ids,
            "max_concurrency": self.max_concurrency,
        }


@dataclasses.dataclass(frozen=True)
class GigahogBackfillCandidate:
    team_id: int
    schema_id: str
    prepared_queryable_folder: str
    destination: typing.Literal["gigahog"] | None = None


def _list_candidates_sync(
    inputs: BackfillGigahogImportsInputs, *, destination: typing.Literal["gigahog"] | None
) -> list[GigahogBackfillCandidate]:
    teams_qs = Team.objects.filter(organization_id=inputs.organization_id)
    if inputs.team_ids is not None:
        teams_qs = teams_qs.filter(id__in=inputs.team_ids)
    resolved_team_ids = list(teams_qs.values_list("id", flat=True))
    if not resolved_team_ids:
        return []

    return [
        GigahogBackfillCandidate(
            team_id=team_id,
            schema_id=schema_id,
            prepared_queryable_folder=folder,
            destination=destination,
        )
        for team_id, schema_id, folder in list_prepared_import_schemas(resolved_team_ids)
    ]


@activity.defn
async def list_gigahog_backfill_candidates_activity(
    inputs: BackfillGigahogImportsInputs,
) -> list[GigahogBackfillCandidate]:
    """Resolve whether an organization uses Hoglake or dual-warehouse and list active prepared import schemas."""
    if not settings.TEST:
        await database_sync_to_async(close_old_connections)()

    try:
        backend = await asyncio.to_thread(trino_backend_for, inputs.organization_id, use_cache=False)
        sidecar_ready = (
            False
            if backend == "hoglake"
            else await asyncio.to_thread(hoglake_sidecar_ready_for, inputs.organization_id, use_cache=False)
        )
    except CPUnavailableError as error:
        raise ApplicationError(str(error), non_retryable=False) from error

    if backend == "hoglake":
        destination: typing.Literal["gigahog"] | None = None
    elif sidecar_ready:
        destination = "gigahog"
    else:
        raise ApplicationError(
            "Organization does not have an active Hoglake or dual-warehouse sidecar",
            non_retryable=True,
        )

    return await database_sync_to_async(_list_candidates_sync)(inputs, destination=destination)


@workflow.defn(name="gigahog-backfill-imports")
class BackfillGigahogImportsWorkflow(PostHogWorkflow):
    @staticmethod
    def parse_inputs(inputs: list[str]) -> BackfillGigahogImportsInputs:
        loaded = json.loads(inputs[0])
        return BackfillGigahogImportsInputs(
            organization_id=str(loaded["organization_id"]),
            team_ids=loaded.get("team_ids"),
            max_concurrency=int(loaded.get("max_concurrency", 4)),
        )

    @workflow.run
    async def run(self, inputs: BackfillGigahogImportsInputs) -> int:
        logger = LOGGER.bind(**inputs.properties_to_log)
        if workflow.in_workflow():
            logger = logger.bind(workflow_id=workflow.info().workflow_id)
        logger.info("Starting BackfillGigahogImportsWorkflow")

        candidates = await workflow.execute_activity(
            list_gigahog_backfill_candidates_activity,
            inputs,
            task_queue=settings.WAREHOUSE_CONTROL_TASK_QUEUE,
            start_to_close_timeout=dt.timedelta(minutes=2),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        if not candidates:
            logger.info("No Gigahog backfill candidates found")
            return 0

        run_suffix = workflow.info().run_id[:8] if workflow.in_workflow() else "manual"
        job_id = f"backfill-{run_suffix}"
        semaphore = asyncio.Semaphore(max(1, inputs.max_concurrency))

        async def _register_candidate(candidate: GigahogBackfillCandidate) -> int:
            async with semaphore:
                workflow_id = build_register_data_imports_workflow_id(
                    team_id=candidate.team_id,
                    schema_id=candidate.schema_id,
                    destination=candidate.destination,
                )
                try:
                    await workflow.execute_child_workflow(
                        DuckLakeRegisterDataImportsWorkflow.run,
                        DuckLakeRegisterDataImportsInputs(
                            team_id=candidate.team_id,
                            job_id=job_id,
                            schema_id=uuid.UUID(candidate.schema_id),
                            prepared_queryable_folder=candidate.prepared_queryable_folder,
                            destination=candidate.destination,
                        ),
                        id=workflow_id,
                        task_queue=settings.WAREHOUSE_CONTROL_TASK_QUEUE,
                    )
                    return 1
                except WorkflowAlreadyStartedError:
                    logger.info(
                        "Skipping Gigahog backfill candidate already running",
                        team_id=candidate.team_id,
                        schema_id=candidate.schema_id,
                        workflow_id=workflow_id,
                    )
                    return 0

        results = await asyncio.gather(*(_register_candidate(candidate) for candidate in candidates))
        completed = sum(results)
        logger.info("Finished BackfillGigahogImportsWorkflow", candidate_count=len(candidates), completed=completed)
        return completed
