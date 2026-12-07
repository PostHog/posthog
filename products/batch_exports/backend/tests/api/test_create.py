import re
import json
import uuid
import typing as t
import datetime as dt
from zoneinfo import ZoneInfo

import pytest
from unittest import mock

from django.test.client import Client as HttpClient

from asgiref.sync import async_to_sync
from rest_framework import status

from posthog.api.test.test_team import create_team
from posthog.api.test.test_user import create_user
from posthog.constants import AvailableFeature
from posthog.models import OrganizationMembership
from posthog.models.integration import Integration

from products.access_control.backend.facade.testing import PropertyAccess, set_member_property_access
from products.access_control.backend.models.access_control import AccessControl
from products.batch_exports.backend.models.batch_export import BatchExport, BatchExportSource
from products.batch_exports.backend.tests.api.conftest import (
    assert_is_daily_schedule,
    assert_is_weekly_schedule,
    describe_schedule,
)
from products.batch_exports.backend.tests.api.fixtures import (
    create_batch_export as create_batch_export_fixture,
    create_destination,
    create_organization,
    create_run,
)
from products.batch_exports.backend.tests.api.operations import create_batch_export, list_batch_exports_ok
from products.warehouse_sources.backend.facade.models import DataWarehouseCredential, DataWarehouseTable

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("temporal_worker", "cleanup"),
]


# This file holds generic / cross-destination create tests. Per-destination
# tests live alongside in `test_create_<destination>.py`.


def test_create_batch_export_with_interval_schedule(
    client: HttpClient, temporal, encryption_codec, organization, team, user, s3_compatible_integration
):
    """Test creating a BatchExport.

    When creating a BatchExport, we should create a corresponding Schedule in
    Temporal as described by the associated BatchExportSchedule model. In this
    test we assert this Schedule is created in Temporal and populated with the
    expected inputs.
    """

    interval = "hour"
    other_user = create_user("other@example.com", "Test User", organization)

    destination_data = {
        "type": "S3Compatible",
        "config": {
            "bucket_name": "my-production-s3-bucket",
            "region": "us-east-1",
            "prefix": "posthog-events/",
            "use_virtual_style_addressing": True,
            "legacy_parquet_extension": False,
        },
        "integration": s3_compatible_integration.id,
    }

    batch_export_data: dict[str, t.Any] = {
        "name": "my-production-s3-bucket-destination",
        "destination": destination_data,
        "interval": interval,
        "last_modified_by": other_user.pk,
    }

    client.force_login(user)

    response = create_batch_export(
        client,
        team.pk,
        batch_export_data,
    )

    assert response.status_code == status.HTTP_201_CREATED, response.json()

    data = response.json()

    assert data["model"] == "events"
    assert data["destination"] == batch_export_data["destination"]

    # We should match on top level fields.
    assert {"name": data["name"], "interval": data["interval"]} == {
        "name": "my-production-s3-bucket-destination",
        "interval": interval,
    }

    # validate the underlying temporal schedule has been created
    schedule = describe_schedule(temporal, data["id"])

    batch_export = BatchExport.objects.get(id=data["id"])
    assert batch_export.last_modified_by_id == user.pk
    assert schedule.schedule.spec.intervals[0].every == batch_export.interval_time_delta
    assert schedule.schedule.spec.jitter == batch_export.jitter

    decoded_payload = async_to_sync(encryption_codec.decode)(schedule.schedule.action.args)
    args = json.loads(decoded_payload[0].data)

    # Common inputs
    assert args["team_id"] == team.pk
    assert args["batch_export_id"] == data["id"]
    assert args["interval"] == interval
    assert "user_id" not in args["batch_export_model"]

    # expected jitter is 15 minutes for hourly exports
    assert batch_export.jitter == dt.timedelta(minutes=15)

    # S3 specific inputs
    assert args["bucket_name"] == "my-production-s3-bucket"
    assert args["region"] == "us-east-1"
    assert args["prefix"] == "posthog-events/"
    assert args["use_virtual_style_addressing"]
    assert args["legacy_parquet_extension"] is False
    # Credentials are resolved from the integration at run time, never carried in the schedule.
    assert args["integration_id"] == s3_compatible_integration.id
    assert args.get("aws_access_key_id") is None
    assert args.get("aws_secret_access_key") is None

    # Temporal UI metadata should be set on the schedule's action
    assert schedule.schedule.action.static_summary is not None
    decoded_summary = async_to_sync(encryption_codec.decode)([schedule.schedule.action.static_summary])
    assert json.loads(decoded_summary[0].data) == "Batch export events every hour to S3Compatible"


