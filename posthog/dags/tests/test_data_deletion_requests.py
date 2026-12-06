import json
import pickle
import copyreg
import logging
from concurrent.futures import Future
from contextlib import nullcontext
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import NoReturn
from uuid import UUID, uuid4

import pytest
import time_machine
from unittest.mock import Mock, patch

from django.conf import settings as django_settings
from django.test import override_settings
from django.utils import timezone

import dagster
from clickhouse_driver import Client
from dagster import build_op_context

from posthog.hogql.database.schema.flag_evaluations import FLAG_EVALUATIONS_COMPLETE_DAYS
from posthog.hogql.test.utils import native_stored_document

from posthog.clickhouse.adhoc_events_deletion import ADHOC_EVENTS_DELETION_TABLE
from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.connection import NodeRole
from posthog.clickhouse.cluster import ClickhouseCluster, LightweightDeleteMutationRunner, Query
from posthog.dags.common.s3_staging import S3StagingLocation
from posthog.dags.data_deletion_requests import (
    DataDeletionRequestConfig,
    DeletionRequestContext,
    EventRemovalShard,
    HogQLEventDeletionExecutor,
    HogQLEventRemovalContext,
    PersonRemovalContext,
    PropertyRemovalTarget,
    _claim_deferred_event_removal,
    _claim_hogql_event_removal,
    _cleaned_select_list,
    _event_removal_placements,
    _json_drop_keys_expr,
    _presence_params,
    _property_removal_where,
    _queue_events_for_deferred_deletion,
    _refuse_property_removal_unsweepable,
    _ShardStaging,
    _target_presence_clause,
    auto_approve_deletion_requests_job,
    auto_approve_deletion_requests_schedule,
    cleanup_property_removal_staging,
    complete_event_deletion,
    copy_property_removal_shard,
    data_deletion_request_deferred_event_removal,
    data_deletion_request_event_removal,
    data_deletion_request_hogql_event_removal,
    data_deletion_request_person_removal,
    data_deletion_request_pickup_sensor,
    data_deletion_request_property_removal,
    delete_event_removal_shard,
    delete_person_events_op,
    delete_person_profiles_op,
    delete_person_recordings_op,
    delete_property_removal_shard,
    finalize_deletion_request,
    get_event_removal_shards,
    get_property_removal_shards,
    load_deletion_request,
    load_person_removal_request,
    load_property_removal_request,
    reingest_property_removal_shard,
    verify_property_removal,
    verify_property_removal_shard,
)
from posthog.dags.deletes import deletes_job
from posthog.dags.tests.conftest import insert_flag_evaluations
from posthog.data_deletion import (
    QUERY_BACKED_MAX_EXECUTION_TIME,
    compile_event_uuid_query,
    count_query_backed_deletion,
    create_event_deletion_request,
    preview_event_deletion,
)
from posthog.models.ai_events.test_util import bulk_create_ai_events
from posthog.models.data_deletion_request import (
    DataDeletionRequest,
    ExecutionMode,
    RequestStatus,
    RequestType,
    auto_approve_pending_requests,
    count_remaining_for_request,
)
from posthog.models.deletion_targets import (
    AI_EVENTS,
    EVENTS,
    EVENTS_JSON,
    EXPERIMENT_EXPOSURES,
    EXPERIMENT_METRIC_EVENTS,
    FLAG_EVALUATIONS,
    PERSONAL_DATA_TARGETS,
    DeletionTarget,
    TargetPlacement,
    UnreachableTargetError,
    placement_for,
    resolve_placements,
)
from posthog.models.event.sql import (
    EVENTS_DATA_TABLE,
    EVENTS_PROPERTIES_JSON_TYPE,
    PERSON_PROPERTIES_JSON_TYPE,
    json_property_presence_expr,
)
from posthog.models.flag_evaluations.sql import (
    FLAG_EVALUATIONS_DATA_TABLE,
    FLAG_EVALUATIONS_SOURCE_EVENT,
    FLAG_EVALUATIONS_TTL_DAYS,
)
from posthog.models.person.bulk_delete import (
    DeletionRun,
    PersonDeletionFailure,
    PersonDeletionStep,
    PersonProfileDeletionResult,
)
from posthog.test.persons import create_person

TEAM_ID = 99999


def _insert_events(events: list[tuple], client: Client) -> None:
    client.execute(
        "INSERT INTO writable_events (team_id, event, uuid, timestamp) VALUES",
        events,
    )


def _count_events(team_id: int, client: Client) -> int:
    result = client.execute(
        "SELECT count() FROM writable_events WHERE team_id = %(team_id)s",
        {"team_id": team_id},
    )
    return result[0][0]


def _count_events_by_name(team_id: int, event_name: str, client: Client) -> int:
    result = client.execute(
        "SELECT count() FROM writable_events WHERE team_id = %(team_id)s AND event = %(event)s",
        {"team_id": team_id, "event": event_name},
    )
    return result[0][0]


def _insert_events_with_person(events: list[tuple], client: Client) -> None:
    client.execute(
        "INSERT INTO writable_events (team_id, event, uuid, timestamp, person_id) VALUES",
        events,
    )


def _count_events_for_person(team_id: int, person_uuid: str, client: Client) -> int:
    result = client.execute(
        "SELECT count() FROM writable_events WHERE team_id = %(team_id)s AND person_id = %(p)s",
        {"team_id": team_id, "p": person_uuid},
    )
    return result[0][0]


def _truncate_writable_events(client: Client) -> None:
    client.execute("TRUNCATE TABLE IF EXISTS sharded_events")


def _insert_flag_evaluations_with_properties(rows: list[tuple], client: Client, **row_values: object) -> None:
    # Rows of (team_id, distinct_id, properties_json, uuid, timestamp, inserted_at).
    # Each keyword in row_values sets that column to the same value on every row. The event name is
    # stamped here because a property-removal request narrows on it. inserted_at is set explicitly
    # rather than left to its `DEFAULT timestamp` so a test can place a row before or after the removal
    # marker, which is what the marker-bounded gate keys on.
    columns = "team_id, distinct_id, properties, uuid, timestamp, inserted_at"
    stamped = {"event": FLAG_EVALUATIONS_SOURCE_EVENT, **row_values}
    client.execute(
        f"INSERT INTO writable_flag_evaluations ({columns}, {', '.join(stamped)}) VALUES",
        [(*row, *stamped.values()) for row in rows],
    )


def _flag_evaluation_person_ids(team_id: int, client: Client) -> list[str]:
    # _row_exists = 1 excludes lightweight-deleted rows, which linger until a merge; without it a
    # swept row still reads back and the equality assertion passes on merge timing.
    result = client.execute(
        "SELECT DISTINCT toString(person_id) FROM flag_evaluations "
        "WHERE team_id = %(team_id)s AND _row_exists = 1 ORDER BY person_id",
        {"team_id": team_id},
    )
    return [row[0] for row in result]


def _truncate_flag_evaluations(client: Client) -> None:
    client.execute("TRUNCATE TABLE IF EXISTS sharded_flag_evaluations")


def _truncate_adhoc_events_deletion(client: Client) -> None:
    client.execute(f"TRUNCATE TABLE IF EXISTS {ADHOC_EVENTS_DELETION_TABLE}")


def _adhoc_pending_uuids(team_id: int, client: Client) -> set:
    result = client.execute(
        f"SELECT uuid FROM {ADHOC_EVENTS_DELETION_TABLE} FINAL WHERE team_id = %(team_id)s AND is_deleted = 0",
        {"team_id": team_id},
    )
    return {row[0] for row in result}


def _adhoc_pending_request_ids(team_id: int, client: Client) -> set:
    result = client.execute(
        f"SELECT data_deletion_request_id FROM {ADHOC_EVENTS_DELETION_TABLE} FINAL "
        "WHERE team_id = %(team_id)s AND is_deleted = 0",
        {"team_id": team_id},
    )
    return {row[0] for row in result}


@pytest.mark.django_db
def test_load_deletion_request_transitions_to_in_progress():
    request = DataDeletionRequest.objects.create(
        team_id=TEAM_ID,
        request_type=RequestType.EVENT_REMOVAL,
        events=["$pageview"],
        start_time=datetime.now() - timedelta(days=7),
        end_time=datetime.now(),
        status=RequestStatus.APPROVED,
    )

    config = DataDeletionRequestConfig(request_id=str(request.pk))
    context = build_op_context()
    result = load_deletion_request(context, config)

    assert result.team_id == TEAM_ID
    assert result.events == ["$pageview"]

    request.refresh_from_db()
    assert request.status == RequestStatus.IN_PROGRESS
    assert request.attempt_count == 1
    assert request.first_executed_at is not None
    assert request.last_executed_at == request.first_executed_at
    assert request.last_dagster_run_id == context.run_id


@pytest.mark.django_db
def test_load_deletion_request_increments_attempt_on_retry():
    request = DataDeletionRequest.objects.create(
        team_id=TEAM_ID,
        request_type=RequestType.EVENT_REMOVAL,
        events=["$pageview"],
        start_time=datetime.now() - timedelta(days=7),
        end_time=datetime.now(),
        status=RequestStatus.APPROVED,
    )
    config = DataDeletionRequestConfig(request_id=str(request.pk))

    load_deletion_request(build_op_context(), config)
    request.refresh_from_db()
    first_attempt_at = request.first_executed_at
    first_last_at = request.last_executed_at
    assert first_attempt_at is not None
    assert first_last_at is not None

    DataDeletionRequest.objects.filter(pk=request.pk).update(status=RequestStatus.APPROVED)

    load_deletion_request(build_op_context(), config)
    request.refresh_from_db()

    assert request.attempt_count == 2
    assert request.first_executed_at == first_attempt_at
    assert request.last_executed_at is not None
    assert request.last_executed_at >= first_last_at


@pytest.mark.django_db
def test_load_deletion_request_rejects_non_approved():
    request = DataDeletionRequest.objects.create(
        team_id=TEAM_ID,
        request_type=RequestType.EVENT_REMOVAL,
        events=["$pageview"],
        start_time=datetime.now() - timedelta(days=7),
        end_time=datetime.now(),
        status=RequestStatus.DRAFT,
    )

    config = DataDeletionRequestConfig(request_id=str(request.pk))
    context = build_op_context()

    with pytest.raises(Exception, match="not an approved event_removal request"):
        load_deletion_request(context, config)

    request.refresh_from_db()
    assert request.status == RequestStatus.DRAFT


@pytest.mark.django_db
def test_load_deletion_request_rejects_property_removal():
    request = DataDeletionRequest.objects.create(
        team_id=TEAM_ID,
        request_type=RequestType.PROPERTY_REMOVAL,
        events=["$pageview"],
        properties=["$ip"],
        start_time=datetime.now() - timedelta(days=7),
        end_time=datetime.now(),
        status=RequestStatus.APPROVED,
    )

    config = DataDeletionRequestConfig(request_id=str(request.pk))
    context = build_op_context()

    with pytest.raises(Exception, match="not an approved event_removal request"):
        load_deletion_request(context, config)


@pytest.mark.django_db
def test_claim_hogql_event_removal_snapshots_query_and_creator(user):
    request = DataDeletionRequest.objects.create(
        team_id=user.current_team_id,
        request_type=RequestType.HOGQL_EVENT_REMOVAL,
        execution_mode=ExecutionMode.DEFERRED,
        hogql_query="SELECT uuid FROM events",
        hogql_variables={},
        created_by=user,
        status=RequestStatus.APPROVED,
    )

    claimed = _claim_hogql_event_removal(str(request.pk), "run-1", None)

    assert claimed == HogQLEventRemovalContext(
        request_id=str(request.pk),
        team_id=user.current_team_id,
        created_by_id=user.pk,
        query="SELECT uuid FROM events",
        variables={},
        session_table_version="v2",
    )
    request.refresh_from_db()
    assert request.status == RequestStatus.IN_PROGRESS
    assert request.hogql_session_table_version == "v2"
    assert request.last_dagster_run_id == "run-1"


@pytest.mark.django_db
def test_hogql_batch_fails_a_creatorless_request_and_queues_the_rest(user):
    def approved_request(**fields) -> DataDeletionRequest:
        return DataDeletionRequest.objects.create(
            team_id=user.current_team_id,
            request_type=RequestType.HOGQL_EVENT_REMOVAL,
            execution_mode=ExecutionMode.DEFERRED,
            hogql_query="SELECT uuid FROM events",
            status=RequestStatus.APPROVED,
            **fields,
        )

    creatorless = approved_request()
    queued = approved_request(created_by=user)

    with patch("posthog.dags.data_deletion_requests.sync_execute", return_value=0):
        result = data_deletion_request_hogql_event_removal.execute_in_process(
            run_config={
                "ops": {
                    "queue_hogql_event_removals": {
                        "config": {"request_ids": ["not-a-request-id", str(creatorless.pk), str(queued.pk)]}
                    }
                }
            },
            raise_on_error=False,
        )

    assert not result.success
    creatorless.refresh_from_db()
    queued.refresh_from_db()
    assert creatorless.status == RequestStatus.FAILED
    assert creatorless.attempt_count == 0
    assert queued.status == RequestStatus.QUEUED


@pytest.mark.django_db
def test_hogql_event_deletion_executor_wraps_compiled_select_and_uses_dedicated_user(team, user):
    request_id = str(uuid4())
    deletion_request = HogQLEventRemovalContext(
        request_id=request_id,
        team_id=team.pk,
        created_by_id=user.pk,
        query="SELECT uuid FROM events WHERE event = 'selected'",
        variables={},
    )

    with patch("posthog.dags.data_deletion_requests.sync_execute", return_value=42) as execute:
        assert HogQLEventDeletionExecutor(deletion_request).execute() == 42

    query, params = execute.call_args.args[:2]
    assert query.startswith(f"INSERT INTO {django_settings.CLICKHOUSE_DATABASE}.{ADHOC_EVENTS_DELETION_TABLE}")
    assert "(team_id, uuid, data_deletion_request_id)" in query
    assert "selected.*" in query
    assert params["_deletion_team_id"] == team.pk
    assert params["_deletion_request_id"] == request_id
    assert execute.call_args.kwargs["team_id"] == team.pk
    assert execute.call_args.kwargs["ch_user"].value == "deletion_executor"
    assert execute.call_args.kwargs["settings"]["max_execution_time"] == QUERY_BACKED_MAX_EXECUTION_TIME


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("team_modifiers_at_submission", "flag_at_execution", "team_modifiers_at_execution", "query_condition"),
    [
        pytest.param({}, False, None, "", id="new_org_flag_turned_off"),
        pytest.param({}, True, {"sessionTableVersion": "v2"}, "", id="project_pins_v2"),
        pytest.param(
            {"sessionTableVersion": "v3"},
            True,
            {},
            " AND properties.$vitals_lcp > 0",
            id="project_unpins_v3_on_a_query_with_a_v2_only_field",
        ),
    ],
)
def test_query_deletion_executes_on_the_sessions_table_it_was_submitted_on(
    team, user, team_modifiers_at_submission, flag_at_execution, team_modifiers_at_execution, query_condition
):
    team.organization.created_at = datetime(2026, 11, 10, tzinfo=UTC)
    team.organization.save()
    team.created_at = datetime(2026, 11, 10, tzinfo=UTC)
    team.modifiers = team_modifiers_at_submission
    team.save()
    query = f"SELECT uuid FROM events WHERE session.$entry_utm_source = 'newsletter'{query_condition}"

    with (
        patch("posthog.hogql.modifiers.is_cloud", return_value=True),
        patch("posthog.ph_client.feature_enabled_or_false", return_value=True) as flag,
        override_settings(CLOUD_DEPLOYMENT="US"),
    ):
        reviewed_sql = compile_event_uuid_query(query=query, variables={}, team=team, user=user).sql
        request, _ = create_event_deletion_request(
            query=query, variables={}, submission_id=uuid4(), team=team, user=user
        )
        request.status = RequestStatus.APPROVED
        request.approved = True
        request.save()

        flag.return_value = flag_at_execution
        if team_modifiers_at_execution is not None:
            team.modifiers = team_modifiers_at_execution
            team.save()
        claimed = _claim_hogql_event_removal(str(request.pk), "run-1", None)
        assert claimed is not None
        with patch("posthog.dags.data_deletion_requests.sync_execute", return_value=1) as execute:
            HogQLEventDeletionExecutor(claimed).execute()

    assert "raw_sessions_v3" in reviewed_sql
    assert f"FROM ({reviewed_sql}) AS selected" in execute.call_args.args[0]


@pytest.mark.django_db
def test_query_deletion_from_before_the_stored_version_executes_on_the_sessions_table_it_was_counted_on(team, user):
    team.modifiers = {"sessionTableVersion": "v3"}
    team.save()
    request, _ = create_event_deletion_request(
        query="SELECT uuid FROM events WHERE session.$entry_utm_source = 'newsletter'",
        variables={},
        submission_id=uuid4(),
        team=team,
        user=user,
    )
    request.hogql_session_table_version = None
    request.status = RequestStatus.APPROVED
    request.approved = True
    request.save()

    count_query_backed_deletion(request)
    team.modifiers = {"sessionTableVersion": "v2"}
    team.save()
    claimed = _claim_hogql_event_removal(str(request.pk), "run-1", None)
    assert claimed is not None
    with patch("posthog.dags.data_deletion_requests.sync_execute", return_value=1) as execute:
        HogQLEventDeletionExecutor(claimed).execute()

    assert "raw_sessions_v3" in execute.call_args.args[0]


@pytest.mark.django_db
def test_query_deletion_selects_flag_evaluations_rows_older_than_the_coverage_start(team, user):
    distinct_id = f"erase-{uuid4()}"
    timestamp = datetime.now(UTC) - timedelta(days=FLAG_EVALUATIONS_COMPLETE_DAYS + 10)
    sync_execute(
        "INSERT INTO writable_flag_evaluations (team_id, distinct_id, person_id, uuid, timestamp) VALUES",
        [(team.pk, distinct_id, uuid4(), uuid4(), timestamp)],
    )

    with patch("products.feature_flags.backend.facade.flags.is_flag_evaluations_table_enabled", return_value=True):
        count = preview_event_deletion(
            query=f"SELECT uuid FROM posthog.flag_evaluations WHERE distinct_id = '{distinct_id}'",
            variables={},
            team=team,
            user=user,
        )

    assert count == 1


@pytest.mark.django_db
def test_query_deletion_selects_events_older_than_the_events_retention_window(team, user):
    distinct_id = f"erase-{uuid4()}"
    team.event_retention_months = 12
    team.save()
    sync_execute(
        "INSERT INTO writable_events (team_id, event, uuid, timestamp, distinct_id) VALUES",
        [(team.pk, "old event", uuid4(), datetime.now(UTC) - timedelta(days=400), distinct_id)],
    )

    with override_settings(EVENTS_DATA_RETENTION_ENFORCED=True):
        count = preview_event_deletion(
            query=f"SELECT uuid FROM events WHERE distinct_id = '{distinct_id}'",
            variables={},
            team=team,
            user=user,
        )

    assert count == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("query", "error"),
    [
        ("SELECT uuid, event FROM events", "exactly one event UUID column"),
        ("SELECT event FROM events", "selected column must contain event UUIDs"),
    ],
)
def test_hogql_event_deletion_executor_rejects_invalid_output_before_insert(team, user, query, error):
    deletion_request = HogQLEventRemovalContext(
        request_id=str(uuid4()),
        team_id=team.pk,
        created_by_id=user.pk,
        query=query,
        variables={},
    )

    with patch("posthog.dags.data_deletion_requests.sync_execute") as execute:
        with pytest.raises(dagster.Failure, match=error):
            HogQLEventDeletionExecutor(deletion_request).execute()

    execute.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("other_kind_between", [False, True])
def test_pickup_sensor_launches_hogql_event_removals_as_one_batch(user, other_kind_between):
    now = timezone.now()

    def approved_request(request_type: RequestType, approved_days_ago: int) -> DataDeletionRequest:
        fields: dict = (
            {"hogql_query": "SELECT uuid FROM events", "execution_mode": ExecutionMode.DEFERRED}
            if request_type == RequestType.HOGQL_EVENT_REMOVAL
            else {"events": ["$pageview"], "start_time": now - timedelta(days=7), "end_time": now}
        )
        return DataDeletionRequest.objects.create(
            team_id=user.current_team_id,
            request_type=request_type,
            created_by=user,
            status=RequestStatus.APPROVED,
            approved_at=now - timedelta(days=approved_days_ago),
            **fields,
        )

    first = approved_request(RequestType.HOGQL_EVENT_REMOVAL, approved_days_ago=3)
    approved_request(RequestType.EVENT_REMOVAL, approved_days_ago=2 if other_kind_between else 0)
    second = approved_request(RequestType.HOGQL_EVENT_REMOVAL, approved_days_ago=1)

    result = data_deletion_request_pickup_sensor(
        dagster.build_sensor_context(instance=dagster.DagsterInstance.ephemeral())
    )

    assert isinstance(result, dagster.RunRequest)
    assert result.job_name == data_deletion_request_hogql_event_removal.name
    assert result.run_config["ops"]["queue_hogql_event_removals"]["config"]["request_ids"] == (
        [str(first.pk)] if other_kind_between else [str(first.pk), str(second.pk)]
    )
    assert result.run_key == f"{first.pk}:{first.attempt_count}:0"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "execution_mode, start_status, expected_status",
    [
        (ExecutionMode.IMMEDIATE, RequestStatus.IN_PROGRESS, RequestStatus.COMPLETED),
        (ExecutionMode.DEFERRED, RequestStatus.IN_PROGRESS, RequestStatus.QUEUED),
        # A Dagster re-run after a mid-job failure starts from FAILED (the failure hook flipped it);
        # finalize must still be able to complete/queue it.
        (ExecutionMode.IMMEDIATE, RequestStatus.FAILED, RequestStatus.COMPLETED),
        (ExecutionMode.DEFERRED, RequestStatus.FAILED, RequestStatus.QUEUED),
    ],
)
def test_finalize_deletion_request_transitions_status(execution_mode, start_status, expected_status):
    start_time = datetime.now() - timedelta(days=7)
    end_time = datetime.now()
    request = DataDeletionRequest.objects.create(
        team_id=TEAM_ID,
        request_type=RequestType.EVENT_REMOVAL,
        events=["$pageview"],
        start_time=start_time,
        end_time=end_time,
        status=start_status,
        execution_mode=execution_mode,
    )

    deletion_ctx = DeletionRequestContext(
        request_id=str(request.pk),
        team_id=TEAM_ID,
        start_time=start_time,
        end_time=end_time,
        events=["$pageview"],
        execution_mode=execution_mode.value,
    )
    context = build_op_context()
    finalize_deletion_request(context, deletion_ctx)

    request.refresh_from_db()
    assert request.status == expected_status


