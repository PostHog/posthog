import uuid
import logging
import datetime as dt
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest

from django.db import OperationalError
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.signals import connection_created

from asgiref.sync import sync_to_async
from prometheus_client import REGISTRY
from pydantic import BaseModel
from pytest_django.fixtures import Settings as DjangoSettings
from temporalio import activity, workflow
from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from posthog.models import Organization, Team
from posthog.organization_admission import admission as organization_admission
from posthog.organization_admission.admission import OrganizationAdmission
from posthog.temporal.common.interceptor import is_task_queue_supported
from posthog.temporal.common.worker import create_worker, get_free_port, interceptor_classes
from posthog.test.waiting import wait_until

OUTCOMES = ("admitted", "would_skip", "unresolved", "unavailable", "error")
PROBE_ACTIVITIES = ("tenant_probe_activity", "pydantic_probe_activity", "bare_probe_activity")


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@dataclass(frozen=True)
class ProbeInput:
    value: str
    team_id: int | None = None
    organization_id: str | None = None


class PydanticProbeInput(BaseModel):
    value: str
    team_id: int | None = None
    organization_id: str | None = None


@activity.defn
async def tenant_probe_activity(inputs: ProbeInput) -> str:
    return f"ran {inputs.value}"


@activity.defn
async def pydantic_probe_activity(inputs: PydanticProbeInput) -> str:
    return f"ran {inputs.value}"


@activity.defn
async def bare_probe_activity(value: str) -> str:
    return f"ran {value}"


@workflow.defn(name="organization-admission-probe")
class AdmissionProbeWorkflow:
    @workflow.run
    async def run(self, inputs: ProbeInput) -> list[str]:
        timeout = dt.timedelta(seconds=10)
        typed = PydanticProbeInput(value=inputs.value, team_id=inputs.team_id, organization_id=inputs.organization_id)
        return [
            await workflow.execute_activity(tenant_probe_activity, inputs, start_to_close_timeout=timeout),
            await workflow.execute_activity(pydantic_probe_activity, typed, start_to_close_timeout=timeout),
            await workflow.execute_activity(bare_probe_activity, inputs.value, start_to_close_timeout=timeout),
        ]


class ReadBoundary:
    def __init__(self) -> None:
        self.reads = 0
        self.statements = 0
        self.connections = 0
        self.fail = False
        self.release = threading.Event()
        self.release.set()
        self.held = threading.Event()

    def __call__(self, execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]) -> Any:
        self.statements += 1
        if 'FROM "posthog_organization"' in sql:
            self.reads += 1
            if not self.release.is_set():
                self.held.set()
                self.release.wait()
            if self.fail:
                raise OperationalError("postgres is down")
        return execute(sql, params, many, context)

    def hold(self) -> None:
        self.held.clear()
        self.release.clear()


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> Iterator[ReadBoundary]:
    caplog.set_level(logging.INFO, logger="temporalio.activity")
    caplog.set_level(logging.INFO, logger="temporalio.workflow")
    admission = OrganizationAdmission(clock=FakeClock(), refresh_interval=0.1)
    monkeypatch.setattr(organization_admission, "ORGANIZATION_ADMISSION", admission)
    boundary = ReadBoundary()

    def on_any_connection(sender: object, connection: BaseDatabaseWrapper, **kwargs: Any) -> None:
        boundary.connections += 1
        connection.execute_wrappers.append(boundary)

    connection_created.connect(on_any_connection, weak=False)
    yield boundary
    boundary.release.set()
    admission.stop_reloading()
    connection_created.disconnect(on_any_connection)


@pytest.fixture
def pydantic_client(temporal_client: Client) -> Client:
    config = temporal_client.config()
    config["data_converter"] = pydantic_data_converter
    return Client(**config)


def _checks(task_queue: str, activity_type: str) -> dict[str, float]:
    counts = {
        outcome: REGISTRY.get_sample_value(
            "temporal_organization_admission_checks_total",
            {"task_queue": task_queue, "activity_type": activity_type, "outcome": outcome},
        )
        for outcome in OUTCOMES
    }
    return {outcome: count for outcome, count in counts.items() if count}


def _refreshes(outcome: str) -> float:
    return REGISTRY.get_sample_value("temporal_organization_admission_refreshes_total", {"outcome": outcome}) or 0.0


async def _refreshed(times: int = 1, outcome: str = "succeeded") -> None:
    target = _refreshes(outcome) + times
    await sync_to_async(wait_until)(lambda: _refreshes(outcome) >= target)


@asynccontextmanager
async def _probe_worker(client: Client) -> AsyncIterator[str]:
    task_queue = f"admission-{uuid.uuid4()}"
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[AdmissionProbeWorkflow],
        activities=[tenant_probe_activity, pydantic_probe_activity, bare_probe_activity],
        interceptors=[cls() for cls in interceptor_classes() if is_task_queue_supported(task_queue, cls)],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        yield task_queue


async def _run_probe(client: Client, task_queue: str, inputs: ProbeInput) -> tuple[list[str], list[dict]]:
    before = [_checks(task_queue, activity_type) for activity_type in PROBE_ACTIVITIES]
    result = await client.execute_workflow(
        AdmissionProbeWorkflow.run,
        inputs,
        id=str(uuid.uuid4()),
        task_queue=task_queue,
        execution_timeout=dt.timedelta(seconds=30),
    )
    after = [_checks(task_queue, activity_type) for activity_type in PROBE_ACTIVITIES]
    return result, [
        {outcome: count - earlier.get(outcome, 0) for outcome, count in later.items() if count != earlier.get(outcome)}
        for earlier, later in zip(before, after, strict=True)
    ]