@pytest.mark.parametrize(
    "interval,timezone,offset_day,offset_hour,expected_interval_offset",
    [
        ("every 5 minutes", None, None, None, None),
        ("hour", "UTC", None, None, None),
        ("hour", "invalid", None, None, None),  # should return an error as invalid timezone is not valid
        ("hour", "US/Pacific", None, None, None),
        ("hour", "US/Pacific", None, 2, None),  # should return an error as offset hour not valid for hourly exports
        ("day", "US/Pacific", None, None, None),  # should run at midnight US/Pacific time
        ("day", "US/Pacific", None, 0, 0),  # should also run at midnight US/Pacific time
        ("day", "Asia/Kathmandu", None, 2, 7200),  # should run at 2am Asia/Kathmandu time
        (
            "day",
            "Asia/Kathmandu",
            None,
            24,
            None,
        ),  # should return an error as 24 is not a valid offset hour for daily exports
        (
            "day",
            "Asia/Kathmandu",
            1,
            6,
            None,
        ),  # should return an error as non-None offset day is not valid for daily exports
        ("week", None, None, None, None),  # should run at midnight on Sunday UTC
        ("week", "Asia/Kathmandu", None, None, None),  # should run at midnight on Sunday Asia/Kathmandu time
        ("week", "Asia/Kathmandu", 0, 0, 0),  # should also run at midnight on Sunday Asia/Kathmandu time
        ("week", "Europe/Berlin", 1, 2, 93600),  # should run at 2am on Monday Europe/Berlin time (1 days + 2 hours)
        (
            "week",
            "Europe/Berlin",
            7,
            2,
            None,
        ),  # should return an error as 7 is not a valid offset day for weekly exports
    ],
)
def test_create_batch_export_with_different_intervals_timezones_and_interval_offsets(
    client: HttpClient,
    interval: str,
    timezone: str,
    offset_day: int | None,
    offset_hour: int | None,
    expected_interval_offset: int,
    temporal,
    organization,
):
    """Test creating a BatchExport with different intervals, timezones and interval offsets.

    A user should be able to create a BatchExport in the timezone of their choice, and set an offset to run it
    at a different time.  For example they could create a daily export at 1am US/Pacific time by setting timezone and
    the offset_hour to 1.

    For intervals other than daily or weekly, the timezone and offset have no effect.

    When creating a BatchExport, we should create a corresponding Schedule in Temporal as described by the associated
    BatchExport model. In this test we assert this Schedule is created in Temporal with the expected timezone and
    offset. We check the upcoming runs to confirm these look correct based on this information.
    """

    destination_data: dict[str, t.Any] = {
        "type": "AwsS3",
        "config": {
            "bucket_name": "my-production-s3-bucket",
            "region": "us-east-1",
            "prefix": "posthog-events/",
        },
    }

    batch_export_data: dict[str, t.Any] = {
        "name": "my-production-s3-bucket-destination",
        "destination": destination_data,
        "interval": interval,
        "timezone": timezone,
    }

    if offset_hour is not None:
        batch_export_data["offset_hour"] = offset_hour
    if offset_day is not None:
        batch_export_data["offset_day"] = offset_day

    # create a team with a timezone different to the one we are testing to ensure this has no effect on the batch export
    team = create_team(organization, timezone="Asia/Seoul")
    user = create_user("test@user.com", "Test User", organization)
    # Integrations are team-scoped, so this test's own team needs its own.
    integration = Integration.objects.create(
        team=team,
        kind=Integration.IntegrationKind.AWS_S3,
        integration_id="prod-aws",
        config={"name": "prod-aws", "aws_account_id": "123456789012"},
        sensitive_config={"aws_access_key_id": "key", "aws_secret_access_key": "secret"},
        created_by=user,
    )
    destination_data["integration"] = integration.id
    client.force_login(user)

    # ensure high-frequency-batch-exports feature flag is enabled
    with mock.patch(
        "products.batch_exports.backend.presentation.views.batch_export.exports.posthoganalytics.feature_enabled",
        return_value=True,
    ):
        response = create_batch_export(
            client,
            team.pk,
            batch_export_data,
        )

    # if invalid interval offset we should raise a validation error
    expect_error = False
    if offset_day is not None and offset_day > 6:
        expect_error = True
    if offset_hour is not None and offset_hour > 23:
        expect_error = True
    if interval != "day" and interval != "week" and (offset_day is not None or offset_hour is not None):
        expect_error = True
    elif interval == "day" and (offset_day is not None):
        expect_error = True
    elif timezone == "invalid":
        expect_error = True

    if expect_error:
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        return

    assert response.status_code == status.HTTP_201_CREATED, response.json()

    data = response.json()

    schedule = describe_schedule(temporal, data["id"])

    batch_export = BatchExport.objects.get(id=data["id"])
    assert schedule.schedule.spec.jitter == batch_export.jitter
    expected_timezone = timezone if timezone else "UTC"
    assert schedule.schedule.spec.time_zone_name == expected_timezone
    assert batch_export.timezone == expected_timezone
    assert batch_export.interval_offset == expected_interval_offset

    if interval == "hour":
        intervals = schedule.schedule.spec.intervals
        assert len(intervals) == 1
        assert intervals[0].every == dt.timedelta(hours=1)
        assert batch_export.jitter == dt.timedelta(minutes=15)
    elif interval == "every 5 minutes":
        intervals = schedule.schedule.spec.intervals
        assert len(intervals) == 1
        assert intervals[0].every == dt.timedelta(minutes=5)
        assert batch_export.jitter == dt.timedelta(minutes=1)
    elif interval == "day":
        expected_hour = offset_hour if offset_hour is not None else 0
        assert batch_export.offset_hour == expected_hour
        assert data["offset_hour"] == expected_hour
        assert_is_daily_schedule(schedule, expected_hour)
    elif interval == "week":
        expected_day = offset_day if offset_day is not None else 0
        expected_hour = offset_hour if offset_hour is not None else 0
        assert batch_export.offset_day == expected_day
        assert data["offset_day"] == expected_day
        assert batch_export.offset_hour == expected_hour
        assert data["offset_hour"] == expected_hour
        assert_is_weekly_schedule(schedule, expected_day, expected_hour)

    # Assert next run time is what we expect based on the interval and offset
    next_runs = schedule.info.next_action_times
    assert len(next_runs) > 1
    next_run = next_runs[0]
    next_run_2 = next_runs[1]

    # Convert to the schedule's timezone
    tz = ZoneInfo(expected_timezone)
    next_run_local = next_run.astimezone(tz)
    jitter = batch_export.jitter

    # Assert time between runs is roughly the interval time delta.
    # For daily/weekly intervals, DST transitions can shift the UTC difference by up to 1 hour.
    next_run_2_local = next_run_2.astimezone(tz)
    dst_shift = abs((next_run_2_local.utcoffset() or dt.timedelta(0)) - (next_run_local.utcoffset() or dt.timedelta(0)))
    assert abs((next_run_2 - next_run) - batch_export.interval_time_delta) <= jitter + dst_shift

    if interval == "day":
        # For daily exports, check that it runs at the expected hour (based on offset_hour)
        expected_hour = offset_hour if offset_hour is not None else 0
        expected_time = next_run_local.replace(hour=expected_hour, minute=0, second=0, microsecond=0)
        time_diff = abs((next_run_local - expected_time).total_seconds())
        assert time_diff <= jitter.total_seconds(), (
            f"Next run {next_run_local} is at {next_run_local.hour}:{next_run_local.minute}, "
            f"expected {expected_hour}:00 within jitter tolerance of {jitter}"
        )
    elif interval == "week":
        # For weekly exports, check that it runs on the expected day and hour (based on offset_day and offset_hour)
        expected_day = offset_day if offset_day is not None else 0
        expected_hour = offset_hour if offset_hour is not None else 0
        expected_time = next_run_local.replace(hour=expected_hour, minute=0, second=0, microsecond=0)
        time_diff = abs((next_run_local - expected_time).total_seconds())
        # Check day of week (Temporal treats Sunday as 0)
        actual_day = next_run_local.weekday()  # Monday=0, Sunday=6
        # Convert to Temporal's day format (Sunday=0)
        actual_day_temporal = (actual_day + 1) % 7
        # Additional sense check here just to ensure this makes sense
        if expected_interval_offset == 0 or expected_interval_offset == 3600:
            assert actual_day_temporal == 0  # Sunday
        elif expected_interval_offset == 108_000:
            assert actual_day_temporal == 1  # Monday
        assert actual_day_temporal == expected_day, (
            f"Next run {next_run_local} is on day {actual_day_temporal}, expected {expected_day}"
        )
        assert time_diff <= jitter.total_seconds(), (
            f"Next run {next_run_local} is at {next_run_local.hour}:{next_run_local.minute}, "
            f"expected {expected_hour}:00 within jitter tolerance of {jitter}"
        )
    # For hour and "every 5 minutes" intervals, timezone and offset have no effect
    # so we don't need to check for a specific time