def _run_event_deletion(cluster: ClickhouseCluster, deletion_ctx: DeletionRequestContext) -> None:
    fan_out = get_event_removal_shards(build_op_context(), cluster, deletion_ctx)
    deleted = [
        delete_event_removal_shard(build_op_context(), cluster, output.value, deletion_ctx) for output in fan_out
    ]
    complete_event_deletion(build_op_context(), cluster, deletion_ctx, deleted)


@pytest.mark.django_db
def test_execute_event_deletion_deletes_matching_events(cluster: ClickhouseCluster):
    now = datetime.now()
    start_time = now - timedelta(days=7)
    end_time = now + timedelta(minutes=1)  # exclusive upper bound, so push past the latest event

    matching_events = [(TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i)) for i in range(50)]
    other_event_name = [(TEAM_ID, "$identify", uuid4(), now - timedelta(hours=i)) for i in range(30)]
    other_team = [(TEAM_ID + 1, "$pageview", uuid4(), now - timedelta(hours=i)) for i in range(20)]
    outside_range = [(TEAM_ID, "$pageview", uuid4(), now - timedelta(days=30)) for _ in range(10)]

    cluster.any_host(partial(_insert_events, matching_events + other_event_name + other_team + outside_range)).result()

    assert cluster.any_host(partial(_count_events, TEAM_ID)).result() == 90
    assert cluster.any_host(partial(_count_events, TEAM_ID + 1)).result() == 20

    deletion_ctx = DeletionRequestContext(
        request_id=str(uuid4()),
        team_id=TEAM_ID,
        start_time=start_time,
        end_time=end_time,
        events=["$pageview"],
    )
    _run_event_deletion(cluster, deletion_ctx)

    # Matching events should be deleted
    assert cluster.any_host(partial(_count_events_by_name, TEAM_ID, "$pageview")).result() == 10  # only outside_range
    # Other events for same team should be untouched
    assert cluster.any_host(partial(_count_events_by_name, TEAM_ID, "$identify")).result() == 30
    # Other team's events should be untouched
    assert cluster.any_host(partial(_count_events, TEAM_ID + 1)).result() == 20


@pytest.mark.django_db
def test_execute_event_deletion_delete_all_events_drops_every_event_for_team(cluster: ClickhouseCluster):
    now = datetime.now()
    start_time = now - timedelta(days=7)
    end_time = now + timedelta(minutes=1)

    team_events = [
        (TEAM_ID, name, uuid4(), now - timedelta(hours=i))
        for i in range(10)
        for name in ("$pageview", "$identify", "$screen")
    ]
    other_team_events = [(TEAM_ID + 1, "$pageview", uuid4(), now - timedelta(hours=i)) for i in range(10)]
    outside_range = [(TEAM_ID, "$pageview", uuid4(), now - timedelta(days=30)) for _ in range(5)]

    cluster.any_host(partial(_insert_events, team_events + other_team_events + outside_range)).result()

    assert cluster.any_host(partial(_count_events, TEAM_ID)).result() == 35

    deletion_ctx = DeletionRequestContext(
        request_id=str(uuid4()),
        team_id=TEAM_ID,
        start_time=start_time,
        end_time=end_time,
        events=[],
        delete_all_events=True,
    )
    _run_event_deletion(cluster, deletion_ctx)

    # Every event for the team within the time range is gone (only outside_range survives).
    assert cluster.any_host(partial(_count_events, TEAM_ID)).result() == 5
    # Other team untouched.
    assert cluster.any_host(partial(_count_events, TEAM_ID + 1)).result() == 10


@pytest.mark.django_db
def test_execute_event_deletion_applies_hogql_predicate(cluster: ClickhouseCluster):
    from posthog.models.organization import Organization
    from posthog.models.team import Team

    org = Organization.objects.create(name="test-org-hogql")
    team = Team.objects.create(organization=org, name="test-team-hogql")

    now = datetime.now()
    start_time = now - timedelta(days=7)
    end_time = now + timedelta(minutes=1)

    chrome_events = [
        (team.id, "$pageview", uuid4(), now - timedelta(hours=i), '{"$browser": "Chrome"}') for i in range(10)
    ]
    firefox_events = [
        (team.id, "$pageview", uuid4(), now - timedelta(hours=i), '{"$browser": "Firefox"}') for i in range(5)
    ]

    cluster.any_host(partial(_insert_events_with_properties, chrome_events + firefox_events)).result()
    assert cluster.any_host(partial(_count_events_by_name, team.id, "$pageview")).result() == 15

    deletion_ctx = DeletionRequestContext(
        request_id=str(uuid4()),
        team_id=team.id,
        start_time=start_time,
        end_time=end_time,
        events=["$pageview"],
        hogql_predicate="properties.$browser = 'Chrome'",
    )
    _run_event_deletion(cluster, deletion_ctx)

    # Only the Chrome events should be deleted; Firefox events remain.
    assert cluster.any_host(partial(_count_events_by_name, team.id, "$pageview")).result() == 5


@pytest.mark.django_db
def test_execute_event_deletion_multiple_event_names(cluster: ClickhouseCluster):
    now = datetime.now()
    start_time = now - timedelta(days=7)
    end_time = now + timedelta(minutes=1)

    pageview_events = [(TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i)) for i in range(20)]
    screen_events = [(TEAM_ID, "$screen", uuid4(), now - timedelta(hours=i)) for i in range(15)]
    keep_events = [(TEAM_ID, "$identify", uuid4(), now - timedelta(hours=i)) for i in range(10)]

    cluster.any_host(partial(_insert_events, pageview_events + screen_events + keep_events)).result()

    deletion_ctx = DeletionRequestContext(
        request_id=str(uuid4()),
        team_id=TEAM_ID,
        start_time=start_time,
        end_time=end_time,
        events=["$pageview", "$screen"],
    )
    _run_event_deletion(cluster, deletion_ctx)

    assert cluster.any_host(partial(_count_events_by_name, TEAM_ID, "$pageview")).result() == 0
    assert cluster.any_host(partial(_count_events_by_name, TEAM_ID, "$screen")).result() == 0
    assert cluster.any_host(partial(_count_events_by_name, TEAM_ID, "$identify")).result() == 10


@pytest.mark.django_db
def test_full_job_event_deletion(cluster: ClickhouseCluster):
    now = datetime.now()
    start_time = now - timedelta(days=7)
    end_time = now + timedelta(minutes=1)

    target_events = [(TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i)) for i in range(50)]
    keep_events = [(TEAM_ID, "$identify", uuid4(), now - timedelta(hours=i)) for i in range(30)]

    cluster.any_host(partial(_insert_events, target_events + keep_events)).result()

    request = DataDeletionRequest.objects.create(
        team_id=TEAM_ID,
        request_type=RequestType.EVENT_REMOVAL,
        events=["$pageview"],
        start_time=start_time,
        end_time=end_time,
        status=RequestStatus.APPROVED,
    )

    result = data_deletion_request_event_removal.execute_in_process(
        run_config={
            "ops": {
                "load_deletion_request": {
                    "config": {"request_id": str(request.pk)},
                },
            },
        },
        resources={"cluster": cluster},
    )
    assert result.success
    assert "delete_event_removal_shard[sharded_events_shard_1]" in {event.step_key for event in result.all_events}

    # Target events deleted
    assert cluster.any_host(partial(_count_events_by_name, TEAM_ID, "$pageview")).result() == 0
    # Other events untouched
    assert cluster.any_host(partial(_count_events_by_name, TEAM_ID, "$identify")).result() == 30

    # Status transitioned to COMPLETED
    request.refresh_from_db()
    assert request.status == RequestStatus.COMPLETED


@pytest.mark.django_db
def test_event_removal_reexecutes_only_the_failed_shard(cluster: ClickhouseCluster) -> None:
    now = datetime.now()
    events = [(TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i)) for i in range(10)]
    cluster.any_host(partial(_insert_events, events)).result()

    request = DataDeletionRequest.objects.create(
        team_id=TEAM_ID,
        request_type=RequestType.EVENT_REMOVAL,
        events=["$pageview"],
        start_time=now - timedelta(days=7),
        end_time=now + timedelta(minutes=1),
        status=RequestStatus.APPROVED,
    )
    run_config = {"ops": {"load_deletion_request": {"config": {"request_id": str(request.pk)}}}}

    original_call = LightweightDeleteMutationRunner.__call__

    def fail_on_events_table(runner: LightweightDeleteMutationRunner, client: Client):
        if runner.table == EVENTS_DATA_TABLE():
            raise Exception("delete failed")
        return original_call(runner, client)

    with patch.object(LightweightDeleteMutationRunner, "__call__", autospec=True, side_effect=fail_on_events_table):
        failed = data_deletion_request_event_removal.execute_in_process(
            run_config=run_config, resources={"cluster": cluster}, raise_on_error=False
        )
    assert not failed.success
    failed_shard_step = f"delete_event_removal_shard[{EVENTS_DATA_TABLE()}_shard_1]"
    shard_outcomes = {
        event.step_key: event.event_type_value
        for event in failed.all_events
        if event.step_key
        and event.step_key.startswith("delete_event_removal_shard[")
        and event.event_type_value in ("STEP_SUCCESS", "STEP_FAILURE")
    }
    assert shard_outcomes.pop(failed_shard_step) == "STEP_FAILURE"
    assert all(outcome == "STEP_SUCCESS" for outcome in shard_outcomes.values())
    request.refresh_from_db()
    assert request.status == RequestStatus.FAILED

    # Re-execute from failure reuses the cached load and fan-out outputs and reruns only the failed shard.
    assert request.start_time is not None and request.end_time is not None
    ctx = DeletionRequestContext(
        request_id=str(request.pk),
        team_id=request.team_id,
        start_time=request.start_time,
        end_time=request.end_time,
        events=request.events,
    )
    retried = delete_event_removal_shard(
        build_op_context(), cluster, EventRemovalShard(data_table=EVENTS_DATA_TABLE(), shard_num=1), ctx
    )
    completed = complete_event_deletion(build_op_context(), cluster, ctx, [retried])
    finalize_deletion_request(build_op_context(), completed)

    request.refresh_from_db()
    assert request.status == RequestStatus.COMPLETED
    assert cluster.any_host(partial(_count_events_by_name, TEAM_ID, "$pageview")).result() == 0


# ---------------------------------------------------------------------------
# Deferred event-removal tests
# ---------------------------------------------------------------------------

DEFERRED_TEAM_ID = 77777


@pytest.mark.django_db
def test_execute_event_deletion_deferred_queues_into_adhoc_table(cluster: ClickhouseCluster):
    now = datetime.now()
    start_time = now - timedelta(days=7)
    end_time = now + timedelta(minutes=1)

    cluster.any_host(_truncate_adhoc_events_deletion).result()

    matching_uuids = [uuid4() for _ in range(25)]
    matching_events = [
        (DEFERRED_TEAM_ID, "$pageview", u, now - timedelta(hours=i)) for i, u in enumerate(matching_uuids)
    ]
    other_events = [(DEFERRED_TEAM_ID, "$identify", uuid4(), now - timedelta(hours=i)) for i in range(10)]

    cluster.any_host(partial(_insert_events, matching_events + other_events)).result()

    deletion_ctx = DeletionRequestContext(
        request_id=str(uuid4()),
        team_id=DEFERRED_TEAM_ID,
        start_time=start_time,
        end_time=end_time,
        events=["$pageview"],
        execution_mode=ExecutionMode.DEFERRED.value,
    )
    _run_event_deletion(cluster, deletion_ctx)

    # Events NOT deleted.
    assert cluster.any_host(partial(_count_events_by_name, DEFERRED_TEAM_ID, "$pageview")).result() == 25
    # UUIDs queued.
    queued = cluster.any_host(partial(_adhoc_pending_uuids, DEFERRED_TEAM_ID)).result()
    assert queued == set(matching_uuids)

    cluster.any_host(_truncate_adhoc_events_deletion).result()


@pytest.mark.django_db
def test_full_job_event_deletion_deferred(cluster: ClickhouseCluster):
    now = datetime.now()
    start_time = now - timedelta(days=7)
    end_time = now + timedelta(minutes=1)

    cluster.any_host(_truncate_adhoc_events_deletion).result()

    target_uuids = [uuid4() for _ in range(15)]
    target_events = [(DEFERRED_TEAM_ID, "$pageview", u, now - timedelta(hours=i)) for i, u in enumerate(target_uuids)]
    keep_events = [(DEFERRED_TEAM_ID, "$identify", uuid4(), now - timedelta(hours=i)) for i in range(10)]

    cluster.any_host(partial(_insert_events, target_events + keep_events)).result()

    request = DataDeletionRequest.objects.create(
        team_id=DEFERRED_TEAM_ID,
        request_type=RequestType.EVENT_REMOVAL,
        events=["$pageview"],
        start_time=start_time,
        end_time=end_time,
        status=RequestStatus.APPROVED,
        execution_mode=ExecutionMode.DEFERRED,
    )

    result = data_deletion_request_event_removal.execute_in_process(
        run_config={
            "ops": {
                "load_deletion_request": {
                    "config": {"request_id": str(request.pk)},
                },
            },
        },
        resources={"cluster": cluster},
    )
    assert result.success

    assert cluster.any_host(partial(_count_events_by_name, DEFERRED_TEAM_ID, "$pageview")).result() == 15
    queued = cluster.any_host(partial(_adhoc_pending_uuids, DEFERRED_TEAM_ID)).result()
    assert queued == set(target_uuids)
    request_ids = cluster.any_host(partial(_adhoc_pending_request_ids, DEFERRED_TEAM_ID)).result()
    assert request_ids == {request.pk}

    request.refresh_from_db()
    assert request.status == RequestStatus.QUEUED

    cluster.any_host(_truncate_adhoc_events_deletion).result()


@pytest.mark.django_db
def test_deferred_batch_queues_each_request_and_fails_only_the_broken_one(cluster: ClickhouseCluster):
    now = datetime.now()
    cluster.any_host(_truncate_adhoc_events_deletion).result()
    pageview_uuids = [uuid4() for _ in range(3)]
    cluster.any_host(
        partial(_insert_events, [(DEFERRED_TEAM_ID, "$pageview", u, now - timedelta(hours=1)) for u in pageview_uuids])
    ).result()

    def deferred_request(event: str, status: RequestStatus = RequestStatus.APPROVED) -> DataDeletionRequest:
        return DataDeletionRequest.objects.create(
            team_id=DEFERRED_TEAM_ID,
            request_type=RequestType.EVENT_REMOVAL,
            events=[event],
            start_time=now - timedelta(days=7),
            end_time=now + timedelta(minutes=1),
            status=status,
            execution_mode=ExecutionMode.DEFERRED,
        )

    queued = deferred_request("$pageview")
    broken = deferred_request("$identify")
    not_approved = deferred_request("$pageleave", status=RequestStatus.PENDING)

    def fail_for_broken(context, cluster, deletion_request):
        if deletion_request.request_id == str(broken.pk):
            raise Exception("queueing failed")
        return _queue_events_for_deferred_deletion(context, cluster, deletion_request)

    with patch("posthog.dags.data_deletion_requests._queue_events_for_deferred_deletion", side_effect=fail_for_broken):
        result = data_deletion_request_deferred_event_removal.execute_in_process(
            run_config={
                "ops": {
                    "queue_deferred_event_removals": {
                        "config": {"request_ids": [str(r.pk) for r in (broken, queued, not_approved)]}
                    }
                }
            },
            resources={"cluster": cluster},
            raise_on_error=False,
        )

    assert not result.success
    statuses = {
        r.pk: r.status for r in DataDeletionRequest.objects.filter(pk__in=[queued.pk, broken.pk, not_approved.pk])
    }
    assert statuses == {
        queued.pk: RequestStatus.QUEUED,
        broken.pk: RequestStatus.FAILED,
        not_approved.pk: RequestStatus.PENDING,
    }
    assert cluster.any_host(partial(_adhoc_pending_uuids, DEFERRED_TEAM_ID)).result() == set(pageview_uuids)
    assert cluster.any_host(partial(_adhoc_pending_request_ids, DEFERRED_TEAM_ID)).result() == {queued.pk}

    cluster.any_host(_truncate_adhoc_events_deletion).result()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "status, last_run, retry_of, claimed",
    [
        pytest.param(RequestStatus.APPROVED, None, None, True, id="approved"),
        pytest.param(RequestStatus.FAILED, "run-1", None, False, id="failed_on_a_fresh_run"),
        pytest.param(RequestStatus.FAILED, "run-1", "run-1", True, id="failed_by_the_parent_run"),
        pytest.param(RequestStatus.IN_PROGRESS, "run-1", "run-1", True, id="stranded_by_the_parent_run"),
        pytest.param(RequestStatus.FAILED, "run-0", "run-1", False, id="failed_by_another_run"),
    ],
)
def test_deferred_batch_claims_what_its_parent_run_left_behind(status, last_run, retry_of, claimed):
    request = DataDeletionRequest.objects.create(
        team_id=DEFERRED_TEAM_ID,
        request_type=RequestType.EVENT_REMOVAL,
        events=["$pageview"],
        start_time=timezone.now() - timedelta(days=7),
        end_time=timezone.now(),
        status=status,
        execution_mode=ExecutionMode.DEFERRED,
        last_dagster_run_id=last_run,
    )

    result = _claim_deferred_event_removal(str(request.pk), "run-2", retry_of)

    request.refresh_from_db()
    assert (result is not None) == claimed
    assert request.status == (RequestStatus.IN_PROGRESS if claimed else status)


@pytest.mark.django_db
def test_verify_queued_request_promotes_when_events_gone(cluster: ClickhouseCluster):
    from posthog.models.data_deletion_request import verify_queued_request

    now = datetime.now()
    request = DataDeletionRequest.objects.create(
        team_id=DEFERRED_TEAM_ID,
        request_type=RequestType.EVENT_REMOVAL,
        events=["$pageview"],
        start_time=now - timedelta(days=7),
        end_time=now + timedelta(minutes=1),
        status=RequestStatus.QUEUED,
        execution_mode=ExecutionMode.DEFERRED,
    )

    outcome = verify_queued_request(request)

    assert outcome.remaining == 0
    assert outcome.promoted is True
    request.refresh_from_db()
    assert request.status == RequestStatus.COMPLETED


@pytest.mark.django_db
def test_verify_queued_request_keeps_status_when_events_remain(cluster: ClickhouseCluster):
    from posthog.models.data_deletion_request import verify_queued_request

    now = datetime.now()
    cluster.any_host(_truncate_writable_events).result()
    remaining_events = [(DEFERRED_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i)) for i in range(3)]
    cluster.any_host(partial(_insert_events, remaining_events)).result()

    request = DataDeletionRequest.objects.create(
        team_id=DEFERRED_TEAM_ID,
        request_type=RequestType.EVENT_REMOVAL,
        events=["$pageview"],
        start_time=now - timedelta(days=7),
        end_time=now + timedelta(minutes=1),
        status=RequestStatus.QUEUED,
        execution_mode=ExecutionMode.DEFERRED,
    )

    outcome = verify_queued_request(request)

    assert outcome.remaining == 3
    assert outcome.promoted is False
    request.refresh_from_db()
    assert request.status == RequestStatus.QUEUED

    cluster.any_host(_truncate_writable_events).result()


@pytest.mark.django_db
def test_verify_queued_job_promotes_in_window_and_skips_old(cluster: ClickhouseCluster):
    from django.utils import timezone

    from posthog.dags.data_deletion_requests import verify_queued_deletion_requests_job

    now = datetime.now()
    common = {
        "team_id": DEFERRED_TEAM_ID,
        "request_type": RequestType.EVENT_REMOVAL,
        "events": ["$pageview"],
        "start_time": now - timedelta(days=7),
        "end_time": now + timedelta(minutes=1),
        "status": RequestStatus.QUEUED,
        "execution_mode": ExecutionMode.DEFERRED,
    }
    cluster.any_host(_truncate_writable_events).result()  # no matching events → remaining 0

    recent = DataDeletionRequest.objects.create(**common)
    old = DataDeletionRequest.objects.create(**common)
    DataDeletionRequest.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=60))

    result = verify_queued_deletion_requests_job.execute_in_process()
    assert result.success

    for request in (recent, old):
        request.refresh_from_db()
    assert recent.status == RequestStatus.COMPLETED
    assert old.status == RequestStatus.QUEUED


def test_verify_queued_job_registered_in_clickhouse_location():
    from posthog.dags.locations.clickhouse import defs

    assert defs.get_job_def("verify_queued_deletion_requests_job") is not None


# ---------------------------------------------------------------------------
# Auto-approve sweep tests
# ---------------------------------------------------------------------------

AUTO_APPROVE_TEAM_ID = 77777


def _pending_event_removal(**overrides) -> DataDeletionRequest:
    now = datetime.now()
    fields = {
        "team_id": AUTO_APPROVE_TEAM_ID,
        "request_type": RequestType.EVENT_REMOVAL,
        "events": ["$pageview"],
        "start_time": now - timedelta(days=7),
        # Closed range: the sweep won't touch a request that is still collecting events.
        "end_time": now - timedelta(minutes=1),
        "status": RequestStatus.PENDING,
        "requires_approval": False,
        **overrides,
    }
    return DataDeletionRequest.objects.create(**fields)


@pytest.mark.django_db
def test_auto_approve_job_approves_small_pending_event_removal(cluster: ClickhouseCluster):
    cluster.any_host(_truncate_writable_events).result()
    now = datetime.now()
    events = [(AUTO_APPROVE_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i + 1)) for i in range(3)]
    cluster.any_host(partial(_insert_events, events)).result()
    request = _pending_event_removal()

    result = auto_approve_deletion_requests_job.execute_in_process()
    assert result.success

    request.refresh_from_db()
    assert request.status == RequestStatus.APPROVED
    assert request.approved is True
    assert request.approved_automatically is True
    # No human approved it, so the audit trail must not name one.
    assert request.approved_by is None
    assert request.approved_at is not None
    assert request.execution_mode == ExecutionMode.DEFERRED
    # The job decides against a count it measured itself, and persists it.
    assert request.count == 3
    assert request.stats_calculated_at is not None

    cluster.any_host(_truncate_writable_events).result()


@pytest.mark.django_db
def test_auto_approve_job_ignores_request_that_opted_out(cluster: ClickhouseCluster):
    cluster.any_host(_truncate_writable_events).result()
    request = _pending_event_removal(requires_approval=True)

    result = auto_approve_deletion_requests_job.execute_in_process()
    assert result.success

    request.refresh_from_db()
    assert request.status == RequestStatus.PENDING
    assert request.approved is False
    # Not even measured: the opt-out is a queryset filter, which is what bounds what a backlog of
    # requests the job can never act on costs in ClickHouse queries.
    assert request.count is None
    assert request.stats_calculated_at is None


