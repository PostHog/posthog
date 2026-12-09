import uuid

import pytest
from unittest.mock import AsyncMock, MagicMock

from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError

from products.managed_warehouse.backend.temporal import gigahog_backfill as backfill_module
from products.managed_warehouse.backend.temporal.gigahog_backfill import (
    BackfillGigahogImportsInputs,
    BackfillGigahogImportsWorkflow,
    GigahogBackfillCandidate,
    list_gigahog_backfill_candidates_activity,
)
from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSchema, ExternalDataSource


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("backend", "sidecar_ready", "expected_destination"),
    [
        ("hoglake", False, None),
        ("ducklake", True, "gigahog"),
        ("ducklake", False, "error"),
    ],
)
async def test_list_gigahog_backfill_candidates_activity(
    ateam, monkeypatch, backend: str, sidecar_ready: bool, expected_destination
) -> None:
    monkeypatch.setattr(backfill_module, "trino_backend_for", lambda org_id, use_cache=False: backend)
    monkeypatch.setattr(backfill_module, "hoglake_sidecar_ready_for", lambda org_id, use_cache=False: sidecar_ready)

    source = await ExternalDataSource.objects.acreate(
        team=ateam, source_id="src", connection_id="conn", source_type="Postgres", status="Running"
    )
    folder = "customers__query_1234567890_abcdef12"
    table = await DataWarehouseTable.objects.acreate(
        team=ateam,
        name="customers",
        format="Delta",
        url_pattern="s3://bucket/path",
        external_data_source=source,
        queryable_folder=folder,
    )
    active_schema = await ExternalDataSchema.objects.acreate(
        team=ateam, name="customers", source=source, table=table, should_sync=True
    )
    await ExternalDataSchema.objects.acreate(team=ateam, name="paused", source=source, table=table, should_sync=False)

    inputs = BackfillGigahogImportsInputs(organization_id=str(ateam.organization_id))
    if expected_destination == "error":
        with pytest.raises(ApplicationError) as exc_info:
            await list_gigahog_backfill_candidates_activity(inputs)
        assert exc_info.value.non_retryable is True
        return

    candidates = await list_gigahog_backfill_candidates_activity(inputs)
    assert candidates == [
        GigahogBackfillCandidate(
            team_id=ateam.id,
            schema_id=str(active_schema.id),
            prepared_queryable_folder=folder,
            destination=expected_destination,
        )
    ]


@pytest.mark.asyncio
async def test_backfill_gigahog_imports_workflow_skips_already_running(monkeypatch) -> None:
    s1 = str(uuid.uuid4())
    s2 = str(uuid.uuid4())
    candidates = [
        GigahogBackfillCandidate(team_id=1, schema_id=s1, prepared_queryable_folder="f1", destination="gigahog"),
        GigahogBackfillCandidate(team_id=1, schema_id=s2, prepared_queryable_folder="f2", destination="gigahog"),
    ]
    execute_activity = AsyncMock(return_value=candidates)
    execute_child = AsyncMock(
        side_effect=[
            None,
            WorkflowAlreadyStartedError(workflow_id="w2", workflow_type="ducklake-register.data-imports"),
        ]
    )
    monkeypatch.setattr(backfill_module.workflow, "execute_activity", execute_activity)
    monkeypatch.setattr(backfill_module.workflow, "execute_child_workflow", execute_child)
    monkeypatch.setattr(backfill_module.workflow, "in_workflow", lambda: True)
    monkeypatch.setattr(backfill_module.workflow, "info", lambda: MagicMock(workflow_id="bf-1", run_id="run-12345678"))

    completed = await BackfillGigahogImportsWorkflow().run(BackfillGigahogImportsInputs(organization_id="org-1"))

    assert completed == 1
    assert execute_child.await_count == 2