@pytest.mark.parametrize(
    "access,expected", [("restricted", status.HTTP_403_FORBIDDEN), ("granted", status.HTTP_201_CREATED)]
)
def test_create_batch_export_follows_property_access(
    client: HttpClient, temporal, organization, team, user, s3_compatible_integration, access: PropertyAccess, expected
):
    membership = OrganizationMembership.objects.get(organization=organization, user=user)
    set_member_property_access(team=team, membership=membership, access=access)
    client.force_login(user)

    response = create_batch_export(
        client,
        team.pk,
        {
            "name": "events-to-s3",
            "interval": "hour",
            "destination": {
                "type": "S3Compatible",
                "config": {"bucket_name": "events-bucket", "region": "us-east-1", "prefix": "events/"},
                "integration": s3_compatible_integration.id,
            },
        },
    )

    assert response.status_code == expected, response.json()
    assert BatchExport.objects.filter(team=team).exists() == (expected == status.HTTP_201_CREATED)


@pytest.mark.parametrize(
    "method,path",
    [
        ("post", "batch_exports/{id}/backfills/"),
        ("post", "batch_exports/{id}/runs/{id}/retry/"),
        ("post", "file_download_batch_exports/"),
        ("get", "file_download_batch_exports/"),
    ],
)
def test_restricted_member_cannot_start_or_read_exports_from_sibling_routes(
    client: HttpClient, organization, team, user, method: str, path: str
):
    membership = OrganizationMembership.objects.get(organization=organization, user=user)
    set_member_property_access(team=team, membership=membership, access="restricted")
    client.force_login(user)

    url = f"/api/projects/{team.pk}/" + path.format(id=uuid.uuid4())
    response = getattr(client, method)(url, {}, content_type="application/json")

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
    assert "property access" in response.json()["detail"].lower()