@pytest.mark.django_db
def test_auto_approve_job_leaves_oversized_request_pending_but_refreshes_its_stats(cluster: ClickhouseCluster):
    cluster.any_host(_truncate_writable_events).result()
    now = datetime.now()
    events = [(AUTO_APPROVE_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i + 1)) for i in range(3)]
    cluster.any_host(partial(_insert_events, events)).result()
    request = _pending_event_removal()

    with patch("posthog.models.data_deletion_request.AUTO_APPROVE_MAX_TEAM_UUIDS", 3):
        result = auto_approve_deletion_requests_job.execute_in_process()
    assert result.success

    request.refresh_from_db()
    assert request.status == RequestStatus.PENDING
    assert request.approved is False
    # Measuring is the job's whole point, so the reviewer inherits a fresh count even when the
    # request is too big to approve.
    assert request.count == 3
    assert request.stats_calculated_at is not None

    cluster.any_host(_truncate_writable_events).result()


@pytest.mark.django_db
def test_auto_approve_job_skips_a_request_it_cannot_measure(cluster: ClickhouseCluster):
    cluster.any_host(_truncate_writable_events).result()
    now = datetime.now()
    events = [(AUTO_APPROVE_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=1))]
    cluster.any_host(partial(_insert_events, events)).result()
    # A predicate that no longer compiles (the referenced property was dropped, the syntax was
    # hand-edited in the DB) makes the stats fetch raise. It must not take the sweep down with it.
    broken = _pending_event_removal(hogql_predicate="this is not ) valid hogql")
    healthy = _pending_event_removal()

    result = auto_approve_deletion_requests_job.execute_in_process()
    assert result.success

    broken.refresh_from_db()
    healthy.refresh_from_db()
    assert broken.status == RequestStatus.PENDING
    assert healthy.status == RequestStatus.APPROVED

    cluster.any_host(_truncate_writable_events).result()


@pytest.mark.django_db
def test_auto_approve_sweep_does_not_let_stuck_requests_starve_new_ones(cluster: ClickhouseCluster):
    # A request the sweep can never approve stays PENDING with requires_approval False, so it is a
    # candidate on every tick, forever. Ordered by created_at it holds the front of the queue and a
    # newer request behind it is never even measured.
    cluster.any_host(_truncate_writable_events).result()
    now = datetime.now()
    events = [(AUTO_APPROVE_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i + 1)) for i in range(3)]
    cluster.any_host(partial(_insert_events, events)).result()

    stuck = _pending_event_removal()
    newer = _pending_event_removal()
    DataDeletionRequest.objects.filter(pk=stuck.pk).update(created_at=timezone.now() - timedelta(days=1))

    # One slot per tick, and a limit that keeps `stuck` permanently over it.
    with patch("posthog.models.data_deletion_request.AUTO_APPROVE_MAX_TEAM_UUIDS", 3):
        auto_approve_pending_requests(max_requests=1)
    # Second tick: the slot must go to the request that has never been looked at.
    auto_approve_pending_requests(max_requests=1)

    stuck.refresh_from_db()
    newer.refresh_from_db()
    assert stuck.status == RequestStatus.PENDING
    assert newer.status == RequestStatus.APPROVED

    cluster.any_host(_truncate_writable_events).result()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "uncounted_approved, expected",
    [
        (False, (RequestStatus.APPROVED, RequestStatus.PENDING)),
        (True, (RequestStatus.PENDING, RequestStatus.PENDING)),
    ],
)
def test_auto_approve_sweep_counts_queued_uuids_and_its_own_approvals_against_the_team_limit(
    cluster: ClickhouseCluster, uncounted_approved: bool, expected: tuple[RequestStatus, RequestStatus]
):
    cluster.any_host(_truncate_writable_events).result()
    cluster.any_host(_truncate_adhoc_events_deletion).result()
    now = datetime.now()
    events = [(AUTO_APPROVE_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i + 1)) for i in range(3)]
    cluster.any_host(partial(_insert_events, events)).result()
    cluster.any_host(
        lambda client: client.execute(
            f"INSERT INTO {ADHOC_EVENTS_DELETION_TABLE} (team_id, uuid) VALUES", [(AUTO_APPROVE_TEAM_ID, uuid4())]
        )
    ).result()
    for status, execution_mode in [
        (RequestStatus.APPROVED, ExecutionMode.IMMEDIATE),
        (RequestStatus.QUEUED, ExecutionMode.DEFERRED),
    ]:
        _pending_event_removal(status=status, execution_mode=execution_mode, count=1_000)
    if uncounted_approved:
        _pending_event_removal(status=RequestStatus.APPROVED, execution_mode=ExecutionMode.DEFERRED, count=None)
    first = _pending_event_removal()
    second = _pending_event_removal()
    DataDeletionRequest.objects.filter(pk=first.pk).update(created_at=timezone.now() - timedelta(minutes=1))

    # 1 queued uuid + 3 for the first request stays under 7. The second request's 3 would reach it.
    with patch("posthog.models.data_deletion_request.AUTO_APPROVE_MAX_TEAM_UUIDS", 7):
        outcome = auto_approve_pending_requests(max_requests=10)

    first.refresh_from_db()
    second.refresh_from_db()
    assert (first.status, second.status) == expected
    assert outcome.approved == expected.count(RequestStatus.APPROVED)

    cluster.any_host(_truncate_writable_events).result()
    cluster.any_host(_truncate_adhoc_events_deletion).result()


def test_auto_approve_job_registered_in_clickhouse_location():
    from posthog.dags.locations.clickhouse import defs

    assert defs.get_job_def("auto_approve_deletion_requests_job") is not None
    assert any(schedule.name == "auto_approve_deletion_requests_schedule" for schedule in defs.schedules or [])


@pytest.mark.django_db
@pytest.mark.parametrize(
    "candidate, launches",
    [
        pytest.param(None, False, id="no_candidate"),
        pytest.param({"stats_calculated_at": None}, True, id="never_measured"),
        pytest.param({"stats_calculated_at": timedelta(minutes=1)}, False, id="measured_this_tick"),
        pytest.param({"stats_calculated_at": timedelta(minutes=29)}, True, id="measured_last_tick"),
        pytest.param({"stats_calculated_at": None, "requires_approval": True}, False, id="opted_out"),
    ],
)
def test_auto_approve_schedule_launches_a_run_only_when_a_candidate_is_due(candidate, launches):
    # A schedule function that returns nothing is registered and cronned exactly like a working one,
    # but Dagster skips every tick ("Schedule function returned an empty result") and the sweep never
    # runs. Nothing else here would notice.
    if candidate is not None:
        measured_ago = candidate.pop("stats_calculated_at")
        DataDeletionRequest.objects.create(
            team_id=TEAM_ID,
            request_type=RequestType.EVENT_REMOVAL,
            events=["$pageview"],
            start_time=timezone.now() - timedelta(days=7),
            end_time=timezone.now() - timedelta(days=1),
            status=RequestStatus.PENDING,
            stats_calculated_at=None if measured_ago is None else timezone.now() - measured_ago,
            requires_approval=candidate.get("requires_approval", False),
        )

    with dagster.build_schedule_context(scheduled_execution_time=None) as context:
        result = auto_approve_deletion_requests_schedule.evaluate_tick(context)

    assert len(result.run_requests or []) == (1 if launches else 0)
    assert (result.skip_message is None) == launches


# ---------------------------------------------------------------------------
# Property removal tests
# ---------------------------------------------------------------------------

PROP_TEAM_ID = 88888


def test_deletion_request_context_loads_a_pickle_written_before_it_was_frozen() -> None:
    expected = DeletionRequestContext(
        request_id="r",
        team_id=PROP_TEAM_ID,
        start_time=datetime(2026, 1, 1, tzinfo=UTC),
        end_time=datetime(2026, 2, 1, tzinfo=UTC),
        events=["$pageview"],
        properties=["secret"],
    )

    # A plain @dataclass pickles as the class plus its __dict__. The pickle IO manager stores op outputs
    # that way, and a re-executed run loads them back into the current class.
    class PlainDataclassPickle:
        def __reduce_ex__(self, protocol):
            state = {f.name: getattr(expected, f.name) for f in fields(expected)}
            # typeshed leaves copyreg._reconstructor out, but every pickle of a plain object uses it.
            return (copyreg._reconstructor, (DeletionRequestContext, object, None), state)  # type: ignore[attr-defined]

    assert pickle.loads(pickle.dumps(PlainDataclassPickle())) == expected


def test_property_removal_cleaned_select_expressions() -> None:
    client = Mock(spec=Client)
    client.execute.return_value = [
        ("properties", "String"),
        ("person_properties", "String"),
        ("inserted_at", "Nullable(DateTime64(6, 'UTC'))"),
        ("_timestamp", "DateTime"),
    ]
    request = DeletionRequestContext(
        request_id=str(uuid4()),
        team_id=PROP_TEAM_ID,
        start_time=datetime.now() - timedelta(days=1),
        end_time=datetime.now(),
        events=["$pageview"],
        properties=["$ip"],
        person_properties=["email"],
    )

    cleaned = _cleaned_select_list(
        client,
        request,
        PropertyRemovalTarget(table="sharded_events", shard=1, json_schema=False),
        [],
        "2026-10-05 13:03:36.419459",
    )

    assert (
        "CAST(if(empty(properties), properties, JSONDropKeysPool(if(empty(properties), '{}', properties), %(keys)s)) "
        "AS String) AS `properties`" in cleaned.expressions
    )
    assert (
        "CAST(if(empty(person_properties), person_properties, "
        "JSONDropKeysPool(if(empty(person_properties), '{}', person_properties), %(person_keys)s)) "
        "AS String) AS `person_properties`" in cleaned.expressions
    )
    assert "`inserted_at`" in cleaned.expressions
    assert "CAST(toDateTime(toDateTime64(%(marker)s, 6, 'UTC')) + 1 AS DateTime) AS `_timestamp`" in cleaned.expressions


def _insert_events_with_properties(events: list[tuple], client: Client) -> None:
    """Insert events with (team_id, event, uuid, timestamp, properties_json)."""
    client.execute(
        "INSERT INTO writable_events (team_id, event, uuid, timestamp, properties) VALUES",
        events,
    )


def _get_properties(team_id: int, event_name: str, client: Client) -> list[dict]:
    result = client.execute(
        "SELECT properties FROM events WHERE team_id = %(team_id)s AND event = %(event)s",
        {"team_id": team_id, "event": event_name},
    )
    return [json.loads(row[0]) for row in result]


def _get_mat_column_values(team_id: int, event_name: str, column: str, client: Client) -> list[str]:
    result = client.execute(
        f"SELECT `{column}` FROM events WHERE team_id = %(team_id)s AND event = %(event)s",
        {"team_id": team_id, "event": event_name},
    )
    return [row[0] for row in result]


@pytest.mark.django_db
def test_load_property_removal_request_transitions_to_in_progress():
    request = DataDeletionRequest.objects.create(
        team_id=PROP_TEAM_ID,
        request_type=RequestType.PROPERTY_REMOVAL,
        events=["$pageview"],
        properties=["$ip", "metrics"],
        start_time=datetime.now() - timedelta(days=7),
        end_time=datetime.now(),
        status=RequestStatus.APPROVED,
    )

    config = DataDeletionRequestConfig(request_id=str(request.pk))
    context = build_op_context()
    result = load_property_removal_request(context, config)

    assert result.team_id == PROP_TEAM_ID
    assert result.properties == ["$ip", "metrics"]

    request.refresh_from_db()
    assert request.status == RequestStatus.IN_PROGRESS
    assert request.last_dagster_run_id == context.run_id


@pytest.mark.django_db
def test_load_property_removal_request_rejects_event_removal():
    request = DataDeletionRequest.objects.create(
        team_id=PROP_TEAM_ID,
        request_type=RequestType.EVENT_REMOVAL,
        events=["$pageview"],
        start_time=datetime.now() - timedelta(days=7),
        end_time=datetime.now(),
        status=RequestStatus.APPROVED,
    )

    config = DataDeletionRequestConfig(request_id=str(request.pk))
    context = build_op_context()

    with pytest.raises(Exception, match="not an approved property_removal request"):
        load_property_removal_request(context, config)


@pytest.mark.django_db
def test_load_property_removal_request_rejects_empty_properties():
    request = DataDeletionRequest.objects.create(
        team_id=PROP_TEAM_ID,
        request_type=RequestType.PROPERTY_REMOVAL,
        events=["$pageview"],
        properties=[],
        start_time=datetime.now() - timedelta(days=7),
        end_time=datetime.now(),
        status=RequestStatus.APPROVED,
    )

    config = DataDeletionRequestConfig(request_id=str(request.pk))
    context = build_op_context()

    with pytest.raises(Exception, match="no properties or person_properties specified"):
        load_property_removal_request(context, config)


@pytest.mark.django_db
def test_load_property_removal_request_persists_marker_across_attempts():
    request = DataDeletionRequest.objects.create(
        team_id=PROP_TEAM_ID,
        request_type=RequestType.PROPERTY_REMOVAL,
        events=["$pageview"],
        properties=["$ip"],
        start_time=datetime.now() - timedelta(days=7),
        end_time=datetime.now(),
        status=RequestStatus.APPROVED,
    )
    config = DataDeletionRequestConfig(request_id=str(request.pk))

    first = load_property_removal_request(build_op_context(), config)
    request.refresh_from_db()
    assert request.property_removal_marker is not None
    assert first.inserted_at_marker == request.property_removal_marker

    DataDeletionRequest.objects.filter(pk=request.pk).update(status=RequestStatus.APPROVED)
    second = load_property_removal_request(build_op_context(), config)
    assert second.inserted_at_marker == first.inserted_at_marker


def _insert_events_with_person_properties(events: list[tuple], client: Client) -> None:
    """Insert events with (team_id, event, uuid, timestamp, person_properties_json)."""
    client.execute(
        "INSERT INTO writable_events (team_id, event, uuid, timestamp, person_properties) VALUES",
        events,
    )


def _get_person_properties(team_id: int, event_name: str, client: Client) -> list[dict]:
    result = client.execute(
        "SELECT person_properties FROM events WHERE team_id = %(team_id)s AND event = %(event)s",
        {"team_id": team_id, "event": event_name},
    )
    return [json.loads(row[0]) if row[0] else {} for row in result]


@pytest.mark.django_db
def test_full_job_person_property_removal(cluster: ClickhouseCluster):
    """Keys in person_properties are removed; the event itself is preserved."""
    now = datetime.now()
    start_time = now - timedelta(days=7)
    end_time = now + timedelta(minutes=1)

    person_props_to_drop = json.dumps({"email": "user@example.com", "keep": "yes"})
    no_target_person_props = json.dumps({"keep": "yes", "other": "value"})

    target_events = [
        (PROP_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i), person_props_to_drop) for i in range(10)
    ]
    events_without_target = [
        (PROP_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i), no_target_person_props) for i in range(5)
    ]

    cluster.any_host(partial(_insert_events_with_person_properties, target_events + events_without_target)).result()

    assert cluster.any_host(partial(_count_events_by_name, PROP_TEAM_ID, "$pageview")).result() == 15

    request = DataDeletionRequest.objects.create(
        team_id=PROP_TEAM_ID,
        request_type=RequestType.PROPERTY_REMOVAL,
        events=["$pageview"],
        properties=[],
        person_properties=["email"],
        start_time=start_time,
        end_time=end_time,
        status=RequestStatus.APPROVED,
    )

    result = data_deletion_request_property_removal.execute_in_process(
        run_config={
            "ops": {
                "load_property_removal_request": {
                    "config": {"request_id": str(request.pk)},
                },
            },
        },
        resources={"cluster": cluster},
    )
    assert result.success

    # Events still exist (properties removed, not deleted)
    assert cluster.any_host(partial(_count_events_by_name, PROP_TEAM_ID, "$pageview")).result() == 15

    # Target key removed from person_properties
    all_person_props = cluster.any_host(partial(_get_person_properties, PROP_TEAM_ID, "$pageview")).result()
    for pprops in all_person_props:
        assert "email" not in pprops, f"email should be removed, got {pprops}"
    # Non-target key preserved on the events that had it
    events_with_keep = [p for p in all_person_props if "keep" in p]
    assert len(events_with_keep) == 15, "keep key should survive on all events"

    request.refresh_from_db()
    assert request.status == RequestStatus.COMPLETED


@pytest.mark.django_db
def test_full_job_both_properties_and_person_properties(cluster: ClickhouseCluster):
    """When both properties and person_properties are specified, both columns are cleaned."""
    now = datetime.now()
    start_time = now - timedelta(days=7)
    end_time = now + timedelta(minutes=1)

    props = json.dumps({"$ip": "1.2.3.4", "keep": "yes"})
    person_props = json.dumps({"email": "user@example.com", "keep_person": "yes"})

    events: list[tuple] = [
        (PROP_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i), props, person_props) for i in range(8)
    ]

    cluster.any_host(
        lambda client: client.execute(
            "INSERT INTO writable_events (team_id, event, uuid, timestamp, properties, person_properties) VALUES",
            events,
        )
    ).result()

    request = DataDeletionRequest.objects.create(
        team_id=PROP_TEAM_ID,
        request_type=RequestType.PROPERTY_REMOVAL,
        events=["$pageview"],
        properties=["$ip"],
        person_properties=["email"],
        start_time=start_time,
        end_time=end_time,
        status=RequestStatus.APPROVED,
    )

    result = data_deletion_request_property_removal.execute_in_process(
        run_config={
            "ops": {
                "load_property_removal_request": {
                    "config": {"request_id": str(request.pk)},
                },
            },
        },
        resources={"cluster": cluster},
    )
    assert result.success

    # Events preserved
    assert cluster.any_host(partial(_count_events_by_name, PROP_TEAM_ID, "$pageview")).result() == 8

    # $ip removed from properties
    all_props = cluster.any_host(partial(_get_properties, PROP_TEAM_ID, "$pageview")).result()
    for p in all_props:
        assert "$ip" not in p, f"$ip should be removed, got {p}"
        assert "keep" in p, f"keep should survive, got {p}"

    # email removed from person_properties
    all_person_props = cluster.any_host(partial(_get_person_properties, PROP_TEAM_ID, "$pageview")).result()
    for pp in all_person_props:
        assert "email" not in pp, f"email should be removed, got {pp}"
        assert "keep_person" in pp, f"keep_person should survive, got {pp}"

    request.refresh_from_db()
    assert request.status == RequestStatus.COMPLETED


@pytest.mark.django_db
def test_load_property_removal_request_loads_person_properties_only():
    """load_property_removal_request succeeds when properties=[] and person_properties is non-empty."""
    request = DataDeletionRequest.objects.create(
        team_id=PROP_TEAM_ID,
        request_type=RequestType.PROPERTY_REMOVAL,
        events=["$pageview"],
        properties=[],
        person_properties=["email", "phone"],
        start_time=datetime.now() - timedelta(days=7),
        end_time=datetime.now(),
        status=RequestStatus.APPROVED,
    )

    config = DataDeletionRequestConfig(request_id=str(request.pk))
    result = load_property_removal_request(build_op_context(), config)

    assert result.properties == []
    assert result.person_properties == ["email", "phone"]
    assert result.team_id == PROP_TEAM_ID
    request.refresh_from_db()
    assert request.status == RequestStatus.IN_PROGRESS


@pytest.mark.django_db
def test_full_job_person_property_removal_ignores_out_of_range_events(cluster: ClickhouseCluster):
    """Events outside the request time range must not have their person_properties modified."""
    now = datetime.now()
    start_time = now - timedelta(days=7)
    end_time = now + timedelta(minutes=1)

    person_props_with_key = json.dumps({"email": "user@example.com", "keep": "yes"})

    in_range = [(PROP_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i), person_props_with_key) for i in range(5)]
    out_of_range = [
        (PROP_TEAM_ID, "$pageview", uuid4(), now - timedelta(days=30), person_props_with_key) for _ in range(3)
    ]

    cluster.any_host(partial(_insert_events_with_person_properties, in_range + out_of_range)).result()

    request = DataDeletionRequest.objects.create(
        team_id=PROP_TEAM_ID,
        request_type=RequestType.PROPERTY_REMOVAL,
        events=["$pageview"],
        properties=[],
        person_properties=["email"],
        start_time=start_time,
        end_time=end_time,
        status=RequestStatus.APPROVED,
    )

    result = data_deletion_request_property_removal.execute_in_process(
        run_config={
            "ops": {
                "load_property_removal_request": {
                    "config": {"request_id": str(request.pk)},
                },
            },
        },
        resources={"cluster": cluster},
    )
    assert result.success

    all_person_props = cluster.any_host(partial(_get_person_properties, PROP_TEAM_ID, "$pageview")).result()

    emails_present = [p for p in all_person_props if "email" in p]
    emails_absent = [p for p in all_person_props if "email" not in p]
    # The 3 out-of-range events still have the email key
    assert len(emails_present) == 3, f"expected 3 out-of-range events to still have email, got {len(emails_present)}"
    # The 5 in-range events have had email removed
    assert len(emails_absent) == 5, f"expected 5 in-range events with email removed, got {len(emails_absent)}"


@pytest.mark.django_db
def test_full_job_person_property_removal_ignores_other_event_names(cluster: ClickhouseCluster):
    """Events with a different event name than requested must not have their person_properties modified."""
    now = datetime.now()
    start_time = now - timedelta(days=7)
    end_time = now + timedelta(minutes=1)

    person_props_with_key = json.dumps({"email": "user@example.com", "keep": "yes"})

    pageview_events = [
        (PROP_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i), person_props_with_key) for i in range(5)
    ]
    identify_events = [
        (PROP_TEAM_ID, "$identify", uuid4(), now - timedelta(hours=i), person_props_with_key) for i in range(4)
    ]

    cluster.any_host(partial(_insert_events_with_person_properties, pageview_events + identify_events)).result()

    request = DataDeletionRequest.objects.create(
        team_id=PROP_TEAM_ID,
        request_type=RequestType.PROPERTY_REMOVAL,
        events=["$pageview"],
        properties=[],
        person_properties=["email"],
        start_time=start_time,
        end_time=end_time,
        status=RequestStatus.APPROVED,
    )

    result = data_deletion_request_property_removal.execute_in_process(
        run_config={
            "ops": {
                "load_property_removal_request": {
                    "config": {"request_id": str(request.pk)},
                },
            },
        },
        resources={"cluster": cluster},
    )
    assert result.success

    pageview_props = cluster.any_host(partial(_get_person_properties, PROP_TEAM_ID, "$pageview")).result()
    for pprops in pageview_props:
        assert "email" not in pprops, f"$pageview should have email removed: {pprops}"

    identify_props = cluster.any_host(partial(_get_person_properties, PROP_TEAM_ID, "$identify")).result()
    for pprops in identify_props:
        assert "email" in pprops, f"$identify email should be untouched: {pprops}"


