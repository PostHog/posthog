import asyncio
import datetime as dt
from typing import Any

import pytest

from django.test import override_settings
from django.test.client import Client as HttpClient

from asgiref.sync import async_to_sync
from rest_framework import status
from temporalio.client import (
    Client as TemporalClient,
    WorkflowFailureError,
)
from temporalio.exceptions import ActivityError, ApplicationError, RetryState

from posthog.models import Team, User
from posthog.temporal.common.schedule import describe_schedule

from products.batch_exports.backend.models.batch_export import BatchExportBackfill
from products.batch_exports.backend.service import BackfillBatchExportInputs, batch_export_delete_schedule
from products.batch_exports.backend.tests.api.operations import (
    create_batch_export_ok,
    get_batch_export_ok,
    pause_batch_export,
    pause_batch_export_ok,
    unpause_batch_export,
    unpause_batch_export_ok,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("temporal_worker", "cleanup"),
]


def test_pause_and_unpause_batch_export(client: HttpClient, temporal, organization, team, user, s3_batch_export_data):
    """Test pausing and unpausing a BatchExport."""

    client.force_login(user)
    batch_export = create_batch_export_ok(
        client,
        team.pk,
        s3_batch_export_data,
    )

    assert batch_export["paused"] is False
    schedule_desc = describe_schedule(temporal, batch_export["id"])
    assert schedule_desc.schedule.state.paused is False

    batch_export_id = batch_export["id"]

    pause_batch_export_ok(client, team.pk, batch_export_id)
    data = get_batch_export_ok(client, team.pk, batch_export_id)

    assert data["paused"] is True
    schedule_desc = describe_schedule(temporal, data["id"])
    assert schedule_desc.schedule.state.paused is True

    unpause_batch_export_ok(client, team.pk, batch_export_id)

    data = get_batch_export_ok(client, team.pk, batch_export_id)

    assert data["paused"] is False
    schedule_desc = describe_schedule(temporal, data["id"])
    assert schedule_desc.schedule.state.paused is False


def test_cannot_pause_and_unpause_batch_exports_of_other_organizations(
    client: HttpClient, temporal, organization, team, user, s3_batch_export_data
):
    from posthog.api.test.test_team import create_team
    from posthog.api.test.test_user import create_user

    from products.batch_exports.backend.tests.api.fixtures import create_organization

    other_organization = create_organization("Other Test Org")
    create_team(other_organization)
    other_user = create_user("another-test@user.com", "Another Test User", other_organization)
    client.force_login(user)
    batch_export = create_batch_export_ok(
        client,
        team.pk,
        s3_batch_export_data,
    )

    batch_export_id = batch_export["id"]

    client.force_login(other_user)
    response = pause_batch_export(client, team.pk, batch_export_id)
    assert response.status_code == 403, response.json()

    # Make sure it's still running
    client.force_login(user)
    data = get_batch_export_ok(client, team.pk, batch_export_id)
    assert data["paused"] is False

    schedule_desc = describe_schedule(temporal, data["id"])
    assert schedule_desc.schedule.state.paused is False

    # Now pause it for real, as the correct user
    pause_batch_export_ok(client, team.pk, batch_export_id)

    # Now check we can't unpause it as the other user.
    client.force_login(other_user)
    response = unpause_batch_export(client, team.pk, batch_export_id)
    assert response.status_code == 403, response.json()

    # Make sure it's still paused
    client.force_login(user)
    data = get_batch_export_ok(client, team.pk, batch_export_id)
    assert data["paused"] is True
    schedule_desc = describe_schedule(temporal, data["id"])
    assert schedule_desc.schedule.state.paused is True


def test_pause_and_unpause_are_partitioned_by_team_id(
    client: HttpClient, temporal, organization, team, user, s3_batch_export_data
):
    from posthog.api.test.test_team import create_team

    other_team = create_team(organization)
    client.force_login(user)
    batch_export = create_batch_export_ok(
        client,
        team.pk,
        s3_batch_export_data,
    )

    batch_export_id = batch_export["id"]

    # True pausing using the other team
    response = pause_batch_export(client, other_team.pk, batch_export_id)
    assert response.status_code == 404, response.json()

    # Make sure it's still running
    data = get_batch_export_ok(client, team.pk, batch_export_id)
    assert data["paused"] is False

    schedule_desc = describe_schedule(temporal, data["id"])
    assert schedule_desc.schedule.state.paused is False

    # Now pause it for real, as the correct team
    pause_batch_export_ok(client, team.pk, batch_export_id)

    # Now check we can't unpause it as the other team.
    response = unpause_batch_export(client, other_team.pk, batch_export_id)
    assert response.status_code == 404, response.json()

    # Make sure it's still paused
    data = get_batch_export_ok(client, team.pk, batch_export_id)
    assert data["paused"] is True
    schedule_desc = describe_schedule(temporal, data["id"])
    assert schedule_desc.schedule.state.paused is True