@pytest.mark.parametrize("access,shows_error", [("restricted", False), ("granted", True)])
def test_run_errors_follow_property_access(
    client: HttpClient, organization, team, user, access: PropertyAccess, shows_error: bool
):
    batch_export = create_batch_export_fixture(team, create_destination())
    run = create_run(
        batch_export, "Failed", dt.datetime(2026, 1, 1, tzinfo=dt.UTC), dt.datetime(2026, 1, 1, 1, tzinfo=dt.UTC)
    )
    run.latest_error = "HTTP 400: rejected payload with an exported value"
    run.save()
    membership = OrganizationMembership.objects.get(organization=organization, user=user)
    set_member_property_access(team=team, membership=membership, access=access)
    client.force_login(user)

    runs = client.get(f"/api/projects/{team.pk}/batch_exports/{batch_export.id}/runs/")
    export = client.get(f"/api/projects/{team.pk}/batch_exports/{batch_export.id}/")

    expected = run.latest_error if shows_error else None
    assert runs.json()["results"][0]["latest_error"] == expected
    assert export.json()["latest_runs"][0]["latest_error"] == expected


def test_cannot_create_a_batch_export_for_another_organization(client: HttpClient, temporal, organization, user):
    destination_data = {
        "type": "AwsS3",
        "config": {
            "bucket_name": "my-production-s3-bucket",
            "region": "us-east-1",
            "prefix": "posthog-events/",
        },
    }

    batch_export_data = {
        "name": "my-production-s3-bucket-destination",
        "destination": destination_data,
        "interval": "hour",
    }

    create_team(organization)

    another_organization = create_organization("Another Test Org")
    another_team = create_team(another_organization)

    client.force_login(user)
    response = create_batch_export(
        client,
        another_team.pk,
        batch_export_data,
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()


@pytest.mark.parametrize(
    "destination_type,integration_kind,config",
    [
        ("AwsS3", Integration.IntegrationKind.AWS_S3, {"bucket_name": "b", "region": "us-east-1", "prefix": "p/"}),
        (
            "Databricks",
            Integration.IntegrationKind.DATABRICKS,
            {"http_path": "p", "catalog": "c", "schema": "s", "table_name": "t"},
        ),
        (
            "Snowflake",
            Integration.IntegrationKind.SNOWFLAKE,
            {"database": "d", "warehouse": "w", "schema": "s"},
        ),
    ],
)
def test_cannot_create_batch_export_with_integration_from_another_team(
    client: HttpClient, temporal, organization, team, user, destination_type, integration_kind, config
):
    """The team-scoped `integration` field rejects an integration owned by another team (IDOR).

    This is common to every integration-backed destination — a foreign id reads as "does not exist"
    at field resolution, before any destination-specific validation runs.
    """
    other_team = create_team(organization)
    foreign_integration = Integration.objects.create(
        team=other_team,
        kind=integration_kind,
        integration_id="foreign",
        config={},
        sensitive_config={},
        created_by=user,
    )

    client.force_login(user)
    response = create_batch_export(
        client,
        team.pk,
        {
            "name": "my-export",
            "interval": "hour",
            "destination": {"type": destination_type, "config": config, "integration": foreign_integration.id},
        },
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
    assert response.json()["attr"] == "destination__integration"
    assert response.json()["code"] == "does_not_exist"


def test_cannot_create_a_batch_export_with_higher_frequencies_if_not_enabled(
    client: HttpClient, temporal, organization, team, user, s3_batch_export_data
):
    batch_export_data = {**s3_batch_export_data, "interval": "every 5 minutes"}

    client.force_login(user)
    with mock.patch(
        "products.batch_exports.backend.presentation.views.batch_export.exports.posthoganalytics.feature_enabled",
        return_value=False,
    ) as feature_enabled:
        response = create_batch_export(
            client,
            team.pk,
            batch_export_data,
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        feature_enabled.assert_called_once_with(
            "high-frequency-batch-exports",
            str(team.uuid),
            groups={"organization": str(team.organization.id)},
            group_properties={
                "organization": {
                    "id": str(team.organization.id),
                    "created_at": team.organization.created_at,
                }
            },
            send_feature_flag_events=False,
        )


TEST_HOGQL_QUERY = """
SELECT
  event,
  team_id AS my_team,
  properties,
  properties.$browser AS browser,
  properties.custom AS custom,
  person_id
FROM events
"""


@pytest.mark.parametrize(
    "grandfathered_batch_export", ["same-team", "same-organization", "other-organization"], indirect=True
)
def test_create_batch_export_with_custom_schema(
    client: HttpClient,
    temporal,
    encryption_codec,
    organization,
    team,
    user,
    s3_batch_export_data,
    grandfathered_batch_export,
):
    """Test creating a BatchExport with a custom schema expressed as a HogQL Query.

    When creating a BatchExport, we should create a corresponding Schedule in
    Temporal as described by the associated BatchExportSchedule model. In this
    test we assert this Schedule is created in Temporal and populated with the
    expected inputs.
    """

    batch_export_data = {**s3_batch_export_data, "hogql_query": TEST_HOGQL_QUERY}

    client.force_login(user)

    response = create_batch_export(
        client,
        team.pk,
        batch_export_data,
    )

    if grandfathered_batch_export.team.organization_id != team.organization_id:
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "hogql_query"
        assert not BatchExport.objects.filter(team=team).exists()
        return

    assert response.status_code == status.HTTP_201_CREATED, response.json()

    data = response.json()
    expected_hogql_query = " ".join(TEST_HOGQL_QUERY.split())  # Don't care about whitespace
    assert data["schema"]["hogql_query"] == expected_hogql_query

    schedule = describe_schedule(temporal, data["id"])

    batch_export = BatchExport.objects.get(id=data["id"])

    decoded_payload = async_to_sync(encryption_codec.decode)(schedule.schedule.action.args)
    args = json.loads(decoded_payload[0].data)

    expected_fields = [
        {"expression": "events.event", "alias": "event"},
        {"expression": "events.team_id", "alias": "my_team"},
        {"expression": "events.properties", "alias": "properties"},
        {
            "expression": "replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_0)s), ''), 'null'), '^\"|\"$', '')",
            "alias": "browser",
        },
        {
            "expression": "replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_1)s), ''), 'null'), '^\"|\"$', '')",
            "alias": "custom",
        },
        {"alias": "person_id", "expression": "events.person_id"},
    ]
    expected_schema = {
        "fields": expected_fields,
        "values": {
            "hogql_val_0": "$browser",
            "hogql_val_1": "custom",
        },
        "hogql_query": expected_hogql_query,
        "restricted_properties": [],
    }

    assert batch_export.schema == expected_schema
    assert args["batch_export_model"] == {
        "filters": [],
        "name": "events",
        "schema": expected_schema,
        "primary_key": [],
        "version_key": [],
        "incremental_mode": "APPEND",
    }


@pytest.mark.parametrize(
    "invalid_query,expected_error_message",
    [
        ("SELECT", "Failed to parse query"),
        ("SELECT event,, FROM events", "Failed to parse query"),
        (
            "SELECT unknown_field FROM events",
            re.compile(r"Invalid HogQL query: Unable to resolve field: unknown_field\. Available fields: .+"),
        ),
        (
            "SELECT event, persons.id FROM events LEFT JOIN persons ON events.person_id = persons.id",
            "JOINs are not supported",
        ),
        ("SELECT event FROM events UNION ALL SELECT event FROM events", "UNIONs are not supported"),
        ("WITH cte AS (SELECT event FROM events) SELECT event FROM cte", "CTEs are not supported"),
        ("SELECT event FROM (SELECT event FROM events)", "Subqueries are not supported"),
        (
            "SELECT event FROM (SELECT event FROM events UNION ALL SELECT event FROM events)",
            "Subqueries are not supported",
        ),
        (
            "SELECT uuid, (SELECT event FROM events LIMIT 1) AS leaked FROM events",
            "Subqueries in SELECT expressions are not supported",
        ),
        (
            "SELECT coalesce((SELECT uuid FROM events LIMIT 1), uuid) AS foo FROM events",
            "Subqueries in SELECT expressions are not supported",
        ),
        (
            "SELECT event, $session_id FROM events",
            "Batch exports cannot read these fields: $session_id. Supported fields are: created_at, "
            "distinct_id, elements_chain, event, person_id, person_properties, properties, team_id, "
            "timestamp, uuid.",
        ),
        (
            "SELECT event, person.created_at FROM events",
            "Batch exports cannot read these fields: person_created_at. Supported fields are: created_at, "
            "distinct_id, elements_chain, event, person_id, person_properties, properties, team_id, "
            "timestamp, uuid.",
        ),
    ],
)
@pytest.mark.usefixtures("grandfathered_batch_export")
def test_create_batch_export_fails_with_invalid_query(
    client: HttpClient,
    invalid_query,
    expected_error_message,
    temporal,
    organization,
    team,
    user,
    s3_batch_export_data,
):
    """Test creating a BatchExport should fail with an invalid query."""

    batch_export_data = {**s3_batch_export_data, "hogql_query": invalid_query}

    client.force_login(user)

    response = create_batch_export(
        client,
        team.pk,
        batch_export_data,
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
    detail = response.json()["detail"]
    if isinstance(expected_error_message, re.Pattern):
        assert expected_error_message.fullmatch(detail), detail
    else:
        assert detail == expected_error_message


@pytest.mark.usefixtures("hogql_batch_exports_enabled")
def test_create_batch_export_with_hogql_model(
    client: HttpClient, temporal, encryption_codec, organization, team, user, hogql_batch_export_data
):
    client.force_login(user)
    other_user = create_user("other@example.com", "Test User", organization)
    hogql_modifiers = {"convertToProjectTimezone": False}

    response = create_batch_export(
        client,
        team.pk,
        {
            **hogql_batch_export_data,
            "hogql_modifiers": hogql_modifiers,
            "last_modified_by": other_user.pk,
            "user_id": other_user.pk,
        },
    )

    assert response.status_code == status.HTTP_201_CREATED, response.json()
    data = response.json()
    assert data["model"] == "hogql"
    assert data["hogql_query"] == hogql_batch_export_data["hogql_query"]
    assert data["hogql_modifiers"] == hogql_modifiers
    assert data["schema"] is None

    batch_export = BatchExport.objects.select_related("source").get(id=data["id"])
    assert batch_export.last_modified_by_id == user.pk
    assert batch_export.source is not None
    assert batch_export.source.team_id == team.pk
    assert batch_export.source.hogql_query == hogql_batch_export_data["hogql_query"]
    assert batch_export.source.hogql_modifiers == hogql_modifiers

    listed = list_batch_exports_ok(client, team.pk)
    assert [export["hogql_query"] for export in listed["results"]] == [hogql_batch_export_data["hogql_query"]]

    schedule = describe_schedule(temporal, data["id"])
    decoded_payload = async_to_sync(encryption_codec.decode)(schedule.schedule.action.args)
    args = json.loads(decoded_payload[0].data)
    assert args["batch_export_model"] == {
        "name": "hogql",
        "query": hogql_batch_export_data["hogql_query"],
        "user_id": user.pk,
        "modifiers": hogql_modifiers,
        "primary_key": [],
        "version_key": [],
        "incremental_mode": "APPEND",
    }


@pytest.mark.usefixtures("hogql_batch_exports_enabled")
@pytest.mark.parametrize("access_level", ["viewer", "none"])
def test_create_batch_export_with_hogql_model_allows_query_without_placeholders(
    client: HttpClient, temporal, organization, team, user, hogql_batch_export_data, access_level: str
):
    organization.available_product_features = [
        {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
    ]
    organization.save()
    credential = DataWarehouseCredential.objects.create(team=team, access_key="key", access_secret="secret")
    table = DataWarehouseTable.objects.create(
        team=team,
        name="export_table",
        format=DataWarehouseTable.TableFormat.Parquet,
        credential=credential,
        url_pattern="s3://test-bucket/export/*",
        columns={"id": "String"},
    )
    AccessControl.objects.create(
        team=team,
        resource="warehouse_table",
        resource_id=str(table.pk),
        access_level=access_level,
        organization_member=OrganizationMembership.objects.get(organization=organization, user=user),
    )
    client.force_login(user)
    hogql_query = "SELECT id FROM export_table"

    response = create_batch_export(client, team.pk, {**hogql_batch_export_data, "hogql_query": hogql_query})

    if access_level == "none":
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "hogql_query"
        assert "You don't have access to table `export_table`" in response.json()["detail"]
        assert not BatchExport.objects.filter(team=team).exists()
        assert not BatchExportSource.objects.for_team(team.pk).exists()
        return

    assert response.status_code == status.HTTP_201_CREATED, response.json()
    batch_export = BatchExport.objects.select_related("source").get(id=response.json()["id"])
    assert batch_export.source is not None
    assert batch_export.source.hogql_query == hogql_query


@pytest.mark.parametrize(
    "overrides,expected_attr,expected_error_message",
    [
        (
            {"hogql_query": "SELECT event AS event FROM events WHERE event = {unknown_placeholder}"},
            "hogql_query",
            "Unknown placeholder '{unknown_placeholder}'. "
            "Only {data_interval_start} and {data_interval_end} are supported in batch export queries",
        ),
        (
            {"hogql_query": "SELECT event AS event FROM events WHERE {filters}"},
            "hogql_query",
            "Unsupported placeholder. "
            "Only {data_interval_start} and {data_interval_end} are supported in batch export queries",
        ),
        ({"hogql_query": None}, "hogql_query", "'hogql_query' is required when 'model' is 'hogql'"),
        (
            {"hogql_query": "SELECT count() FROM events"},
            "hogql_query",
            "Every column in the SELECT clause must be a field or have an alias (e.g. `count() AS event_count`)",
        ),
        (
            {"filters": [{"key": "$browser", "operator": "exact", "type": "event", "value": ["Firefox"]}]},
            "filters",
            "'filters' is only supported for 'events' not 'hogql' model",
        ),
        (
            {"hogql_modifiers": {"notAModifier": True}},
            "hogql_modifiers",
            "notAModifier: Extra inputs are not permitted",
        ),
        (
            {"model": "events", "hogql_modifiers": {"convertToProjectTimezone": False}},
            "hogql_modifiers",
            "'hogql_modifiers' is only supported for 'hogql' not 'events' model",
        ),
    ],
    ids=[
        "unknown-placeholder",
        "filters-placeholder",
        "missing-hogql-query",
        "unaliased-column",
        "filters",
        "unknown-modifier",
        "modifiers-with-events-model",
    ],
)
@pytest.mark.usefixtures("hogql_batch_exports_enabled")
def test_create_batch_export_with_hogql_model_fails_with_invalid_request(
    client: HttpClient,
    temporal,
    organization,
    team,
    user,
    hogql_batch_export_data,
    overrides,
    expected_attr,
    expected_error_message,
):
    client.force_login(user)

    response = create_batch_export(client, team.pk, {**hogql_batch_export_data, **overrides})

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
    assert response.json()["attr"] == expected_attr
    # HogQL may append field name suggestions to a resolution error, so match on the prefix.
    assert response.json()["detail"].startswith(expected_error_message), response.json()["detail"]
    assert BatchExportSource.objects.for_team(team.pk).count() == 0
    assert not BatchExport.objects.filter(team=team).exists()


def test_cannot_create_batch_export_with_hogql_model_if_not_enabled(
    client: HttpClient, temporal, organization, team, user, hogql_batch_export_data
):
    client.force_login(user)
    with mock.patch(
        "products.batch_exports.backend.presentation.views.utils.posthoganalytics.feature_enabled", return_value=False
    ) as feature_enabled:
        response = create_batch_export(client, team.pk, hogql_batch_export_data)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
    assert feature_enabled.call_args[0][0] == "hogql-batch-exports"
    assert BatchExportSource.objects.for_team(team.pk).count() == 0


@pytest.mark.parametrize(
    "type,config,expected_error_message",
    [
        (
            "Snowflake",
            {
                "database": "my-db",
                "warehouse": "COMPUTE_WH",
                "schema": "public",
                "table_name": 2,  # Wrong type
            },
            "invalid type: got 'int', expected 'str'",
        ),
        (
            "AwsS3",
            {
                "bucket_name": "my-s3-bucket",
                "region": "us-east-1",
                "prefix": "posthog-events/",
                "hello": 123,  # Unknown field
                "hello2": 123,  # Another unknown field
            },
            "unknown field/s: 'hello', 'hello2'",
        ),
        (
            "AwsS3",
            {
                "bucket_name": "my-s3-bucket",
                "region": "us-east-1",
                "prefix": "posthog-events/",
                "use_new_events_schema": 1,  # Wrong type
            },
            "invalid type: got 'int', expected 'bool'",
        ),
        (
            "Postgres",
            {
                "user": "test",
                "password": "password",
                "host": "localhost",
                "database": "db",
                "schema": None,  # Not optional
                "table_name": "test",
            },
            "invalid type: got 'NoneType', expected 'str'",
        ),
        (
            "BigQuery",
            {
                "project_id": "test",
                # Missing required `dataset_id`
            },
            "missing required field: 'dataset_id'",
        ),
    ],
)
def test_create_batch_export_with_invalid_config(
    client: HttpClient, temporal, type, config, expected_error_message, organization, team, user
):
    """Test creating a BatchExport with an invalid configuration returns an error."""

    destination_data = {
        "type": type,
        "config": config,
    }

    batch_export_data = {
        "name": "destination",
        "destination": destination_data,
        "interval": "hour",
    }

    client.force_login(user)

    response = create_batch_export(
        client,
        team.pk,
        batch_export_data,
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert expected_error_message in response.json()["detail"]


_S3_FILTER_TEST_CONFIG = {
    "bucket_name": "my-s3-bucket",
    "region": "us-east-1",
    "prefix": "posthog-events/",
}


@pytest.mark.parametrize(
    "filters,expected_status,expected_error",
    [
        ({"filters": {"filter_something": 123}}, status.HTTP_400_BAD_REQUEST, "should be an array"),
        (None, status.HTTP_201_CREATED, None),
        ([], status.HTTP_201_CREATED, None),
        (
            [{"data_interval_start": "2025-01-01"}],
            status.HTTP_400_BAD_REQUEST,
            "not 'filters'. Trigger a backfill",
        ),
        # A list of bare strings (not objects) would pass decoding into the DB but crash the
        # workflow at input-decode time — reject it at write time instead.
        (["$pageview"], status.HTTP_400_BAD_REQUEST, "must be an object"),
        ([{"key": "$browser", "operator": "exact"}], status.HTTP_400_BAD_REQUEST, "must have a 'type'"),
        (
            [{"key": "$browser", "operator": "exact", "type": "event", "value": ["Firefox"]}],
            status.HTTP_201_CREATED,
            None,
        ),
    ],
)
def test_creating_batch_export_with_filters(
    client: HttpClient,
    temporal,
    organization,
    team,
    user,
    aws_s3_integration,
    filters,
    expected_status,
    expected_error,
):
    """Test validation of the filters field when creating a batch export."""

    destination_data = {
        "type": "AwsS3",
        "integration": aws_s3_integration.id,
        "config": _S3_FILTER_TEST_CONFIG,
    }

    batch_export_data = {
        "name": "my-destination",
        "destination": destination_data,
        "interval": "hour",
        "model": "events",
        "filters": filters,
    }

    client.force_login(user)
    response = create_batch_export(
        client,
        team.pk,
        batch_export_data,
    )

    assert response.status_code == expected_status, response.json()

    if expected_error:
        assert expected_error in response.json()["detail"]