def _add_person_property_mat_columns(col_defs: list[tuple[str, str, str]], client: Client) -> None:
    """Add materialized columns sourced from person_properties for testing.

    Comment uses ``column_materializer::person_properties::<prop_name>`` so
    ``_get_affected_mat_columns(..., table_column="person_properties")`` picks them up.
    """
    from django.conf import settings

    db = settings.CLICKHOUSE_DATABASE
    for col_name, prop_name, col_type in col_defs:
        comment = f"column_materializer::person_properties::{prop_name}"
        client.execute(
            f"ALTER TABLE {db}.sharded_events "
            f"ADD COLUMN IF NOT EXISTS `{col_name}` {col_type} "
            f"DEFAULT JSONExtractRaw(person_properties, '{prop_name}')"
        )
        client.execute(f"ALTER TABLE {db}.events ADD COLUMN IF NOT EXISTS `{col_name}` {col_type} COMMENT '{comment}'")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "col_defs, person_properties_to_delete, expected_empty_cols",
    [
        pytest.param(
            [("mat_pp_email", "email", "String")],
            ["email"],
            ["mat_pp_email"],
            id="single_person_property",
        ),
        pytest.param(
            [
                ("mat_pp_phone", "phone", "String"),
                ("mat_pp_city", "city", "Nullable(String)"),
            ],
            ["phone", "city"],
            ["mat_pp_phone", "mat_pp_city"],
            id="multiple_person_properties_mixed_nullable",
        ),
    ],
)
def test_full_job_person_property_removal_clears_mat_columns(
    cluster: ClickhouseCluster,
    col_defs: list[tuple[str, str, str]],
    person_properties_to_delete: list[str],
    expected_empty_cols: list[str],
):
    """Materialized columns sourced from person_properties are zeroed when those keys are deleted."""
    cluster.any_host(partial(_add_person_property_mat_columns, col_defs)).result()

    try:
        now = datetime.now()
        start_time = now - timedelta(days=7)
        end_time = now + timedelta(minutes=1)

        target_person_props = {prop: "secret" for _, prop, _ in col_defs}
        target_person_props["keep"] = "yes"
        pp_with_target = json.dumps(target_person_props)
        pp_without_target = json.dumps({"keep": "yes", "other": "value"})

        target_events = [
            (PROP_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i), pp_with_target) for i in range(20)
        ]
        control_events = [
            (PROP_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i), pp_without_target) for i in range(10)
        ]

        cluster.any_host(partial(_insert_events_with_person_properties, target_events + control_events)).result()

        # Precondition: mat columns have values populated from person_properties
        for col_name in expected_empty_cols:
            mat_values = cluster.any_host(partial(_get_mat_column_values, PROP_TEAM_ID, "$pageview", col_name)).result()
            assert any(v and "secret" in v for v in mat_values), (
                f"expected 'secret' in {col_name} before deletion, got {set(mat_values)}"
            )

        request = DataDeletionRequest.objects.create(
            team_id=PROP_TEAM_ID,
            request_type=RequestType.PROPERTY_REMOVAL,
            events=["$pageview"],
            properties=[],
            person_properties=person_properties_to_delete,
            start_time=start_time,
            end_time=end_time,
            status=RequestStatus.APPROVED,
        )

        result = data_deletion_request_property_removal.execute_in_process(
            run_config={
                "ops": {
                    "load_property_removal_request": {
                        "config": {"request_id": str(request.pk)},
                    },
                },
            },
            resources={"cluster": cluster},
        )
        assert result.success

        # Events still exist — only person_properties mutated
        assert cluster.any_host(partial(_count_events_by_name, PROP_TEAM_ID, "$pageview")).result() == 30

        # Target keys removed from person_properties JSON
        all_pp = cluster.any_host(partial(_get_person_properties, PROP_TEAM_ID, "$pageview")).result()
        for pp in all_pp:
            for prop in person_properties_to_delete:
                assert prop not in pp, f"{prop} should be removed from person_properties, got {pp}"
            assert "keep" in pp, f"keep should be preserved, got {pp}"

        # Materialized columns zeroed out
        for col_name in expected_empty_cols:
            mat_values = cluster.any_host(partial(_get_mat_column_values, PROP_TEAM_ID, "$pageview", col_name)).result()
            non_empty = [v for v in mat_values if v and v not in ("", None)]
            assert not non_empty, f"{col_name} should be empty after deletion, got non-empty: {set(non_empty)}"

        request.refresh_from_db()
        assert request.status == RequestStatus.COMPLETED
    finally:
        cluster.any_host(partial(_drop_default_mat_columns, col_defs)).result()


@pytest.mark.django_db
def test_full_job_property_removal(cluster: ClickhouseCluster):
    now = datetime.now()
    start_time = now - timedelta(days=7)
    end_time = now + timedelta(minutes=1)

    props_to_drop_obj = {
        "$ip": "1.2.3.4",
        "metrics": "data",
        "keep": "yes",
        "sub": {"prop": "value"},
        "sub2": {"a": "b", "c": "d"},
    }
    props_to_drop = json.dumps(props_to_drop_obj)
    no_target_props = json.dumps({"keep": "yes", "other": "value"})

    target_events = [(PROP_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i), props_to_drop) for i in range(30)]
    events_without_props = [
        (PROP_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i), no_target_props) for i in range(20)
    ]
    other_event = [(PROP_TEAM_ID, "$identify", uuid4(), now - timedelta(hours=i), props_to_drop) for i in range(10)]

    cluster.any_host(
        partial(_insert_events_with_properties, target_events + events_without_props + other_event)
    ).result()

    # Precondition: all events present
    assert cluster.any_host(partial(_count_events_by_name, PROP_TEAM_ID, "$pageview")).result() == 50
    assert cluster.any_host(partial(_count_events_by_name, PROP_TEAM_ID, "$identify")).result() == 10

    request = DataDeletionRequest.objects.create(
        team_id=PROP_TEAM_ID,
        request_type=RequestType.PROPERTY_REMOVAL,
        events=["$pageview"],
        properties=["$ip", "metrics", "sub.prop", "sub2.a"],
        start_time=start_time,
        end_time=end_time,
        status=RequestStatus.APPROVED,
    )

    result = data_deletion_request_property_removal.execute_in_process(
        run_config={
            "ops": {
                "load_property_removal_request": {
                    "config": {"request_id": str(request.pk)},
                },
            },
        },
        resources={"cluster": cluster},
    )
    assert result.success

    # Events still exist (not deleted, only properties modified)
    assert cluster.any_host(partial(_count_events_by_name, PROP_TEAM_ID, "$pageview")).result() == 50

    # Target properties removed from matching events
    pageview_props = cluster.any_host(partial(_get_properties, PROP_TEAM_ID, "$pageview")).result()
    for props in pageview_props:
        assert "$ip" not in props, f"$ip should be removed, got {props}"
        assert "metrics" not in props, f"metrics should be removed, got {props}"
        assert "prop" not in props.get("sub", {}), f"sub.prop should be removed, got {props}"
        assert "keep" in props, f"keep should be preserved, got {props}"
        sub = props.get("sub2", None)
        if sub is not None:
            assert "a" not in sub, f"sub.prop should be removed, got {props}"
            assert "c" in sub, f"sub.prop should be preserved, got {props}"

    # $identify events untouched (different event name, not in request)
    identify_props = cluster.any_host(partial(_get_properties, PROP_TEAM_ID, "$identify")).result()
    for props in identify_props:
        assert props_to_drop_obj == props, f"Properties should not be modified, got {props}"

    # Status transitioned to COMPLETED
    request.refresh_from_db()
    assert request.status == RequestStatus.COMPLETED


@pytest.mark.django_db
def test_full_job_property_removal_single_property(cluster: ClickhouseCluster):
    now = datetime.now()
    start_time = now - timedelta(days=7)
    end_time = now + timedelta(minutes=1)

    props = json.dumps({"secret": "value", "keep_me": "yes"})
    events = [(PROP_TEAM_ID, "custom_event", uuid4(), now - timedelta(hours=i), props) for i in range(20)]

    cluster.any_host(partial(_insert_events_with_properties, events)).result()

    request = DataDeletionRequest.objects.create(
        team_id=PROP_TEAM_ID,
        request_type=RequestType.PROPERTY_REMOVAL,
        events=["custom_event"],
        properties=["secret"],
        start_time=start_time,
        end_time=end_time,
        status=RequestStatus.APPROVED,
    )

    result = data_deletion_request_property_removal.execute_in_process(
        run_config={
            "ops": {
                "load_property_removal_request": {
                    "config": {"request_id": str(request.pk)},
                },
            },
        },
        resources={"cluster": cluster},
    )
    assert result.success

    all_props = cluster.any_host(partial(_get_properties, PROP_TEAM_ID, "custom_event")).result()
    for event_props in all_props:
        assert "secret" not in event_props
        assert "keep_me" in event_props

    request.refresh_from_db()
    assert request.status == RequestStatus.COMPLETED


@pytest.mark.django_db
def test_full_job_property_removal_applies_hogql_predicate(cluster: ClickhouseCluster):
    """A property removal scoped by hogql_predicate must clean only matching events."""
    from posthog.models.organization import Organization
    from posthog.models.team import Team

    org = Organization.objects.create(name="test-org-prop-hogql")
    team = Team.objects.create(organization=org, name="test-team-prop-hogql")

    now = datetime.now()
    start_time = now - timedelta(days=7)
    end_time = now + timedelta(minutes=1)

    chrome_props = json.dumps({"secret": "value", "$browser": "Chrome"})
    firefox_props = json.dumps({"secret": "value", "$browser": "Firefox"})
    chrome_events = [(team.id, "$pageview", uuid4(), now - timedelta(hours=i), chrome_props) for i in range(10)]
    firefox_events = [(team.id, "$pageview", uuid4(), now - timedelta(hours=i), firefox_props) for i in range(5)]

    cluster.any_host(partial(_insert_events_with_properties, chrome_events + firefox_events)).result()

    request = DataDeletionRequest.objects.create(
        team_id=team.id,
        request_type=RequestType.PROPERTY_REMOVAL,
        events=["$pageview"],
        properties=["secret"],
        start_time=start_time,
        end_time=end_time,
        hogql_predicate="properties.$browser = 'Chrome'",
        status=RequestStatus.APPROVED,
    )

    result = data_deletion_request_property_removal.execute_in_process(
        run_config={
            "ops": {
                "load_property_removal_request": {
                    "config": {"request_id": str(request.pk)},
                },
            },
        },
        resources={"cluster": cluster},
    )
    assert result.success

    # Chrome events: secret cleaned, $browser preserved
    all_props = cluster.any_host(partial(_get_properties, team.id, "$pageview")).result()
    chrome = [p for p in all_props if p.get("$browser") == "Chrome"]
    firefox = [p for p in all_props if p.get("$browser") == "Firefox"]
    assert len(chrome) == 10, f"expected 10 Chrome rows, got {len(chrome)}"
    assert len(firefox) == 5, f"expected 5 Firefox rows untouched, got {len(firefox)}"
    for props in chrome:
        assert "secret" not in props, f"Chrome event still has secret: {props}"
    for props in firefox:
        assert props.get("secret") == "value", f"Firefox event must keep secret: {props}"


def _assert_subfield_removed(props: dict, path: str) -> None:
    """Assert a dotted subfield path was removed from props."""
    parts = path.split(".")
    obj = props
    for part in parts[:-1]:
        obj = obj.get(part, {})
    assert parts[-1] not in obj, f"{path} should be removed, got {props}"


def _assert_subfield_present(props: dict, path: str, expected_value: object) -> None:
    """Assert a dotted subfield path is present with expected value.

    Skips if a parent key is missing (control event that never had this structure).
    """
    parts = path.split(".")
    obj = props
    for part in parts[:-1]:
        child = obj.get(part)
        if child is None:
            return
        obj = child
    assert obj.get(parts[-1]) == expected_value, f"{path} should be {expected_value}, got {props}"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "properties, target_props_obj, expected_removed, expected_preserved",
    [
        pytest.param(
            ["sub.prop", "sub2.a"],
            {"keep": "yes", "sub": {"prop": "value", "other": "keep"}, "sub2": {"a": "b", "c": "d"}},
            ["sub.prop", "sub2.a"],
            [("keep", "yes"), ("sub.other", "keep"), ("sub2.c", "d")],
            id="multiple_subfields",
        ),
        pytest.param(
            ["nested.secret"],
            {"keep": "yes", "nested": {"secret": "value", "visible": "ok"}},
            ["nested.secret"],
            [("keep", "yes"), ("nested.visible", "ok")],
            id="single_subfield",
        ),
    ],
)
def test_full_job_property_removal_subfield_only(
    cluster: ClickhouseCluster,
    properties: list[str],
    target_props_obj: dict,
    expected_removed: list[str],
    expected_preserved: list[tuple[str, object]],
):
    now = datetime.now()
    start_time = now - timedelta(days=7)
    end_time = now + timedelta(minutes=1)

    target_props = json.dumps(target_props_obj)
    no_target_props = json.dumps({"keep": "yes", "other": "value"})

    target_events = [(PROP_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i), target_props) for i in range(30)]
    control_events = [
        (PROP_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i), no_target_props) for i in range(20)
    ]

    cluster.any_host(partial(_insert_events_with_properties, target_events + control_events)).result()

    request = DataDeletionRequest.objects.create(
        team_id=PROP_TEAM_ID,
        request_type=RequestType.PROPERTY_REMOVAL,
        events=["$pageview"],
        properties=properties,
        start_time=start_time,
        end_time=end_time,
        status=RequestStatus.APPROVED,
    )

    result = data_deletion_request_property_removal.execute_in_process(
        run_config={
            "ops": {
                "load_property_removal_request": {
                    "config": {"request_id": str(request.pk)},
                },
            },
        },
        resources={"cluster": cluster},
    )
    assert result.success

    assert cluster.any_host(partial(_count_events_by_name, PROP_TEAM_ID, "$pageview")).result() == 50

    all_props = cluster.any_host(partial(_get_properties, PROP_TEAM_ID, "$pageview")).result()
    for props in all_props:
        for path in expected_removed:
            _assert_subfield_removed(props, path)
        for path, value in expected_preserved:
            _assert_subfield_present(props, path, value)

    request.refresh_from_db()
    assert request.status == RequestStatus.COMPLETED


def _add_default_mat_columns(col_defs: list[tuple[str, str, str]], client: Client) -> None:
    """Add materialized columns to events tables for testing.

    Mirrors production: ``sharded_events`` gets the column with the ``DEFAULT``
    expression but no comment, ``events`` (distributed) gets just the type plus
    the ``column_materializer::`` comment. See ``materialize()`` in
    ee/clickhouse/materialized_columns/columns.py.

    Each entry is (col_name, prop_name, col_type).
    """
    from django.conf import settings

    db = settings.CLICKHOUSE_DATABASE
    for col_name, prop_name, col_type in col_defs:
        comment = f"column_materializer::properties::{prop_name}"
        client.execute(
            f"ALTER TABLE {db}.sharded_events "
            f"ADD COLUMN IF NOT EXISTS `{col_name}` {col_type} "
            f"DEFAULT JSONExtractRaw(properties, '{prop_name}')"
        )
        client.execute(f"ALTER TABLE {db}.events ADD COLUMN IF NOT EXISTS `{col_name}` {col_type} COMMENT '{comment}'")


def _drop_default_mat_columns(col_defs: list[tuple[str, str, str]], client: Client) -> None:
    from django.conf import settings

    db = settings.CLICKHOUSE_DATABASE
    for col_name, _prop, _typ in col_defs:
        for table in ("sharded_events", "events"):
            client.execute(f"ALTER TABLE {db}.{table} DROP COLUMN IF EXISTS `{col_name}`")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "col_defs, properties_to_delete, expected_empty_cols",
    [
        pytest.param(
            [("mat_test_single", "test_single", "String")],
            ["test_single"],
            ["mat_test_single"],
            id="single_property",
        ),
        pytest.param(
            [
                ("mat_test_a", "test_a", "String"),
                ("mat_test_b", "test_b", "Nullable(String)"),
            ],
            ["test_a", "test_b"],
            ["mat_test_a", "mat_test_b"],
            id="multiple_properties_mixed_nullable",
        ),
    ],
)
def test_full_job_property_removal_clears_materialized_columns(
    cluster: ClickhouseCluster,
    col_defs: list[tuple[str, str, str]],
    properties_to_delete: list[str],
    expected_empty_cols: list[str],
):
    cluster.any_host(partial(_add_default_mat_columns, col_defs)).result()

    try:
        now = datetime.now()
        start_time = now - timedelta(days=7)
        end_time = now + timedelta(minutes=1)

        target_props = {prop: "secret" for _, prop, _ in col_defs}
        target_props["keep"] = "yes"
        props_with_target = json.dumps(target_props)
        props_without_target = json.dumps({"keep": "yes", "other": "value"})

        target_events = [
            (PROP_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i), props_with_target) for i in range(20)
        ]
        control_events = [
            (PROP_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i), props_without_target) for i in range(10)
        ]

        cluster.any_host(partial(_insert_events_with_properties, target_events + control_events)).result()

        # Precondition: DEFAULT mat columns have values
        for col_name in expected_empty_cols:
            mat_values = cluster.any_host(partial(_get_mat_column_values, PROP_TEAM_ID, "$pageview", col_name)).result()
            assert any(v and "secret" in v for v in mat_values), f"expected secret in {col_name}, got {set(mat_values)}"

        request = DataDeletionRequest.objects.create(
            team_id=PROP_TEAM_ID,
            request_type=RequestType.PROPERTY_REMOVAL,
            events=["$pageview"],
            properties=properties_to_delete,
            start_time=start_time,
            end_time=end_time,
            status=RequestStatus.APPROVED,
        )

        result = data_deletion_request_property_removal.execute_in_process(
            run_config={
                "ops": {
                    "load_property_removal_request": {
                        "config": {"request_id": str(request.pk)},
                    },
                },
            },
            resources={"cluster": cluster},
        )
        assert result.success

        assert cluster.any_host(partial(_count_events_by_name, PROP_TEAM_ID, "$pageview")).result() == 30

        all_props = cluster.any_host(partial(_get_properties, PROP_TEAM_ID, "$pageview")).result()
        for props in all_props:
            for prop in properties_to_delete:
                assert prop not in props, f"{prop} should be removed, got {props}"
            assert "keep" in props, f"keep should be preserved, got {props}"

        # DEFAULT materialized columns cleared
        for col_name in expected_empty_cols:
            mat_values = cluster.any_host(partial(_get_mat_column_values, PROP_TEAM_ID, "$pageview", col_name)).result()
            non_empty = [v for v in mat_values if v and v not in ("", None)]
            assert not non_empty, f"{col_name} should be empty, got non-empty values: {set(non_empty)}"

        request.refresh_from_db()
        assert request.status == RequestStatus.COMPLETED
    finally:
        cluster.any_host(partial(_drop_default_mat_columns, col_defs)).result()


def _insert_events_with_properties_and_inserted_at(events: list[tuple], client: Client, **row_values: object) -> None:
    # writable_events does not expose inserted_at, so write the shard-local table directly.
    columns = ", ".join(["team_id, event, uuid, distinct_id, timestamp, properties, inserted_at", *row_values])
    client.execute(
        f"INSERT INTO sharded_events ({columns}) VALUES",
        [(*row, *row_values.values()) for row in events],
    )


def _row_counts_against_marker(team_id: int, marker: datetime, client: Client) -> tuple[int, int, int]:
    # Rows with the bumped _timestamp, rows ingested before the marker, and all rows.
    marker_str = marker.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")
    row = client.execute(
        "SELECT countIf(_timestamp = toDateTime(toDateTime64(%(marker)s, 6, 'UTC')) + 1), "
        "countIf(inserted_at < toDateTime64(%(marker)s, 6, 'UTC')), count() "
        "FROM events WHERE team_id = %(team_id)s",
        {"team_id": team_id, "marker": marker_str},
    )
    return row[0][0], row[0][1], row[0][2]


@pytest.mark.django_db
def test_full_job_property_removal_leaves_events_ingested_after_marker_untouched(cluster: ClickhouseCluster):
    from django.utils import timezone

    marker = timezone.now()
    now = datetime.now()
    props = json.dumps({"secret": "value", "keep": "yes"})
    in_scope = [
        (PROP_TEAM_ID, "$pageview", uuid4(), "user-1", now - timedelta(hours=i + 1), props, marker - timedelta(hours=1))
        for i in range(5)
    ]
    late = [
        (PROP_TEAM_ID, "$pageview", uuid4(), "user-1", now - timedelta(hours=1), props, marker + timedelta(hours=1))
    ]
    cluster.any_host(partial(_insert_events_with_properties_and_inserted_at, in_scope + late)).result()

    request = DataDeletionRequest.objects.create(
        team_id=PROP_TEAM_ID,
        request_type=RequestType.PROPERTY_REMOVAL,
        events=["$pageview"],
        properties=["secret"],
        start_time=now - timedelta(days=7),
        end_time=now + timedelta(minutes=1),
        status=RequestStatus.APPROVED,
        property_removal_marker=marker,
    )
    result = data_deletion_request_property_removal.execute_in_process(
        run_config={"ops": {"load_property_removal_request": {"config": {"request_id": str(request.pk)}}}},
        resources={"cluster": cluster},
    )
    assert result.success

    # No duplicates: 5 cleaned + 1 late original, nothing else.
    assert cluster.any_host(partial(_count_events_by_name, PROP_TEAM_ID, "$pageview")).result() == 6
    all_props = cluster.any_host(partial(_get_properties, PROP_TEAM_ID, "$pageview")).result()
    assert sum(1 for p in all_props if "secret" in p) == 1  # only the late arrival keeps it


def _property_removal_request(start_time: datetime, **overrides) -> DataDeletionRequest:
    return DataDeletionRequest.objects.create(
        **{
            "team_id": PROP_TEAM_ID,
            "request_type": RequestType.PROPERTY_REMOVAL,
            "events": ["$pageview"],
            "properties": ["secret"],
            "start_time": start_time,
            "end_time": datetime.now(UTC) + timedelta(minutes=1),
            "status": RequestStatus.APPROVED,
            **overrides,
        }
    )


def _request_context(request: DataDeletionRequest) -> DeletionRequestContext:
    assert request.start_time is not None and request.end_time is not None
    return DeletionRequestContext(
        request_id=str(request.pk),
        team_id=request.team_id,
        start_time=request.start_time,
        end_time=request.end_time,
        events=request.events,
        properties=request.properties,
        person_properties=list(request.person_properties or []),
        delete_all_events=request.delete_all_events,
        execution_mode=request.execution_mode,
        hogql_predicate=request.hogql_predicate or "",
        inserted_at_marker=request.property_removal_marker,
    )