def test_pause_batch_export_that_is_already_paused(
    client: HttpClient, temporal, organization, team, user, s3_batch_export_data
):
    """Test pausing a BatchExport that is already paused doesn't actually do anything."""

    client.force_login(user)
    batch_export = create_batch_export_ok(
        client,
        team.pk,
        s3_batch_export_data,
    )

    assert batch_export["paused"] is False
    schedule_desc = describe_schedule(temporal, batch_export["id"])
    assert schedule_desc.schedule.state.paused is False

    batch_export_id = batch_export["id"]

    pause_batch_export_ok(client, team.pk, batch_export_id)
    data = get_batch_export_ok(client, team.pk, batch_export_id)

    last_updated_at = data["last_updated_at"]

    assert last_updated_at > batch_export["last_updated_at"]
    assert data["paused"] is True
    schedule_desc = describe_schedule(temporal, data["id"])
    assert schedule_desc.schedule.state.paused is True

    pause_batch_export_ok(client, team.pk, batch_export_id)
    data = get_batch_export_ok(client, team.pk, batch_export_id)

    assert last_updated_at == data["last_updated_at"]


def test_unpause_batch_export_that_is_already_unpaused(
    client: HttpClient, temporal, organization, team, user, s3_batch_export_data
):
    """Test unpausing a BatchExport that is already unpaused doesn't actually do anything."""

    client.force_login(user)
    batch_export = create_batch_export_ok(
        client,
        team.pk,
        s3_batch_export_data,
    )

    assert batch_export["paused"] is False
    schedule_desc = describe_schedule(temporal, batch_export["id"])
    assert schedule_desc.schedule.state.paused is False

    batch_export_id = batch_export["id"]
    last_updated_at = batch_export["last_updated_at"]

    unpause_batch_export_ok(client, team.pk, batch_export_id)
    data = get_batch_export_ok(client, team.pk, batch_export_id)

    assert last_updated_at == data["last_updated_at"]


def test_pause_non_existent_batch_export(client: HttpClient, temporal, organization, team, user, s3_batch_export_data):
    """Test pausing a BatchExport that doesn't exist."""

    client.force_login(user)
    batch_export = create_batch_export_ok(
        client,
        team.pk,
        s3_batch_export_data,
    )

    assert batch_export["paused"] is False
    schedule_desc = describe_schedule(temporal, batch_export["id"])
    assert schedule_desc.schedule.state.paused is False

    batch_export_delete_schedule(temporal, batch_export["id"])

    batch_export_id = batch_export["id"]
    resp = pause_batch_export(client, team.pk, batch_export_id)
    assert resp.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db(transaction=True)
@override_settings(BATCH_EXPORT_MAX_CONCURRENT_BACKFILLS_PER_TEAM=1)
def test_unpause_resumes_schedule_even_when_temporal_rejects_the_backfill(
    client: HttpClient, temporal: TemporalClient, team: Team, user: User, s3_batch_export_data: dict[str, Any]
) -> None:
    client.force_login(user)
    batch_export = create_batch_export_ok(
        client,
        team.pk,
        s3_batch_export_data,
    )

    assert batch_export["paused"] is False
    schedule_desc = describe_schedule(temporal, batch_export["id"])
    assert schedule_desc.schedule.state.paused is False
    batch_export_id = batch_export["id"]

    pause_batch_export_ok(client, team.pk, batch_export_id)

    BatchExportBackfill.objects.create(
        team=team, batch_export_id=batch_export_id, status=BatchExportBackfill.Status.RUNNING
    )
    unpause_batch_export_ok(client, team.pk, batch_export_id, backfill=True)

    data = get_batch_export_ok(client, team.pk, batch_export_id)
    assert batch_export["last_updated_at"] < data["last_updated_at"]
    start_at = dt.datetime.strptime(data["last_paused_at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=dt.UTC)
    end_at = dt.datetime.strptime(data["last_updated_at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=dt.UTC)
    workflow_id = f"{batch_export_id}-Backfill-{start_at.isoformat()}-{end_at.isoformat()}"
    handle = temporal.get_workflow_handle(workflow_id)
    with pytest.raises(WorkflowFailureError) as exc:
        async_to_sync(asyncio.wait_for)(handle.result(), timeout=60)
    assert isinstance(exc.value.cause, ActivityError)
    assert exc.value.cause.retry_state == RetryState.NON_RETRYABLE_FAILURE
    assert isinstance(exc.value.cause.cause, ApplicationError)
    assert exc.value.cause.cause.type == "TooManyConcurrentBackfillsError"
    rejected = BatchExportBackfill.objects.get(
        team=team, batch_export_id=batch_export_id, start_at=start_at, end_at=end_at
    )
    history = async_to_sync(handle.fetch_history)()
    payloads = history.events[0].workflow_execution_started_event_attributes.input.payloads
    (submitted,) = async_to_sync(temporal.data_converter.decode)(payloads, [BackfillBatchExportInputs])
    assert submitted.backfill_id == str(rejected.pk)
    assert rejected.status == BatchExportBackfill.Status.FAILED
    assert rejected.finished_at is not None
    assert not rejected.runs.exists()
    assert data["paused"] is False
    assert describe_schedule(temporal, batch_export_id).schedule.state.paused is False