async def _team_in_organization(is_active: bool | None) -> Team:
    organization = await sync_to_async(Organization.objects.create)(name="Admission probe org", is_active=is_active)
    return await sync_to_async(Team.objects.create)(organization=organization, name="Admission probe team")


async def _set_active(team: Team, is_active: bool) -> None:
    await sync_to_async(Organization.objects.filter(id=team.organization_id).update)(is_active=is_active)


RAN = ["ran x", "ran x", "ran x"]


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "is_active,by_organization,expected",
    [
        (True, False, "admitted"),
        (None, False, "admitted"),
        (False, False, "would_skip"),
        (False, True, "would_skip"),
        (True, True, "admitted"),
    ],
)
async def test_shadow_counts_each_activity_and_leaves_its_result(
    pydantic_client: Client,
    settings: DjangoSettings,
    reads: ReadBoundary,
    is_active: bool | None,
    by_organization: bool,
    expected: str,
) -> None:
    settings.TEMPORAL_ORGANIZATION_ADMISSION_MODE = "shadow"
    team = await _team_in_organization(is_active)
    inputs = (
        ProbeInput(value="x", organization_id=str(team.organization_id))
        if by_organization
        else ProbeInput(value="x", team_id=team.id)
    )

    async with _probe_worker(pydantic_client) as task_queue:
        await _refreshed()
        result, checks = await _run_probe(pydantic_client, task_queue, inputs)

    assert result == RAN
    assert checks == [{expected: 1}, {expected: 1}, {"unresolved": 1}]


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_a_running_worker_reloads_the_set_without_any_activity(
    pydantic_client: Client, settings: DjangoSettings, reads: ReadBoundary
) -> None:
    settings.TEMPORAL_ORGANIZATION_ADMISSION_MODE = "shadow"
    team = await _team_in_organization(is_active=True)

    async with _probe_worker(pydantic_client) as task_queue:
        await _refreshed()
        await _set_active(team, False)
        await _refreshed(times=2)
        _, checks = await _run_probe(pydantic_client, task_queue, ProbeInput(value="x", team_id=team.id))

    assert checks[0] == {"would_skip": 1}


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_an_activity_never_waits_for_a_pending_read(
    pydantic_client: Client, settings: DjangoSettings, reads: ReadBoundary
) -> None:
    settings.TEMPORAL_ORGANIZATION_ADMISSION_MODE = "shadow"
    team = await _team_in_organization(is_active=True)
    inputs = ProbeInput(value="x", team_id=team.id)

    reads.hold()
    async with _probe_worker(pydantic_client) as task_queue:
        assert await sync_to_async(reads.held.wait)(10)
        cold_result, cold = await _run_probe(pydantic_client, task_queue, inputs)
        reads.release.set()
        await _refreshed()

        reads.hold()
        assert await sync_to_async(reads.held.wait)(10)
        await _set_active(team, False)
        warm_result, warm = await _run_probe(pydantic_client, task_queue, inputs)
        reads.release.set()
        await _refreshed()
        _, reloaded = await _run_probe(pydantic_client, task_queue, inputs)

    assert (cold_result, warm_result) == (RAN, RAN)
    assert cold[0] == {"unavailable": 1}
    assert warm[0] == {"admitted": 1}
    assert reloaded[0] == {"would_skip": 1}


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_shadow_runs_the_activity_when_postgres_fails(
    pydantic_client: Client, settings: DjangoSettings, reads: ReadBoundary, capfd: pytest.CaptureFixture
) -> None:
    settings.TEMPORAL_ORGANIZATION_ADMISSION_MODE = "shadow"
    reads.fail = True

    async with _probe_worker(pydantic_client) as task_queue:
        await _refreshed(outcome="failed")
        result, checks = await _run_probe(pydantic_client, task_queue, ProbeInput(value="x", team_id=42))

    assert result == RAN
    assert checks[0] == {"unavailable": 1}
    assert "organization_admission" not in capfd.readouterr().out


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_off_reads_nothing_and_counts_nothing(
    pydantic_client: Client, settings: DjangoSettings, reads: ReadBoundary
) -> None:
    settings.TEMPORAL_ORGANIZATION_ADMISSION_MODE = "off"

    async with _probe_worker(pydantic_client) as task_queue:
        result, checks = await _run_probe(pydantic_client, task_queue, ProbeInput(value="x", team_id=42))

    assert result == RAN
    assert checks == [{}, {}, {}]
    assert (reads.connections, reads.statements) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["enforce", "Shadow"])
async def test_worker_refuses_an_unknown_mode(settings: DjangoSettings, mode: str) -> None:
    settings.TEMPORAL_ORGANIZATION_ADMISSION_MODE = mode

    with pytest.raises(ValueError):
        await create_worker(
            settings.TEMPORAL_HOST,
            int(settings.TEMPORAL_PORT),
            metrics_port=get_free_port(),
            namespace=settings.TEMPORAL_NAMESPACE,
            task_queue=f"admission-{uuid.uuid4()}",
            workflows=[AdmissionProbeWorkflow],
            activities=[tenant_probe_activity, pydantic_probe_activity, bare_probe_activity],
        )