def _property_removal_targets(cluster: ClickhouseCluster, ctx: DeletionRequestContext) -> list[PropertyRemovalTarget]:
    return [output.value for output in get_property_removal_shards(build_op_context(), cluster, ctx)]


def _non_empty_staged_files(cluster: ClickhouseCluster, ctx: DeletionRequestContext) -> list[str]:
    # The One format lists files without reading them, so emptied files do not need a schema.
    location = S3StagingLocation.for_data_deletion()
    args = location.s3_args(f"property_removal/{ctx.request_id}/*/*/data/*.native", "One")
    rows = cluster.any_host(lambda client: client.execute(f"SELECT _path FROM s3({args}) WHERE _size > 0")).result()
    return [path for (path,) in rows]


def _fail_before_recording(step: str):
    original = _ShardStaging.finish_step

    def finish_step(self: _ShardStaging, client: Client, name: str, payload: dict) -> None:
        # The step's work is already done when its progress file is written, so failing here leaves
        # that work behind with no record of it.
        if name == step:
            raise Exception(f"died before recording {step}")
        original(self, client, name, payload)

    return patch.object(_ShardStaging, "finish_step", finish_step)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "failure,failed_runs",
    [
        ("delete", 1),
        # The originals are already deleted when the attempt dies, so the staged files hold the only
        # copy. The retry must keep them rather than copy the now-empty source again.
        ("after_delete", 1),
        ("reingest", 1),
        # The second failed attempt clears the month with the same command as the first. The clear
        # must run again, not adopt the first attempt's finished mutation.
        ("reingest", 2),
    ],
)
def test_full_job_property_removal_fresh_run_after_failure_restores_every_row(
    cluster: ClickhouseCluster, failure: str, failed_runs: int
):
    now = datetime.now(UTC)
    props = json.dumps({"secret": "value", "keep": "yes"})
    # Three months, so the reingest writes one staged file per month and a failure lands mid-way.
    timestamps = [now - timedelta(days=days, hours=i) for days in (1, 35, 70) for i in range(5)]
    events = [(PROP_TEAM_ID, "$pageview", uuid4(), ts, props) for ts in timestamps]
    cluster.any_host(partial(_insert_events_with_properties, events)).result()
    months = sorted({ts.strftime("%Y%m") for ts in timestamps})
    # A legacy row with no inserted_at, in the month the reingest retries.
    legacy_ts = next(ts for ts in timestamps if ts.strftime("%Y%m") == months[1])
    cluster.any_host(
        partial(
            _insert_events_with_properties_and_inserted_at,
            [(PROP_TEAM_ID, "$pageview", uuid4(), "legacy", legacy_ts, props, None)],
        )
    ).result()

    request = _property_removal_request(start_time=now - timedelta(days=100))
    run_config = {"ops": {"load_property_removal_request": {"config": {"request_id": str(request.pk)}}}}

    for _ in range(failed_runs):
        inject = {
            "delete": lambda: patch.object(
                LightweightDeleteMutationRunner, "__call__", side_effect=Exception("delete-originals failed")
            ),
            "after_delete": lambda: _fail_before_recording("deleted"),
            "reingest": lambda: _fail_before_recording(f"reingested_{months[1]}"),
        }[failure]()
        with inject:
            failed = data_deletion_request_property_removal.execute_in_process(
                run_config=run_config, resources={"cluster": cluster}, raise_on_error=False
            )
        assert not failed.success
        request.refresh_from_db()
        assert request.status == RequestStatus.FAILED
        DataDeletionRequest.objects.filter(pk=request.pk).update(status=RequestStatus.APPROVED)
    marker = request.property_removal_marker
    assert marker is not None

    # A late copy of a staged event, in the month the reingest retries. It arrives after the marker, so it
    # is out of scope, and Kafka received it in the second that cleaned rows carry in _timestamp.
    late_uuid, late_ts = next((uuid, ts) for _, _, uuid, ts, _ in events if ts.strftime("%Y%m") == months[1])
    cluster.any_host(
        partial(
            _insert_events_with_properties_and_inserted_at,
            [(PROP_TEAM_ID, "$pageview", late_uuid, "late", late_ts, props, marker + timedelta(seconds=2))],
            _timestamp=marker.replace(microsecond=0) + timedelta(seconds=1),
        )
    ).result()

    # The admin Retry button starts a fresh run from the load op.
    rerun = data_deletion_request_property_removal.execute_in_process(
        run_config=run_config, resources={"cluster": cluster}
    )
    assert rerun.success

    assert cluster.any_host(partial(_count_events_by_name, PROP_TEAM_ID, "$pageview")).result() == len(events) + 2
    all_props = cluster.any_host(partial(_get_properties, PROP_TEAM_ID, "$pageview")).result()
    assert all("keep" in row_props for row_props in all_props)
    assert sum("secret" in row_props for row_props in all_props) == 1
    # Cleaned rows keep their original inserted_at, so a deletion requested before the removal reaches them.
    counts = cluster.any_host(partial(_row_counts_against_marker, PROP_TEAM_ID, marker)).result()
    assert counts == (len(events) + 2, len(events), len(events) + 2)
    # Cleanup empties every staged file once the request is verified.
    assert _non_empty_staged_files(cluster, _request_context(request)) == []
    request.refresh_from_db()
    assert request.status == RequestStatus.COMPLETED


@pytest.mark.django_db
def test_reingest_refuses_staged_rows_without_the_cleaned_timestamp(cluster: ClickhouseCluster):
    now = datetime.now(UTC)
    props = json.dumps({"secret": "value", "keep": "yes"})
    events = [(PROP_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i + 1), props) for i in range(3)]
    cluster.any_host(partial(_insert_events_with_properties, events)).result()
    request = _property_removal_request(start_time=now - timedelta(days=7))
    run_config = {"ops": {"load_property_removal_request": {"config": {"request_id": str(request.pk)}}}}

    # An earlier version of the job staged rows with their Kafka _timestamp, then died after the delete.
    with (
        patch("posthog.dags.data_deletion_requests._CLEANED_TIMESTAMP", "`_timestamp`"),
        _fail_before_recording("deleted"),
    ):
        assert not data_deletion_request_property_removal.execute_in_process(
            run_config=run_config, resources={"cluster": cluster}, raise_on_error=False
        ).success
    DataDeletionRequest.objects.filter(pk=request.pk).update(status=RequestStatus.APPROVED)

    rerun = data_deletion_request_property_removal.execute_in_process(
        run_config=run_config, resources={"cluster": cluster}, raise_on_error=False
    )

    assert not rerun.success
    assert cluster.any_host(partial(_count_events_by_name, PROP_TEAM_ID, "$pageview")).result() == 0
    assert _non_empty_staged_files(cluster, _request_context(request)) != []


def _staged_by_previous_version(timestamp_kept: bool):
    # The previous version stamped inserted_at with the marker. On a table that was not a ReplacingMergeTree
    # it also kept the Kafka _timestamp.
    def cleaned_select_list(*args, **kwargs):
        cleaned = _cleaned_select_list(*args, **kwargs)
        expressions = [
            "toDateTime64(%(marker)s, 6, 'UTC') AS `inserted_at`" if expression == "`inserted_at`" else expression
            for expression in cleaned.expressions
        ]
        if timestamp_kept:
            expressions = [
                "`_timestamp`" if expression.endswith("AS `_timestamp`") else expression for expression in expressions
            ]
        return replace(cleaned, expressions=expressions)

    return patch("posthog.dags.data_deletion_requests._cleaned_select_list", cleaned_select_list)


@pytest.mark.django_db
@pytest.mark.parametrize("timestamp_kept", [True, False], ids=["plain_merge_tree", "replacing_merge_tree"])
def test_delete_rebuilds_a_copy_staged_by_the_previous_version(cluster: ClickhouseCluster, timestamp_kept: bool):
    now = datetime.now(UTC)
    props = json.dumps({"secret": "value", "keep": "yes"})
    events = [(PROP_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i + 1), props) for i in range(3)]
    cluster.any_host(partial(_insert_events_with_properties, events)).result()
    request = _property_removal_request(start_time=now - timedelta(days=7))
    run_config = {"ops": {"load_property_removal_request": {"config": {"request_id": str(request.pk)}}}}

    def run():
        result = data_deletion_request_property_removal.execute_in_process(
            run_config=run_config, resources={"cluster": cluster}, raise_on_error=False
        )
        DataDeletionRequest.objects.filter(pk=request.pk, status=RequestStatus.FAILED).update(
            status=RequestStatus.APPROVED
        )
        return result.success

    # The delete refuses a copy in the previous version's format and discards it before deleting anything.
    with _staged_by_previous_version(timestamp_kept):
        assert not run()
    # The next run copies the intact originals again.
    assert run()

    request.refresh_from_db()
    assert request.status == RequestStatus.COMPLETED
    assert request.property_removal_marker is not None
    counts = cluster.any_host(
        partial(_row_counts_against_marker, PROP_TEAM_ID, request.property_removal_marker)
    ).result()
    assert counts == (len(events), len(events), len(events))
    assert not any(
        "secret" in row for row in cluster.any_host(partial(_get_properties, PROP_TEAM_ID, "$pageview")).result()
    )


@pytest.mark.django_db
def test_a_property_removal_waits_for_an_unfinished_one_on_the_same_team(cluster: ClickhouseCluster):
    now = datetime.now(UTC)
    props = json.dumps({"secret": "value", "other": "value", "keep": "yes"})
    events = [(PROP_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i + 1), props) for i in range(3)]
    cluster.any_host(partial(_insert_events_with_properties, events)).result()
    first = _property_removal_request(start_time=now - timedelta(days=7))
    second = _property_removal_request(start_time=now - timedelta(days=7), properties=["other"])

    def run(request: DataDeletionRequest) -> bool:
        DataDeletionRequest.objects.filter(pk=request.pk, status=RequestStatus.FAILED).update(
            status=RequestStatus.APPROVED
        )
        return data_deletion_request_property_removal.execute_in_process(
            run_config={"ops": {"load_property_removal_request": {"config": {"request_id": str(request.pk)}}}},
            resources={"cluster": cluster},
            raise_on_error=False,
        ).success

    # The first removal stages its copy and dies before it deletes anything.
    with _fail_before_recording("delete_started"):
        assert not run(first)
    # A second removal would rewrite the rows the first one staged, so it refuses to start.
    assert not run(second)
    second.refresh_from_db()
    assert second.property_removal_marker is None

    assert run(first)
    assert run(second)

    all_props = cluster.any_host(partial(_get_properties, PROP_TEAM_ID, "$pageview")).result()
    assert len(all_props) == len(events)
    assert all("secret" not in row and "other" not in row and "keep" in row for row in all_props)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "state, marker_kept",
    [
        ({"attempt_count": 0}, False),
        ({"attempt_count": 1}, True),
        # A duplicate run's load refuses the request that a first run is still working on.
        (
            {
                "attempt_count": 1,
                "status": RequestStatus.IN_PROGRESS,
                "property_removal_marker": datetime.now(UTC),
                "last_dagster_run_id": "active-run",
            },
            True,
        ),
    ],
    ids=["first_run", "later_run", "duplicate_of_an_active_first_run"],
)
def test_a_first_run_that_fails_before_staging_releases_the_team(
    cluster: ClickhouseCluster, state: dict, marker_kept: bool
):
    # A first run that fails before the copy has staged nothing, so its marker would only block the team.
    # A later run may follow an attempt that staged a copy, which needs the marker it was stamped with.
    request = _property_removal_request(start_time=datetime.now(UTC) - timedelta(days=7), **state)

    with patch(
        "posthog.dags.data_deletion_requests._refuse_property_removal_unsweepable",
        side_effect=dagster.Failure(description="refused"),
    ):
        assert not data_deletion_request_property_removal.execute_in_process(
            run_config={"ops": {"load_property_removal_request": {"config": {"request_id": str(request.pk)}}}},
            resources={"cluster": cluster},
            raise_on_error=False,
        ).success

    request.refresh_from_db()
    assert request.status == RequestStatus.FAILED
    assert (request.property_removal_marker is not None) == marker_kept


@pytest.mark.django_db
def test_delete_refuses_a_run_whose_marker_the_request_no_longer_holds(cluster: ClickhouseCluster):
    now = datetime.now(UTC)
    props = json.dumps({"secret": "value", "keep": "yes"})
    events = [(PROP_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i + 1), props) for i in range(3)]
    cluster.any_host(partial(_insert_events_with_properties, events)).result()
    request = _property_removal_request(start_time=now - timedelta(days=7), property_removal_marker=timezone.now())
    ctx = _request_context(request)
    target = next(t for t in _property_removal_targets(cluster, ctx) if not t.json_schema)
    copy_property_removal_shard(build_op_context(), cluster, target, ctx)

    # A criteria edit clears the marker, which lets another removal on the team start. Re-executing the
    # old run's delete step still carries the old context.
    DataDeletionRequest.objects.filter(pk=request.pk).update(property_removal_marker=None)

    with pytest.raises(dagster.Failure, match="no longer holds"):
        delete_property_removal_shard(build_op_context(), cluster, target, ctx)
    all_props = cluster.any_host(partial(_get_properties, PROP_TEAM_ID, "$pageview")).result()
    assert len(all_props) == len(events)
    assert all("secret" in row for row in all_props)


@pytest.mark.django_db
@time_machine.travel("2026-11-06T12:00:00Z", tick=False)
def test_fan_out_refuses_a_run_whose_marker_the_request_no_longer_holds(cluster: ClickhouseCluster):
    request = _property_removal_request(
        start_time=datetime.now(UTC) - timedelta(days=7), property_removal_marker=timezone.now()
    )
    ctx = _request_context(request)

    # A first attempt that fails in the fan-out releases the marker. Re-executing from that failure reuses
    # the load op's output, which still carries the old marker.
    DataDeletionRequest.objects.filter(pk=request.pk).update(property_removal_marker=None)

    with pytest.raises(dagster.Failure, match="no longer holds"):
        list(get_property_removal_shards(build_op_context(), cluster, ctx))


@pytest.mark.django_db
def test_reingest_keeps_a_flag_evaluation_that_differs_from_a_staged_row_only_by_flag_key(cluster: ClickhouseCluster):
    marker = timezone.now() - timedelta(minutes=5)
    now = datetime.now(UTC)
    shared_uuid = str(uuid4())
    ingested = marker - timedelta(milliseconds=100)
    # The producer clock ran ahead, so both rows carry the second that cleaned rows get.
    kafka_time = marker.replace(microsecond=0) + timedelta(seconds=1)
    # flag_key is materialized from $feature_flag and leads the sorting key, so the two rows stay separate.
    for props in ({"$feature_flag": "cleaned", "secret": "value"}, {"$feature_flag": "untouched", "keep": "yes"}):
        cluster.any_host(
            partial(
                _insert_flag_evaluations_with_properties,
                [(PROP_TEAM_ID, "user-1", json.dumps(props), shared_uuid, now - timedelta(hours=1), ingested)],
                _timestamp=kafka_time,
            )
        ).result()

    request = _property_removal_request(
        start_time=now - timedelta(days=7), events=[FLAG_EVALUATIONS_SOURCE_EVENT], property_removal_marker=marker
    )
    result = data_deletion_request_property_removal.execute_in_process(
        run_config={"ops": {"load_property_removal_request": {"config": {"request_id": str(request.pk)}}}},
        resources={"cluster": cluster},
        raise_on_error=False,
    )

    assert result.success
    flag_keys = sorted(row[5] for row in cluster.any_host(partial(_flag_evaluation_rows, PROP_TEAM_ID)).result())
    assert flag_keys == ["cleaned", "untouched"]


@pytest.mark.django_db
def test_reingest_keeps_an_unselected_event_that_shares_a_staged_rows_uuid_and_timestamps(cluster: ClickhouseCluster):
    marker = timezone.now() - timedelta(minutes=5)
    now = datetime.now(UTC)
    props = json.dumps({"secret": "value", "keep": "yes"})
    shared_uuid = uuid4()
    # One ingestion batch gave both events the same inserted_at. The producer clock ran ahead, so their
    # Kafka _timestamp is the second that cleaned rows get.
    ingested = marker - timedelta(milliseconds=100)
    kafka_time = marker.replace(microsecond=0) + timedelta(seconds=1)
    for event in ("$pageview", "$other"):
        cluster.any_host(
            partial(
                _insert_events_with_properties_and_inserted_at,
                [(PROP_TEAM_ID, event, shared_uuid, "user-1", now - timedelta(hours=1), props, ingested)],
                _timestamp=kafka_time,
            )
        ).result()

    request = _property_removal_request(start_time=now - timedelta(days=7), property_removal_marker=marker)
    result = data_deletion_request_property_removal.execute_in_process(
        run_config={"ops": {"load_property_removal_request": {"config": {"request_id": str(request.pk)}}}},
        resources={"cluster": cluster},
        raise_on_error=False,
    )

    assert result.success
    assert cluster.any_host(partial(_count_events_by_name, PROP_TEAM_ID, "$other")).result() == 1


@pytest.mark.django_db
def test_full_job_property_removal_counts_duplicate_uuids_once(cluster: ClickhouseCluster):
    marker = timezone.now() - timedelta(minutes=5)
    now = datetime.now()
    dup_uuid = uuid4()
    props = json.dumps({"secret": "value", "keep": "yes"})
    rows = [
        (PROP_TEAM_ID, "$pageview", dup_uuid, "user-1", now - timedelta(hours=1), props, marker - timedelta(hours=1)),
        (PROP_TEAM_ID, "$pageview", dup_uuid, "user-2", now - timedelta(hours=1), props, marker - timedelta(hours=1)),
        (PROP_TEAM_ID, "$pageview", dup_uuid, "user-3", now - timedelta(days=35), props, marker - timedelta(hours=1)),
    ]
    cluster.any_host(partial(_insert_events_with_properties_and_inserted_at, rows)).result()

    request = _property_removal_request(start_time=now - timedelta(days=60), property_removal_marker=marker)
    result = data_deletion_request_property_removal.execute_in_process(
        run_config={"ops": {"load_property_removal_request": {"config": {"request_id": str(request.pk)}}}},
        resources={"cluster": cluster},
        raise_on_error=False,
    )
    assert result.success
    request.refresh_from_db()
    assert request.status == RequestStatus.COMPLETED
    cleaned = cluster.any_host(partial(_get_properties, PROP_TEAM_ID, "$pageview")).result()
    assert len(cleaned) == 3
    assert all("secret" not in properties and "keep" in properties for properties in cleaned)


@pytest.mark.django_db
def test_reexecuting_after_partial_delete_restores_every_row(cluster: ClickhouseCluster):
    now = datetime.now()
    props = json.dumps({"secret": "value", "keep": "yes"})
    events = [(PROP_TEAM_ID, "$pageview", uuid4(), now - timedelta(hours=i + 1), props) for i in range(20)]
    cluster.any_host(partial(_insert_events_with_properties, events)).result()

    request = _property_removal_request(start_time=now - timedelta(days=7))
    run_config = {"ops": {"load_property_removal_request": {"config": {"request_id": str(request.pk)}}}}

    deleted_uuid = events[0][2]

    def partially_delete_then_fail(runner: LightweightDeleteMutationRunner, client: Client) -> NoReturn:
        client.execute(
            f"DELETE FROM {django_settings.CLICKHOUSE_DATABASE}.{runner.table} WHERE uuid = %(uuid)s",
            {"uuid": deleted_uuid},
            settings={"lightweight_deletes_sync": 2, "mutations_sync": 2},
        )
        raise Exception("delete-originals failed after deleting one row")

    with patch.object(LightweightDeleteMutationRunner, "__call__", partially_delete_then_fail):
        failed = data_deletion_request_property_removal.execute_in_process(
            run_config=run_config, resources={"cluster": cluster}, raise_on_error=False
        )
    assert not failed.success
    assert cluster.any_host(partial(_count_events_by_name, PROP_TEAM_ID, "$pageview")).result() == 19
    request.refresh_from_db()
    assert request.status == RequestStatus.FAILED

    # UI-style re-execution: load and copy are NOT re-run. Rebuild load's cached output from the
    # persisted request and drive only the steps from the failed one onward.
    ctx = _request_context(request)
    stats = []
    for target in _property_removal_targets(cluster, ctx):
        delete_property_removal_shard(build_op_context(), cluster, target, ctx)
        reingest_property_removal_shard(build_op_context(), cluster, target, ctx)
        stats.append(verify_property_removal_shard(build_op_context(), cluster, target, ctx))
    verify_property_removal(build_op_context(), cluster, ctx, stats)
    cleanup_property_removal_staging(build_op_context(), cluster, ctx, stats)
    finalize_deletion_request(build_op_context(), ctx)

    request.refresh_from_db()
    assert request.status == RequestStatus.COMPLETED
    assert cluster.any_host(partial(_count_events_by_name, PROP_TEAM_ID, "$pageview")).result() == 20
    for row_props in cluster.any_host(partial(_get_properties, PROP_TEAM_ID, "$pageview")).result():
        assert "secret" not in row_props
        assert "keep" in row_props


@pytest.mark.django_db
@pytest.mark.parametrize("change", ["extra_original", "extra_original_after_delete_started", "newer_original"])
def test_delete_guards_against_source_changes_after_copy(cluster: ClickhouseCluster, change: str):
    marker = timezone.now()
    now = datetime.now()
    props = json.dumps({"secret": "value", "keep": "yes"})
    originals = [
        (PROP_TEAM_ID, "$pageview", uuid4(), "user-1", now - timedelta(hours=i + 1), props, marker - timedelta(hours=1))
        for i in range(5)
    ]
    cluster.any_host(partial(_insert_events_with_properties_and_inserted_at, originals)).result()

    request = _property_removal_request(start_time=now - timedelta(days=7), property_removal_marker=marker)
    ctx = _request_context(request)
    target = next(t for t in _property_removal_targets(cluster, ctx) if not t.json_schema)
    copy_property_removal_shard(build_op_context(), cluster, target, ctx)
    staging = _ShardStaging(request_id=ctx.request_id, target=target)
    if change == "extra_original_after_delete_started":
        cluster.any_host(lambda client: staging.finish_step(client, "delete_started", {"rows": 5})).result()

    unseen_inserted_at = marker - timedelta(minutes=30) if change == "newer_original" else marker - timedelta(hours=1)
    # An original the copy never saw, inside the request marker bound. A row newer than the copy's
    # inserted_at cutoff is outside its destructive set; an older row must make the delete refuse.
    unseen = (
        PROP_TEAM_ID,
        "$pageview",
        uuid4(),
        "user-1",
        now - timedelta(hours=1),
        props,
        unseen_inserted_at,
    )
    cluster.any_host(partial(_insert_events_with_properties_and_inserted_at, [unseen])).result()
    expected = 6

    if change == "newer_original":
        delete_property_removal_shard(build_op_context(), cluster, target, ctx)
        props_after = cluster.any_host(partial(_get_properties, PROP_TEAM_ID, "$pageview")).result()
        assert len(props_after) == 1
        assert "secret" in props_after[0]
        return

    refusal = "not in the staged copy" if change == "extra_original_after_delete_started" else "differ from the staged"
    with pytest.raises(dagster.Failure, match=refusal):
        delete_property_removal_shard(build_op_context(), cluster, target, ctx)
    props_after = cluster.any_host(partial(_get_properties, PROP_TEAM_ID, "$pageview")).result()
    assert len(props_after) == expected
    assert all("secret" in p for p in props_after)
    if change == "extra_original_after_delete_started":
        # Once a delete has started the staged copy may be the only copy, so it is never discarded.
        assert "copied" in cluster.any_host(staging.finished_steps).result()
        return

    # The pre-delete mismatch invalidated the copy marker. Re-run the copy op explicitly before
    # retrying the delete; the delete op never writes or replaces staged data.
    copy_property_removal_shard(build_op_context(), cluster, target, ctx)
    delete_property_removal_shard(build_op_context(), cluster, target, ctx)
    assert cluster.any_host(partial(_count_events_by_name, PROP_TEAM_ID, "$pageview")).result() == 0


def _surviving_rows_with_secret(team_id: int, client: Client) -> dict[str, tuple[int, int]]:
    # _row_exists = 1 excludes lightweight-deleted rows, which stay readable until a merge.
    counts = {}
    for table in ("events", "flag_evaluations"):
        [[rows, with_secret]] = client.execute(
            f"SELECT count(), countIf(JSONHas(properties, 'secret')) FROM {table} "
            "WHERE team_id = %(team_id)s AND _row_exists = 1",
            {"team_id": team_id},
        )
        counts[table] = (rows, with_secret)
    return counts


@pytest.mark.django_db
@pytest.mark.parametrize("deletion", ["person", "adhoc_uuid", "deferred_event_removal_with_predicate"])
def test_a_property_removal_does_not_hide_rows_from_a_deletion_queued_before_it(
    cluster: ClickhouseCluster, deletion: str
):
    from posthog.models.async_deletion import AsyncDeletion, DeletionType
    from posthog.models.organization import Organization
    from posthog.models.person.sql import PERSON_DISTINCT_ID_OVERRIDES_TABLE
    from posthog.models.team import Team

    team = Team.objects.create(organization=Organization.objects.create(name=deletion), name=deletion)
    now = datetime.now(UTC)
    ingested = now - timedelta(hours=2)
    requested = now - timedelta(hours=1)
    person_id, row_uuid = uuid4(), uuid4()
    props = json.dumps({"secret": "value", "keep": "yes"})
    cluster.any_host(
        partial(
            _insert_events_with_properties_and_inserted_at,
            [(team.id, FLAG_EVALUATIONS_SOURCE_EVENT, row_uuid, "someone", ingested, props, ingested)],
            person_id=person_id,
        )
    ).result()
    cluster.any_host(
        partial(
            _insert_flag_evaluations_with_properties,
            [(team.id, "someone", props, str(row_uuid), ingested, ingested)],
            person_id=person_id,
        )
    ).result()

    if deletion == "person":
        AsyncDeletion.objects.create(team_id=team.id, deletion_type=DeletionType.Person, key=str(person_id))
        AsyncDeletion.objects.filter(team_id=team.id).update(created_at=requested)
        # The drain loads person deletions requested before the oldest override, so one override after
        # the request lets it through.
        cluster.any_host(
            lambda client: client.execute(
                f"INSERT INTO {PERSON_DISTINCT_ID_OVERRIDES_TABLE} (team_id, distinct_id, person_id, _timestamp, version) VALUES",
                [(team.id, "unrelated", uuid4(), now + timedelta(days=1), 1)],
            )
        ).result()
    elif deletion == "adhoc_uuid":
        cluster.any_host(
            lambda client: client.execute(
                f"INSERT INTO {ADHOC_EVENTS_DELETION_TABLE} (team_id, uuid, created_at) VALUES",
                [(team.id, row_uuid, requested)],
            )
        ).result()
    else:
        # The queue stamps created_at with the current time, which already sits between the ingestion and
        # the property removal below.
        event_removal = DataDeletionRequest.objects.create(
            team_id=team.id,
            request_type=RequestType.EVENT_REMOVAL,
            delete_all_events=True,
            start_time=now - timedelta(days=1),
            end_time=now + timedelta(minutes=1),
            hogql_predicate="properties.secret = 'value'",
            status=RequestStatus.QUEUED,
            execution_mode=ExecutionMode.DEFERRED.value,
        )
        _run_event_deletion(cluster, _request_context(event_removal))
        assert cluster.any_host(partial(_adhoc_pending_uuids, team.id)).result() == {row_uuid}

    property_removal = DataDeletionRequest.objects.create(
        team_id=team.id,
        request_type=RequestType.PROPERTY_REMOVAL,
        events=[FLAG_EVALUATIONS_SOURCE_EVENT],
        properties=["secret"],
        start_time=now - timedelta(days=1),
        end_time=now + timedelta(minutes=1),
        status=RequestStatus.APPROVED,
    )
    assert data_deletion_request_property_removal.execute_in_process(
        run_config={"ops": {"load_property_removal_request": {"config": {"request_id": str(property_removal.pk)}}}},
        resources={"cluster": cluster},
    ).success
    assert cluster.any_host(partial(_surviving_rows_with_secret, team.id)).result() == {
        "events": (1, 0),
        "flag_evaluations": (1, 0),
    }

    deletes_job.execute_in_process(resources={"cluster": cluster})

    assert cluster.any_host(partial(_surviving_rows_with_secret, team.id)).result() == {
        "events": (0, 0),
        "flag_evaluations": (0, 0),
    }


@pytest.mark.django_db
def test_load_person_removal_request_transitions_to_in_progress():
    request = DataDeletionRequest.objects.create(
        team_id=TEAM_ID,
        request_type=RequestType.PERSON_REMOVAL,
        person_uuids=[str(uuid4())],
        person_drop_profiles=True,
        person_drop_events=True,
        person_drop_recordings=False,
        status=RequestStatus.APPROVED,
    )
    config = DataDeletionRequestConfig(request_id=str(request.pk))
    ctx = build_op_context()

    result = load_person_removal_request(ctx, config)

    assert result.team_id == TEAM_ID
    assert result.drop_profiles is True
    assert result.drop_events is True
    assert result.drop_recordings is False
    request.refresh_from_db()
    assert request.status == RequestStatus.IN_PROGRESS
    assert request.last_dagster_run_id == ctx.run_id


@pytest.mark.django_db
def test_load_person_removal_rejects_both_selectors():
    # Belt-and-suspenders: model.clean() enforces mutual exclusion at the API boundary, but if
    # a row is created bypassing clean() (e.g. raw SQL or .objects.create), the dagster job must
    # still refuse to run because resolve_persons_for_deletion's elif would silently drop one set.
    request = DataDeletionRequest.objects.create(
        team_id=TEAM_ID,
        request_type=RequestType.PERSON_REMOVAL,
        person_uuids=[str(uuid4())],
        person_distinct_ids=["did-1"],
        person_drop_profiles=True,
        person_drop_events=False,
        person_drop_recordings=False,
        status=RequestStatus.APPROVED,
    )
    config = DataDeletionRequestConfig(request_id=str(request.pk))
    with pytest.raises(Exception, match="mutually exclusive"):
        load_person_removal_request(build_op_context(), config)


@pytest.mark.django_db
def test_load_person_removal_rejects_wrong_type():
    request = DataDeletionRequest.objects.create(
        team_id=TEAM_ID,
        request_type=RequestType.EVENT_REMOVAL,
        events=["$pageview"],
        start_time=datetime.now() - timedelta(days=1),
        end_time=datetime.now(),
        status=RequestStatus.APPROVED,
    )
    config = DataDeletionRequestConfig(request_id=str(request.pk))
    with pytest.raises(Exception, match="not an approved person_removal request"):
        load_person_removal_request(build_op_context(), config)


@pytest.mark.django_db
def test_delete_person_events_op_runs_lightweight_delete_per_shard(cluster: ClickhouseCluster):
    person_uuid = str(uuid4())
    other_uuid = str(uuid4())
    now = datetime.now()

    cluster.any_host(_truncate_writable_events).result()
    cluster.any_host(_truncate_flag_evaluations).result()
    cluster.any_host(
        partial(
            _insert_events_with_person,
            [
                (TEAM_ID, "$pageview", str(uuid4()), now, person_uuid),
                (TEAM_ID, "$pageview", str(uuid4()), now, other_uuid),
            ],
        )
    ).result()
    # flag_evaluations rides the same person_id-keyed sweep, so a person deletion must reach it too.
    cluster.any_host(
        partial(
            insert_flag_evaluations,
            [
                (TEAM_ID, "erase", person_uuid, str(uuid4()), now),
                (TEAM_ID, "keep", other_uuid, str(uuid4()), now),
            ],
        )
    ).result()

    ctx = PersonRemovalContext(
        request_id=str(uuid4()),
        team_id=TEAM_ID,
        person_uuids=[person_uuid],
        person_distinct_ids=[],
        drop_profiles=False,
        drop_events=True,
        drop_recordings=False,
    )

    delete_person_events_op(build_op_context(), cluster, ctx)

    assert cluster.any_host(partial(_count_events_for_person, TEAM_ID, person_uuid)).result() == 0
    assert cluster.any_host(partial(_count_events_for_person, TEAM_ID, other_uuid)).result() == 1
    surviving = cluster.any_host(partial(_flag_evaluation_person_ids, TEAM_ID)).result()
    assert surviving == [other_uuid]


@pytest.mark.django_db
def test_placement_for_refuses_a_target_no_cluster_here_can_sweep(cluster: ClickhouseCluster):
    # Mutations dispatch over the shards of the one cluster a handle enumerates, so a storage table
    # rolled out on another one is on no host it can reach. Reporting it simply absent drops it from
    # resolve_placements and every sweep then completes without touching it, which is the failure
    # this guard exists to stop. Standing in for that: a storage table no host carries, on a cluster
    # this deployment does not define, behind a proxy that still reads rows.
    target = DeletionTarget(
        data_table="sharded_events_on_another_cluster",
        read_table="events",
        optional=True,
        cluster_setting="CLICKHOUSE_EVENTS_CLUSTER",
    )

    cluster.any_host(_truncate_writable_events).result()
    assert placement_for(cluster, target) is None

    cluster.any_host(partial(_insert_events, [(TEAM_ID, "$pageview", str(uuid4()), datetime.now())])).result()
    with pytest.raises(UnreachableTargetError):
        placement_for(cluster, target)


@pytest.mark.django_db
def test_delete_person_events_op_dispatches_on_the_targets_own_cluster(cluster: ClickhouseCluster):
    # Shard numbers are per cluster, so the handle a target is paired with is the only one whose
    # shards mean anything for it. Sweeping an off-cluster table over the job's own handle sends
    # its mutations to hosts that never held those rows, and every shard still reports complete.
    person_uuid = str(uuid4())
    cluster.any_host(_truncate_writable_events).result()
    cluster.any_host(
        partial(_insert_events_with_person, [(TEAM_ID, "$pageview", str(uuid4()), datetime.now(), person_uuid)])
    ).result()

    # A second handle over the same node: a different object with its own shard map, which is what
    # an off-cluster target's placement looks like here.
    sibling = cluster.sibling(django_settings.CLICKHOUSE_SINGLE_SHARD_CLUSTER)
    ctx = PersonRemovalContext(
        request_id=str(uuid4()),
        team_id=TEAM_ID,
        person_uuids=[person_uuid],
        person_distinct_ids=[],
        drop_profiles=False,
        drop_events=True,
        drop_recordings=False,
    )

    with (
        patch(
            "posthog.dags.data_deletion_requests.resolve_placements",
            return_value=[TargetPlacement(target=EVENTS, cluster=sibling)],
        ),
        patch.object(sibling, "map_any_host_in_shards", wraps=sibling.map_any_host_in_shards) as on_sibling,
        patch.object(cluster, "map_any_host_in_shards", wraps=cluster.map_any_host_in_shards) as on_job_handle,
    ):
        delete_person_events_op(build_op_context(), cluster, ctx)

    assert on_sibling.called
    assert not on_job_handle.called
    assert cluster.any_host(partial(_count_events_for_person, TEAM_ID, person_uuid)).result() == 0


@pytest.mark.django_db
def test_delete_person_events_op_fails_when_the_persons_rows_outlive_the_sweep(cluster: ClickhouseCluster):
    # The mutation lands on a table the person's rows are not on, so `events` still returns them
    # once every shard reports complete. That is what an unreachable shard or an off-cluster storage
    # table looks like from here, and the request must fail rather than reach COMPLETED.
    person_uuid = str(uuid4())
    cluster.any_host(_truncate_writable_events).result()
    cluster.any_host(_truncate_flag_evaluations).result()
    cluster.any_host(
        partial(_insert_events_with_person, [(TEAM_ID, "$pageview", str(uuid4()), datetime.now(), person_uuid)])
    ).result()

    stranded = DeletionTarget(data_table=FLAG_EVALUATIONS_DATA_TABLE, read_table="events")
    ctx = PersonRemovalContext(
        request_id=str(uuid4()),
        team_id=TEAM_ID,
        person_uuids=[person_uuid],
        person_distinct_ids=[],
        drop_profiles=False,
        drop_events=True,
        drop_recordings=False,
    )

    placement = TargetPlacement(target=stranded, cluster=cluster)
    with patch("posthog.dags.data_deletion_requests.resolve_placements", return_value=[placement]):
        with pytest.raises(dagster.Failure, match="still readable"):
            delete_person_events_op(build_op_context(), cluster, ctx)


@pytest.mark.django_db
def test_delete_person_events_op_noop_when_disabled(cluster: ClickhouseCluster):
    ctx = PersonRemovalContext(
        request_id=str(uuid4()),
        team_id=TEAM_ID,
        person_uuids=[str(uuid4())],
        person_distinct_ids=[],
        drop_profiles=False,
        drop_events=False,
        drop_recordings=False,
    )
    delete_person_events_op(build_op_context(), cluster, ctx)


@pytest.mark.django_db
def test_deferred_event_removal_queues_flag_evaluations_and_blocks_promotion(cluster: ClickhouseCluster):
    # Every other deferred test names an event flag_evaluations can't hold, so stored_events skips
    # the table and none of this code runs. A request naming $feature_flag_called must queue the
    # table's own uuids, and must not be promoted to COMPLETED while its rows survive.
    now = datetime.now()
    start_time = now - timedelta(days=7)
    end_time = now + timedelta(minutes=1)
    request = DataDeletionRequest.objects.create(
        team_id=DEFERRED_TEAM_ID,
        request_type=RequestType.EVENT_REMOVAL,
        events=[FLAG_EVALUATIONS_SOURCE_EVENT],
        start_time=start_time,
        end_time=end_time,
        status=RequestStatus.QUEUED,
        execution_mode=ExecutionMode.DEFERRED.value,
    )

    cluster.any_host(_truncate_adhoc_events_deletion).result()
    cluster.any_host(_truncate_flag_evaluations).result()

    # A uuid that exists only in flag_evaluations: reading candidates from the events table alone
    # would never queue it.
    flag_uuid = uuid4()
    cluster.any_host(
        partial(
            _insert_flag_evaluations_with_properties,
            [(DEFERRED_TEAM_ID, "someone", "{}", str(flag_uuid), now, now)],
        )
    ).result()

    deletion_ctx = DeletionRequestContext(
        request_id=str(request.pk),
        team_id=DEFERRED_TEAM_ID,
        start_time=start_time,
        end_time=end_time,
        events=[FLAG_EVALUATIONS_SOURCE_EVENT],
        execution_mode=ExecutionMode.DEFERRED.value,
    )
    _run_event_deletion(cluster, deletion_ctx)

    queued = cluster.any_host(partial(_adhoc_pending_uuids, DEFERRED_TEAM_ID)).result()
    assert flag_uuid in queued

    # The row is still there until the drain runs, so verification must not promote the request.
    from posthog.models.data_deletion_request import verify_queued_request

    outcome = verify_queued_request(request)
    assert outcome.remaining == 2
    assert outcome.promoted is False

    cluster.any_host(_truncate_adhoc_events_deletion).result()


def _delete_uuid(table: str, uuid: UUID, client: Client) -> None:
    client.execute(
        f"DELETE FROM {table} WHERE uuid = %(uuid)s", {"uuid": uuid}, settings={"lightweight_deletes_sync": 2}
    )


def _deferred_hogql_flag_request(
    name: str, hogql_predicate: str = "properties.$browser = 'Chrome'"
) -> tuple[DataDeletionRequest, DeletionRequestContext]:
    from posthog.models.organization import Organization
    from posthog.models.team import Team

    # OPTIMIZED is the cloud setting. It makes events read a non-$ key from a property-group map.
    team = Team.objects.create(
        organization=Organization.objects.create(name=name), name=name, modifiers={"propertyGroupsMode": "optimized"}
    )
    now = datetime.now(UTC)
    request = DataDeletionRequest.objects.create(
        team_id=team.id,
        request_type=RequestType.EVENT_REMOVAL,
        delete_all_events=True,
        start_time=now - timedelta(days=14),
        end_time=now + timedelta(minutes=1),
        hogql_predicate=hogql_predicate,
        status=RequestStatus.QUEUED,
        execution_mode=ExecutionMode.DEFERRED.value,
    )
    return request, _request_context(request)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "hogql_predicate",
    [
        pytest.param("properties.$browser = 'Chrome'", id="dollar_property"),
        pytest.param("properties.$browser = 'Chrome' AND properties.plan = 'pro'", id="property_group_map"),
    ],
)
def test_deferred_event_removal_with_a_hogql_predicate_queues_what_each_table_matches(
    cluster: ClickhouseCluster, hogql_predicate: str
) -> None:
    from posthog.models.data_deletion_request import verify_queued_request

    request, ctx = _deferred_hogql_flag_request("test-deferred-hogql-flag-copies", hogql_predicate)
    now = datetime.now(UTC)
    earlier = now - timedelta(days=10)
    chrome, firefox, earlier_chrome, drifted = uuid4(), uuid4(), uuid4(), uuid4()
    # Both predicates match these properties, so both cases queue the same uuids.
    chrome_pro = '{"$browser": "Chrome", "plan": "pro"}'
    cluster.any_host(_truncate_adhoc_events_deletion).result()
    cluster.any_host(_truncate_flag_evaluations).result()
    cluster.any_host(
        partial(
            _insert_events_with_properties,
            [
                (ctx.team_id, FLAG_EVALUATIONS_SOURCE_EVENT, chrome, now, chrome_pro),
                (ctx.team_id, FLAG_EVALUATIONS_SOURCE_EVENT, firefox, now, '{"$browser": "Firefox"}'),
                (ctx.team_id, FLAG_EVALUATIONS_SOURCE_EVENT, earlier_chrome, earlier, chrome_pro),
                (ctx.team_id, FLAG_EVALUATIONS_SOURCE_EVENT, drifted, now, '{"$browser": "Firefox"}'),
            ],
        )
    ).result()
    cluster.any_host(
        partial(
            _insert_flag_evaluations_with_properties,
            [
                (ctx.team_id, "", chrome_pro, str(chrome), now, now),
                (ctx.team_id, "", '{"$browser": "Firefox"}', str(firefox), now, now),
                (ctx.team_id, "", chrome_pro, str(earlier_chrome), earlier, earlier),
                # The predicate matches this flag row and not the events row with the same uuid. Each
                # table queues the rows that its own compile of the predicate matches.
                (ctx.team_id, "", chrome_pro, str(drifted), now, now),
            ],
        )
    ).result()

    try:
        _run_event_deletion(cluster, ctx)
        assert cluster.any_host(partial(_adhoc_pending_uuids, ctx.team_id)).result() == {
            chrome,
            earlier_chrome,
            drifted,
        }

        for queued_uuid in (chrome, earlier_chrome):
            cluster.any_host(partial(_delete_uuid, EVENTS_DATA_TABLE(), queued_uuid)).result()
            cluster.any_host(partial(_delete_uuid, FLAG_EVALUATIONS_DATA_TABLE, queued_uuid)).result()
        cluster.any_host(partial(_delete_uuid, FLAG_EVALUATIONS_DATA_TABLE, drifted)).result()
        # Every matching row is gone, so only the queued uuids hold the request until the drain runs.
        assert verify_queued_request(request).promoted is False

        # Emptying the queue stands in for the drain marking the queued uuids deleted.
        cluster.any_host(_truncate_adhoc_events_deletion).result()
        assert verify_queued_request(request).promoted is True
    finally:
        cluster.any_host(_truncate_adhoc_events_deletion).result()
        cluster.any_host(_truncate_flag_evaluations).result()


@pytest.mark.django_db
def test_deferred_event_removal_with_a_hogql_predicate_queues_flag_rows_without_an_event(
    cluster: ClickhouseCluster,
) -> None:
    from posthog.models.data_deletion_request import verify_queued_request

    request, ctx = _deferred_hogql_flag_request("test-deferred-hogql-flag-no-copy")
    earlier = datetime.now(UTC) - timedelta(days=10)
    chrome, firefox = uuid4(), uuid4()
    cluster.any_host(_truncate_adhoc_events_deletion).result()
    cluster.any_host(_truncate_flag_evaluations).result()
    cluster.any_host(
        partial(
            _insert_flag_evaluations_with_properties,
            [
                (ctx.team_id, "", '{"$browser": "Chrome"}', str(chrome), earlier, earlier),
                (ctx.team_id, "", '{"$browser": "Firefox"}', str(firefox), earlier, earlier),
            ],
        )
    ).result()

    try:
        _run_event_deletion(cluster, ctx)
        assert cluster.any_host(partial(_adhoc_pending_uuids, ctx.team_id)).result() == {chrome}
        assert verify_queued_request(request).promoted is False

        # Emptying the queue stands in for the drain marking the queued uuids deleted.
        cluster.any_host(_truncate_adhoc_events_deletion).result()
        cluster.any_host(partial(_delete_uuid, FLAG_EVALUATIONS_DATA_TABLE, chrome)).result()
        assert verify_queued_request(request).promoted is True
    finally:
        cluster.any_host(_truncate_adhoc_events_deletion).result()
        cluster.any_host(_truncate_flag_evaluations).result()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "execution_mode, hogql_predicate",
    [
        pytest.param(ExecutionMode.DEFERRED, "properties.$browser = 'Chrome'", id="deferred_with_predicate"),
        pytest.param(ExecutionMode.DEFERRED, "", id="deferred_without_predicate"),
        pytest.param(ExecutionMode.IMMEDIATE, "properties.$browser = 'Chrome'", id="immediate_with_predicate"),
    ],
)
def test_event_removal_reaches_flag_evaluations_on_another_cluster(
    cluster: ClickhouseCluster, execution_mode: ExecutionMode, hogql_predicate: str
) -> None:
    request, _ = _deferred_hogql_flag_request(
        f"test-flag-other-cluster-{execution_mode.value}-{bool(hogql_predicate)}", hogql_predicate
    )
    request.execution_mode = execution_mode.value
    request.save()
    ctx = _request_context(request)
    now = datetime.now(UTC)
    flag_uuid = uuid4()
    cluster.any_host(_truncate_adhoc_events_deletion).result()
    cluster.any_host(_truncate_flag_evaluations).result()
    # The flag row has no events row, so only a read of flag_evaluations finds its uuid.
    cluster.any_host(
        partial(
            _insert_flag_evaluations_with_properties,
            [(ctx.team_id, "", '{"$browser": "Chrome"}', str(flag_uuid), now, now)],
        )
    ).result()

    # A second handle over the same node stands in for the flags cluster.
    flags_cluster = cluster.sibling(django_settings.CLICKHOUSE_SINGLE_SHARD_CLUSTER)

    def placements(handle: ClickhouseCluster, targets=PERSONAL_DATA_TARGETS) -> list[TargetPlacement]:
        return [
            replace(p, cluster=flags_cluster) if p.target is FLAG_EVALUATIONS else p
            for p in resolve_placements(handle, targets)
        ]

    try:
        with patch("posthog.dags.data_deletion_requests.resolve_placements", side_effect=placements):
            _run_event_deletion(cluster, ctx)
        queued = cluster.any_host(partial(_adhoc_pending_uuids, ctx.team_id)).result()
        flag_rows = cluster.any_host(partial(_flag_evaluation_person_ids, ctx.team_id)).result()
        if execution_mode == ExecutionMode.DEFERRED:
            assert queued == {flag_uuid}
        else:
            assert flag_rows == []
    finally:
        cluster.any_host(_truncate_adhoc_events_deletion).result()
        cluster.any_host(_truncate_flag_evaluations).result()


@pytest.mark.django_db
def test_get_property_removal_shards_refuses_a_hogql_predicate_when_flag_evaluations_holds_matching_rows(
    cluster: ClickhouseCluster,
):
    # A HogQL predicate compiles only against the events schema, so the sweep cannot apply it to
    # flag_evaluations. Sweeping the table without it would erase rows the predicate excludes, and
    # skipping the table would report the property erased while a copy of it survived.
    request = DataDeletionRequest.objects.create(
        team_id=PROP_TEAM_ID,
        request_type=RequestType.PROPERTY_REMOVAL,
        events=[FLAG_EVALUATIONS_SOURCE_EVENT],
        properties=["$ip"],
        hogql_predicate="properties.$browser = 'Chrome'",
        start_time=datetime.now() - timedelta(days=7),
        end_time=datetime.now() + timedelta(days=1),
        status=RequestStatus.APPROVED,
    )
    config = DataDeletionRequestConfig(request_id=str(request.pk))
    deletion_request = load_property_removal_request(build_op_context(), config)
    marker = deletion_request.inserted_at_marker
    assert marker is not None
    before_marker = marker - timedelta(minutes=1)
    after_marker = marker + timedelta(minutes=1)

    cluster.any_host(_truncate_flag_evaluations).result()
    cluster.any_host(
        partial(
            _insert_flag_evaluations_with_properties,
            [(PROP_TEAM_ID, "someone", '{"$ip": "1.2.3.4"}', str(uuid4()), before_marker, before_marker)],
        )
    ).result()

    # Match the refusal itself, not just the table name: an UNKNOWN_TABLE error would also carry
    # "flag_evaluations" and would let a broken gate pass this test.
    with pytest.raises(dagster.Failure, match="cannot be deleted: the request carries a HogQL predicate"):
        list(get_property_removal_shards(build_op_context(), cluster, deletion_request))

    # A row ingested after the marker is outside the deletion snapshot, so the gate must ignore it
    # rather than refuse forever. Without the marker bound this row wedges every retry.
    cluster.any_host(_truncate_flag_evaluations).result()
    cluster.any_host(
        partial(
            _insert_flag_evaluations_with_properties,
            [(PROP_TEAM_ID, "someone", '{"$ip": "1.2.3.4"}', str(uuid4()), after_marker, after_marker)],
        )
    ).result()
    assert list(get_property_removal_shards(build_op_context(), cluster, deletion_request))

    # With nothing left to strand the same request proceeds, so the gate cannot degrade into an
    # unconditional block on every property removal.
    cluster.any_host(_truncate_flag_evaluations).result()
    assert list(get_property_removal_shards(build_op_context(), cluster, deletion_request))


@pytest.mark.django_db
@pytest.mark.parametrize(
    "hogql_predicate, properties, person_properties, stored_properties, stored_person_properties, error",
    [
        pytest.param(
            "",
            [],
            ["email"],
            "{}",
            '{"email": "a@example.com"}',
            "still match the removal predicate",
            id="person_properties_only",
        ),
        pytest.param(
            "",
            ["$ip"],
            ["email"],
            "{}",
            '{"email": "a@example.com"}',
            "still match the removal predicate",
            id="mixed_row_holds_only_the_person_key",
        ),
        pytest.param(
            "",
            ["$ip"],
            ["email"],
            '{"$ip": "1.2.3.4"}',
            "{}",
            "still match the removal predicate",
            id="mixed_matches_event_property",
        ),
        pytest.param(
            "properties.$browser = 'Chrome'",
            [],
            ["email"],
            "{}",
            '{"email": "a@example.com"}',
            "cannot be deleted",
            id="gated_person_properties_only",
        ),
        pytest.param(
            "properties.$browser = 'Chrome'",
            ["$ip"],
            ["email"],
            '{"$ip": "1.2.3.4"}',
            "{}",
            "cannot be deleted",
            id="gated_mixed_matches_event_property",
        ),
    ],
)
def test_verify_property_removal_counts_person_properties_on_flag_evaluations(
    cluster: ClickhouseCluster,
    team,
    hogql_predicate: str,
    properties: list[str],
    person_properties: list[str],
    stored_properties: str,
    stored_person_properties: str,
    error: str,
) -> None:
    # The admin Verify button marks a request completed when its count is zero, so that count must see
    # the same surviving rows the job's verify does. It counts this table without the HogQL fragment.
    request = DataDeletionRequest.objects.create(
        team_id=team.id,
        request_type=RequestType.PROPERTY_REMOVAL,
        events=[FLAG_EVALUATIONS_SOURCE_EVENT],
        properties=properties,
        person_properties=person_properties,
        hogql_predicate=hogql_predicate,
        start_time=datetime.now() - timedelta(days=7),
        end_time=datetime.now() + timedelta(days=1),
        status=RequestStatus.APPROVED,
    )
    config = DataDeletionRequestConfig(request_id=str(request.pk))
    deletion_request = load_property_removal_request(build_op_context(), config)
    marker = deletion_request.inserted_at_marker
    assert marker is not None
    before_marker = marker - timedelta(minutes=1)

    cluster.any_host(_truncate_flag_evaluations).result()
    cluster.any_host(
        partial(
            _insert_flag_evaluations_with_properties,
            [(team.id, "someone", stored_properties, str(uuid4()), before_marker, before_marker)],
            person_properties=stored_person_properties,
        )
    ).result()

    with pytest.raises(dagster.Failure, match=error):
        verify_property_removal(build_op_context(), cluster, deletion_request, [])
    assert count_remaining_for_request(request) == 1

    cluster.any_host(_truncate_flag_evaluations).result()


def _flag_evaluation_rows(
    team_id: int, client: Client
) -> list[tuple[str, dict, dict | None, str, str, str, str, int, dict[str, str], dict[str, str]]]:
    rows = client.execute(
        "SELECT toString(uuid), properties, person_properties, toString(person_created_at), person_mode, flag_key, "
        "session_id, toUnixTimestamp(_timestamp), properties_group_custom, person_properties_map_custom "
        "FROM flag_evaluations WHERE team_id = %(team_id)s AND _row_exists = 1",
        {"team_id": team_id},
    )
    return sorted(
        (
            (uuid, json.loads(properties), json.loads(person_properties or "null"), *rest)
            for uuid, properties, person_properties, *rest in rows
        ),
        key=lambda row: row[0],
    )


_STORED_PERSON = {"email": "a@example.com", "plan": "pro"}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "properties, person_properties, stored_person",
    [
        pytest.param(["$session_id"], [], _STORED_PERSON, id="typed_column"),
        pytest.param(["$feature_flag"], [], _STORED_PERSON, id="sort_key_column"),
        pytest.param(["$session_id"], ["email"], _STORED_PERSON, id="with_person_properties"),
        pytest.param(["keep"], [], _STORED_PERSON, id="custom_property"),
        # An insert that sets person_properties to '' stores '', and the event-property half still
        # selects the row, so the copy must leave the empty value alone.
        pytest.param(["$session_id"], ["email"], None, id="empty_person_properties"),
    ],
)
def test_full_job_property_removal_rewrites_flag_evaluations(
    cluster: ClickhouseCluster, properties: list[str], person_properties: list[str], stored_person: dict | None
) -> None:
    now = timezone.now()
    ingested = now - timedelta(hours=1)
    stored = {"$feature_flag": "beta", "$session_id": "s1", "keep": "yes"}
    uuids = sorted(str(uuid4()) for _ in range(2))
    rows = [(PROP_TEAM_ID, "someone", json.dumps(stored), uuid, ingested, ingested) for uuid in uuids]
    cluster.any_host(_truncate_flag_evaluations).result()
    # Non-default values, so a copy that reset the person columns would fail the comparison below.
    cluster.any_host(
        partial(
            _insert_flag_evaluations_with_properties,
            rows,
            person_properties=json.dumps(stored_person) if stored_person else "",
            person_created_at=datetime(2026, 1, 2, 3, 4, 5, 678000),
            person_mode="propertyless",
        )
    ).result()

    request = DataDeletionRequest.objects.create(
        team_id=PROP_TEAM_ID,
        request_type=RequestType.PROPERTY_REMOVAL,
        events=[FLAG_EVALUATIONS_SOURCE_EVENT],
        properties=properties,
        person_properties=person_properties,
        start_time=now - timedelta(days=7),
        end_time=now + timedelta(minutes=1),
        status=RequestStatus.APPROVED,
    )
    result = data_deletion_request_property_removal.execute_in_process(
        run_config={"ops": {"load_property_removal_request": {"config": {"request_id": str(request.pk)}}}},
        resources={"cluster": cluster},
    )
    assert result.success
    assert count_remaining_for_request(request) == 0
    request.refresh_from_db()
    assert request.status == RequestStatus.COMPLETED
    marker = request.property_removal_marker
    assert marker is not None

    cleaned = {key: value for key, value in stored.items() if key not in properties}
    cleaned_person = (
        None if stored_person is None else {k: v for k, v in stored_person.items() if k not in person_properties}
    )
    # Cleaned rows carry a _timestamp version past the original's, so a merge with a surviving original keeps them.
    expected = [
        (
            uuid,
            cleaned,
            cleaned_person,
            "2026-01-02 03:04:05.678",
            "propertyless",
            cleaned.get("$feature_flag", ""),
            cleaned.get("$session_id", ""),
            int(marker.timestamp()) + 1,
            {key: value for key, value in cleaned.items() if not key.startswith("$")},
            cleaned_person or {},
        )
        for uuid in uuids
    ]
    assert cluster.any_host(partial(_flag_evaluation_rows, PROP_TEAM_ID)).result() == expected

    cluster.any_host(_truncate_flag_evaluations).result()


@pytest.mark.django_db
def test_full_job_property_removal_survives_the_ttl_dropping_reingested_flag_evaluations(
    cluster: ClickhouseCluster,
) -> None:
    # Tests build the table without a TTL, so the patch deletes the expired row where the drop would.
    now = timezone.now()
    live_at = now - timedelta(hours=1)
    expired_at = now - timedelta(days=FLAG_EVALUATIONS_TTL_DAYS + 5)
    stored = json.dumps({"$session_id": "s1", "keep": "yes"})
    live_uuid, expired_uuid = str(uuid4()), str(uuid4())
    rows = [
        (PROP_TEAM_ID, "someone", stored, live_uuid, live_at, live_at),
        (PROP_TEAM_ID, "someone", stored, expired_uuid, expired_at, expired_at),
    ]
    cluster.any_host(_truncate_flag_evaluations).result()
    cluster.any_host(partial(_insert_flag_evaluations_with_properties, rows)).result()

    request = DataDeletionRequest.objects.create(
        team_id=PROP_TEAM_ID,
        request_type=RequestType.PROPERTY_REMOVAL,
        events=[FLAG_EVALUATIONS_SOURCE_EVENT],
        properties=["$session_id"],
        start_time=now - timedelta(days=FLAG_EVALUATIONS_TTL_DAYS + 30),
        end_time=now + timedelta(minutes=1),
        status=RequestStatus.APPROVED,
    )
    original = _ShardStaging.finish_step

    def drop_expired_after_reingest(self: _ShardStaging, client: Client, name: str, payload: dict) -> None:
        original(self, client, name, payload)
        if self.target.table == FLAG_EVALUATIONS_DATA_TABLE and name == "reingested":
            client.execute(
                f"DELETE FROM {FLAG_EVALUATIONS_DATA_TABLE} WHERE uuid = %(uuid)s",
                {"uuid": expired_uuid},
                settings={"lightweight_deletes_sync": 2, "mutations_sync": 2},
            )

    with patch.object(_ShardStaging, "finish_step", drop_expired_after_reingest):
        result = data_deletion_request_property_removal.execute_in_process(
            run_config={"ops": {"load_property_removal_request": {"config": {"request_id": str(request.pk)}}}},
            resources={"cluster": cluster},
        )
    assert result.success

    remaining = cluster.any_host(partial(_flag_evaluation_rows, PROP_TEAM_ID)).result()
    assert [(uuid, properties) for uuid, properties, *_ in remaining] == [(live_uuid, {"keep": "yes"})]
    request.refresh_from_db()
    assert request.status == RequestStatus.COMPLETED

    cluster.any_host(_truncate_flag_evaluations).result()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "events, delete_all_events, hogql_predicate, refusal, rows_left",
    [
        pytest.param([FLAG_EVALUATIONS_SOURCE_EVENT], False, "", None, 0, id="named_event"),
        pytest.param([], True, "", None, 0, id="all_events"),
        pytest.param(
            [FLAG_EVALUATIONS_SOURCE_EVENT],
            False,
            "properties.$browser = 'Chrome'",
            None,
            0,
            id="hogql_predicate_that_matches",
        ),
        pytest.param(
            [FLAG_EVALUATIONS_SOURCE_EVENT],
            False,
            "properties.$browser = 'Firefox'",
            None,
            1,
            id="hogql_predicate_that_does_not_match",
        ),
        pytest.param(
            [FLAG_EVALUATIONS_SOURCE_EVENT],
            False,
            "properties.$browser = 'Chrome' AND person_id = '5f1c9e2a-0b7d-4e63-9a48-2c3d1e7f6b90'",
            "does not run on this table",
            1,
            id="hogql_predicate_that_cannot_run_on_flag_evaluations",
        ),
    ],
)
def test_immediate_event_deletion_of_flag_evaluations(
    cluster: ClickhouseCluster,
    events: list[str],
    delete_all_events: bool,
    hogql_predicate: str,
    refusal: str | None,
    rows_left: int,
) -> None:
    from posthog.models.organization import Organization
    from posthog.models.team import Team

    org = Organization.objects.create(name="test-org-immediate-flag-evaluations")
    team = Team.objects.create(organization=org, name="test-team-immediate-flag-evaluations")
    now = datetime.now(UTC)
    event_uuid = uuid4()

    cluster.any_host(_truncate_flag_evaluations).result()
    cluster.any_host(
        partial(
            _insert_events_with_properties,
            [(team.id, FLAG_EVALUATIONS_SOURCE_EVENT, event_uuid, now, '{"$browser": "Chrome"}')],
        )
    ).result()
    cluster.any_host(
        partial(
            _insert_flag_evaluations_with_properties,
            [(team.id, "someone", '{"$browser": "Chrome"}', str(uuid4()), now, now)],
        )
    ).result()

    deletion_ctx = DeletionRequestContext(
        request_id=str(uuid4()),
        team_id=team.id,
        start_time=now - timedelta(days=7),
        end_time=now + timedelta(minutes=1),
        events=events,
        delete_all_events=delete_all_events,
        hogql_predicate=hogql_predicate,
    )
    with pytest.raises(dagster.Failure, match=refusal) if refusal else nullcontext():
        _run_event_deletion(cluster, deletion_ctx)

    # A refusal comes before any delete, so the events row survives it too.
    assert (
        cluster.any_host(partial(_count_events_by_name, team.id, FLAG_EVALUATIONS_SOURCE_EVENT)).result() == rows_left
    )
    assert len(cluster.any_host(partial(_flag_evaluation_person_ids, team.id)).result()) == rows_left

    cluster.any_host(_truncate_flag_evaluations).result()


@pytest.mark.django_db
def test_delete_person_events_op_resolves_distinct_ids_to_uuids(cluster: ClickhouseCluster):
    # When the request was submitted by distinct_id, the events op must resolve to UUIDs
    # because the CH events table is keyed by person_id (UUID).
    p = create_person(team_id=TEAM_ID, uuid=uuid4(), distinct_ids=["distinct-only"])
    bystander_uuid = str(uuid4())
    now = datetime.now()

    cluster.any_host(_truncate_writable_events).result()
    cluster.any_host(
        partial(
            _insert_events_with_person,
            [
                (TEAM_ID, "$pageview", str(uuid4()), now, str(p.uuid)),
                (TEAM_ID, "$pageview", str(uuid4()), now, bystander_uuid),
            ],
        )
    ).result()

    ctx = PersonRemovalContext(
        request_id=str(uuid4()),
        team_id=TEAM_ID,
        person_uuids=[],
        person_distinct_ids=["distinct-only"],
        drop_profiles=False,
        drop_events=True,
        drop_recordings=False,
    )

    delete_person_events_op(build_op_context(), cluster, ctx)

    assert cluster.any_host(partial(_count_events_for_person, TEAM_ID, str(p.uuid))).result() == 0
    assert cluster.any_host(partial(_count_events_for_person, TEAM_ID, bystander_uuid)).result() == 1


@pytest.mark.django_db
def test_delete_person_recordings_op_calls_helper_when_enabled():
    p_uuid = str(uuid4())
    create_person(team_id=TEAM_ID, uuid=p_uuid, distinct_ids=["a"])
    ctx = PersonRemovalContext(
        request_id=str(uuid4()),
        team_id=TEAM_ID,
        person_uuids=[p_uuid],
        person_distinct_ids=[],
        drop_profiles=False,
        drop_events=False,
        drop_recordings=True,
    )
    with patch("posthog.dags.data_deletion_requests.queue_person_recording_deletion") as queue:
        delete_person_recordings_op(build_op_context(), ctx)
        queue.assert_called_once()
        kwargs = queue.call_args.kwargs
        assert kwargs["actor"] is None  # no DRF user in Dagster


@pytest.mark.django_db
def test_delete_person_recordings_op_noop_when_disabled():
    ctx = PersonRemovalContext(
        request_id=str(uuid4()),
        team_id=TEAM_ID,
        person_uuids=[str(uuid4())],
        person_distinct_ids=[],
        drop_profiles=False,
        drop_events=False,
        drop_recordings=False,
    )
    with patch("posthog.dags.data_deletion_requests.queue_person_recording_deletion") as queue:
        delete_person_recordings_op(build_op_context(), ctx)
        queue.assert_not_called()


@pytest.mark.django_db
def test_delete_person_profiles_op_calls_helper_when_enabled():
    p_uuid = str(uuid4())
    create_person(team_id=TEAM_ID, uuid=p_uuid, distinct_ids=["a"])
    ctx = PersonRemovalContext(
        request_id=str(uuid4()),
        team_id=TEAM_ID,
        person_uuids=[p_uuid],
        person_distinct_ids=[],
        drop_profiles=True,
        drop_events=False,
        drop_recordings=False,
    )
    op_context = build_op_context()
    with patch("posthog.dags.data_deletion_requests.delete_persons_profile") as deleter:
        deleter.return_value = PersonProfileDeletionResult(deleted_count=1)
        delete_person_profiles_op(op_context, ctx)
        deleter.assert_called_once()
        # The Dagster run id keeps a retried run on the saga op it started.
        assert deleter.call_args.kwargs["run"] == DeletionRun(run_id=op_context.run_id)


@pytest.mark.django_db
def test_delete_person_profiles_op_noop_when_disabled():
    ctx = PersonRemovalContext(
        request_id=str(uuid4()),
        team_id=TEAM_ID,
        person_uuids=[str(uuid4())],
        person_distinct_ids=[],
        drop_profiles=False,
        drop_events=False,
        drop_recordings=False,
    )
    with patch("posthog.dags.data_deletion_requests.delete_persons_profile") as deleter:
        delete_person_profiles_op(build_op_context(), ctx)
        deleter.assert_not_called()


@pytest.mark.django_db
def test_delete_person_profiles_op_records_per_person_errors_in_metadata():
    # Best-effort semantics: per-person failures are recorded in op metadata and surfaced via
    # logs, but the op returns normally so the request can finalize to COMPLETED and the
    # operator can issue a follow-up request for the failed UUIDs.
    p_uuid = str(uuid4())
    create_person(team_id=TEAM_ID, uuid=p_uuid, distinct_ids=["a"])
    ctx = PersonRemovalContext(
        request_id=str(uuid4()),
        team_id=TEAM_ID,
        person_uuids=[p_uuid],
        person_distinct_ids=[],
        drop_profiles=True,
        drop_events=False,
        drop_recordings=False,
    )
    op_context = build_op_context()
    with patch("posthog.dags.data_deletion_requests.delete_persons_profile") as deleter:
        deleter.return_value = PersonProfileDeletionResult(
            deleted_count=0,
            failures=[
                PersonDeletionFailure(
                    step=PersonDeletionStep.PUBLISH_CLICKHOUSE_TOMBSTONE,
                    person_uuid=UUID(p_uuid),
                    error="RuntimeError: x",
                )
            ],
        )
        with patch.object(op_context.log, "warning") as warn:
            result = delete_person_profiles_op(op_context, ctx)

    # No raise — best-effort, returns the context.
    assert result is ctx
    # The op surfaced the failure via a warning log so operators can find the failed UUIDs.
    assert warn.called
    warn_message = warn.call_args.args[0] if warn.call_args.args else ""
    assert "1 per-person failures" in warn_message


@pytest.mark.django_db
def test_delete_person_profiles_op_raises_when_the_postgres_tombstone_fails():
    p_uuid = str(uuid4())
    create_person(team_id=TEAM_ID, uuid=p_uuid, distinct_ids=["a"])
    ctx = PersonRemovalContext(
        request_id=str(uuid4()),
        team_id=TEAM_ID,
        person_uuids=[p_uuid],
        person_distinct_ids=[],
        drop_profiles=True,
        drop_events=False,
        drop_recordings=False,
    )
    tombstone_failed = uuid4()
    with patch("posthog.dags.data_deletion_requests.delete_persons_profile") as deleter:
        deleter.return_value = PersonProfileDeletionResult(
            deleted_count=0,
            failures=[
                PersonDeletionFailure(
                    step=PersonDeletionStep.PUBLISH_CLICKHOUSE_TOMBSTONE,
                    person_uuid=tombstone_failed,
                    error="RuntimeError: ch",
                ),
                PersonDeletionFailure(
                    step=PersonDeletionStep.TOMBSTONE_POSTGRES, person_uuid=UUID(p_uuid), error="RuntimeError: down"
                ),
            ],
        )
        with pytest.raises(dagster.Failure, match="Postgres tombstone failed for 1 persons") as raised:
            delete_person_profiles_op(build_op_context(), ctx)
    # The run metadata still carries every failure, not only the Postgres ones named in the description.
    assert raised.value.metadata["errors"].value == 2
    assert raised.value.metadata["deleted_count"].value == 0
    assert set(str(raised.value.metadata["error_uuids"].value).split(", ")) == {str(tombstone_failed), p_uuid}


@pytest.mark.django_db
@pytest.mark.parametrize("postgres_tombstone_fails", [False, True])
def test_data_deletion_request_person_removal_lifecycle(cluster: ClickhouseCluster, postgres_tombstone_fails: bool):
    p_uuid = str(uuid4())
    create_person(team_id=TEAM_ID, uuid=p_uuid, distinct_ids=["a"])
    request = DataDeletionRequest.objects.create(
        team_id=TEAM_ID,
        request_type=RequestType.PERSON_REMOVAL,
        person_uuids=[p_uuid],
        person_drop_profiles=True,
        person_drop_events=True,
        person_drop_recordings=False,
        status=RequestStatus.APPROVED,
    )

    with (
        patch("posthog.dags.data_deletion_requests.delete_persons_profile") as profile,
        patch("posthog.dags.data_deletion_requests.queue_person_recording_deletion"),
    ):
        profile.return_value = (
            PersonProfileDeletionResult(
                deleted_count=0,
                failures=[
                    PersonDeletionFailure(
                        step=PersonDeletionStep.TOMBSTONE_POSTGRES, person_uuid=UUID(p_uuid), error="RuntimeError: down"
                    )
                ],
            )
            if postgres_tombstone_fails
            else PersonProfileDeletionResult(deleted_count=1)
        )
        result = data_deletion_request_person_removal.execute_in_process(
            run_config={
                "ops": {
                    "load_person_removal_request": {"config": {"request_id": str(request.pk)}},
                },
            },
            resources={"cluster": cluster},
            raise_on_error=False,
        )

    # A failed Postgres delete has to reach the request status through the skipped finalize op and
    # the failure hook, not only raise inside the op.
    assert result.success is not postgres_tombstone_fails
    request.refresh_from_db()
    assert request.status == (RequestStatus.FAILED if postgres_tombstone_fails else RequestStatus.COMPLETED)


@pytest.mark.django_db
def test_pickup_sensor_routes_person_removal_request():
    request = DataDeletionRequest.objects.create(
        team_id=TEAM_ID,
        request_type=RequestType.PERSON_REMOVAL,
        person_uuids=[str(uuid4())],
        person_drop_profiles=True,
        status=RequestStatus.APPROVED,
        approved_at=datetime.now(),
    )
    instance = dagster.DagsterInstance.ephemeral()
    ctx = dagster.build_sensor_context(instance=instance)
    result = data_deletion_request_pickup_sensor(ctx)
    assert isinstance(result, dagster.RunRequest)
    assert result.job_name == "data_deletion_request_person_removal"
    assert "load_person_removal_request" in result.run_config["ops"]
    assert result.run_key == f"{request.pk}:{request.attempt_count}:0"


@pytest.mark.django_db
def test_pickup_sensor_launches_deferred_event_removals_as_one_batch():
    now = timezone.now()

    def approved_request(execution_mode: ExecutionMode, approved_days_ago: int) -> DataDeletionRequest:
        return DataDeletionRequest.objects.create(
            team_id=TEAM_ID,
            request_type=RequestType.EVENT_REMOVAL,
            events=["$pageview"],
            start_time=now - timedelta(days=7),
            end_time=now,
            status=RequestStatus.APPROVED,
            approved_at=now - timedelta(days=approved_days_ago),
            execution_mode=execution_mode,
        )

    first = approved_request(ExecutionMode.DEFERRED, approved_days_ago=3)
    second = approved_request(ExecutionMode.DEFERRED, approved_days_ago=2)
    approved_request(ExecutionMode.IMMEDIATE, approved_days_ago=1)

    result = data_deletion_request_pickup_sensor(
        dagster.build_sensor_context(instance=dagster.DagsterInstance.ephemeral())
    )

    assert isinstance(result, dagster.RunRequest)
    assert result.job_name == "data_deletion_request_deferred_event_removal"
    assert result.run_config["ops"]["queue_deferred_event_removals"]["config"]["request_ids"] == [
        str(first.pk),
        str(second.pk),
    ]
    assert result.run_key == f"{first.pk}:{first.attempt_count}:0"


@pytest.mark.django_db
@pytest.mark.parametrize("older_created_by_staff", [False, None])
def test_pickup_sensor_launches_staff_request_before_older_non_staff_request(older_created_by_staff):
    def approved_request(created_by_staff: bool | None, approved_at: datetime) -> DataDeletionRequest:
        return DataDeletionRequest.objects.create(
            team_id=TEAM_ID,
            request_type=RequestType.EVENT_REMOVAL,
            events=["$pageview"],
            start_time=approved_at - timedelta(days=7),
            end_time=approved_at,
            status=RequestStatus.APPROVED,
            approved_at=approved_at,
            created_by_staff=created_by_staff,
        )

    now = timezone.now()
    approved_request(older_created_by_staff, now - timedelta(days=2))
    staff_request = approved_request(True, now - timedelta(hours=1))

    result = data_deletion_request_pickup_sensor(
        dagster.build_sensor_context(instance=dagster.DagsterInstance.ephemeral())
    )

    assert isinstance(result, dagster.RunRequest)
    assert result.tags["deletion_request_id"] == str(staff_request.pk)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "blocker_status, launched",
    [(RequestStatus.FAILED, "other_team"), (RequestStatus.APPROVED, "blocker")],
    ids=["blocker_failed", "blocker_retried"],
)
def test_pickup_sensor_skips_a_property_removal_that_waits_for_another_on_its_team(
    blocker_status: RequestStatus, launched: str
):
    now = timezone.now()
    removal = {
        "request_type": RequestType.PROPERTY_REMOVAL,
        "events": ["$pageview"],
        "start_time": now - timedelta(days=7),
        "end_time": now,
    }
    # A retried blocker holds its own marker and must not wait on itself.
    blocker = DataDeletionRequest.objects.create(
        **removal,
        team_id=TEAM_ID,
        properties=["secret"],
        status=blocker_status,
        property_removal_marker=now,
        approved_at=now - timedelta(days=400),
        created_by_staff=True,
    )
    # Staff-created and approved before the other team's removal, so the sensor would pick it next.
    waiting = DataDeletionRequest.objects.create(
        **removal,
        team_id=TEAM_ID,
        properties=["other"],
        status=RequestStatus.APPROVED,
        approved_at=now - timedelta(days=365),
        created_by_staff=True,
    )
    other_team = DataDeletionRequest.objects.create(
        **removal, team_id=TEAM_ID + 1, properties=["secret"], status=RequestStatus.APPROVED, approved_at=now
    )

    result = data_deletion_request_pickup_sensor(
        dagster.build_sensor_context(instance=dagster.DagsterInstance.ephemeral())
    )

    assert isinstance(result, dagster.RunRequest)
    expected = {"other_team": other_team, "blocker": blocker}[launched]
    assert result.tags["deletion_request_id"] == str(expected.pk) != str(waiting.pk)


@pytest.mark.django_db
@pytest.mark.parametrize("status", [dagster.DagsterRunStatus.STARTED, dagster.DagsterRunStatus.CANCELING])
def test_pickup_sensor_waits_while_a_deletion_run_is_unfinished(status):
    DataDeletionRequest.objects.create(
        team_id=TEAM_ID,
        request_type=RequestType.EVENT_REMOVAL,
        events=["$pageview"],
        start_time=timezone.now() - timedelta(days=7),
        end_time=timezone.now(),
        status=RequestStatus.APPROVED,
        approved_at=timezone.now(),
    )
    instance = dagster.DagsterInstance.ephemeral()
    instance.create_run_for_job(
        job_def=data_deletion_request_event_removal,
        run_config={"ops": {"load_deletion_request": {"config": {"request_id": str(uuid4())}}}},
        status=status,
    )

    result = data_deletion_request_pickup_sensor(dagster.build_sensor_context(instance=instance))

    assert isinstance(result, dagster.SkipReason)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "attempt_count_after_first_run",
    [
        pytest.param(1, id="load_op_ran_then_retried"),
        pytest.param(0, id="run_ended_before_load_op"),
    ],
)
def test_pickup_sensor_run_key_changes_after_a_finished_run(attempt_count_after_first_run):
    # Dagster drops a repeated run_key, so a request that is APPROVED again after a finished run
    # must get a new key, or it blocks the whole queue.
    request = DataDeletionRequest.objects.create(
        team_id=TEAM_ID,
        request_type=RequestType.EVENT_REMOVAL,
        events=["$pageview"],
        start_time=datetime.now() - timedelta(days=7),
        end_time=datetime.now(),
        status=RequestStatus.APPROVED,
        approved_at=datetime.now(),
        attempt_count=0,
    )
    instance = dagster.DagsterInstance.ephemeral()

    first = data_deletion_request_pickup_sensor(dagster.build_sensor_context(instance=instance))
    assert isinstance(first, dagster.RunRequest)
    assert first.run_key == f"{request.pk}:0:0"

    instance.create_run_for_job(
        job_def=data_deletion_request_event_removal,
        run_config=first.run_config,
        tags=first.tags,
        status=dagster.DagsterRunStatus.FAILURE,
    )
    DataDeletionRequest.objects.filter(pk=request.pk).update(attempt_count=attempt_count_after_first_run)

    second = data_deletion_request_pickup_sensor(dagster.build_sensor_context(instance=instance))
    assert isinstance(second, dagster.RunRequest)
    assert second.run_key == f"{request.pk}:{attempt_count_after_first_run}:1"


def _property_removal_ctx(**overrides) -> DeletionRequestContext:
    base = DeletionRequestContext(
        request_id=str(uuid4()),
        team_id=TEAM_ID,
        start_time=datetime.now() - timedelta(days=7),
        end_time=datetime.now(),
        events=["$pageview"],
        properties=["$ip"],
    )
    return replace(base, **overrides)


@pytest.mark.parametrize(
    "properties,person_properties,column,document,refuses",
    [
        (["$groups.organization"], [], "properties", '{"$groups":{"organization":"secret"}}', True),
        (["$feature/beta"], [], "properties", '{"$feature_flags":{"beta":"secret"}}', True),
        (["$set"], [], "temporary_properties", '{"$set":{"email":"a@example.com"}}', True),
        (["$feature_flag_request_id"], [], "temporary_properties", '{"$feature_flag_request_id":"id"}', True),
        (["secret"], [], "properties", '{"$unparseable_properties":"malformed secret"}', True),
        ([], ["secret"], "person_properties", '{"$unparseable_properties":"malformed secret"}', True),
        ([], ["email"], "properties", '{"$unparseable_properties":"malformed $set email"}', True),
        ([], ["email"], "temporary_properties", '{"$set_once":{"email":"a@example.com"}}', True),
        (["secret"], [], "temporary_properties", '{"$set":{"email":"a@example.com"}}', False),
        (["secret"], [], "properties", '{"other":"value"}', False),
    ],
)
def test_native_property_removal_gate_checks_retained_copies(
    properties: list[str], person_properties: list[str], column: str, document: str, refuses: bool
) -> None:
    marker_time = datetime(2026, 1, 1, tzinfo=UTC)
    marker = marker_time.strftime("%Y-%m-%d %H:%M:%S.%f")
    request = _property_removal_ctx(
        properties=properties,
        person_properties=person_properties,
        start_time=marker_time - timedelta(days=1),
        end_time=marker_time + timedelta(days=1),
    )
    stored = {
        "properties": "{}",
        "person_properties": "{}",
        "temporary_properties": "{}",
        column: native_stored_document(document),
    }

    def execute_query(query: Query, _role: NodeRole) -> Future[list[tuple[object, ...]]]:
        assert isinstance(query.parameters, dict)
        result: Future[list[tuple[object, ...]]] = Future()
        result.set_result(
            sync_execute(
                """WITH events_json AS (
                SELECT %(team_id)s AS team_id, '$pageview' AS event,
                    toDateTime64(%(inserted_at_max)s, 6, 'UTC') AS timestamp,
                    timestamp - INTERVAL 1 SECOND AS inserted_at, 1 AS _row_exists,
                    CAST(%(properties)s, %(event_type)s) AS properties,
                    CAST(%(person_properties)s, %(person_type)s) AS person_properties,
                    CAST(%(temporary_properties)s, 'JSON(max_dynamic_paths=32)') AS temporary_properties
            ) """
                + query.query,
                {
                    **query.parameters,
                    **stored,
                    "event_type": EVENTS_PROPERTIES_JSON_TYPE(),
                    "person_type": PERSON_PROPERTIES_JSON_TYPE(),
                },
            )
        )
        return result

    cluster = Mock(spec=ClickhouseCluster)
    cluster.any_host_by_role.side_effect = execute_query
    with pytest.raises(dagster.Failure, match="cannot be deleted") if refuses else nullcontext():
        # EVENTS_JSON accepts the rewrite, so the gate skips it. A copy without the flag reaches the
        # gate's predicate.
        unsweepable = replace(EVENTS_JSON, accepts_property_rewrite=False)
        _refuse_property_removal_unsweepable(cluster, [unsweepable], request, marker, log=logging.getLogger(__name__))


@pytest.mark.parametrize(
    "properties,person_properties,marker_age,refuses",
    [
        (["$ai_input"], [], timedelta(0), True),
        ([], ["email"], timedelta(0), True),
        (["$ai_input"], [], timedelta(days=2), False),
    ],
    ids=["event_property", "person_property", "row_ingested_after_the_marker"],
)
@pytest.mark.django_db
def test_property_removal_refuses_while_ai_events_holds_rows_in_its_window(
    cluster: ClickhouseCluster,
    properties: list[str],
    person_properties: list[str],
    marker_age: timedelta,
    refuses: bool,
) -> None:
    # ai_events has no person_properties or inserted_at, and keeps $ai_input in its own column, so the
    # presence predicate cannot run there.
    now = datetime.now(UTC)
    bulk_create_ai_events(
        [
            {
                "event": "$ai_generation",
                "distinct_id": "d",
                "team_id": TEAM_ID,
                "properties": {"$ai_input": "prompt"},
                "timestamp": now - timedelta(days=1),
            }
        ]
    )
    marker = (now - marker_age).strftime("%Y-%m-%d %H:%M:%S.%f")
    request = _property_removal_ctx(
        events=["$ai_generation"], properties=properties, person_properties=person_properties
    )

    with pytest.raises(dagster.Failure, match="cannot be deleted") if refuses else nullcontext():
        _refuse_property_removal_unsweepable(cluster, [AI_EVENTS], request, marker, log=logging.getLogger(__name__))


@pytest.mark.parametrize(
    "properties,person_properties,stored_properties,present",
    [
        ([], ["email"], '{"$unparseable_properties":"malformed $set email"}', True),
        ([], ["email"], '{"other":"value"}', False),
    ],
)
def test_json_target_presence_clause_sees_quarantine_on_person_only_requests(
    properties: list[str], person_properties: list[str], stored_properties: str, present: bool
) -> None:
    # A copy that kept quarantined raw properties would pass this check and be reinserted past the
    # marker, where the final verification no longer looks.
    request = _property_removal_ctx(properties=properties, person_properties=person_properties)
    target = PropertyRemovalTarget(table=EVENTS_JSON.data_table, shard=1, json_schema=True)
    clause = _target_presence_clause(request, target, [])
    [[matched]] = sync_execute(
        f"""WITH rows AS (
            SELECT CAST(%(properties)s, %(event_type)s) AS properties,
                CAST('{{}}', %(person_type)s) AS person_properties,
                CAST('{{}}', 'JSON(max_dynamic_paths=32)') AS temporary_properties
        ) SELECT countIf({clause}) FROM rows""",
        {
            **_presence_params(request),
            "properties": stored_properties,
            "event_type": EVENTS_PROPERTIES_JSON_TYPE(),
            "person_type": PERSON_PROPERTIES_JSON_TYPE(),
        },
    )
    assert bool(matched) is present


def test_property_removal_where_scopes_to_events_by_default():
    sql, params = _property_removal_where(_property_removal_ctx())
    assert "AND event IN %(events)s" in sql
    assert params["events"] == ["$pageview"]


def test_property_removal_where_omits_event_filter_when_delete_all_events():
    sql, params = _property_removal_where(_property_removal_ctx(events=[], delete_all_events=True))
    assert "event IN" not in sql
    assert "events" not in params


@pytest.mark.django_db
@pytest.mark.parametrize(
    "failed_step,raises",
    [
        (PersonDeletionStep.TOMBSTONE_POSTGRES, True),
        (PersonDeletionStep.PUBLISH_CLICKHOUSE_TOMBSTONE, False),
    ],
)
def test_delete_person_profiles_op_raises_only_when_the_person_is_still_live(failed_step, raises):
    p_uuid = str(uuid4())
    create_person(team_id=TEAM_ID, uuid=p_uuid, distinct_ids=["a"])
    ctx = PersonRemovalContext(
        request_id=str(uuid4()),
        team_id=TEAM_ID,
        person_uuids=[p_uuid],
        person_distinct_ids=[],
        drop_profiles=True,
        drop_events=False,
        drop_recordings=False,
    )
    with patch("posthog.dags.data_deletion_requests.delete_persons_profile") as deleter:
        deleter.return_value = PersonProfileDeletionResult(
            deleted_count=0 if raises else 1,
            failures=[PersonDeletionFailure(step=failed_step, person_uuid=UUID(p_uuid), error="down")],
        )
        if raises:
            with pytest.raises(dagster.Failure, match="Postgres tombstone failed for 1 persons"):
                delete_person_profiles_op(build_op_context(), ctx)
        else:
            assert delete_person_profiles_op(build_op_context(), ctx) is ctx


@pytest.mark.parametrize(
    "document,prop,expected",
    [
        ('{"$browser":"Chrome"}', "$groups.organization", 0),
        ('{"$browser":"Chrome"}', "$groups", 0),
        ('{"$groups":{"organization":"org1"}}', "$groups.organization", 1),
        ('{"$groups":{"custom_group":"g"}}', "$groups", 1),
        ('{"$browser":""}', "$browser", 0),
        ('{"custom":""}', "custom", 0),
        ('{"custom":{"a":""}}', "custom", 1),
        ('{"custom":{"a":"y"}}', "custom", 1),
        ('{"custom":{}}', "custom", 1),
        ('{"$groups":{"custom_group":"g"}}', "$groups.organization", 0),
    ],
)
def test_json_property_presence_expr_treats_empty_values_as_absent(document: str, prop: str, expected: int):
    predicate = json_property_presence_expr("properties", prop)
    [(present,)] = sync_execute(
        f"SELECT toUInt8({predicate}) FROM (SELECT CAST(%(raw)s, %(json_type)s) AS properties)",
        {"raw": native_stored_document(document), "json_type": EVENTS_PROPERTIES_JSON_TYPE()},
    )

    assert present == expected


@pytest.mark.parametrize(
    "keys,changed",
    [
        (["plain"], {"plain": None}),
        (["nested.secret", "plain"], {"plain": None, "nested": '{"price":2.0,"visible":"ok"}'}),
        (["nested.missing"], {}),
        (["tags.secret"], {"tags": '[{"keep":2}]'}),
        (["quoted.secret"], {"quoted": '{"z":1}'}),
        (["$feature_flags.beta"], {"$feature_flags": {}}),
    ],
)
def test_json_drop_keys_expr_changes_only_the_member_that_holds_the_key(keys: list[str], changed: dict) -> None:
    sent = (
        '{"plain": "x", "nested": {"visible": "ok", "secret": "s", "price": 2.0}, '
        '"unrelated": {"big": 123456789012345678901234567890, "price": 2.0}, '
        '"quoted": "{ \\"z\\": 1, \\"secret\\": 2 }", "tags": [{"secret": 1, "keep": 2}], '
        '"$feature_flags": {"beta": "on"}}'
    )
    stored = native_stored_document(sent)
    [(rewritten,)] = sync_execute(
        f"""SELECT toJSONString(CAST({_json_drop_keys_expr("properties", keys, "keys")}, %(json_type)s))
        FROM (SELECT CAST(%(raw)s, %(json_type)s) AS properties)""",
        {"raw": stored, "json_type": EVENTS_PROPERTIES_JSON_TYPE(), "keys": keys},
    )

    before = json.loads(stored)
    after = json.loads(rewritten)
    assert {key: after.get(key) for key in before} == {**before, **changed}


def test_event_removal_resolves_no_placement_for_a_target_of_derived_rows() -> None:
    # Resolving a placement probes the target's cluster. Event removal never reads or sweeps a target
    # of derived rows, so probing its cluster would only make the request fail while that cluster is
    # down. The target has to be left out before the resolution, not filtered from its result.
    ctx = DeletionRequestContext(
        request_id="derived",
        team_id=1,
        start_time=datetime(2026, 1, 1, tzinfo=UTC),
        end_time=datetime(2026, 1, 2, tzinfo=UTC),
        events=["$pageview"],
    )

    with patch("posthog.dags.data_deletion_requests.resolve_placements", return_value=[]) as resolve:
        _event_removal_placements(Mock(), ctx)

    targets = resolve.call_args.args[1]
    assert EXPERIMENT_EXPOSURES not in targets and EXPERIMENT_METRIC_EVENTS not in targets
    assert EVENTS in targets and FLAG_EVALUATIONS in targets
