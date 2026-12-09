import re
import json
import uuid
import contextlib
import dataclasses
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest
import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin
from unittest import mock

from django.conf import settings
from django.core.cache.backends.locmem import LocMemCache
from django.db import connection
from django.test import SimpleTestCase
from django.test.client import Client as HttpClient
from django.test.utils import CaptureQueriesContext

import psycopg
import pytest_asyncio
from asgiref.sync import sync_to_async
from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import ValidationError
from temporalio.service import RPCError, RPCStatusCode

from posthog.api.test.test_log_entries import create_log_entry
from posthog.api.test.test_organization import create_organization
from posthog.api.test.test_team import create_team
from posthog.api.test.test_user import create_user
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.personal_api_key import PersonalAPIKey, hash_key_value
from posthog.models.utils import generate_random_token_personal
from posthog.redis import get_client
from posthog.temporal.common.schedule import create_schedule, describe_schedule

from products.cdp.backend.facade.models import HogFunction
from products.data_modeling.backend.facade.api import set_declared_target
from products.data_modeling.backend.facade.models import DAG, DataWarehouseSavedQuery, Edge, Node, NodeType
from products.data_warehouse.backend.facade.api import (
    DIRECT_POSTGRES_URL_PATTERN,
    DIRECT_SNOWFLAKE_URL_PATTERN,
    sync_external_data_job_workflow,
)
from products.data_warehouse.backend.facade.contracts import WebhookHogFunctionCreateResult
from products.warehouse_sources.backend.facade.incremental_field_model import WIZARD_PATH, recommend_for_candidates
from products.warehouse_sources.backend.facade.models import (
    INCREMENTAL_HISTORY_KEY,
    DataWarehouseTable,
    ExternalDataJob,
    ExternalDataSchema,
    ExternalDataSource,
    WarehouseColumnStatistics,
    update_sync_type_config_keys,
)
from products.warehouse_sources.backend.facade.source_management import CDC_RESET_PENDING_KEY
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType
from products.warehouse_sources.backend.models.external_data_schema import (
    MANUAL_RUN_REQUESTED_AT_KEY,
    SCHEMA_PINNED_METADATA_KEY,
)
from products.warehouse_sources.backend.presentation.views.external_data_schema import (
    UNREADABLE_SOURCE_CONFIG_ERROR,
    ExternalDataSchemaSerializer,
    ExternalDataSchemaViewset,
    live_query_unavailable_reason,
    masked_columns_error,
    schema_display_status,
)
from products.warehouse_sources.backend.presentation.views.external_data_source.helpers import (
    INVALID_CREDENTIALS_FALLBACK_MESSAGE,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.repair import _repair_lock_key
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    VersionDeprecation,
    WebhookCreationResult,
    WebhookSyncResult,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.file_parsing import FILE_MODIFIED_AT_COLUMN
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.config import CsvOptions
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.discovery import (
    TableDefinition,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.errors import (
    ACCESS_DENIED_ERROR,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.tests.fake_source import (
    PrefixScopedS3Client,
    bucket_root_store,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema
from products.warehouse_sources.backend.temporal.data_imports.sources.redshift.source import RedshiftSource
from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.constants import (
    CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME as STRIPE_CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME,
    CUSTOMER_RESOURCE_NAME as STRIPE_CUSTOMER_RESOURCE_NAME,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source import StripeSource
from products.warehouse_sources.backend.tests.api.utils import (
    create_external_data_source_ok,
    fake_decision_model,
    open_orders_schema,
)
from products.warehouse_sources.sources.amazon_s3.source import AmazonS3Source

TUNING_SKILL_PATH = Path(__file__).parents[3] / "skills" / "tuning-incremental-sync-config" / "SKILL.md"


def skill_steps(heading: str) -> list[tuple[str, str]]:
    section = TUNING_SKILL_PATH.read_text().split(f"\n### {heading}\n", 1)[1].split("\n### ", 1)[0]
    parsed = []
    for step in re.split(r"^\d+\. ", section, flags=re.MULTILINE)[1:]:
        tool = re.match(r"`([a-z-]+)`", step)
        assert tool, f"step does not start with a tool name: {step!r}"
        parsed.append((tool.group(1), step))
    return parsed


_PH_HISTORY_NAMING_FLAG = (
    "products.warehouse_sources.backend.temporal.data_imports.cdc.history_table.is_source_flag_enabled"
)

pytestmark = [
    pytest.mark.django_db,
]


@pytest.fixture
def postgres_config():
    return {
        "user": settings.PG_USER,
        "password": settings.PG_PASSWORD,
        "database": "external_data_database",
        "schema": "external_data_schema",
        "host": settings.PG_HOST,
        "port": int(settings.PG_PORT),
    }


@pytest_asyncio.fixture
async def postgres_connection(postgres_config, setup_postgres_test_db):
    if setup_postgres_test_db:
        await anext(setup_postgres_test_db)

    connection = await psycopg.AsyncConnection.connect(
        user=postgres_config["user"],
        password=postgres_config["password"],
        dbname=postgres_config["database"],
        host=postgres_config["host"],
        port=postgres_config["port"],
    )

    yield connection

    await connection.close()


class _UnreachableCache(LocMemCache):
    def add(self, *args, **kwargs):
        raise ConnectionError("cache unreachable")


@pytest.mark.usefixtures("postgres_connection", "postgres_config")
class TestExternalDataSchema(APIBaseTest):
    @pytest.fixture(autouse=True)
    def _setup(self, postgres_connection, postgres_config, temporal):
        self.postgres_connection = postgres_connection
        self.postgres_config = postgres_config
        self.temporal = temporal

    @parameterized.expand(
        [
            ("healthy", {}, ExternalDataSchema.Status.RUNNING),
            (
                "halted",
                {"cdc_extraction_paused": {"reason": "transaction_too_large"}},
                ExternalDataSchema.Status.FAILED,
            ),
        ]
    )
    def test_sync_now_leaves_a_halted_cdc_schema_failed(self, _name: str, config: dict, expected: str) -> None:
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        schema = ExternalDataSchema.objects.create(
            name="users",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.FAILED,
            sync_type=ExternalDataSchema.SyncType.CDC,
            sync_type_config=config,
        )

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema._trigger_schema_sync"
        ):
            response = self.client.post(f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/reload/")

        assert response.status_code == 200, response.content
        schema.refresh_from_db()
        assert schema.status == expected

    @parameterized.expand(
        [
            ("failing", {"failure_streak": {"runs": 8}}, {"failure_streak": {"runs": 8, "manual_run_requested": True}}),
            ("healthy", {}, {}),
        ]
    )
    def test_sync_now_lets_a_failing_schema_run(self, _name: str, config: dict, expected: dict) -> None:
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.STRIPE)
        schema = ExternalDataSchema.objects.create(
            name="Charge",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.FAILED,
            sync_type_config=config,
        )

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema._trigger_schema_sync"
        ):
            response = self.client.post(f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/reload/")

        assert response.status_code == 200, response.content
        schema.refresh_from_db()
        assert {k: v for k, v in schema.sync_type_config.items() if k != MANUAL_RUN_REQUESTED_AT_KEY} == expected
        assert schema.manual_sync_pending is True

    def test_sync_now_of_a_paused_source_type_is_refused_and_leaves_the_schema_alone(self) -> None:
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.STRIPE)
        schema = ExternalDataSchema.objects.create(
            name="Charge",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
        )

        with (
            mock.patch(
                "posthoganalytics.feature_enabled",
                side_effect=lambda flag, *_, **__: flag == "warehouse-sources-paused",
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema._trigger_schema_sync"
            ) as trigger,
        ):
            response = self.client.post(f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/reload/")

        assert response.status_code == 400, response.content
        trigger.assert_not_called()
        schema.refresh_from_db()
        assert schema.status == ExternalDataSchema.Status.COMPLETED

    @parameterized.expand(
        [("flag_off", False, True, False), ("flag_on", True, True, True), ("unsupported", True, False, False)]
    )
    def test_incremental_fields_stripe(
        self, _name: str, flag_on: bool, supports_history: bool, history_available: bool
    ):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )
        with (
            mock.patch.object(StripeSource, "validate_credentials", return_value=(True, None)),
            mock.patch.object(StripeSource, "supports_incremental_history", new=supports_history),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.is_incremental_history_enabled_for_team",
                return_value=flag_on,
            ),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/incremental_fields",
            )
        payload = response.json()

        assert payload == {
            "incremental_fields": [
                {"label": "created_at", "type": "datetime", "field": "created", "field_type": "integer"}
            ],
            "incremental_available": False,
            "append_available": True,
            "cdc_available": None,
            "xmin_available": None,
            "incremental_history_available": history_available,
            "incremental_history_unavailable_reason": None,
            "history_only_unavailable_reason": None,
            "full_refresh_available": True,
            "supports_webhooks": False,
            "webhook_only": False,
            "available_columns": [],
            "detected_primary_keys": None,
            "primary_key_detection_supported": False,
        }

    def test_incremental_fields_handles_a_probe_that_raises(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )
        with mock.patch.object(StripeSource, "validate_credentials", side_effect=RuntimeError("probe exploded")):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/incremental_fields",
            )

        assert response.status_code == 400
        assert response.json()["message"] == INVALID_CREDENTIALS_FALLBACK_MESSAGE

    @parameterized.expand(
        [
            ("non_retryable_source_error", Exception("Invalid API Key provided"), False),
            ("retryable_source_error", Exception("Request rate limit exceeded"), False),
            ("unclassified_error", RuntimeError("schema parser exploded"), True),
        ]
    )
    @mock.patch("products.warehouse_sources.backend.presentation.views.external_data_schema.capture_exception")
    def test_incremental_fields_capture_depends_on_source_error_classification(
        self, _name, raised_exception, should_capture, mock_capture_exception
    ):
        # `validate_credentials` above this call already probed the same connection successfully, so
        # a failure the source itself classifies is an expected customer/upstream condition and must
        # not flood error tracking - mirrors `refresh_schemas`'s equivalent classification. A
        # retryable classification counts too: a source that moves a condition from the
        # non-retryable map to the retryable one still declares it self-recovering, so the guard
        # must read both or that move starts minting error-tracking issues.
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )
        with (
            mock.patch.object(StripeSource, "validate_credentials", return_value=(True, None)),
            mock.patch.object(StripeSource, "get_schemas", side_effect=raised_exception),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/incremental_fields",
            )

        assert response.status_code == 400
        assert response.json()["message"] == str(raised_exception)
        assert mock_capture_exception.called is should_capture

    def test_incremental_fields_probe_uses_schema_pin_over_source_pin(self):
        # A schema-level api_version override must win over the source pin in capability probes,
        # matching sync-time precedence — consolidating probe callers to the source pin would
        # silently ignore overrides and no other test would fail.
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
            api_version="v-source-pin",
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            api_version="v-schema-pin",
        )
        with (
            mock.patch.object(StripeSource, "validate_credentials", return_value=(True, None)) as validate,
            mock.patch.object(StripeSource, "get_schemas", return_value=[]) as get_schemas,
        ):
            self.client.post(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/incremental_fields",
            )
        assert validate.call_args.kwargs["api_version"] == "v-schema-pin"
        assert get_schemas.call_args_list, "expected the probe to run discovery"
        assert all(c.kwargs["api_version"] == "v-schema-pin" for c in get_schemas.call_args_list)

    def test_sync_type_gate_probes_under_incoming_api_version(self):
        # A PATCH changing api_version and sync_type together must gate capabilities under the
        # incoming version (what the schema will sync with), not the stored one.
        current_version = StripeSource().supported_versions[0]
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.WEBHOOK,
            api_version="v-retired-pin",
        )
        with mock.patch.object(StripeSource, "get_schemas", return_value=[]) as get_schemas:
            self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/",
                data={"sync_type": "full_refresh", "api_version": current_version},
            )
        assert get_schemas.call_args_list, "expected the webhook-only gate to probe discovery"
        assert all(c.kwargs["api_version"] == current_version for c in get_schemas.call_args_list)

    def test_incremental_fields_missing_source_type(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type="bad_source",
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/incremental_fields",
        )

        assert response.status_code == 400

    def test_incremental_fields_returns_400_when_stored_config_is_still_encrypted(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "gAAAAAfake-undecrypted-token"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/incremental_fields",
        )

        assert response.status_code == 400
        assert response.json() == {"message": UNREADABLE_SOURCE_CONFIG_ERROR}

    def test_incremental_fields_missing_table_name(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="Some_other_non_existent_table",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/incremental_fields",
        )

        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_incremental_fields_postgres(self):
        if not isinstance(self.postgres_connection, psycopg.AsyncConnection):
            postgres_connection: psycopg.AsyncConnection = await anext(self.postgres_connection)
        else:
            postgres_connection = self.postgres_connection

        await postgres_connection.execute(
            "CREATE TABLE IF NOT EXISTS {schema}.posthog_test (id integer)".format(
                schema=self.postgres_config["schema"]
            )
        )
        await postgres_connection.execute(
            "INSERT INTO {schema}.posthog_test (id) VALUES (1)".format(schema=self.postgres_config["schema"])
        )
        await postgres_connection.commit()

        source = await sync_to_async(ExternalDataSource.objects.create)(
            source_id=uuid.uuid4(),
            connection_id=uuid.uuid4(),
            destination_id=uuid.uuid4(),
            team=self.team,
            status="running",
            source_type="Postgres",
            job_inputs={
                "host": self.postgres_config["host"],
                "port": self.postgres_config["port"],
                "database": self.postgres_config["database"],
                "user": self.postgres_config["user"],
                "password": self.postgres_config["password"],
                "schema": self.postgres_config["schema"],
                "ssh_tunnel_enabled": False,
            },
        )

        schema = await sync_to_async(ExternalDataSchema.objects.create)(
            name="posthog_test",
            team=self.team,
            source=source,
        )

        response = await sync_to_async(self.client.post)(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/incremental_fields",
        )
        payload = response.json()

        assert payload == {
            "incremental_fields": [
                {
                    "label": "id",
                    "type": "integer",
                    "field": "id",
                    "field_type": "integer",
                    "nullable": True,
                    # Table has no index on `id`, so the warning UI will fire for this field.
                    "is_indexed": False,
                    "recommended": True,
                    "notes": [
                        "Only marks new rows. Edits to existing rows don't sync.",
                        "Not indexed, so each sync scans the whole table.",
                        "Can be empty. Rows where it's empty never sync.",
                    ],
                },
                # xmin is synthetic: advertised for any ordinary PG13+ table, unindexed by definition.
                {
                    "label": "xmin",
                    "type": "xid",
                    "field": "xmin",
                    "field_type": "xid",
                    "is_indexed": False,
                },
            ],
            "incremental_available": True,
            "append_available": True,
            "cdc_available": None,
            "xmin_available": True,
            "incremental_history_available": False,
            "incremental_history_unavailable_reason": None,
            "history_only_unavailable_reason": None,
            "full_refresh_available": True,
            "supports_webhooks": False,
            "webhook_only": False,
            "available_columns": [
                {"field": "id", "label": "id", "type": "integer", "nullable": True, "sensitivity": None},
            ],
            "detected_primary_keys": ["id"],
            "primary_key_detection_supported": True,
        }

    @parameterized.expand(
        [
            # (test name, source_cdc_enabled, expected_cdc_available)
            ("source_enabled", True, True),
            ("source_disabled", False, None),
        ]
    )
    def test_incremental_fields_cdc_available_gating(
        self, _name: str, source_cdc_enabled: bool, expected_cdc_available
    ):
        from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source import PostgresSource

        job_inputs = {
            "host": "localhost",
            "port": 5432,
            "database": "postgres",
            "user": "postgres",
            "password": "postgres",
            "schema": "public",
            "ssh_tunnel_enabled": False,
        }
        if source_cdc_enabled:
            job_inputs["cdc_enabled"] = True

        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type="Postgres",
            job_inputs=job_inputs,
        )
        schema = ExternalDataSchema.objects.create(
            name="some_table",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        fake_schema = SourceSchema(
            name="some_table",
            supports_incremental=False,
            supports_append=False,
            supports_cdc=True,
            incremental_fields=[],
            columns=[("id", "integer", False)],
            detected_primary_keys=["id"],
        )

        with (
            mock.patch.object(PostgresSource, "validate_credentials", return_value=(True, None)),
            mock.patch.object(PostgresSource, "get_schemas", return_value=[fake_schema]),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/incremental_fields",
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["cdc_available"] is expected_cdc_available

    @parameterized.expand(
        [
            # (test name, source_type, supports_xmin, expected_xmin_available)
            ("postgres_capable", ExternalDataSourceType.POSTGRES, True, True),
            ("postgres_not_capable", ExternalDataSourceType.POSTGRES, False, False),
            ("non_postgres_capable", ExternalDataSourceType.MYSQL, True, None),
        ]
    )
    def test_incremental_fields_xmin_available_gating(
        self, _name: str, source_type, supports_xmin: bool, expected_xmin_available
    ):
        # xmin is Postgres-only: the endpoint must report `xmin_available=None` for any other source,
        # even one that erroneously sets `supports_xmin=True`.
        from products.warehouse_sources.backend.temporal.data_imports.sources.mysql.source import MySQLSource
        from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source import PostgresSource

        source_impl = PostgresSource if source_type == ExternalDataSourceType.POSTGRES else MySQLSource
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=source_type,
            job_inputs={"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        schema = ExternalDataSchema.objects.create(
            name="some_table",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        fake_schema = SourceSchema(
            name="some_table",
            supports_incremental=False,
            supports_append=False,
            supports_xmin=supports_xmin,
            incremental_fields=[],
            columns=[("id", "integer", False)],
            detected_primary_keys=["id"],
        )

        with (
            mock.patch.object(source_impl, "validate_credentials", return_value=(True, None)),
            mock.patch.object(source_impl, "get_schemas", return_value=[fake_schema]),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/incremental_fields",
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["xmin_available"] is expected_xmin_available

    @parameterized.expand(
        [
            (
                # Mimics sources (e.g. Slack) that ignore `names` and return every schema. The first
                # element is an unrelated table; the endpoint must pick the one matching instance.name.
                "name_match_when_names_filter_ignored",
                False,
                None,
                False,
                [["C123"]],
                [
                    SourceSchema(name="$channels", supports_incremental=False, supports_append=False),
                    SourceSchema(
                        name="C123", supports_incremental=False, supports_append=False, supports_webhooks=True
                    ),
                ],
            ),
            (
                "resource_id_match_after_rename",
                True,
                {"schema_metadata": {"source_resource_id": "123"}},
                True,
                [["C123"], None],
                [
                    SourceSchema(
                        name="other_sheet",
                        supports_incremental=False,
                        supports_append=False,
                        schema_metadata={"source_resource_id": "456"},
                    ),
                    SourceSchema(
                        name="new_title",
                        supports_incremental=False,
                        supports_append=False,
                        supports_webhooks=True,
                        schema_metadata={"source_resource_id": "123"},
                    ),
                ],
            ),
            (
                "name_filter_kept_when_name_still_matches_resource_id",
                True,
                {"schema_metadata": {"source_resource_id": "123"}},
                True,
                [["C123"]],
                [
                    SourceSchema(
                        name="other_sheet",
                        supports_incremental=False,
                        supports_append=False,
                        schema_metadata={"source_resource_id": "456"},
                    ),
                    SourceSchema(
                        name="C123",
                        supports_incremental=False,
                        supports_append=False,
                        supports_webhooks=True,
                        schema_metadata={"source_resource_id": "123"},
                    ),
                ],
            ),
            (
                # A schema with no stored resource id keeps the name filter and skips the full discovery.
                "name_filter_kept_without_stored_resource_id",
                True,
                None,
                True,
                [["C123"]],
                [
                    SourceSchema(
                        name="C123", supports_incremental=False, supports_append=False, supports_webhooks=True
                    ),
                ],
            ),
        ]
    )
    def test_incremental_fields_matches_discovered_schema(
        self,
        _name,
        uses_stable_schema_resource_ids,
        sync_type_config,
        honors_names_filter,
        expected_names_per_call,
        discovered_schemas,
    ):
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=StripeSource().source_type, job_inputs={"stripe_secret_key": "test_key"}
        )
        schema = ExternalDataSchema.objects.create(
            name="C123",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.WEBHOOK,
            sync_type_config=sync_type_config or {},
        )

        def get_schemas(*args, names=None, **kwargs):
            if names is None or not honors_names_filter:
                return discovered_schemas
            return [s for s in discovered_schemas if s.name in names]

        with (
            mock.patch.object(StripeSource, "uses_stable_schema_resource_ids", uses_stable_schema_resource_ids),
            mock.patch.object(StripeSource, "validate_credentials", return_value=(True, None)),
            mock.patch.object(StripeSource, "get_schemas", side_effect=get_schemas) as mock_get_schemas,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/incremental_fields",
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["supports_webhooks"] is True
        assert [call.kwargs["names"] for call in mock_get_schemas.call_args_list] == expected_names_per_call

    @parameterized.expand(
        [
            ("no_cursor_yet", {}, ["created_at", "fecha_actualizacion"], 1),
            ("cursor_configured", {"incremental_field": "created_at"}, ["created_at", "created_at"], 0),
            (
                "stale_stored_pick",
                {"incremental_field_suggestion": {"field": "dropped_column", "candidates": "older-column-set"}},
                ["created_at", "fecha_actualizacion"],
                1,
            ),
            ("unsure_answer", {}, ["created_at", "created_at"], 1, "c1", 0.3),
            ("wizard_already_asked", {}, ["fecha_actualizacion", "fecha_actualizacion"], 1, "c1", 0.9, True),
        ]
    )
    def test_incremental_fields_stores_the_model_pick_for_later_opens(
        self,
        _name,
        sync_type_config,
        expected_first_field_per_open,
        expected_model_calls,
        choice="c1",
        confidence=0.9,
        wizard_asked_first=False,
    ):
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=StripeSource().source_type, job_inputs={"stripe_secret_key": "test_key"}
        )
        schema = ExternalDataSchema.objects.create(
            name="orders",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            sync_type_config=sync_type_config,
        )
        with (
            mock.patch.object(StripeSource, "validate_credentials", return_value=(True, None)),
            mock.patch.object(StripeSource, "get_schemas", side_effect=lambda *_, **__: [open_orders_schema()]),
            fake_decision_model(choice=choice, confidence=confidence) as model_calls,
            mock.patch(
                "products.warehouse_sources.backend.logic.incremental_field_model.cache",
                LocMemCache(f"incremental-field-{_name}", {}),
            ),
        ):
            if wizard_asked_first:
                discovered = open_orders_schema()
                recommend_for_candidates(
                    [(discovered.name, discovered.incremental_fields)], team=self.team, path=WIZARD_PATH
                )
            first_fields = []
            for _ in expected_first_field_per_open:
                response = self.client.post(
                    f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/incremental_fields",
                )
                assert response.status_code == status.HTTP_200_OK, response.json()
                first_fields.append(response.json()["incremental_fields"][0]["field"])

        assert first_fields == expected_first_field_per_open
        assert len(model_calls) == expected_model_calls

    def test_incremental_fields_queues_nothing_when_the_wizard_answer_agrees_with_the_rules(self):
        schema = self._orders_schema_without_cursor()
        recommender = "products.warehouse_sources.backend.logic.incremental_field_model"
        with (
            mock.patch.object(StripeSource, "validate_credentials", return_value=(True, None)),
            mock.patch.object(StripeSource, "get_schemas", side_effect=lambda *_, **__: [open_orders_schema()]),
            mock.patch(f"{recommender}.cache", LocMemCache("incremental-field-agrees", {})),
            mock.patch(
                "products.warehouse_sources.backend.tasks.tasks.compute_incremental_field_suggestion.apply_async"
            ) as dispatch,
            fake_decision_model(choice="c0"),
        ):
            discovered = open_orders_schema()
            recommend_for_candidates(
                [(discovered.name, discovered.incremental_fields)], team=self.team, path=WIZARD_PATH
            )
            first_field = self._open_sync_form(schema)

        assert first_field == "created_at"
        assert dispatch.call_count == 0

    def _orders_schema_without_cursor(self) -> ExternalDataSchema:
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=StripeSource().source_type, job_inputs={"stripe_secret_key": "test_key"}
        )
        return ExternalDataSchema.objects.create(
            name="orders",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

    def _open_sync_form(self, schema: ExternalDataSchema) -> str:
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/incremental_fields",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        return response.json()["incremental_fields"][0]["field"]

    def test_incremental_fields_withdraws_a_stored_pick_when_ai_consent_is_revoked(self):
        schema = self._orders_schema_without_cursor()
        recommender = "products.warehouse_sources.backend.logic.incremental_field_model"
        with (
            mock.patch.object(StripeSource, "validate_credentials", return_value=(True, None)),
            mock.patch.object(StripeSource, "get_schemas", side_effect=lambda *_, **__: [open_orders_schema()]),
            mock.patch(f"{recommender}.cache", LocMemCache("incremental-field-flag-off", {})),
            fake_decision_model(),
        ):
            self._open_sync_form(schema)
            assert self._open_sync_form(schema) == "fecha_actualizacion"
            self.organization.is_ai_data_processing_approved = False
            self.organization.save()
            assert self._open_sync_form(schema) == "created_at"

    @parameterized.expand(
        [
            ("broker_up", LocMemCache, None, 1),
            ("broker_down", LocMemCache, OSError("broker unreachable"), 3),
            ("cache_down", _UnreachableCache, None, 0),
        ]
    )
    def test_incremental_fields_queues_one_question_while_one_is_pending(
        self, _name, cache_class, dispatch_error, expected_dispatches
    ):
        schema = self._orders_schema_without_cursor()
        recommender = "products.warehouse_sources.backend.logic.incremental_field_model"
        with (
            mock.patch.object(StripeSource, "validate_credentials", return_value=(True, None)),
            mock.patch.object(StripeSource, "get_schemas", side_effect=lambda *_, **__: [open_orders_schema()]),
            mock.patch(f"{recommender}.cache", cache_class(f"incremental-field-queue-{_name}", {})),
            mock.patch(
                "products.warehouse_sources.backend.tasks.tasks.compute_incremental_field_suggestion.apply_async",
                side_effect=dispatch_error,
            ) as dispatch,
            fake_decision_model(),
        ):
            first_fields = [self._open_sync_form(schema) for _ in range(3)]

        assert first_fields == ["created_at"] * 3
        assert dispatch.call_count == expected_dispatches

    @parameterized.expand(
        [
            (
                "empty_discovery",
                RedshiftSource,
                [],
                "Could not discover schema C999. The connection may be missing SELECT or schema access privileges, "
                "or discovery may not support this relation type. Check that the relation exists, restore read "
                "privileges, or expose it as a supported table or view, then try again.",
            ),
            (
                "nonempty_discovery",
                RedshiftSource,
                [SourceSchema(name="$channels", supports_incremental=False, supports_append=False)],
                "Schema with name C999 not found",
            ),
            (
                "nonempty_api_discovery",
                StripeSource,
                [SourceSchema(name="$channels", supports_incremental=False, supports_append=False)],
                "Schema with name C999 not found",
            ),
        ]
    )
    def test_incremental_fields_returns_400_when_schema_name_absent(
        self, _name, source_class, discovered_schemas, expected_message
    ):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=source_class().source_type,
            job_inputs={
                "host": "localhost",
                "port": 5439,
                "database": "dev",
                "user": "test",
                "password": "test",
                "schema": "public",
            }
            if source_class is RedshiftSource
            else {"stripe_secret_key": "test_key"},
        )
        schema = ExternalDataSchema.objects.create(
            name="C999",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.WEBHOOK,
        )

        with (
            mock.patch.object(source_class, "validate_credentials", return_value=(True, None)),
            mock.patch.object(source_class, "get_schemas", return_value=discovered_schemas),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/incremental_fields",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {"message": expected_message}

    def test_update_schema_change_sync_type(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            sync_time_of_day="12:00:00",
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
            ) as mock_trigger_external_data_workflow,
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "full_refresh"},
            )

            assert response.status_code == 200
            mock_trigger_external_data_workflow.assert_not_called()
            schema.refresh_from_db()
            assert schema.sync_type_config.get("reset_pipeline") is None
            assert schema.sync_type == ExternalDataSchema.SyncType.FULL_REFRESH

    @parameterized.expand(
        [
            ("no_key_and_no_id_column", [{"name": "amount"}], None, None, False, "no primary key"),
            ("id_column_is_the_fallback", [{"name": "id"}, {"name": "amount"}], None, None, True, ""),
            (
                "key_supplied_in_the_request",
                [{"name": "amount"}, {"name": "order_id"}],
                None,
                ["order_id"],
                True,
                "",
            ),
            ("columns_unknown", [], None, None, True, ""),
            ("clearing_an_existing_key", [{"name": "amount"}], ["order_id"], [], False, "no primary key"),
            ("key_naming_a_missing_column", [{"name": "amount"}], None, ["nope"], False, "no column named"),
            (
                "source_declares_its_key_in_code",
                [{"name": "amount"}],
                None,
                None,
                True,
                "",
                "full_refresh",
                ExternalDataSourceType.STRIPE,
            ),
            (
                "clickhouse_without_a_sorting_key_is_refused",
                [{"name": "amount"}],
                None,
                None,
                False,
                "no primary key",
                "full_refresh",
                ExternalDataSourceType.CLICKHOUSE,
            ),
            (
                "clickhouse_with_a_key_passes",
                [{"name": "amount"}, {"name": "event_id"}],
                None,
                ["event_id"],
                True,
                "",
                "full_refresh",
                ExternalDataSourceType.CLICKHOUSE,
            ),
            ("already_incremental_reenable_passes", [{"name": "amount"}], None, None, True, "", "incremental"),
            (
                "already_incremental_clearing_key_is_refused",
                [{"name": "amount"}],
                ["order_id"],
                [],
                False,
                "no primary key",
                "incremental",
            ),
        ]
    )
    def test_switching_to_incremental_requires_a_key_the_merge_can_use(
        self,
        _name: str,
        columns: list[dict[str, str]],
        persisted_keys: list[str] | None,
        requested_keys: list[str] | None,
        expected_ok: bool,
        expected_error: str,
        initial_sync_type: str = "full_refresh",
        source_type: str = ExternalDataSourceType.POSTGRES,
    ) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=source_type,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="orders",
            team=self.team,
            source=source,
            should_sync=False,
            sync_type=initial_sync_type,
            sync_type_config={
                **({"primary_key_columns": persisted_keys} if persisted_keys else {}),
                **(
                    {"incremental_field": "created_at", "incremental_field_type": "datetime"}
                    if initial_sync_type == "incremental"
                    else {}
                ),
                "schema_metadata": {"columns": columns},
            },
        )
        payload: dict[str, Any] = {"should_sync": True}
        if initial_sync_type != "incremental":
            payload.update(
                {"sync_type": "incremental", "incremental_field": "created_at", "incremental_field_type": "datetime"}
            )
        if requested_keys is not None:
            payload["primary_key_columns"] = requested_keys

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}", data=payload
            )

        if expected_ok:
            assert response.status_code == 200, response.content
        else:
            assert response.status_code == 400, response.content
            assert expected_error in str(response.json()).lower()

    def test_update_schema_sync_type_is_logged_to_activity(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "full_refresh"},
            )
            assert response.status_code == 200

        logs = ActivityLog.objects.filter(scope="ExternalDataSchema", item_id=str(schema.id), activity="updated")
        sync_type_changes = [
            c for log in logs for c in (log.detail or {}).get("changes", []) if c["field"] == "sync_type"
        ]
        assert sync_type_changes == [
            {
                "type": "ExternalDataSchema",
                "field": "sync_type",
                "action": "changed",
                "before": "incremental",
                "after": "full_refresh",
            }
        ]

    def test_update_schema_sets_and_clears_incremental_field_lookback_seconds(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={
                    "sync_type": "incremental",
                    "incremental_field": "updated_at",
                    "incremental_field_type": "timestamp",
                    "incremental_field_lookback_seconds": 3600,
                },
            )
            assert response.status_code == 200, response.json()
            assert response.json()["incremental_field_lookback_seconds"] == 3600
            schema.refresh_from_db()
            assert schema.sync_type_config["incremental_field_lookback_seconds"] == 3600

            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={
                    "sync_type": "incremental",
                    "incremental_field": "updated_at",
                    "incremental_field_type": "timestamp",
                    "incremental_field_lookback_seconds": None,
                },
            )
            assert response.status_code == 200, response.json()
            assert response.json()["incremental_field_lookback_seconds"] is None
            schema.refresh_from_db()
            assert schema.sync_type_config["incremental_field_lookback_seconds"] is None

    def test_update_incremental_field_without_sync_type_persists(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            sync_type_config={
                "incremental_field": "created_at",
                "incremental_field_type": "timestamp",
                "incremental_field_last_value": "2026-06-14T15:33:31.802833",
            },
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
        ):
            # A bare incremental_field edit — no sync_type re-sent — must actually persist, not just
            # echo the submitted value back in the response.
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"incremental_field": "updated_at"},
            )

            assert response.status_code == 200, response.json()
            assert response.json()["incremental_field"] == "updated_at"
            schema.refresh_from_db()
            assert schema.sync_type_config["incremental_field"] == "updated_at"

    def test_update_incremental_field_on_non_incremental_schema_errors(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            # Seed leftover config so the post-request assertion catches a regression that writes the
            # value rather than leaving it untouched (a missing key would pass trivially).
            sync_type_config={"incremental_field": "old_value", "primary_key_columns": ["id"]},
        )

        # Setting incremental_field on a full_refresh schema without switching sync_type can't be
        # applied — it must fail loudly instead of returning 200 and dropping the change.
        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data={"incremental_field": "updated_at"},
        )

        assert response.status_code == 400, response.json()
        schema.refresh_from_db()
        assert schema.sync_type_config.get("incremental_field") == "old_value"

        # primary_key_columns is dropped the same way on a non-incremental schema, so it errors too.
        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data={"primary_key_columns": ["other_id"]},
        )

        assert response.status_code == 400, response.json()
        schema.refresh_from_db()
        assert schema.sync_type_config.get("primary_key_columns") == ["id"]

    @parameterized.expand(
        [
            ("switch_to_incremental_without_field", "full_refresh", None, True, {"sync_type": "incremental"}, 400),
            (
                "switch_to_append_with_null_field",
                "full_refresh",
                None,
                True,
                {"sync_type": "append", "incremental_field": None},
                400,
            ),
            ("clear_field_on_incremental", "incremental", "created", True, {"incremental_field": None}, 400),
            ("enable_schema_without_field", "incremental", None, False, {"should_sync": True}, 400),
            (
                "unrelated_edit_on_schema_without_field",
                "incremental",
                None,
                True,
                {"sync_type": "incremental", "incremental_field": None, "should_sync": False},
                200,
            ),
            (
                "switch_to_incremental_with_field",
                "full_refresh",
                None,
                True,
                {"sync_type": "incremental", "incremental_field": "created", "incremental_field_type": "integer"},
                200,
            ),
        ]
    )
    def test_update_schema_requires_incremental_field_for_cursor_sync_types(
        self,
        _name: str,
        stored_sync_type: str,
        stored_field: str | None,
        stored_should_sync: bool,
        request_data: dict[str, Any],
        expected_status: int,
    ):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=stored_should_sync,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=stored_sync_type,
            sync_type_config={"incremental_field": stored_field, "incremental_field_type": "integer"}
            if stored_field
            else {},
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data=request_data,
            )

        assert response.status_code == expected_status, response.json()
        schema.refresh_from_db()
        if expected_status == 400:
            assert "needs an incremental field" in response.json()["detail"]
            assert schema.should_sync == stored_should_sync
            assert schema.sync_type == stored_sync_type
            assert schema.sync_type_config.get("incremental_field") == stored_field

    def test_incremental_field_lookback_seconds_survives_reset(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            sync_type_config={
                "incremental_field": "updated_at",
                "incremental_field_type": "timestamp",
                "incremental_field_last_value": "2026-06-14T15:33:31.802833",
                "incremental_field_lookback_seconds": 7200,
            },
        )

        schema.update_sync_type_config_for_reset_pipeline()

        schema.refresh_from_db()
        assert "incremental_field_last_value" not in schema.sync_type_config
        assert schema.sync_type_config["incremental_field_lookback_seconds"] == 7200

    def test_create_source_persists_lookback_for_incremental_omits_for_non_incremental(self):
        incremental_schema = SourceSchema(
            name="Orders",
            supports_incremental=True,
            supports_append=False,
            supports_webhooks=False,
        )
        full_refresh_schema = SourceSchema(
            name="Products",
            supports_incremental=False,
            supports_append=False,
            supports_webhooks=False,
        )

        with (
            mock.patch.object(StripeSource, "validate_credentials", return_value=(True, None)),
            mock.patch.object(StripeSource, "get_schemas", return_value=[incremental_schema, full_refresh_schema]),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/",
                data={
                    "source_type": "Stripe",
                    "payload": {
                        "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                        "schemas": [
                            {
                                "name": "Orders",
                                "should_sync": True,
                                "sync_type": "incremental",
                                "incremental_field": "updated_at",
                                "incremental_field_type": "timestamp",
                                "incremental_field_lookback_seconds": 3600,
                            },
                            {
                                "name": "Products",
                                "should_sync": True,
                                "sync_type": "full_refresh",
                                "incremental_field_lookback_seconds": 3600,
                            },
                        ],
                    },
                },
                content_type="application/json",
            )

        assert response.status_code == 201, response.json()

        incremental = ExternalDataSchema.objects.get(
            source__team=self.team, name="Orders", sync_type=ExternalDataSchema.SyncType.INCREMENTAL
        )
        assert incremental.sync_type_config["incremental_field_lookback_seconds"] == 3600

        full_refresh = ExternalDataSchema.objects.get(
            source__team=self.team, name="Products", sync_type=ExternalDataSchema.SyncType.FULL_REFRESH
        )
        assert "incremental_field_lookback_seconds" not in full_refresh.sync_type_config

    def test_update_schema_rejects_lookback_above_60_days(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={
                    "sync_type": "incremental",
                    "incremental_field": "updated_at",
                    "incremental_field_type": "timestamp",
                    "incremental_field_lookback_seconds": 5_184_001,  # 60 days + 1 second
                },
            )

        assert response.status_code == 400

    def test_create_source_rejects_lookback_above_60_days(self):
        incremental_schema = SourceSchema(
            name="Orders",
            supports_incremental=True,
            supports_append=False,
            supports_webhooks=False,
        )

        with (
            mock.patch.object(StripeSource, "validate_credentials", return_value=(True, None)),
            mock.patch.object(StripeSource, "get_schemas", return_value=[incremental_schema]),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/",
                data={
                    "source_type": "Stripe",
                    "payload": {
                        "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                        "schemas": [
                            {
                                "name": "Orders",
                                "should_sync": True,
                                "sync_type": "incremental",
                                "incremental_field": "updated_at",
                                "incremental_field_type": "timestamp",
                                "incremental_field_lookback_seconds": 5_184_001,  # 60 days + 1 second
                            },
                        ],
                    },
                },
                content_type="application/json",
            )

        assert response.status_code == 400
        assert "5184000" in response.json().get("message", "")
        assert not ExternalDataSource.objects.filter(team=self.team, source_type="Stripe").exists()

    @parameterized.expand(
        [
            # Stored PK from earlier discovery — reuse it; no caller override needed.
            (
                "reuses_stored_primary_key",
                {"primary_key_columns": ["id"], "schema_metadata": {}},
                None,
                status.HTTP_200_OK,
                ExternalDataSchema.SyncType.CDC,
                ["id"],
            ),
            # Caller explicitly provides PK — takes precedence over (and persists alongside)
            # whatever was stored.
            (
                "caller_override_wins",
                {"primary_key_columns": ["old"], "schema_metadata": {}},
                ["new_pk"],
                status.HTTP_200_OK,
                ExternalDataSchema.SyncType.CDC,
                ["new_pk"],
            ),
            # No stored PK, no override → refuse the switch.
            (
                "rejects_when_no_primary_key_available",
                {"schema_metadata": {}},
                None,
                status.HTTP_400_BAD_REQUEST,
                ExternalDataSchema.SyncType.FULL_REFRESH,
                None,
            ),
            (
                "rejects_a_source_column_named_like_the_position_column",
                {
                    "primary_key_columns": ["id"],
                    "schema_metadata": {"columns": [{"name": "id"}, {"name": "_ph_cdc_seq"}]},
                },
                None,
                status.HTTP_400_BAD_REQUEST,
                ExternalDataSchema.SyncType.FULL_REFRESH,
                None,
                "_ph_cdc_seq",
            ),
            (
                "rejects_a_source_column_the_load_renames_to_a_capture_column",
                {
                    "primary_key_columns": ["id"],
                    "schema_metadata": {"columns": [{"name": "id"}, {"name": "_PH_CDC_SEQ"}]},
                },
                None,
                status.HTTP_400_BAD_REQUEST,
                ExternalDataSchema.SyncType.FULL_REFRESH,
                None,
                "_ph_cdc_seq",
            ),
            (
                "rejects_a_history_table_for_a_source_column_named_like_a_validity_column",
                {
                    "primary_key_columns": ["id"],
                    "schema_metadata": {"columns": [{"name": "id"}, {"name": "_ph_valid_from"}]},
                },
                None,
                status.HTTP_400_BAD_REQUEST,
                ExternalDataSchema.SyncType.FULL_REFRESH,
                None,
                "_ph_valid_from",
                "both",
            ),
            (
                "accepts_a_validity_column_name_without_a_history_table",
                {
                    "primary_key_columns": ["id"],
                    "schema_metadata": {"columns": [{"name": "id"}, {"name": "valid_from"}]},
                },
                None,
                status.HTTP_200_OK,
                ExternalDataSchema.SyncType.CDC,
                ["id"],
            ),
        ]
    )
    def test_update_schema_to_cdc(
        self,
        _name: str,
        initial_sync_type_config: dict,
        payload_pk: list[str] | None,
        expected_status: int,
        expected_sync_type: str,
        expected_pk_columns: list[str] | None,
        expected_error: str = "primary key",
        cdc_table_mode: str | None = None,
    ):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        schema = ExternalDataSchema.objects.create(
            name="quotes",
            team=self.team,
            source=source,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config=initial_sync_type_config,
        )

        request_body: dict[str, Any] = {"sync_type": "cdc"}
        if payload_pk is not None:
            request_body["primary_key_columns"] = payload_pk
        if cdc_table_mode is not None:
            request_body["cdc_table_mode"] = cdc_table_mode

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data=request_body,
            )

        assert response.status_code == expected_status, response.content
        if expected_status == status.HTTP_400_BAD_REQUEST:
            assert expected_error in str(response.json()).lower()
        schema.refresh_from_db()
        assert schema.sync_type == expected_sync_type
        if expected_pk_columns is not None:
            assert schema.sync_type_config["primary_key_columns"] == expected_pk_columns
            assert schema.sync_type_config["cdc_mode"] == "snapshot"

    @parameterized.expand(
        [
            # CDC uses the PK as the UPDATE/DELETE merge key, so it can't be swapped once data has synced.
            (
                "swapping_an_established_key_is_rejected",
                ExternalDataSchema.SyncType.CDC,
                {"cdc_mode": "streaming", "primary_key_columns": ["id"]},
                400,
                ["id"],
            ),
            # A table synced by full refresh has no key to break, so switching it to CDC sets the first one.
            ("setting_the_first_key_is_allowed", ExternalDataSchema.SyncType.FULL_REFRESH, {}, 200, ["order_key"]),
        ]
    )
    def test_update_synced_schema_to_cdc_primary_key(
        self,
        _name: str,
        initial_sync_type: str,
        initial_sync_type_config: dict,
        expected_status: int,
        expected_pk: list[str],
    ):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        table = DataWarehouseTable.objects.create(team=self.team)
        schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=initial_sync_type,
            sync_type_config=initial_sync_type_config,
            table=table,
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "cdc", "primary_key_columns": ["order_key"]},
            )

        assert response.status_code == expected_status, response.content
        schema.refresh_from_db()
        assert schema.sync_type_config["primary_key_columns"] == expected_pk

    def _xmin_postgres_source(self) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p", "schema": "public"},
        )

    @staticmethod
    def _xmin_discovery_patch(supports_xmin: bool = True):
        from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source import PostgresSource

        fake_schema = SourceSchema(
            name="public.orders",
            supports_incremental=False,
            supports_append=False,
            supports_xmin=supports_xmin,
            incremental_fields=[],
            columns=[("id", "integer", False)],
            detected_primary_keys=["id"],
        )
        return mock.patch.object(PostgresSource, "get_schemas", return_value=[fake_schema])

    def test_update_schema_to_xmin_succeeds_with_primary_key(self):
        source = self._xmin_postgres_source()
        schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=source,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={},
        )

        with self._xmin_discovery_patch():
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "xmin", "primary_key_columns": ["id"]},
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        schema.refresh_from_db()
        assert schema.sync_type == ExternalDataSchema.SyncType.XMIN
        assert schema.sync_type_config["primary_key_columns"] == ["id"]
        # xmin never sets CDC state.
        assert "cdc_mode" not in schema.sync_type_config

    @parameterized.expand(
        [
            ("switch_to_xmin_rejected", ExternalDataSchema.SyncType.FULL_REFRESH, status.HTTP_400_BAD_REQUEST),
            # A table saved as xmin before its first sync has no key yet; the sync resolves one.
            ("enable_keyless_xmin_accepted", ExternalDataSchema.SyncType.XMIN, status.HTTP_200_OK),
        ]
    )
    def test_update_schema_to_xmin_without_primary_key(self, _name: str, current_sync_type: str, expected_status: int):
        source = self._xmin_postgres_source()
        schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=source,
            should_sync=False,
            sync_type=current_sync_type,
            sync_type_config={},
        )

        with (
            self._xmin_discovery_patch(),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "xmin", "should_sync": True},
            )

        assert response.status_code == expected_status, response.content
        schema.refresh_from_db()
        if expected_status == status.HTTP_400_BAD_REQUEST:
            assert "primary key" in str(response.json()).lower()
            assert schema.sync_type == ExternalDataSchema.SyncType.FULL_REFRESH
        else:
            assert schema.sync_type == ExternalDataSchema.SyncType.XMIN
            assert schema.should_sync

    @parameterized.expand(
        [
            ("xmin", "xmin", "postgres"),
            ("cdc", "cdc", "cdc is not supported"),
        ]
    )
    def test_update_schema_replication_sync_type_rejected_for_unsupported_source(
        self, _name: str, sync_type: str, expected_message: str
    ):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.MYSQL,
            job_inputs={"host": "h", "port": 3306, "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=source,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={"primary_key_columns": ["id"]},
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data={"sync_type": sync_type, "primary_key_columns": ["id"]},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert expected_message in str(response.json()).lower()
        schema.refresh_from_db()
        assert schema.sync_type == ExternalDataSchema.SyncType.FULL_REFRESH

    @parameterized.expand(
        [
            # A plain view / partitioned parent reports supports_xmin=False — reject even with a PK.
            ("table_not_capable", None, "xmin replication is not available"),
            ("discovery_failed", ConnectionError("could not connect to server"), "couldn't check whether"),
        ]
    )
    def test_update_schema_to_xmin_rejected_when_table_not_capable(
        self, _name: str, discovery_error: Exception | None, expected_message: str
    ):
        source = self._xmin_postgres_source()
        schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=source,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={"primary_key_columns": ["id"]},
        )

        with self._xmin_discovery_patch(supports_xmin=False) as get_schemas:
            get_schemas.side_effect = discovery_error
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "xmin", "primary_key_columns": ["id"]},
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert expected_message in str(response.json()).lower()
        schema.refresh_from_db()
        assert schema.sync_type == ExternalDataSchema.SyncType.FULL_REFRESH

    def test_update_schema_xmin_accepts_row_filters(self):
        source = self._xmin_postgres_source()
        schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=source,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.XMIN,
            sync_type_config={
                "primary_key_columns": ["id"],
                "schema_metadata": {"columns": [{"name": "id", "data_type": "integer", "is_nullable": False}]},
            },
        )

        with self._xmin_discovery_patch():
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"row_filters": [{"column": "id", "operator": ">", "value": "5"}]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        schema.refresh_from_db()
        assert schema.row_filters == [{"column": "id", "operator": ">", "value": "5"}]

    @parameterized.expand(
        [
            ("one_minute_rejected", "1min", 400),
            ("five_minute_accepted", "5min", 200),
        ]
    )
    def test_update_schema_xmin_floors_at_five_minutes(self, _name, sync_frequency, expected_status):
        # xmin floors at the 5-minute minimum like every other sync type.
        source = self._xmin_postgres_source()
        schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.XMIN,
            sync_type_config={"primary_key_columns": ["id"]},
        )

        with (
            self._xmin_discovery_patch(),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "xmin", "primary_key_columns": ["id"], "sync_frequency": sync_frequency},
            )

        assert response.status_code == expected_status, response.content
        if expected_status == 400:
            assert "not a valid sync frequency" in str(response.json()).lower()

    def test_update_schema_to_xmin_forces_full_resync(self):
        # Switching to xmin from another strategy adds the `_ph_xmin` control column to the physical
        # schema, so the existing Delta table must be rebuilt — force a full resync.
        source = self._xmin_postgres_source()
        table = DataWarehouseTable.objects.create(team=self.team)
        schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={"primary_key_columns": ["id"]},
            table=table,
        )

        with (
            self._xmin_discovery_patch(),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
            ) as mock_trigger,
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "xmin", "primary_key_columns": ["id"]},
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        schema.refresh_from_db()
        assert schema.sync_type == ExternalDataSchema.SyncType.XMIN
        assert schema.sync_type_config.get("reset_pipeline") is True
        mock_trigger.assert_called_once()

    def test_update_schema_from_xmin_forces_full_resync(self):
        # Leaving xmin for another strategy must also rebuild the table — the lingering `_ph_xmin`
        # column would otherwise break the incremental write.
        source = self._xmin_postgres_source()
        table = DataWarehouseTable.objects.create(team=self.team)
        schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.XMIN,
            sync_type_config={"primary_key_columns": ["id"], "xmin_last_value": 123},
            table=table,
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
            ) as mock_trigger,
            mock.patch.object(DataWarehouseTable, "get_max_value_for_column", return_value=1),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "incremental", "incremental_field": "id", "incremental_field_type": "integer"},
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        schema.refresh_from_db()
        assert schema.sync_type == ExternalDataSchema.SyncType.INCREMENTAL
        assert schema.sync_type_config.get("reset_pipeline") is True
        mock_trigger.assert_called_once()

    @parameterized.expand(
        [
            ("incremental_one_minute", ExternalDataSchema.SyncType.INCREMENTAL, "1min", 400),
            ("full_refresh_one_minute", ExternalDataSchema.SyncType.FULL_REFRESH, "1min", 400),
            ("cdc_one_minute", ExternalDataSchema.SyncType.CDC, "1min", 400),
            ("cdc_five_minutes", ExternalDataSchema.SyncType.CDC, "5min", 200),
        ]
    )
    def test_update_schema_sync_frequency_floors_at_five_minutes(
        self, _name, sync_type, sync_frequency, expected_status
    ):
        # The 5-minute floor applies to every sync type, CDC included. The backend must enforce it
        # regardless of caller (UI, API, or MCP).
        is_cdc = sync_type == ExternalDataSchema.SyncType.CDC
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES if is_cdc else ExternalDataSourceType.STRIPE,
            job_inputs={"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=sync_type,
            sync_type_config={"primary_key_columns": ["id"]} if is_cdc else {},
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_cdc_extraction_schedule"
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_frequency": sync_frequency},
            )

        assert response.status_code == expected_status, response.content
        if expected_status == 400:
            assert "not a valid sync frequency" in str(response.json()).lower()
            schema.refresh_from_db()
            # Rejected before the interval is persisted.
            assert schema.sync_frequency_interval != timedelta(minutes=1)

    def test_update_schema_one_minute_clamps_on_switch_away_from_cdc(self):
        # A schema whose stored interval predates the 5-minute floor (a legacy 1-minute CDC row)
        # switched to a non-CDC sync type without re-sending sync_frequency must not dead-end:
        # the inherited cadence is clamped to the floor so the switch goes through.
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.CDC,
            sync_type_config={"primary_key_columns": ["id"]},
            sync_frequency_interval=timedelta(minutes=1),
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_cdc_extraction_schedule"
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "full_refresh"},
            )

        assert response.status_code == 200, response.content
        schema.refresh_from_db()
        assert schema.sync_frequency_interval == timedelta(minutes=5)
        assert schema.sync_type == ExternalDataSchema.SyncType.FULL_REFRESH

    def test_stored_one_minute_interval_still_deserializes(self):
        # Rows written before the 5-minute floor still carry a 1-minute interval until the
        # migration command runs. Reading them must keep working, or every list/retrieve
        # containing such a row 500s.
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.CDC,
            sync_type_config={"primary_key_columns": ["id"]},
            sync_frequency_interval=timedelta(minutes=1),
        )

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}")

        assert response.status_code == 200, response.content
        assert response.json()["sync_frequency"] == "1min"

    def test_update_schema_frequency_on_disabled_schema_does_not_touch_missing_schedule(self):
        # A disabled / never-activated schema has no Temporal schedule. Changing its sync frequency
        # must not try to update a schedule that doesn't exist (which raises "workflow not found");
        # the new frequency is just saved, to apply if/when the schema is enabled.
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=source,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_frequency_interval=timedelta(hours=6),
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
            ) as mock_sync_workflow,
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_frequency": "30day"},
            )

        assert response.status_code == 200, response.content
        # The frequency is saved...
        schema.refresh_from_db()
        assert schema.sync_frequency_interval == timedelta(days=30)
        # ...but no schedule create/update is attempted, because the schema has no schedule to touch.
        mock_sync_workflow.assert_not_called()

    @parameterized.expand(
        [
            ("canonical", "24hour", 200, timedelta(hours=24)),
            ("daily", "daily", 200, timedelta(hours=24)),
            ("hourly", "hourly", 200, timedelta(hours=1)),
            ("weekly", "weekly", 200, timedelta(days=7)),
            ("sixty_minutes", "60min", 200, timedelta(hours=1)),
            ("one_h", "1h", 200, timedelta(hours=1)),
            ("never", "never", 400, timedelta(hours=6)),
            ("unknown", "fortnightly", 400, timedelta(hours=6)),
        ]
    )
    def test_update_schema_sync_frequency_synonyms(self, _name, sync_frequency, expected_status, expected_interval):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=source,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_frequency_interval=timedelta(hours=6),
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data={"sync_frequency": sync_frequency},
        )

        assert response.status_code == expected_status, response.content
        schema.refresh_from_db()
        assert schema.sync_frequency_interval == expected_interval
        if sync_frequency == "never":
            assert "should_sync" in response.json()["detail"]
        elif expected_status == 400:
            assert "5min" in response.json()["detail"]
            assert "30day" in response.json()["detail"]

    def test_update_schema_frequency_on_enabled_schema_without_schedule_creates_it(self):
        # An enabled schema whose Temporal schedule is missing should have it created when the
        # cadence is edited (even when should_sync isn't re-sent), not left silently unscheduled.
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=source,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_frequency_interval=timedelta(hours=6),
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
            ) as mock_sync_workflow,
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_frequency": "30day"},
            )

        assert response.status_code == 200, response.content
        schema.refresh_from_db()
        assert schema.sync_frequency_interval == timedelta(days=30)
        # The missing schedule is created (recovered) with the new cadence, not left absent.
        mock_sync_workflow.assert_called_once()
        assert mock_sync_workflow.call_args.kwargs["create"] is True

    @parameterized.expand(
        [
            ("shorter_frequency_syncs_now", {}, {"sync_frequency": "5min"}, timedelta(minutes=5), True),
            ("longer_frequency_waits", {}, {"sync_frequency": "24hour"}, timedelta(hours=24), False),
            (
                "disabled_table_waits",
                {"should_sync": False},
                {"sync_frequency": "5min"},
                timedelta(minutes=5),
                False,
            ),
            (
                "turning_sync_off_waits",
                {},
                {"sync_frequency": "5min", "should_sync": False},
                timedelta(minutes=5),
                False,
            ),
            (
                "pending_cdc_reset_waits",
                {"sync_type_config": {CDC_RESET_PENDING_KEY: True}},
                {"sync_frequency": "5min"},
                timedelta(minutes=5),
                False,
            ),
            (
                "billing_limit_pause_waits",
                {"status": ExternalDataSchema.Status.PAUSED},
                {"sync_frequency": "5min"},
                timedelta(minutes=5),
                False,
            ),
        ]
    )
    def test_update_schema_frequency_starts_a_sync_only_when_it_gets_shorter(
        self, _name, schema_fields, payload, expected_interval, expect_trigger
    ):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=source,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_frequency_interval=timedelta(hours=1),
            **{"should_sync": True, "status": ExternalDataSchema.Status.COMPLETED, **schema_fields},
        )

        service = "products.data_warehouse.backend.logic.data_load.service"
        with (
            mock.patch(f"{service}.sync_connect"),
            mock.patch(f"{service}.schedule_exists", return_value=True),
            mock.patch(f"{service}.update_schedule") as temporal_update,
            mock.patch(f"{service}.set_schedule_paused"),
            mock.patch(f"{service}.trigger_schedule") as temporal_trigger,
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data=payload,
            )

        assert response.status_code == 200, response.content
        schema.refresh_from_db()
        assert schema.sync_frequency_interval == expected_interval
        assert temporal_update.call_args.kwargs["schedule"].spec.intervals[0].every == expected_interval
        triggered = [call.kwargs["schedule_id"] for call in temporal_trigger.call_args_list]
        assert triggered == ([str(schema.id)] if expect_trigger else [])
        # A run in failure backoff creates no job, so only the job-creation activity sets Running.
        assert schema.status == schema_fields.get("status", ExternalDataSchema.Status.COMPLETED)

    @parameterized.expand(
        [
            (
                "view_follows_the_faster_source",
                {"sync_frequency": "15min"},
                timedelta(minutes=15),
                [timedelta(minutes=15)],
            ),
            ("view_held_by_its_own_target", {"sync_frequency": "15min"}, timedelta(hours=24), []),
            ("paused_source_frees_the_view", {"should_sync": False}, timedelta(minutes=15), [timedelta(minutes=15)]),
        ]
    )
    def test_update_schema_sync_settings_reschedule_only_views_whose_cadence_moves(
        self, _name, payload, view_target, expected_tier_intervals
    ):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        table = DataWarehouseTable.objects.create(name="postgres_orders", team=self.team)
        schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=source,
            table=table,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_frequency_interval=timedelta(hours=24),
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
        )
        dag = DAG.get_or_create_default(self.team)
        source_node = Node.objects.create(
            team=self.team,
            dag=dag,
            name="orders",
            type=NodeType.TABLE,
            properties={"origin": "warehouse", "warehouse_table_id": str(table.id)},
        )
        view = DataWarehouseSavedQuery.objects.create(
            name="orders_view", team=self.team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
        )
        view_node = Node.objects.create(team=self.team, dag=dag, saved_query=view, type=NodeType.MAT_VIEW)
        Edge.objects.create(team=self.team, dag=dag, source=source_node, target=view_node)
        set_declared_target(view_node, view_target)

        async def no_existing_schedules(*_args, **_kwargs):
            async def empty():
                return
                yield

            return empty()

        data_modeling_temporal = mock.Mock(list_schedules=no_existing_schedules)
        service = "products.data_warehouse.backend.logic.data_load.service"
        reconcile = "products.data_modeling.backend.logic.schedule_reconcile"
        with (
            mock.patch(f"{service}.sync_connect"),
            mock.patch(f"{service}.schedule_exists", return_value=True),
            mock.patch(f"{service}.update_schedule"),
            mock.patch(f"{service}.set_schedule_paused"),
            mock.patch(f"{service}.trigger_schedule"),
            mock.patch(f"{reconcile}.async_connect", new=mock.AsyncMock(return_value=data_modeling_temporal)),
            mock.patch(f"{reconcile}.a_create_schedule", new=mock.AsyncMock()) as create_tier_schedule,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data=payload,
            )

        assert response.status_code == 200, response.content
        created_tier_ids = [call.kwargs["id"] for call in create_tier_schedule.call_args_list]
        assert created_tier_ids == [f"{dag.id}:{int(interval.total_seconds())}" for interval in expected_tier_intervals]

    @parameterized.expand(
        [
            ("temporal_rejects_the_trigger", RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b"")),
            ("temporal_connection_fails", RuntimeError("Failed client connect")),
        ]
    )
    def test_update_schema_frequency_keeps_the_new_cadence_when_the_sync_cannot_start(self, _name, error):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=source,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_frequency_interval=timedelta(hours=1),
        )

        service = "products.data_warehouse.backend.logic.data_load.service"
        with (
            mock.patch(f"{service}.sync_connect"),
            mock.patch(f"{service}.schedule_exists", return_value=True),
            mock.patch(f"{service}.update_schedule") as temporal_update,
            mock.patch(f"{service}.set_schedule_paused"),
            mock.patch(f"{service}.trigger_schedule", side_effect=error),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_frequency": "5min"},
            )

        assert response.status_code == 200, response.content
        schema.refresh_from_db()
        assert schema.sync_frequency_interval == timedelta(minutes=5)
        assert temporal_update.call_args.kwargs["schedule"].spec.intervals[0].every == timedelta(minutes=5)

    @parameterized.expand(
        [
            (
                "enabling_starts_the_clock",
                ExternalDataSchema.SyncType.INCREMENTAL,
                None,
                {"full_refresh_interval_days": 7},
                200,
                (7, datetime(2026, 10, 1, 12, tzinfo=UTC)),
            ),
            (
                "changing_the_interval_restarts_the_clock",
                ExternalDataSchema.SyncType.INCREMENTAL,
                7,
                {"full_refresh_interval_days": 3},
                200,
                (3, datetime(2026, 9, 27, 12, tzinfo=UTC)),
            ),
            (
                "resaving_the_same_interval_keeps_the_clock",
                ExternalDataSchema.SyncType.INCREMENTAL,
                7,
                {"full_refresh_interval_days": 7, "sync_time_of_day": "05:00:00"},
                200,
                (7, datetime(2026, 9, 26, tzinfo=UTC)),
            ),
            (
                "clearing_the_interval_clears_the_clock",
                ExternalDataSchema.SyncType.INCREMENTAL,
                7,
                {"full_refresh_interval_days": None},
                200,
                (None, None),
            ),
            (
                "switching_to_full_refresh_turns_it_off",
                ExternalDataSchema.SyncType.INCREMENTAL,
                7,
                {"sync_type": "full_refresh"},
                200,
                (None, None),
            ),
            (
                "switching_to_full_refresh_with_the_saved_interval_resent_turns_it_off",
                ExternalDataSchema.SyncType.INCREMENTAL,
                7,
                {"sync_type": "full_refresh", "full_refresh_interval_days": 7},
                200,
                (None, None),
            ),
            (
                "a_full_refresh_table_rejects_it",
                ExternalDataSchema.SyncType.FULL_REFRESH,
                None,
                {"full_refresh_interval_days": 7},
                400,
                (None, None),
            ),
            (
                "an_interval_shorter_than_the_sync_frequency_is_rejected",
                ExternalDataSchema.SyncType.INCREMENTAL,
                None,
                {"full_refresh_interval_days": 3, "sync_frequency": "7day"},
                400,
                (None, None),
            ),
            (
                "a_sync_frequency_longer_than_the_interval_is_rejected",
                ExternalDataSchema.SyncType.INCREMENTAL,
                3,
                {"sync_frequency": "7day"},
                400,
                (3, datetime(2026, 9, 26, tzinfo=UTC)),
            ),
            (
                "setting_a_time_moves_the_next_refresh_to_it",
                ExternalDataSchema.SyncType.INCREMENTAL,
                7,
                {"full_refresh_interval_days": 7, "full_refresh_time_of_day": "03:00:00"},
                200,
                (7, datetime(2026, 10, 1, 3, tzinfo=UTC)),
                None,
                time(3, 0),
            ),
            (
                "resaving_the_same_time_keeps_the_clock",
                ExternalDataSchema.SyncType.INCREMENTAL,
                7,
                {"full_refresh_interval_days": 7, "full_refresh_time_of_day": "03:00:00"},
                200,
                (7, datetime(2026, 9, 26, tzinfo=UTC)),
                time(3, 0),
                time(3, 0),
            ),
            (
                "a_time_without_an_interval_is_not_stored",
                ExternalDataSchema.SyncType.INCREMENTAL,
                None,
                {"full_refresh_time_of_day": "03:00:00"},
                200,
                (None, None),
            ),
            (
                "clearing_the_interval_clears_the_time",
                ExternalDataSchema.SyncType.INCREMENTAL,
                7,
                {"full_refresh_interval_days": None, "full_refresh_time_of_day": "03:00:00"},
                200,
                (None, None),
                time(3, 0),
                None,
            ),
        ]
    )
    def test_full_refresh_interval_schedules_the_next_full_refresh(
        self,
        _name: str,
        sync_type: str,
        initial_days: int | None,
        payload: dict[str, Any],
        expected_status: int,
        expected: tuple[int | None, datetime | None],
        initial_time: time | None = None,
        expected_time: time | None = None,
    ) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=source,
            should_sync=False,
            sync_type=sync_type,
            sync_type_config={"incremental_field": "updated_at", "incremental_field_type": "timestamp"},
            full_refresh_interval_days=initial_days,
            full_refresh_time_of_day=initial_time,
            next_full_refresh_at=datetime(2026, 9, 26, tzinfo=UTC) if initial_days else None,
        )

        with (
            time_machine.travel(datetime(2026, 9, 24, 12, tzinfo=UTC), tick=False),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}", data=payload, format="json"
            )

        assert response.status_code == expected_status, response.content
        schema.refresh_from_db()
        assert (schema.full_refresh_interval_days, schema.next_full_refresh_at) == expected
        assert schema.full_refresh_time_of_day == expected_time

    @parameterized.expand(
        [
            ("toggle_only", {"should_sync": True}),
            # The settings page resends the sync type on every save.
            ("with_sync_type", {"sync_type": "cdc", "should_sync": True}),
        ]
    )
    def test_update_schema_enable_should_sync_rejects_cdc_without_primary_key(self, _name: str, data: dict[str, Any]):
        # Schemas already in CDC mode with an empty primary_key_columns (created before the
        # API gate landed) must not be re-enabled until a PK is added on the source side.
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        schema = ExternalDataSchema.objects.create(
            name="tracking_link",
            team=self.team,
            source=source,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.CDC,
            sync_type_config={"cdc_mode": "snapshot", "primary_key_columns": []},
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data=data,
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "primary key" in str(response.json()).lower()
        schema.refresh_from_db()
        assert schema.should_sync is False

    @parameterized.expand(
        [ExternalDataSchema.SyncType.APPEND, ExternalDataSchema.SyncType.INCREMENTAL],
    )
    def test_update_schema_to_webhook_does_not_reset_pipeline(self, from_sync_type):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        table = DataWarehouseTable.objects.create(team=self.team)
        schema = ExternalDataSchema.objects.create(
            name="Charge",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=from_sync_type,
            sync_type_config={
                "incremental_field": "created",
                "incremental_field_type": "integer",
                "incremental_field_last_value": 1000,
                "incremental_field_earliest_value": 500,
            },
            table=table,
        )

        mock_hog_fn_result = WebhookHogFunctionCreateResult(
            hog_function_id=str(uuid.uuid4()),
            webhook_url="https://test.com/webhook",
            hog_function_created=False,
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
            ) as mock_trigger_external_data_workflow,
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=True,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.get_or_create_webhook_hog_function",
                return_value=mock_hog_fn_result,
            ),
        ):
            # The frontend sends null incremental fields alongside the switch — they must not
            # wipe the cursor config, or the webhook initial sync degrades to an unbounded
            # full-history scan with no durable watermark progress.
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "webhook", "incremental_field": None, "incremental_field_type": None},
            )

            assert response.status_code == 200
            mock_trigger_external_data_workflow.assert_not_called()

            schema.refresh_from_db()

            assert schema.sync_type == ExternalDataSchema.SyncType.WEBHOOK
            assert schema.sync_type_config.get("reset_pipeline") is None
            assert schema.sync_type_config.get("incremental_field") == "created"
            assert schema.sync_type_config.get("incremental_field_type") == "integer"
            assert schema.sync_type_config.get("incremental_field_last_value") == 1000
            assert schema.sync_type_config.get("incremental_field_earliest_value") == 500

    def test_update_schema_change_sync_type_incremental_field(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        table = DataWarehouseTable.objects.create(team=self.team)
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            sync_type_config={"incremental_field": "some_other_field", "incremental_field_type": "integer"},
            table=table,
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
            ) as mock_trigger_external_data_workflow,
            mock.patch.object(DataWarehouseTable, "get_max_value_for_column", return_value=1),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "incremental", "incremental_field": "field", "incremental_field_type": "integer"},
            )

            assert response.status_code == 200
            mock_trigger_external_data_workflow.assert_not_called()

            schema.refresh_from_db()

            assert schema.sync_type_config.get("reset_pipeline") is None
            assert schema.sync_type_config.get("incremental_field") == "field"
            assert schema.sync_type_config.get("incremental_field_type") == "integer"
            assert schema.sync_type_config.get("incremental_field_last_value") == 1

    def test_update_schema_with_primary_key_columns(self):
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "123"}
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            sync_type_config={"incremental_field": "created", "incremental_field_type": "integer"},
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data={
                "sync_type": "incremental",
                "incremental_field": "created",
                "incremental_field_type": "integer",
                "primary_key_columns": ["_id", "source_id"],
            },
        )

        assert response.status_code == 200

        schema.refresh_from_db()

        assert schema.sync_type_config.get("primary_key_columns") == ["_id", "source_id"]
        assert schema.primary_key_columns == ["_id", "source_id"]

    @parameterized.expand(
        [
            ("swapping_an_established_key_is_rejected", ["id"], 400, ["id"]),
            ("setting_the_first_key_is_allowed", None, 200, ["_id"]),
        ]
    )
    def test_update_schema_primary_key_change_with_existing_data(
        self, _name: str, stored_pk: list[str] | None, expected_status: int, expected_pk: list[str]
    ):
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "123"}
        )
        table = DataWarehouseTable.objects.create(team=self.team)
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            sync_type_config={
                "incremental_field": "created",
                "incremental_field_type": "integer",
                "incremental_field_last_value": 1,
                **({"primary_key_columns": stored_pk} if stored_pk else {}),
            },
            table=table,
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data={
                "sync_type": "incremental",
                "incremental_field": "created",
                "incremental_field_type": "integer",
                "primary_key_columns": ["_id"],
            },
        )

        assert response.status_code == expected_status

        schema.refresh_from_db()
        assert schema.sync_type_config.get("primary_key_columns") == expected_pk

    def test_skill_incremental_primary_key_change_steps_are_accepted(self):
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "123"}
        )
        table = DataWarehouseTable.objects.create(team=self.team, external_data_source=source)
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            sync_type_config={
                "incremental_field": "created",
                "incremental_field_type": "integer",
                "incremental_field_last_value": 1,
                "primary_key_columns": ["id"],
            },
            table=table,
        )
        url = f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}"
        steps = skill_steps("Changing primary keys on an incremental table")
        new_key: list[str] | None = None

        views = "products.warehouse_sources.backend.presentation.views.external_data_schema"
        with (
            mock.patch(f"{views}.external_data_workflow_exists", return_value=True),
            mock.patch(f"{views}.pause_external_data_schedule"),
            mock.patch(f"{views}.unpause_external_data_schedule"),
            mock.patch(f"{views}._trigger_schema_sync"),
            mock.patch("products.data_warehouse.backend.facade.api.get_s3_client"),
        ):
            for tool, text in steps:
                if tool == "external-data-schemas-delete-data":
                    response = self.client.delete(f"{url}/delete_data")
                elif tool == "external-data-schemas-partial-update":
                    payload_match = re.search(r"`(\{.*?\})`", text, flags=re.DOTALL)
                    assert payload_match, f"partial-update step has no JSON payload: {text!r}"
                    payload = json.loads(payload_match.group(1))
                    new_key = payload["primary_key_columns"]
                    response = self.client.patch(url, data=payload, content_type="application/json")
                elif tool == "external-data-schemas-reload":
                    response = self.client.post(f"{url}/reload/")
                else:
                    raise AssertionError(f"unexpected step {tool}")
                assert response.status_code == 200, (tool, response.content)

        assert [tool for tool, _ in steps][-1] == "external-data-schemas-reload"
        schema.refresh_from_db()
        assert new_key is not None and new_key != ["id"]
        assert schema.primary_key_columns == new_key
        assert schema.should_sync is True

    def test_update_schema_primary_key_columns_not_reset_on_full_refresh(self):
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "123"}
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            sync_type_config={
                "incremental_field": "created",
                "incremental_field_type": "integer",
                "primary_key_columns": ["_id"],
            },
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data={"sync_type": "full_refresh"},
        )

        assert response.status_code == 200

        schema.refresh_from_db()

        assert schema.sync_type_config.get("primary_key_columns") == ["_id"]

    def test_incremental_field_change_lets_a_failing_schema_run(self):
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "123"}
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.FAILED,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            sync_type_config={
                "incremental_field": "created",
                "incremental_field_type": "integer",
                "failure_streak": {"runs": 8},
            },
            table=DataWarehouseTable.objects.create(team=self.team),
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
            ) as mock_trigger,
            mock.patch.object(DataWarehouseTable, "get_max_value_for_column", return_value=None),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"incremental_field": "available_on", "incremental_field_type": "integer"},
            )

        assert response.status_code == 200, response.content
        mock_trigger.assert_called_once()
        schema.refresh_from_db()
        assert schema.manual_run_requested is True

    def test_switch_synced_incremental_schema_to_append_with_existing_pk(self):
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "123"}
        )
        table = DataWarehouseTable.objects.create(team=self.team)
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            sync_type_config={
                "incremental_field": "created",
                "incremental_field_type": "integer",
                "primary_key_columns": ["id"],
            },
            table=table,
        )

        with mock.patch.object(DataWarehouseTable, "get_max_value_for_column", return_value=1):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={
                    "sync_type": "append",
                    "incremental_field": "created",
                    "incremental_field_type": "integer",
                    "primary_key_columns": None,
                },
            )

            assert response.status_code == 200

            schema.refresh_from_db()
            assert schema.sync_type == ExternalDataSchema.SyncType.APPEND
            assert schema.sync_type_config.get("primary_key_columns") is None

    def test_primary_key_columns_returned_in_serializer(self):
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "123"}
        )
        ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            sync_type_config={
                "incremental_field": "created",
                "incremental_field_type": "integer",
                "primary_key_columns": ["_id"],
            },
        )

        response = self.client.get(
            f"/api/environments/{self.team.pk}/external_data_schemas/",
        )

        assert response.status_code == 200
        assert response.json()["results"][0]["primary_key_columns"] == ["_id"]

    def test_update_schema_to_webhook_triggers_webhook_creation(self):
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "test_key"}
        )
        schema = ExternalDataSchema.objects.create(
            name="Charge",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        mock_hog_fn_result = WebhookHogFunctionCreateResult(
            hog_function_id=str(uuid.uuid4()),
            webhook_url="https://test.com/webhook",
            hog_function_created=True,
        )
        mock_webhook_schemas = [
            SourceSchema(name="Charge", supports_incremental=True, supports_append=True, supports_webhooks=True),
        ]

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.get_or_create_webhook_hog_function",
                return_value=mock_hog_fn_result,
            ) as mock_get_or_create,
            mock.patch.object(
                StripeSource, "create_webhook", return_value=WebhookCreationResult(success=True)
            ) as mock_create_webhook,
            mock.patch.object(StripeSource, "get_schemas", return_value=mock_webhook_schemas),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "webhook", "incremental_field": "created", "incremental_field_type": "integer"},
            )

        assert response.status_code == 200
        mock_get_or_create.assert_called_once()
        mock_create_webhook.assert_called_once()

    def test_update_schema_to_webhook_existing_function_reconciles_events(self):
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "test_key"}
        )
        schema = ExternalDataSchema.objects.create(
            name="Charge",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        # hog_function_created=False → existing webhook, so the reconcile path (not create) runs.
        mock_hog_fn_result = WebhookHogFunctionCreateResult(
            hog_function_id=str(uuid.uuid4()),
            webhook_url="https://test.com/webhook",
            hog_function_created=False,
        )
        mock_webhook_schemas = [
            SourceSchema(name="Charge", supports_incremental=True, supports_append=True, supports_webhooks=True),
        ]

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.get_or_create_webhook_hog_function",
                return_value=mock_hog_fn_result,
            ),
            mock.patch.object(
                StripeSource, "create_webhook", return_value=WebhookCreationResult(success=True)
            ) as mock_create_webhook,
            mock.patch.object(
                StripeSource, "sync_webhook_events", return_value=WebhookSyncResult(success=True)
            ) as mock_sync_events,
            mock.patch.object(StripeSource, "get_schemas", return_value=mock_webhook_schemas),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "webhook", "incremental_field": "created", "incremental_field_type": "integer"},
            )

        assert response.status_code == 200
        # Existing webhook: reconcile events, never re-create.
        mock_sync_events.assert_called_once()
        mock_create_webhook.assert_not_called()

    @parameterized.expand([("single", True, False), ("bulk", True, True), ("no_webhook", False, False)])
    def test_enabling_a_webhook_table_routes_it_on_the_existing_webhook(
        self, _name: str, has_webhook: bool, bulk: bool
    ) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "test_key"}
        )
        schemas = [
            ExternalDataSchema.objects.create(
                name=name,
                team=self.team,
                source=source,
                should_sync=False,
                status=ExternalDataSchema.Status.COMPLETED,
                sync_type=ExternalDataSchema.SyncType.WEBHOOK,
            )
            for name in (("Charge", "Invoice") if bulk else ("Charge",))
        ]
        # Already syncs by webhook; some providers replace their subscription with the names they get.
        ExternalDataSchema.objects.create(
            name="Subscription",
            team=self.team,
            source=source,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.WEBHOOK,
        )
        function = None
        if has_webhook:
            function = HogFunction.objects.create(
                team=self.team,
                type="warehouse_source_webhook",
                hog="return event",
                enabled=True,
                inputs_schema=[
                    {"key": "source_id", "type": "string"},
                    {"key": "schema_mapping", "type": "json"},
                    {"key": "http_auth_user", "type": "string"},
                ],
                inputs={
                    "source_id": {"value": str(source.pk)},
                    "schema_mapping": {"value": {}},
                    "http_auth_user": {"value": "posthog"},
                },
            )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch.object(
                StripeSource, "sync_webhook_events", return_value=WebhookSyncResult(success=True)
            ) as sync_events,
        ):
            if bulk:
                response = self.client.patch(
                    f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
                    data={"schemas": [{"id": str(schema.id), "should_sync": True} for schema in schemas]},
                    format="json",
                )
            else:
                response = self.client.patch(
                    f"/api/environments/{self.team.pk}/external_data_schemas/{schemas[0].id}",
                    data={"should_sync": True},
                )

        assert response.status_code == 200, response.content
        if function is None:
            # Without a webhook the table reports `not_registered`; enabling it must not register one.
            assert not HogFunction.objects.filter(team=self.team, type="warehouse_source_webhook").exists()
            sync_events.assert_not_called()
            return
        function.refresh_from_db()
        inputs = function.inputs or {}
        assert inputs["schema_mapping"]["value"] == {
            StripeSource().webhook_mapping_key(schema.name): str(schema.id) for schema in schemas
        }
        # The webhook's other inputs stay as set, or its template drops every delivery.
        assert inputs["http_auth_user"] == {"value": "posthog"}
        # One provider reconciliation per source, with every enabled webhook table of the source.
        assert sync_events.call_count == 1
        assert sync_events.call_args.args[3] == sorted([*(schema.name for schema in schemas), "Subscription"])

    def test_update_schema_to_webhook_existing_function_reconcile_failure_does_not_block(self):
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "test_key"}
        )
        schema = ExternalDataSchema.objects.create(
            name="Charge",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        mock_hog_fn_result = WebhookHogFunctionCreateResult(
            hog_function_id=str(uuid.uuid4()),
            webhook_url="https://test.com/webhook",
            hog_function_created=False,
        )
        mock_webhook_schemas = [
            SourceSchema(name="Charge", supports_incremental=True, supports_append=True, supports_webhooks=True),
        ]

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.get_or_create_webhook_hog_function",
                return_value=mock_hog_fn_result,
            ),
            mock.patch.object(
                StripeSource,
                "sync_webhook_events",
                return_value=WebhookSyncResult(success=False, error="add Write permission"),
            ),
            mock.patch.object(StripeSource, "get_schemas", return_value=mock_webhook_schemas),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "webhook", "incremental_field": "created", "incremental_field_type": "integer"},
            )

        # Reconcile failure must not hard-fail the schema enable.
        assert response.status_code == 200
        schema.refresh_from_db()
        assert schema.sync_type == ExternalDataSchema.SyncType.WEBHOOK

    def test_update_schema_to_webhook_reconcile_raising_does_not_block(self):
        # The dangerous case: sync_webhook_events RAISES (bad creds, OAuth expired, network)
        # before any internal handling. This must never roll back the schema enable.
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "test_key"}
        )
        schema = ExternalDataSchema.objects.create(
            name="Charge",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        mock_hog_fn_result = WebhookHogFunctionCreateResult(
            hog_function_id=str(uuid.uuid4()),
            webhook_url="https://test.com/webhook",
            hog_function_created=False,
        )
        mock_webhook_schemas = [
            SourceSchema(name="Charge", supports_incremental=True, supports_append=True, supports_webhooks=True),
        ]

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.get_or_create_webhook_hog_function",
                return_value=mock_hog_fn_result,
            ),
            mock.patch.object(StripeSource, "sync_webhook_events", side_effect=ValueError("Missing Stripe API key")),
            mock.patch.object(StripeSource, "get_schemas", return_value=mock_webhook_schemas),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "webhook", "incremental_field": "created", "incremental_field_type": "integer"},
            )

        assert response.status_code == 200
        schema.refresh_from_db()
        assert schema.sync_type == ExternalDataSchema.SyncType.WEBHOOK

    def test_update_schema_to_incremental_does_not_trigger_webhook(self):
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "test_key"}
        )
        schema = ExternalDataSchema.objects.create(
            name="Charge",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.get_or_create_webhook_hog_function"
            ) as mock_get_or_create,
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "incremental", "incremental_field": "created", "incremental_field_type": "integer"},
            )

        assert response.status_code == 200
        mock_get_or_create.assert_not_called()

    def test_update_schema_to_full_refresh_does_not_trigger_webhook(self):
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "test_key"}
        )
        schema = ExternalDataSchema.objects.create(
            name="Charge",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.get_or_create_webhook_hog_function"
            ) as mock_get_or_create,
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "full_refresh"},
            )

        assert response.status_code == 200
        mock_get_or_create.assert_not_called()

    def test_update_schema_to_webhook_non_webhook_source_rejected(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={
                "host": "localhost",
                "port": 5432,
                "database": "test",
                "user": "user",
                "password": "pass",
                "schema": "public",
                "ssh_tunnel_enabled": False,
            },
        )
        schema = ExternalDataSchema.objects.create(
            name="some_table",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.get_or_create_webhook_hog_function"
            ) as mock_get_or_create,
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "webhook", "incremental_field": "id", "incremental_field_type": "integer"},
            )

        assert response.status_code == 400
        mock_get_or_create.assert_not_called()
        schema.refresh_from_db()
        assert schema.sync_type == ExternalDataSchema.SyncType.FULL_REFRESH

    @parameterized.expand(
        [
            (
                "no_webhook_support",
                "BalanceTransaction",
                ExternalDataSchema.SyncType.FULL_REFRESH,
                400,
                ExternalDataSchema.SyncType.FULL_REFRESH,
            ),
            (
                "no_webhook_support_already_webhook",
                "BalanceTransaction",
                ExternalDataSchema.SyncType.WEBHOOK,
                200,
                ExternalDataSchema.SyncType.WEBHOOK,
            ),
            (
                "webhook_support",
                "Charge",
                ExternalDataSchema.SyncType.FULL_REFRESH,
                200,
                ExternalDataSchema.SyncType.WEBHOOK,
            ),
        ]
    )
    def test_update_schema_to_webhook_requires_webhook_support(
        self, _name, schema_name, from_sync_type, expected_status, expected_sync_type
    ):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        schema = ExternalDataSchema.objects.create(
            name=schema_name,
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=from_sync_type,
        )

        mock_hog_fn_result = WebhookHogFunctionCreateResult(
            hog_function_id=str(uuid.uuid4()),
            webhook_url="https://test.com/webhook",
            hog_function_created=False,
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.get_or_create_webhook_hog_function",
                return_value=mock_hog_fn_result,
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "webhook", "incremental_field": "created", "incremental_field_type": "integer"},
            )

        assert response.status_code == expected_status, response.json()
        schema.refresh_from_db()
        assert schema.sync_type == expected_sync_type

    def test_update_schema_to_webhook_reports_failed_lookup(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="Charge",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        with mock.patch.object(StripeSource, "get_schemas", side_effect=TimeoutError("Read timed out")):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "webhook", "incremental_field": "created", "incremental_field_type": "integer"},
            )

        assert response.status_code == 400
        assert "Couldn't check whether Charge supports webhook sync" in str(response.json())
        schema.refresh_from_db()
        assert schema.sync_type == ExternalDataSchema.SyncType.FULL_REFRESH


class TestUpdateExternalDataSchema:
    @pytest.fixture
    def organization(self):
        organization = create_organization("Test Org")

        yield organization

        organization.delete()

    @pytest.fixture
    def team(self, organization):
        team = create_team(organization)

        yield team

        # Creating a source syncs managed Revenue Analytics views into a DAG, leaving Node rows whose
        # saved_query FK is PROTECT. Team cascades to DataWarehouseSavedQuery, so the nodes/edges must
        # go first — same ordering production relies on in delete_bulky_postgres_data.
        Edge.objects.filter(team=team).delete()
        Node.objects.filter(team=team).delete()
        team.delete()

    @pytest.fixture
    def user(self, team):
        user = create_user("test@user.com", "Test User", team.organization)

        yield user

        user.delete()

    def test_update_schema_change_should_sync_on_without_existing_schedule(
        self, team, user, client: HttpClient, temporal
    ):
        client.force_login(user)
        source_id = create_external_data_source_ok(client, team.pk)
        schema = ExternalDataSchema.objects.filter(source_id=source_id, should_sync=False).first()
        assert schema is not None

        # This is expected to raise an RPCError if the schedule doesn't exist yet
        with pytest.raises(RPCError):
            schedule_desc = describe_schedule(temporal, str(schema.id))

        response = client.patch(
            f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
            data={
                "id": str(schema.id),
                "name": schema.name,
                "should_sync": True,
                "incremental": False,
                "status": "Completed",
                "sync_type": "full_refresh",
                "incremental_field": None,
                "incremental_field_type": None,
                "sync_frequency": "6hour",
                "sync_time_of_day": "00:00:00",
            },
            content_type="application/json",
        )

        assert response.status_code == 200

        schema.refresh_from_db()
        assert schema.should_sync is True

        schedule_desc = describe_schedule(temporal, str(schema.id))
        assert schedule_desc.schedule.state.paused is False

    def test_update_schema_change_should_sync_off(self, team, user, client: HttpClient, temporal):
        """Test that we can pause a schedule by setting should_sync to false.

        We try to simulate the behaviour in production as close as possible since the previous tests using mocks were
        not catching issues with us not updating the schedule in Temporal correctly.
        """
        client.force_login(user)
        source_id = create_external_data_source_ok(client, team.pk)
        schema = ExternalDataSchema.objects.filter(source_id=source_id, should_sync=True).first()
        assert schema is not None

        schedule_desc = describe_schedule(temporal, str(schema.id))
        assert schedule_desc.schedule.state.paused is False

        response = client.patch(
            f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
            # here we try to mimic the payload from the frontend, which actually sends all fields, not just should_sync
            data={
                "id": str(schema.id),
                "name": schema.name,
                "should_sync": False,
                "incremental": False,
                "status": "Completed",
                "sync_type": "full_refresh",
                "incremental_field": None,
                "incremental_field_type": None,
                "sync_frequency": "6hour",
                "sync_time_of_day": "00:00:00",
            },
            content_type="application/json",
        )
        assert response.status_code == 200

        schema.refresh_from_db()
        assert schema.should_sync is False

        schedule_desc = describe_schedule(temporal, str(schema.id))
        assert schedule_desc.schedule.state.paused is True

    def test_update_schema_change_should_sync_on_with_existing_schedule(self, team, user, client: HttpClient, temporal):
        client.force_login(user)
        source_id = create_external_data_source_ok(client, team.pk)
        schema = ExternalDataSchema.objects.filter(source_id=source_id, should_sync=True).first()
        assert schema is not None

        # ensure schedule exists first
        schedule_desc = describe_schedule(temporal, str(schema.id))
        assert schedule_desc.schedule.state.paused is False

        # pause the schedule
        response = client.patch(
            f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
            data={
                "id": str(schema.id),
                "name": schema.name,
                "should_sync": False,
                "incremental": False,
                "status": "Completed",
                "sync_type": "full_refresh",
                "incremental_field": None,
                "incremental_field_type": None,
                "sync_frequency": "6hour",
                "sync_time_of_day": "00:00:00",
            },
            content_type="application/json",
        )
        assert response.status_code == 200

        schema.refresh_from_db()
        assert schema.should_sync is False

        schedule_desc = describe_schedule(temporal, str(schema.id))
        assert schedule_desc.schedule.state.paused is True

        # now turn it back on
        response = client.patch(
            f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
            data={
                "id": str(schema.id),
                "name": schema.name,
                "should_sync": True,
                "incremental": False,
                "status": "Completed",
                "sync_type": "full_refresh",
                "incremental_field": None,
                "incremental_field_type": None,
                "sync_frequency": "6hour",
                "sync_time_of_day": "00:00:00",
            },
            content_type="application/json",
        )

        assert response.status_code == 200

        schema.refresh_from_db()
        # needed to appease mypy ;-(
        new_schema = schema
        assert new_schema.should_sync is True

        schedule_desc = describe_schedule(temporal, str(schema.id))
        assert schedule_desc.schedule.state.paused is False

    def test_update_schema_change_should_sync_on_without_sync_type(self, team, user, client: HttpClient, temporal):
        """Test that we can turn on a schema that doesn't have a sync type set.

        Not sure in which cases this can happen.
        """
        client.force_login(user)
        source_id = create_external_data_source_ok(client, team.pk)
        schema = ExternalDataSchema.objects.filter(source_id=source_id, should_sync=False).first()
        assert schema is not None
        schema.sync_type = None
        schema.save()

        response = client.patch(
            f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
            data={
                "id": str(schema.id),
                "name": schema.name,
                "should_sync": True,
                "incremental": False,
                "status": "Completed",
                "sync_type": None,
                "incremental_field": None,
                "incremental_field_type": None,
                "sync_frequency": "6hour",
                "sync_time_of_day": "00:00:00",
            },
            content_type="application/json",
        )

        assert response.status_code == 400

    def test_update_schema_exposes_direct_postgres_table_without_sync_type(
        self, team, user, client: HttpClient, temporal
    ):
        client.force_login(user)
        source = ExternalDataSource.objects.create(
            team=team,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            status=ExternalDataSource.Status.RUNNING,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={},
        )
        schema = ExternalDataSchema.objects.create(
            team=team,
            source=source,
            name="accounts",
            should_sync=False,
            sync_type=None,
            sync_type_config={
                "schema_metadata": {
                    "columns": [{"name": "id", "data_type": "integer", "is_nullable": False}],
                    "foreign_keys": [],
                }
            },
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists"
            ) as mock_external_data_workflow_exists,
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
            ) as mock_sync_external_data_job_workflow,
        ):
            response = client.patch(
                f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
                data={
                    "id": str(schema.id),
                    "name": schema.name,
                    "should_sync": True,
                    "incremental": False,
                    "status": "Completed",
                    "sync_type": None,
                    "incremental_field": None,
                    "incremental_field_type": None,
                    "sync_frequency": "6hour",
                    "sync_time_of_day": "00:00:00",
                },
                content_type="application/json",
            )

            assert response.status_code == 200
            schema.refresh_from_db()
            assert schema.should_sync is True
            assert schema.table is not None
            assert schema.table.deleted is False
            assert schema.table.url_pattern == DIRECT_POSTGRES_URL_PATTERN
            mock_external_data_workflow_exists.assert_not_called()
            mock_sync_external_data_job_workflow.assert_not_called()

    def test_update_schema_hides_direct_postgres_table_when_disabled(self, team, user, client: HttpClient, temporal):
        client.force_login(user)
        source = ExternalDataSource.objects.create(
            team=team,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            status=ExternalDataSource.Status.RUNNING,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={},
        )
        table = DataWarehouseTable.objects.create(
            name="accounts",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=team,
            url_pattern=DIRECT_POSTGRES_URL_PATTERN,
            external_data_source=source,
            columns={"id": {"clickhouse": "Int32", "hogql": "integer", "valid": True}},
        )
        schema = ExternalDataSchema.objects.create(
            team=team,
            source=source,
            name="accounts",
            should_sync=True,
            sync_type=None,
            table=table,
            sync_type_config={
                "schema_metadata": {
                    "columns": [{"name": "id", "data_type": "integer", "is_nullable": False}],
                    "foreign_keys": [],
                }
            },
        )

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.Database.create_for"
        ):
            response = client.patch(
                f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
                data={
                    "id": str(schema.id),
                    "name": schema.name,
                    "should_sync": False,
                    "incremental": False,
                    "status": "Completed",
                    "sync_type": None,
                    "incremental_field": None,
                    "incremental_field_type": None,
                    "sync_frequency": "6hour",
                    "sync_time_of_day": "00:00:00",
                },
                content_type="application/json",
            )

        assert response.status_code == 200
        schema.refresh_from_db()
        assert schema.should_sync is False
        assert DataWarehouseTable.raw_objects.get(pk=table.pk).deleted is True

    def test_update_schema_exposes_direct_snowflake_table_without_sync_type(
        self, team, user, client: HttpClient, temporal
    ):
        # Exercises the Snowflake reproject branch: a non-Postgres direct source must rebuild via the
        # Snowflake helper (DIRECT_SNOWFLAKE_URL_PATTERN), not silently fall through to the MySQL one.
        client.force_login(user)
        source = ExternalDataSource.objects.create(
            team=team,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            status=ExternalDataSource.Status.RUNNING,
            source_type=ExternalDataSourceType.SNOWFLAKE,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"database": "ANALYTICS"},
        )
        schema = ExternalDataSchema.objects.create(
            team=team,
            source=source,
            name="SALES.ACCOUNTS",
            should_sync=False,
            sync_type=None,
            sync_type_config={
                "schema_metadata": {
                    "columns": [{"name": "ID", "data_type": "NUMBER", "is_nullable": False}],
                    "foreign_keys": [],
                    "source_catalog": "ANALYTICS",
                    "source_schema": "SALES",
                    "source_table_name": "ACCOUNTS",
                }
            },
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists"
            ) as mock_external_data_workflow_exists,
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
            ) as mock_sync_external_data_job_workflow,
        ):
            response = client.patch(
                f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
                data={
                    "id": str(schema.id),
                    "name": schema.name,
                    "should_sync": True,
                    "incremental": False,
                    "status": "Completed",
                    "sync_type": None,
                    "incremental_field": None,
                    "incremental_field_type": None,
                    "sync_frequency": "6hour",
                    "sync_time_of_day": "00:00:00",
                },
                content_type="application/json",
            )

            assert response.status_code == 200
            schema.refresh_from_db()
            assert schema.should_sync is True
            assert schema.table is not None
            assert schema.table.deleted is False
            assert schema.table.url_pattern == DIRECT_SNOWFLAKE_URL_PATTERN
            mock_external_data_workflow_exists.assert_not_called()
            mock_sync_external_data_job_workflow.assert_not_called()

    def test_update_schema_hides_direct_snowflake_table_when_disabled(self, team, user, client: HttpClient, temporal):
        client.force_login(user)
        source = ExternalDataSource.objects.create(
            team=team,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            status=ExternalDataSource.Status.RUNNING,
            source_type=ExternalDataSourceType.SNOWFLAKE,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"database": "ANALYTICS"},
        )
        table = DataWarehouseTable.objects.create(
            name="SALES.ACCOUNTS",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=team,
            url_pattern=DIRECT_SNOWFLAKE_URL_PATTERN,
            external_data_source=source,
            columns={"ID": {"clickhouse": "Int64", "hogql": "integer", "valid": True}},
        )
        schema = ExternalDataSchema.objects.create(
            team=team,
            source=source,
            name="SALES.ACCOUNTS",
            should_sync=True,
            sync_type=None,
            table=table,
            sync_type_config={
                "schema_metadata": {
                    "columns": [{"name": "ID", "data_type": "NUMBER", "is_nullable": False}],
                    "foreign_keys": [],
                }
            },
        )

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.Database.create_for"
        ):
            response = client.patch(
                f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
                data={
                    "id": str(schema.id),
                    "name": schema.name,
                    "should_sync": False,
                    "incremental": False,
                    "status": "Completed",
                    "sync_type": None,
                    "incremental_field": None,
                    "incremental_field_type": None,
                    "sync_frequency": "6hour",
                    "sync_time_of_day": "00:00:00",
                },
                content_type="application/json",
            )

        assert response.status_code == 200
        schema.refresh_from_db()
        assert schema.should_sync is False
        assert DataWarehouseTable.raw_objects.get(pk=table.pk).deleted is True

    def test_update_schema_cdc_with_blank_source_schema_uses_physical_schema_metadata(
        self, team, user, client: HttpClient, temporal
    ):
        client.force_login(user)
        source = ExternalDataSource.objects.create(
            team=team,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            status=ExternalDataSource.Status.RUNNING,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={
                "schema": "",
                "cdc_enabled": True,
                "cdc_management_mode": "posthog",
                "cdc_slot_name": "test_slot",
                "cdc_publication_name": "test_pub",
                "host": "localhost",
                "port": 5432,
                "database": "app",
                "user": "user",
                "password": "pass",
            },
        )
        schema = ExternalDataSchema.objects.create(
            team=team,
            source=source,
            name="analytics.events",
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "primary_key_columns": ["id"],
                "schema_metadata": {
                    "columns": [{"name": "id", "data_type": "integer", "is_nullable": False}],
                    "foreign_keys": [],
                    "source_schema": "analytics",
                    "source_table_name": "events",
                },
            },
        )

        ExternalDataSchema.objects.create(
            team=team,
            source=source,
            name="orders",
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.CDC,
            sync_type_config={},
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.add_table"
            ) as mock_add_table,
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_cdc_extraction_schedule"
            ),
        ):
            response = client.patch(
                f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
                data={
                    "id": str(schema.id),
                    "name": schema.name,
                    "should_sync": True,
                    "incremental": False,
                    "status": "Completed",
                    "sync_type": "cdc",
                    "incremental_field": None,
                    "incremental_field_type": None,
                    "sync_frequency": "6hour",
                    "sync_time_of_day": "00:00:00",
                },
                content_type="application/json",
            )

        assert response.status_code == 200
        # The adapter reads the publication name from config itself, so the call is
        # (target, schema, table, active CDC tables).
        mock_add_table.assert_called_once()
        assert mock_add_table.call_args.args[0].source_id == str(source.id)
        assert mock_add_table.call_args.args[1:3] == ("analytics", "events")
        assert mock_add_table.call_args.args[3] == ["public.orders"]

    @staticmethod
    def _managed_cdc_source_and_full_refresh_schema(team, **schema_fields: Any):
        source = ExternalDataSource.objects.create(
            team=team,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            status=ExternalDataSource.Status.RUNNING,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={
                "schema": "",
                "cdc_enabled": True,
                "cdc_management_mode": "posthog",
                "cdc_slot_name": "test_slot",
                "cdc_publication_name": "test_pub",
                "host": "localhost",
                "port": 5432,
                "database": "app",
                "user": "user",
                "password": "pass",
            },
        )
        sync_type_config = {
            "primary_key_columns": ["id"],
            "schema_metadata": {
                "columns": [{"name": "id", "data_type": "integer", "is_nullable": False}],
                "foreign_keys": [],
                "source_schema": "analytics",
                "source_table_name": "events",
            },
            **schema_fields.pop("sync_type_config", {}),
        }
        schema = ExternalDataSchema.objects.create(
            team=team,
            source=source,
            name="analytics.events",
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config=sync_type_config,
            **{"should_sync": False, **schema_fields},
        )
        return source, schema

    @staticmethod
    def _patch_cdc_switch(add_table_side_effect: BaseException | None = None) -> contextlib.ExitStack:
        stack = contextlib.ExitStack()
        views = "products.warehouse_sources.backend.presentation.views.external_data_schema"
        stack.enter_context(mock.patch(f"{views}.external_data_workflow_exists", return_value=False))
        stack.enter_context(mock.patch(f"{views}.sync_external_data_job_workflow"))
        stack.enter_context(mock.patch(f"{views}.sync_cdc_extraction_schedule"))
        stack.enter_context(
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.add_table",
                side_effect=add_table_side_effect,
            )
        )
        return stack

    @pytest.mark.parametrize(
        "initial_sync_complete, prior_config, management_mode",
        [
            pytest.param(False, {}, "posthog", id="never_synced"),
            pytest.param(True, {}, "posthog", id="loaded_by_full_refresh"),
            pytest.param(
                True,
                {
                    "cdc_mode": "streaming",
                    "cdc_last_log_position": "0/16B3748",
                    "cdc_snapshot_lane": "buffer",
                    "cdc_snapshot_position": 23803368,
                },
                "posthog",
                id="left_over_from_earlier_cdc_period",
            ),
            pytest.param(
                True,
                {"cdc_mode": "streaming", "cdc_snapshot_lane": "buffer"},
                "self_managed",
                id="left_over_on_a_self_managed_source",
            ),
        ],
    )
    def test_switch_to_cdc_starts_a_fresh_snapshot(
        self, team, user, client: HttpClient, temporal, initial_sync_complete, prior_config, management_mode
    ):
        client.force_login(user)
        source, schema = self._managed_cdc_source_and_full_refresh_schema(
            team, initial_sync_complete=initial_sync_complete, sync_type_config=prior_config
        )
        source.job_inputs = {**source.job_inputs, "cdc_management_mode": management_mode}
        source.save()

        with self._patch_cdc_switch():
            response = client.patch(
                f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "cdc", "should_sync": True},
                content_type="application/json",
            )

        assert response.status_code == 200, response.content
        schema.refresh_from_db()
        assert schema.sync_type == ExternalDataSchema.SyncType.CDC
        assert schema.sync_type_config["cdc_mode"] == "snapshot"
        assert "cdc_last_log_position" not in schema.sync_type_config
        assert "cdc_snapshot_lane" not in schema.sync_type_config
        assert "cdc_snapshot_position" not in schema.sync_type_config
        assert schema.initial_sync_complete is False

    @pytest.mark.parametrize(
        "add_table_error, expected_message, captured",
        [
            pytest.param(
                psycopg.errors.InsufficientPrivilege("must be owner of table events"),
                "PostgreSQL only lets a table's owner publish it",
                False,
                id="table_not_owned",
            ),
            pytest.param(
                psycopg.OperationalError("connection refused"),
                "Couldn't connect to your database to add analytics.events to change data capture",
                False,
                id="database_unreachable",
            ),
            pytest.param(
                RuntimeError("unexpected"),
                "Couldn't add analytics.events to change data capture",
                True,
                id="unexpected_error",
            ),
        ],
    )
    def test_switch_to_cdc_refused_when_table_cannot_join_publication(
        self, team, user, client: HttpClient, temporal, add_table_error, expected_message, captured
    ):
        client.force_login(user)
        _, schema = self._managed_cdc_source_and_full_refresh_schema(team, initial_sync_complete=True)

        with (
            self._patch_cdc_switch(add_table_side_effect=add_table_error),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.cdc.adapters.capture_exception"
            ) as mock_capture,
        ):
            response = client.patch(
                f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
                data={"sync_type": "cdc", "should_sync": True},
                content_type="application/json",
            )

        assert response.status_code == 400, response.content
        assert expected_message in response.json()["detail"]
        assert mock_capture.called is captured
        schema.refresh_from_db()
        assert schema.sync_type == ExternalDataSchema.SyncType.FULL_REFRESH
        assert schema.should_sync is False
        assert schema.initial_sync_complete is True

    def test_delete_data_hides_direct_postgres_table(self, team, user, client: HttpClient, temporal):
        client.force_login(user)
        source = ExternalDataSource.objects.create(
            team=team,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            status=ExternalDataSource.Status.RUNNING,
            source_type=ExternalDataSourceType.POSTGRES,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={},
        )
        table = DataWarehouseTable.objects.create(
            name="accounts",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=team,
            url_pattern=DIRECT_POSTGRES_URL_PATTERN,
            external_data_source=source,
            columns={"id": {"clickhouse": "Int32", "hogql": "integer", "valid": True}},
        )
        schema = ExternalDataSchema.objects.create(
            team=team,
            source=source,
            name="accounts",
            should_sync=True,
            sync_type=None,
            table=table,
            sync_type_config={
                "schema_metadata": {
                    "columns": [{"name": "id", "data_type": "integer", "is_nullable": False}],
                    "foreign_keys": [],
                }
            },
        )

        response = client.delete(f"/api/environments/{team.pk}/external_data_schemas/{schema.id}/delete_data")

        assert response.status_code == 200
        schema.refresh_from_db()
        assert schema.should_sync is False
        assert schema.table_id == table.id
        assert DataWarehouseTable.raw_objects.get(pk=table.pk).deleted is True

    def test_delete_data_turns_off_sync_and_pauses_schedule(self, team, user, client: HttpClient, temporal):
        client.force_login(user)
        source = ExternalDataSource.objects.create(
            team=team,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            status=ExternalDataSource.Status.RUNNING,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={},
        )
        table = DataWarehouseTable.objects.create(
            name="stripe_customer",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=team,
            external_data_source=source,
        )
        schema = ExternalDataSchema.objects.create(
            team=team,
            source=source,
            name="Customer",
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            table=table,
        )

        views = "products.warehouse_sources.backend.presentation.views.external_data_schema"
        with (
            mock.patch(f"{views}.external_data_workflow_exists", return_value=True),
            mock.patch(f"{views}.pause_external_data_schedule") as mock_pause,
            mock.patch("products.data_warehouse.backend.facade.api.get_s3_client"),
        ):
            response = client.delete(f"/api/environments/{team.pk}/external_data_schemas/{schema.id}/delete_data")

        assert response.status_code == 200
        mock_pause.assert_called_once_with(str(schema.id))
        schema.refresh_from_db()
        assert schema.should_sync is False
        assert schema.table_id is None
        assert DataWarehouseTable.raw_objects.get(pk=table.pk).deleted is True

    def test_update_schema_change_sync_type_with_invalid_type(self, team, user, client: HttpClient, temporal):
        client.force_login(user)
        source_id = create_external_data_source_ok(client, team.pk)
        schema = ExternalDataSchema.objects.filter(source_id=source_id).first()
        assert schema is not None

        response = client.patch(
            f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
            data={
                "id": str(schema.id),
                "name": schema.name,
                "should_sync": True,
                "incremental": False,
                "status": "Completed",
                "sync_type": "blah",
                "incremental_field": None,
                "incremental_field_type": None,
                "sync_frequency": "6hour",
                "sync_time_of_day": "00:00:00",
            },
            content_type="application/json",
        )

        assert response.status_code == 400

    def test_update_schema_sync_frequency(self, team, user, client: HttpClient, temporal):
        client.force_login(user)
        source_id = create_external_data_source_ok(client, team.pk)
        schema = ExternalDataSchema.objects.filter(source_id=source_id).first()
        assert schema is not None

        response = client.patch(
            f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
            data={
                "id": str(schema.id),
                "name": schema.name,
                "should_sync": True,
                "incremental": False,
                "status": "Completed",
                "sync_type": "full_refresh",
                "incremental_field": None,
                "incremental_field_type": None,
                "sync_frequency": "7day",
                "sync_time_of_day": "00:00:00",
            },
            content_type="application/json",
        )

        assert response.status_code == 200

        schema.refresh_from_db()
        assert schema.sync_frequency_interval == timedelta(days=7)

        schedule_desc = describe_schedule(temporal, str(schema.id))
        assert schedule_desc.schedule.spec.intervals[0].every == timedelta(days=7)

    @pytest.mark.parametrize(
        "marker, marked_table_sync_type, synced_before, payload, runs",
        [
            pytest.param(
                {"reason": "auto_dropped_critical_lag"},
                "cdc",
                True,
                {"sync_frequency": "1hour"},
                False,
                id="frequency_change_on_a_broken_source",
            ),
            pytest.param(
                {"reason": "auto_dropped_critical_lag"},
                "cdc",
                False,
                {"should_sync": True},
                False,
                id="sync_turned_on_on_a_broken_source",
            ),
            pytest.param(
                {"reason": "auto_dropped_critical_lag"},
                "cdc",
                True,
                {"sync_frequency": "1hour"},
                True,
                id="frequency_change_after_a_repair_resumed_the_table",
            ),
            pytest.param(
                {"reason": "critical_lag_self_managed"},
                "cdc",
                True,
                {"sync_frequency": "1hour"},
                True,
                id="frequency_change_under_self_managed_lag",
            ),
            pytest.param(
                {"reason": "billing_limit_expired", "slot_kept": True},
                "cdc",
                True,
                {"sync_frequency": "1hour"},
                True,
                id="frequency_change_after_a_billing_stop_that_kept_the_slot",
            ),
            pytest.param(
                {"reason": "auto_dropped_critical_lag"},
                "incremental",
                True,
                {"sync_frequency": "1hour"},
                True,
                id="frequency_change_beside_a_marker_left_on_a_table_that_left_cdc",
            ),
        ],
    )
    def test_an_edit_leaves_a_cdc_tables_schedule_as_the_broken_marker_left_it(
        self, team, user, client: HttpClient, temporal, marker, marked_table_sync_type, synced_before, payload, runs
    ):
        client.force_login(user)
        schema = self._cdc_table_beside_a_marked_one(team, marker, marked_table_sync_type, synced_before)
        sync_external_data_job_workflow(schema, create=True, should_sync=runs, trigger_immediately=False)

        with self._patch_cdc_edit():
            response = client.patch(
                f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
                data=payload,
                content_type="application/json",
            )

        assert response.status_code == 200, response.content
        schema.refresh_from_db()
        assert schema.should_sync is True
        schedule = describe_schedule(temporal, str(schema.id)).schedule
        assert schedule.state.paused is (not runs)
        if "sync_frequency" in payload:
            assert schedule.spec.intervals[0].every == timedelta(hours=1)

    def test_sync_turned_on_without_a_schedule_on_a_broken_source_creates_it_paused(
        self, team, user, client: HttpClient, temporal
    ):
        client.force_login(user)
        schema = self._cdc_table_beside_a_marked_one(team, {"reason": "auto_dropped_critical_lag"}, "cdc", False)

        service = "products.data_warehouse.backend.logic.data_load.service"
        with (
            self._patch_cdc_edit(),
            mock.patch(f"{service}.create_schedule", wraps=create_schedule) as create,
        ):
            response = client.patch(
                f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
                data={"should_sync": True},
                content_type="application/json",
            )

        assert response.status_code == 200, response.content
        assert describe_schedule(temporal, str(schema.id)).schedule.state.paused is True
        assert create.call_args.kwargs["trigger_immediately"] is False

    @pytest.mark.parametrize(
        "synced_before, payload, runs_after",
        [
            pytest.param(False, {"should_sync": True}, True, id="sync_turned_on_is_resumed"),
            pytest.param(True, {"sync_frequency": "1hour"}, False, id="frequency_change_keeps_the_pause"),
        ],
    )
    def test_an_edit_while_a_repair_runs(
        self, team, user, client: HttpClient, temporal, synced_before, payload, runs_after
    ):
        client.force_login(user)
        schema = self._cdc_table_beside_a_marked_one(
            team, {"reason": "auto_dropped_critical_lag"}, "cdc", synced_before
        )
        sync_external_data_job_workflow(schema, create=True, should_sync=False, trigger_immediately=False)
        repair_lock = _repair_lock_key(str(schema.source_id))
        get_client().set(repair_lock, "1", ex=60)

        try:
            with self._patch_cdc_edit():
                response = client.patch(
                    f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
                    data=payload,
                    content_type="application/json",
                )
        finally:
            get_client().delete(repair_lock)

        assert response.status_code == 200, response.content
        assert describe_schedule(temporal, str(schema.id)).schedule.state.paused is (not runs_after)

    def test_sync_turned_on_as_a_repair_finishes_resumes_the_table(self, team, user, client: HttpClient, temporal):
        client.force_login(user)
        schema = self._cdc_table_beside_a_marked_one(team, {"reason": "auto_dropped_critical_lag"}, "cdc", False)
        sync_external_data_job_workflow(schema, create=True, should_sync=False, trigger_immediately=False)

        def finish_the_repair(_source: ExternalDataSource) -> bool:
            self._clear_broken_markers(schema)
            return False

        views = "products.warehouse_sources.backend.presentation.views.external_data_schema"
        with (
            self._patch_cdc_edit(),
            mock.patch(f"{views}.repair_is_running", side_effect=finish_the_repair),
        ):
            response = client.patch(
                f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
                data={"should_sync": True},
                content_type="application/json",
            )

        assert response.status_code == 200, response.content
        assert describe_schedule(temporal, str(schema.id)).schedule.state.paused is False

    @pytest.mark.parametrize(
        "reset_left_to_capture, runs_after",
        [
            pytest.param(False, True, id="resumes_the_table"),
            pytest.param(True, False, id="keeps_a_reset_left_to_capture_paused"),
        ],
    )
    def test_sync_turned_on_without_a_schedule_as_a_repair_ends(
        self, team, user, client: HttpClient, temporal, reset_left_to_capture, runs_after
    ):
        client.force_login(user)
        schema = self._cdc_table_beside_a_marked_one(team, {"reason": "auto_dropped_critical_lag"}, "cdc", False)

        def create_as_the_repair_ends(*args: Any, **kwargs: Any) -> Any:
            created = create_schedule(*args, **kwargs)
            self._clear_broken_markers(schema)
            return created

        service = "products.data_warehouse.backend.logic.data_load.service"
        with (
            self._patch_cdc_edit(queued_batches=reset_left_to_capture),
            mock.patch(f"{service}.create_schedule", side_effect=create_as_the_repair_ends),
        ):
            response = client.patch(
                f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
                data={"should_sync": True},
                content_type="application/json",
            )

        assert response.status_code == 200, response.content
        assert describe_schedule(temporal, str(schema.id)).schedule.state.paused is (not runs_after)

    @staticmethod
    def _clear_broken_markers(schema: ExternalDataSchema) -> None:
        marked = ExternalDataSchema.objects.filter(source_id=schema.source_id, sync_type_config__has_key="cdc_broken")
        for schema_id in marked.values_list("id", flat=True):
            update_sync_type_config_keys(schema_id, schema.team_id, removes=["cdc_broken"])

    def _cdc_table_beside_a_marked_one(
        self, team, marker: dict[str, Any], marked_table_sync_type: str, synced_before: bool
    ) -> ExternalDataSchema:
        streaming = {"cdc_mode": "streaming", "cdc_table_mode": "consolidated"}
        source_is_marked = marked_table_sync_type == "cdc"
        source, schema = self._managed_cdc_source_and_full_refresh_schema(
            team,
            should_sync=synced_before,
            initial_sync_complete=True,
            sync_frequency_interval=timedelta(minutes=5),
            sync_type_config={**streaming, **({"cdc_broken": marker} if synced_before and source_is_marked else {})},
        )
        ExternalDataSchema.objects.filter(id=schema.id).update(sync_type=ExternalDataSchema.SyncType.CDC)
        ExternalDataSchema.objects.create(
            team=team,
            source=source,
            name="analytics.orders",
            should_sync=True,
            sync_type=marked_table_sync_type,
            sync_type_config={**streaming, "cdc_broken": marker},
        )
        schema.refresh_from_db()
        return schema

    @staticmethod
    def _patch_cdc_edit(queued_batches: bool = False) -> contextlib.ExitStack:
        stack = contextlib.ExitStack()
        views = "products.warehouse_sources.backend.presentation.views.external_data_schema"
        data_imports = "products.warehouse_sources.backend.temporal.data_imports"
        facade = "products.data_warehouse.backend.facade.api"
        stack.enter_context(mock.patch(f"{views}.sync_cdc_extraction_schedule"))
        stack.enter_context(mock.patch(f"{facade}.trigger_cdc_extraction_schedule", return_value=True))
        stack.enter_context(mock.patch(f"{data_imports}.sources.postgres.cdc.adapter.PostgresCDCAdapter.add_table"))
        stack.enter_context(
            mock.patch(f"{data_imports}.cdc.source_manager.has_queued_batches", return_value=queued_batches)
        )
        return stack

    def test_update_schema_sync_time_of_day_when_previously_not_set(self, team, user, client: HttpClient, temporal):
        client.force_login(user)
        source_id = create_external_data_source_ok(client, team.pk)
        schema = ExternalDataSchema.objects.filter(source_id=source_id, sync_time_of_day=None).first()
        assert schema is not None

        response = client.patch(
            f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
            data={
                "id": str(schema.id),
                "name": schema.name,
                "should_sync": True,
                "incremental": False,
                "status": "Completed",
                "sync_type": "full_refresh",
                "incremental_field": None,
                "incremental_field_type": None,
                "sync_frequency": "24hour",
                "sync_time_of_day": "15:30:00",
            },
            content_type="application/json",
        )

        assert response.status_code == 200

        schema.refresh_from_db()
        assert schema.sync_time_of_day is not None
        assert schema.sync_time_of_day.hour == 15
        assert schema.sync_time_of_day.minute == 30
        assert schema.sync_time_of_day.second == 0

        schedule_desc = describe_schedule(temporal, str(schema.id))
        assert schedule_desc.schedule.spec.intervals[0].offset == timedelta(hours=15, minutes=30)

    def test_update_schema_sync_time_of_day_when_previously_set(self, team, user, client: HttpClient, temporal):
        client.force_login(user)
        source_id = create_external_data_source_ok(client, team.pk)
        schema = ExternalDataSchema.objects.filter(source_id=source_id, sync_time_of_day__isnull=False).first()
        assert schema is not None

        response = client.patch(
            f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
            data={
                "id": str(schema.id),
                "name": schema.name,
                "should_sync": True,
                "incremental": False,
                "status": "Completed",
                "sync_type": "full_refresh",
                "incremental_field": None,
                "incremental_field_type": None,
                "sync_frequency": "24hour",
                "sync_time_of_day": "15:30:00",
            },
            content_type="application/json",
        )

        assert response.status_code == 200

        schema.refresh_from_db()
        assert schema.sync_time_of_day is not None
        assert schema.sync_time_of_day.hour == 15
        assert schema.sync_time_of_day.minute == 30
        assert schema.sync_time_of_day.second == 0

        schedule_desc = describe_schedule(temporal, str(schema.id))
        assert schedule_desc.schedule.spec.intervals[0].offset == timedelta(hours=15, minutes=30)

    def test_update_webhook_schema_reenable_triggers_reset_pipeline(self, team, user, client: HttpClient, temporal):
        source = ExternalDataSource.objects.create(
            team=team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "test_key"}
        )
        schema = ExternalDataSchema.objects.create(
            name="Charge",
            team=team,
            source=source,
            should_sync=False,
            initial_sync_complete=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.WEBHOOK,
            sync_type_config={"incremental_field": "created", "incremental_field_type": "integer"},
        )

        client.force_login(user)

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow",
            ) as mock_trigger,
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow",
            ),
        ):
            response = client.patch(
                f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
                data={"should_sync": True},
                content_type="application/json",
            )

        assert response.status_code == 200

        schema.refresh_from_db()
        assert schema.should_sync is True
        assert schema.sync_type_config.get("reset_pipeline") is True
        mock_trigger.assert_called_once()

    def test_update_webhook_schema_reenable_skips_reset_if_never_synced(self, team, user, client: HttpClient, temporal):
        source = ExternalDataSource.objects.create(
            team=team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "test_key"}
        )
        schema = ExternalDataSchema.objects.create(
            name="Charge",
            team=team,
            source=source,
            should_sync=False,
            initial_sync_complete=False,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.WEBHOOK,
            sync_type_config={"incremental_field": "created", "incremental_field_type": "integer"},
        )

        client.force_login(user)

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow",
            ) as mock_trigger,
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow",
            ),
        ):
            response = client.patch(
                f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
                data={"should_sync": True},
                content_type="application/json",
            )

        assert response.status_code == 200

        schema.refresh_from_db()
        assert schema.should_sync is True
        assert schema.sync_type_config.get("reset_pipeline") is None
        mock_trigger.assert_not_called()

    def test_update_cdc_schema_reenable_triggers_reset_pipeline(self, team, user, client: HttpClient, temporal):
        client.force_login(user)
        source = ExternalDataSource.objects.create(
            team=team,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={
                "schema": "public",
                "cdc_enabled": True,
                "cdc_management_mode": "posthog",
                "cdc_slot_name": "test_slot",
                "cdc_publication_name": "test_pub",
                "host": "localhost",
                "port": 5432,
                "database": "app",
                "user": "user",
                "password": "pass",
            },
        )
        schema = ExternalDataSchema.objects.create(
            name="public.events",
            team=team,
            source=source,
            should_sync=False,
            initial_sync_complete=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.CDC,
            sync_type_config={"cdc_mode": "streaming", "primary_key_columns": ["id"]},
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.add_table"
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_cdc_extraction_schedule"
            ),
            # The load queue lives in the warehouse-sources database, which this test does not
            # create. Left real, the probe raises and the reset is handed to capture instead.
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager.has_queued_batches",
                return_value=False,
            ),
        ):
            response = client.patch(
                f"/api/environments/{team.pk}/external_data_schemas/{schema.id}",
                data={"should_sync": True},
                content_type="application/json",
            )

        assert response.status_code == 200, response.content

        schema.refresh_from_db()
        assert schema.should_sync is True
        # Re-enable must wipe the warehouse table, not merge current rows over stale pre-disable ones.
        assert schema.sync_type_config.get("reset_pipeline") is True
        assert schema.sync_type_config["cdc_mode"] == "snapshot"
        assert schema.initial_sync_complete is False


class TestCancelExternalDataSchema(APIBaseTest):
    def _create_schema_with_running_job(self, pipeline_version=None):
        from products.warehouse_sources.backend.facade.models import ExternalDataJob

        source = ExternalDataSource.objects.create(
            team=self.team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "123"}
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.RUNNING,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )
        job = ExternalDataJob.objects.create(
            team=self.team,
            pipeline=source,
            schema=schema,
            status=ExternalDataJob.Status.RUNNING,
            workflow_id="test-workflow-id",
            pipeline_version=pipeline_version,
        )
        return schema, job

    @mock.patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.finish_row_tracking",
        new_callable=mock.AsyncMock,
    )
    @mock.patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.cancel_external_data_workflow"
    )
    def test_cancel_running_v3_sync_marks_job_failed(self, mock_cancel, mock_finish_row_tracking):
        from products.warehouse_sources.backend.facade.models import ExternalDataJob

        schema, job = self._create_schema_with_running_job(pipeline_version=ExternalDataJob.PipelineVersion.V3)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/cancel/",
        )

        assert response.status_code == 200
        mock_cancel.assert_called_once_with(job.workflow_id)

        job.refresh_from_db()
        schema.refresh_from_db()
        assert job.status == ExternalDataJob.Status.FAILED
        assert job.latest_error == "Sync cancelled by user"
        assert schema.status == ExternalDataSchema.Status.FAILED
        # Nothing will finish the in-flight row counter once the job is Failed, so cancel must.
        mock_finish_row_tracking.assert_awaited_once_with(self.team.pk, str(schema.id))

    @parameterized.expand(
        [
            # v3 loading phase: the extraction workflow completed but the job stays Running while
            # the loader drains batches. Cancel must mark the job Failed (the loader acts on that
            # marker) instead of returning a 400.
            ("workflow_already_finished", "NOT_FOUND"),
            # Transient RPC failure: the Failed marker is durable and absorbing, so the cancel
            # stands and a 500 would strand the user (the job is no longer Running, so a retry
            # can't reach the workflow again).
            ("transient_rpc_failure", "UNAVAILABLE"),
        ]
    )
    @mock.patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.finish_row_tracking",
        new_callable=mock.AsyncMock,
    )
    @mock.patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.cancel_external_data_workflow"
    )
    def test_cancel_v3_succeeds_when_cancel_rpc_fails(self, _case, rpc_status_name, mock_cancel, _mock_finish):
        from temporalio.service import RPCError

        from products.warehouse_sources.backend.facade.models import ExternalDataJob

        schema, job = self._create_schema_with_running_job(pipeline_version=ExternalDataJob.PipelineVersion.V3)
        mock_cancel.side_effect = RPCError("cancel failed", RPCStatusCode[rpc_status_name], b"")

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/cancel/",
        )

        assert response.status_code == 200

        job.refresh_from_db()
        schema.refresh_from_db()
        assert job.status == ExternalDataJob.Status.FAILED
        assert job.latest_error == "Sync cancelled by user"
        assert schema.status == ExternalDataSchema.Status.FAILED

    @parameterized.expand([("v1", "v1-dlt-sync"), ("legacy_null_version", None)])
    @mock.patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.cancel_external_data_workflow"
    )
    def test_cancel_legacy_pipeline_leaves_status_to_the_workflow(self, _case, pipeline_version, mock_cancel):
        # Pre-v3 pipelines: the cancelled workflow records the job's terminal status itself,
        # so the endpoint must not write a Failed marker.
        from products.warehouse_sources.backend.facade.models import ExternalDataJob

        schema, job = self._create_schema_with_running_job(pipeline_version=pipeline_version)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/cancel/",
        )

        assert response.status_code == 200
        mock_cancel.assert_called_once_with(job.workflow_id)

        job.refresh_from_db()
        assert job.status == ExternalDataJob.Status.RUNNING
        assert job.latest_error is None

    @parameterized.expand([("v1", "v1-dlt-sync"), ("legacy_null_version", None)])
    @mock.patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.cancel_external_data_workflow"
    )
    def test_cancel_legacy_pipeline_recovers_when_workflow_already_gone(self, _case, pipeline_version, mock_cancel):
        # A workflow that was terminated (not cancelled) never runs the cleanup that writes the
        # terminal status, so the cancel RPC comes back NOT_FOUND. Without recovery the job and
        # schema would stay stuck on Running forever and the schema could never be synced again.
        from temporalio.service import RPCError

        from products.warehouse_sources.backend.facade.models import ExternalDataJob

        schema, job = self._create_schema_with_running_job(pipeline_version=pipeline_version)
        mock_cancel.side_effect = RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/cancel/",
        )

        assert response.status_code == 200

        job.refresh_from_db()
        schema.refresh_from_db()
        assert job.status == ExternalDataJob.Status.FAILED
        assert job.latest_error == "Sync cancelled by user"
        assert schema.status == ExternalDataSchema.Status.FAILED

    @mock.patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.cancel_external_data_workflow"
    )
    def test_cancel_legacy_pipeline_returns_400_on_transient_rpc_error(self, mock_cancel):
        # A transient RPC failure against a possibly-live workflow must not mark the job Failed -
        # the workflow still owns the terminal status, so leave it Running and surface the error.
        from temporalio.service import RPCError

        from products.warehouse_sources.backend.facade.models import ExternalDataJob

        schema, job = self._create_schema_with_running_job(pipeline_version=ExternalDataJob.PipelineVersion.V1)
        mock_cancel.side_effect = RPCError("temporal unavailable", RPCStatusCode.UNAVAILABLE, b"")

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/cancel/",
        )

        assert response.status_code == 400

        job.refresh_from_db()
        assert job.status == ExternalDataJob.Status.RUNNING

    @mock.patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.cancel_external_data_workflow"
    )
    def test_cancel_when_no_running_job(self, mock_cancel):
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "123"}
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/cancel/",
        )

        assert response.status_code == 400
        assert response.json()["detail"] == "No running sync to cancel."
        mock_cancel.assert_not_called()

    @parameterized.expand(
        [
            # A trigger that never started a run leaves Running with no job at all.
            ("no_job", None, ExternalDataSchema.Status.FAILED, None),
            # A failed run whose schema repaint was lost leaves Running over a Failed job.
            ("failed_job", "Failed", ExternalDataSchema.Status.FAILED, "the source broke"),
            ("completed_job", "Completed", ExternalDataSchema.Status.COMPLETED, None),
        ]
    )
    @mock.patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.cancel_external_data_workflow"
    )
    def test_cancel_corrects_stale_running_schema(
        self, _case, job_status, expected_schema_status, job_error, mock_cancel
    ):
        # A schema stuck reporting Running with no running job used to 400 on cancel, leaving the
        # user no way to clear the stale status. Cancel must correct it instead.
        from products.warehouse_sources.backend.facade.models import ExternalDataJob

        source = ExternalDataSource.objects.create(
            team=self.team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "123"}
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.RUNNING,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )
        if job_status is not None:
            ExternalDataJob.objects.create(
                team=self.team,
                pipeline=source,
                schema=schema,
                status=job_status,
                latest_error=job_error,
                workflow_id="test-workflow-id",
                pipeline_version=ExternalDataJob.PipelineVersion.V3,
            )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/cancel/",
        )

        assert response.status_code == 200
        mock_cancel.assert_not_called()

        schema.refresh_from_db()
        assert schema.status == expected_schema_status
        if job_error is not None:
            assert schema.latest_error == job_error


class TestTriggerFailureDoesNotPaintRunning(APIBaseTest):
    def _create_schema(self):
        source = ExternalDataSource.objects.create(
            team=self.team, source_type=ExternalDataSourceType.STRIPE, job_inputs={"stripe_secret_key": "123"}
        )
        return ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.FAILED,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

    @parameterized.expand([("reload",), ("resync",)])
    @mock.patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
    )
    def test_schema_not_marked_running_when_trigger_fails(self, endpoint, mock_trigger):
        # Painting Running when no workflow started leaves the schema stuck on Running forever
        # (nothing finalizes it) and blocks cancel with "No running sync to cancel."
        from temporalio.service import RPCError

        schema = self._create_schema()
        mock_trigger.side_effect = RPCError("temporal unavailable", RPCStatusCode.UNAVAILABLE, b"")

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/{endpoint}/",
        )

        assert response.status_code == 400

        schema.refresh_from_db()
        assert schema.status == ExternalDataSchema.Status.FAILED

    @parameterized.expand([("reload",), ("resync",)])
    @mock.patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
    )
    @mock.patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
    )
    def test_missing_schedule_is_created_so_the_sync_starts(self, endpoint, mock_trigger, mock_create_schedule):
        # A schema with no schedule behind it can't be triggered, and retrying never fixes it. The
        # source-level reload already recovers by creating the schedule; one table must too.
        from temporalio.service import RPCError

        schema = self._create_schema()
        mock_trigger.side_effect = RPCError("schedule not found", RPCStatusCode.NOT_FOUND, b"")

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/{endpoint}/",
        )

        assert response.status_code == 200
        mock_create_schedule.assert_called_once_with(schema, create=True, should_sync=True)

        schema.refresh_from_db()
        assert schema.status == ExternalDataSchema.Status.RUNNING

    @parameterized.expand([("reload",), ("resync",)])
    @mock.patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
    )
    @mock.patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
    )
    def test_missing_schedule_without_a_sync_frequency_is_reported(self, endpoint, mock_trigger, mock_create_schedule):
        # Recovery builds the schedule from the schema's own cadence, so a schema without one has
        # nothing to recover with. Say so instead of crashing inside the schedule builder.
        from temporalio.service import RPCError

        schema = self._create_schema()
        ExternalDataSchema.objects.filter(id=schema.id).update(sync_frequency_interval=None)
        mock_trigger.side_effect = RPCError("schedule not found", RPCStatusCode.NOT_FOUND, b"")

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/{endpoint}/",
        )

        assert response.status_code == 400
        assert "Set a sync frequency first" in str(response.json())
        mock_create_schedule.assert_not_called()

        schema.refresh_from_db()
        assert schema.status == ExternalDataSchema.Status.FAILED


class TestExternalDataSchemaAPIKeyScopes(APIBaseTest):
    def _make_api_key(self, scopes: list[str]) -> str:
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="test",
            secure_value=hash_key_value(value),
            scopes=scopes,
        )
        return value

    def setUp(self):
        super().setUp()
        self.source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"stripe_secret_key": "123"},
        )
        self.schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=self.source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
        )
        self.client.force_authenticate(None)

    @parameterized.expand(
        [
            ("external_data_source:read", "GET", "list", True),
            ("external_data_source:read", "GET", "retrieve", True),
            ("external_data_source:read", "PATCH", "partial_update", False),
            ("external_data_source:write", "GET", "list", True),
            ("external_data_source:write", "PATCH", "partial_update", True),
            ("other_scope:read", "GET", "list", False),
            ("other_scope:write", "PATCH", "partial_update", False),
            ("external_data_source:read", "GET", "destinations", True),
            ("external_data_source:read", "PATCH", "destinations", False),
            ("external_data_source:write", "PATCH", "destinations", True),
        ]
    )
    def test_api_key_scope_gating(self, scope, method, action, should_have_access):
        api_key = self._make_api_key([scope])
        headers = {"authorization": f"Bearer {api_key}"}

        if action == "list":
            url = f"/api/environments/{self.team.pk}/external_data_schemas/"
            response = self.client.get(url, headers=headers)
        elif action == "retrieve":
            url = f"/api/environments/{self.team.pk}/external_data_schemas/{self.schema.id}/"
            response = self.client.get(url, headers=headers)
        elif action == "partial_update":
            url = f"/api/environments/{self.team.pk}/external_data_schemas/{self.schema.id}/"
            response = self.client.patch(url, {"should_sync": False}, format="json", headers=headers)
        elif action == "destinations":
            url = f"/api/environments/{self.team.pk}/external_data_schemas/{self.schema.id}/destinations/"
            if method == "GET":
                response = self.client.get(url, headers=headers)
            else:
                response = self.client.patch(url, {"destination_ids": None}, format="json", headers=headers)
        else:
            self.fail(f"Unknown action: {action}")

        if should_have_access:
            self.assertNotEqual(
                response.status_code,
                status.HTTP_403_FORBIDDEN,
                f"Expected access but got 403 for {scope} on {method} {action}",
            )
        else:
            self.assertEqual(
                response.status_code,
                status.HTTP_403_FORBIDDEN,
                f"Expected 403 but got {response.status_code} for {scope} on {method} {action}",
            )


class TestExternalDataSchemaSerializerValidation(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"stripe_secret_key": "123"},
        )
        self.schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=self.source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            sync_type_config={"incremental_field": "created", "incremental_field_type": "integer"},
        )

    def test_update_sync_type_null_clears_existing_value(self):
        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{self.schema.id}/",
            {"sync_type": None},
            format="json",
        )
        assert response.status_code == 200
        self.schema.refresh_from_db()
        assert self.schema.sync_type is None

    @parameterized.expand(
        [
            ("never_frequency", timedelta(hours=6), {"sync_frequency": "never"}, 400, "set should_sync to false"),
            ("enable_without_frequency", None, {"should_sync": True}, 400, "Set a sync frequency first"),
            ("retime_without_frequency", None, {"sync_time_of_day": "03:00:00"}, 400, "Set a sync frequency first"),
            ("disable_without_frequency", None, {"should_sync": False}, 200, None),
        ]
    )
    def test_schedule_needs_a_usable_sync_frequency(
        self, _name, stored_interval, payload, expected_status, expected_message
    ):
        # A null interval builds no schedule: "never" maps to one, and rows written before it was
        # rejected still carry one. Both used to crash the schedule builder. Disabling stays allowed
        # because pausing needs no cadence, and it is how a table with no frequency is turned off.
        ExternalDataSchema.objects.filter(id=self.schema.id).update(sync_frequency_interval=stored_interval)

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
            ) as mock_build_schedule,
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{self.schema.id}/",
                payload,
                format="json",
            )

        assert response.status_code == expected_status, response.content
        if expected_message is not None:
            assert expected_message in str(response.json())
        mock_build_schedule.assert_not_called()
        self.schema.refresh_from_db()
        assert self.schema.sync_frequency_interval == stored_interval

    def test_update_absent_sync_type_preserves_existing_value(self):
        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{self.schema.id}/",
            {"should_sync": True},
            format="json",
        )
        assert response.status_code == 200
        self.schema.refresh_from_db()
        assert self.schema.sync_type == ExternalDataSchema.SyncType.INCREMENTAL


@dataclasses.dataclass(frozen=True)
class _OutputTablesCase:
    mode: str
    initial_mode: str
    cursor_type: str = "datetime"
    flag_on: bool = True
    request_body: dict[str, Any] | None = None
    source_supports_history: bool = True
    initial_sync_type: str = ExternalDataSchema.SyncType.INCREMENTAL
    blocking_table: str | None = None
    source_columns: tuple[str, ...] = ()


class TestSerializerLostUpdateProtection(APIBaseTest):
    """A PATCH must not revert what another writer committed after the request loaded the row —
    a sync_type_config key from a CDC extract activity, or the link fields "Delete data" clears."""

    def setUp(self):
        super().setUp()
        self.source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            # self_managed so the CDC publication hook in update() returns early without touching the source.
            job_inputs={
                "host": "h",
                "port": 5432,
                "database": "d",
                "user": "u",
                "password": "p",
                "schema": "public",
                "cdc_enabled": True,
                "cdc_management_mode": "self_managed",
                "cdc_slot_name": "s",
                "cdc_publication_name": "p",
            },
        )
        self.schema = ExternalDataSchema.objects.create(
            name="public.orders",
            team=self.team,
            source=self.source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type=ExternalDataSchema.SyncType.CDC,
            sync_type_config={
                "cdc_mode": "streaming",
                "cdc_table_mode": "consolidated",
                "cdc_last_log_position": "0/100",
                "primary_key_columns": ["id"],
                "schema_metadata": {"columns": [{"name": "id", "data_type": "integer", "is_nullable": False}]},
            },
        )

    def test_patch_does_not_clobber_concurrent_activity_position(self):
        from products.warehouse_sources.backend.presentation.views.external_data_schema import (
            ExternalDataSchemaSerializer,
        )

        # The serializer's in-memory copy is loaded here, holding position 0/100.
        instance = ExternalDataSchema.objects.get(id=self.schema.id)

        # A CDC extract activity commits a newer position while the request is mid-flight.
        update_sync_type_config_keys(self.schema.id, self.team.pk, updates={"cdc_last_log_position": "0/900"})

        # A user PATCH edits an unrelated (non-sync_type_config) field off the stale copy and saves.
        serializer = ExternalDataSchemaSerializer(
            instance,
            data={"enabled_columns": ["id"]},
            partial=True,
            context={"team_id": self.team.pk, "post_commit_actions": []},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        self.schema.refresh_from_db()
        # The user's edit applied AND the concurrent position survived (not reverted to 0/100).
        assert self.schema.enabled_columns == ["id"]
        assert self.schema.sync_type_config["cdc_last_log_position"] == "0/900"

    def test_patch_changing_sync_type_config_key_keeps_concurrent_write(self):
        from products.warehouse_sources.backend.presentation.views.external_data_schema import (
            ExternalDataSchemaSerializer,
        )

        instance = ExternalDataSchema.objects.get(id=self.schema.id)  # in-memory copy, position 0/100

        # A CDC extract activity commits a newer position while the request is mid-flight.
        update_sync_type_config_keys(self.schema.id, self.team.pk, updates={"cdc_last_log_position": "0/900"})

        # The user changes a sync_type_config key (cdc_table_mode). The re-snapshot it would trigger is
        # deferred to post-commit (which we don't run), so only the merge itself is under test here.
        serializer = ExternalDataSchemaSerializer(
            instance,
            data={"cdc_table_mode": "both"},
            partial=True,
            context={"team_id": self.team.pk, "post_commit_actions": []},
        )
        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.is_any_external_data_schema_paused",
            return_value=False,
        ):
            serializer.is_valid(raise_exception=True)
            serializer.save()

        self.schema.refresh_from_db()
        # The user's key change landed AND the concurrent position (a key the request didn't touch) survived.
        assert self.schema.cdc_table_mode == "both"
        assert self.schema.sync_type_config["cdc_last_log_position"] == "0/900"

    @parameterized.expand(
        [
            (
                "turning_history_on_over_a_synced_column_is_refused",
                "consolidated",
                None,
                {"cdc_table_mode": "both"},
                True,
            ),
            (
                "turning_history_on_over_a_column_left_out_is_allowed",
                "consolidated",
                ["id"],
                {"cdc_table_mode": "both"},
                False,
            ),
            (
                "adding_the_column_to_enabled_columns_is_refused",
                "both",
                ["id"],
                {"enabled_columns": ["id", "valid_to"]},
                True,
            ),
            ("editing_a_table_that_already_syncs_it_is_allowed", "both", None, {"enabled_columns": None}, False),
            (
                "a_new_history_table_leaves_valid_to_to_the_source",
                "consolidated",
                None,
                {"cdc_table_mode": "both"},
                False,
                "valid_to",
                False,
            ),
            (
                "a_new_history_table_refuses_its_own_validity_name",
                "consolidated",
                None,
                {"cdc_table_mode": "both"},
                True,
                "_ph_valid_to",
                False,
            ),
            # Capture columns are refused on every CDC table, history or not.
            (
                "adding_a_capture_column_to_enabled_columns_is_refused",
                "consolidated",
                ["id"],
                {"enabled_columns": ["id", "_PH_DELETED"]},
                True,
                "_PH_DELETED",
                False,
            ),
            (
                "editing_a_table_that_already_syncs_a_capture_column_is_allowed",
                "consolidated",
                None,
                {"enabled_columns": None},
                False,
                "_PH_DELETED",
                False,
            ),
        ]
    )
    @mock.patch(_PH_HISTORY_NAMING_FLAG, new=lambda *_: True)
    def test_patch_checks_the_columns_a_cdc_sync_writes(
        self,
        _name: str,
        initial_mode: str,
        initial_enabled_columns: list[str] | None,
        request_body: dict,
        refused: bool,
        column: str = "valid_to",
        legacy_table: bool = True,
    ):
        from products.warehouse_sources.backend.presentation.views.external_data_schema import (
            ExternalDataSchemaSerializer,
        )
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.helpers import build_table_name

        if legacy_table:
            DataWarehouseTable.objects.create(
                team=self.team,
                name=build_table_name(self.source, f"{self.schema.name}_cdc"),
                format="DeltaS3Wrapper",
                url_pattern="s3://bucket/orders_cdc",
                external_data_source=self.source,
            )
        self.schema.sync_type_config["cdc_table_mode"] = initial_mode
        self.schema.sync_type_config["schema_metadata"] = {"columns": [{"name": "id"}, {"name": column}]}
        self.schema.enabled_columns = initial_enabled_columns
        self.schema.save()

        serializer = ExternalDataSchemaSerializer(
            self.schema,
            data=request_body,
            partial=True,
            context={"team_id": self.team.pk, "post_commit_actions": []},
        )
        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.is_any_external_data_schema_paused",
            return_value=False,
        ):
            serializer.is_valid(raise_exception=True)
            if refused:
                with pytest.raises(ValidationError, match=column):
                    serializer.save()
            else:
                serializer.save()

        self.schema.refresh_from_db()
        assert self.schema.cdc_table_mode == (
            initial_mode if refused else request_body.get("cdc_table_mode", initial_mode)
        )
        assert self.schema.enabled_columns == (
            initial_enabled_columns if refused else request_body.get("enabled_columns", initial_enabled_columns)
        )
        keeps_history = not refused and self.schema.cdc_table_mode in ("cdc_only", "both")
        expected_pin = ("legacy" if legacy_table else "ph_validity") if keeps_history else None
        assert self.schema.sync_type_config.get("history_naming") == expected_pin

    def _save_through_serializer(self, schema: ExternalDataSchema, request_body: dict) -> None:
        from products.warehouse_sources.backend.presentation.views.external_data_schema import (
            ExternalDataSchemaSerializer,
        )

        serializer = ExternalDataSchemaSerializer(
            schema, data=request_body, partial=True, context={"team_id": self.team.pk, "post_commit_actions": []}
        )
        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.is_any_external_data_schema_paused",
            return_value=False,
        ):
            serializer.is_valid(raise_exception=True)
            serializer.save()

    @mock.patch(_PH_HISTORY_NAMING_FLAG, new=lambda *_: True)
    def test_patch_refuses_a_history_table_named_like_a_synced_table(self):
        ExternalDataSchema.objects.create(
            name="public.orders_history", team=self.team, source=self.source, should_sync=True
        )

        with pytest.raises(ValidationError, match="share its name"):
            self._save_through_serializer(self.schema, {"cdc_table_mode": "both"})

        self.schema.refresh_from_db()
        assert self.schema.cdc_table_mode == "consolidated"

    @mock.patch(_PH_HISTORY_NAMING_FLAG, new=lambda *_: True)
    def test_patch_refuses_syncing_a_table_named_like_another_schemas_history_table(self):
        # The history table is not registered until the first snapshot loads, and the name is taken already.
        self.schema.sync_type_config["cdc_table_mode"] = "both"
        self.schema.save()
        sibling = ExternalDataSchema.objects.create(
            name="public.orders_history",
            team=self.team,
            source=self.source,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        with pytest.raises(ValidationError, match="history table of another table"):
            self._save_through_serializer(sibling, {"should_sync": True})

        sibling.refresh_from_db()
        assert sibling.should_sync is False

    @parameterized.expand(
        [
            ("flag_off", _OutputTablesCase(mode="both", initial_mode="consolidated", flag_on=False), "not enabled"),
            (
                "integer_cursor",
                _OutputTablesCase(mode="both", initial_mode="consolidated", cursor_type="integer"),
                "date and time",
            ),
            (
                "source_replaces_rows_by_file",
                _OutputTablesCase(mode="both", initial_mode="consolidated", source_supports_history=False),
                "replaces rows by file",
            ),
            (
                "integer_field_while_keeping_history",
                _OutputTablesCase(
                    mode="both",
                    initial_mode="both",
                    request_body={"incremental_field": "id", "incremental_field_type": "integer"},
                ),
                "date and time",
            ),
            (
                "integer_field_sent_with_the_unchanged_mode",
                _OutputTablesCase(
                    mode="both",
                    initial_mode="both",
                    request_body={
                        "cdc_table_mode": "both",
                        "incremental_field": "id",
                        "incremental_field_type": "integer",
                    },
                ),
                "date and time",
            ),
            (
                "switch_from_cdc_with_a_legacy_history_table",
                _OutputTablesCase(
                    mode="both",
                    initial_mode="both",
                    request_body={"sync_type": "incremental", "cdc_table_mode": "both"},
                    initial_sync_type=ExternalDataSchema.SyncType.CDC,
                    blocking_table="legacy_history_table",
                ),
                "older history table",
            ),
            (
                "switch_from_cdc_when_a_sibling_syncs_the_history_name",
                _OutputTablesCase(
                    mode="both",
                    initial_mode="both",
                    request_body={"sync_type": "incremental", "cdc_table_mode": "both"},
                    initial_sync_type=ExternalDataSchema.SyncType.CDC,
                    blocking_table="sibling_schema",
                ),
                "share its name",
            ),
            (
                "a_source_column_named_like_a_validity_column",
                _OutputTablesCase(mode="both", initial_mode="consolidated", source_columns=("_ph_valid_from",)),
                "can't sync the column",
            ),
            (
                "a_source_column_named_like_a_staging_column",
                _OutputTablesCase(mode="both", initial_mode="consolidated", source_columns=("_ph_staged_batch",)),
                "can't sync the column",
            ),
        ]
    )
    @mock.patch(_PH_HISTORY_NAMING_FLAG, new=lambda *_: True)
    def test_patch_refuses_output_tables_an_incremental_table_cannot_have(
        self, _name: str, case: _OutputTablesCase, refusal: str
    ):
        with pytest.raises(ValidationError, match=refusal):
            self._patch_output_tables(case)

        self.schema.refresh_from_db()
        assert self.schema.cdc_table_mode == case.initial_mode
        assert self.schema.keeps_history == (case.initial_mode != "consolidated")
        assert not self.schema.sync_type_config.get("reset_pipeline")

    @parameterized.expand(
        [
            ("turn_on", _OutputTablesCase(mode="both", initial_mode="consolidated"), True),
            (
                "turn_on_with_a_column_named_like_a_capture_column",
                _OutputTablesCase(mode="both", initial_mode="consolidated", source_columns=("_ph_cdc_seq",)),
                True,
            ),
            ("turn_off", _OutputTablesCase(mode="consolidated", initial_mode="both", cursor_type="date"), False),
            # The form sends the mode it shows on every save, which must not need the flag again.
            ("flag_off_keeping_the_mode", _OutputTablesCase(mode="both", initial_mode="both", flag_on=False), False),
            (
                "switch_from_cdc_keeping_the_history_table",
                _OutputTablesCase(
                    mode="both",
                    initial_mode="both",
                    request_body={"sync_type": "incremental", "cdc_table_mode": "both"},
                    initial_sync_type=ExternalDataSchema.SyncType.CDC,
                ),
                False,
            ),
        ]
    )
    @mock.patch(_PH_HISTORY_NAMING_FLAG, new=lambda *_: True)
    def test_patch_sets_the_output_tables_of_an_incremental_table(
        self, _name: str, case: _OutputTablesCase, reloads: bool
    ):
        self._patch_output_tables(case)

        self.schema.refresh_from_db()
        assert self.schema.cdc_table_mode == case.mode
        assert self.schema.keeps_history == (case.mode != "consolidated")
        assert bool(self.schema.sync_type_config.get("reset_pipeline")) == reloads

    def _patch_output_tables(self, case: _OutputTablesCase) -> None:
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.helpers import build_table_name

        self.schema.sync_type = case.initial_sync_type
        self.schema.sync_type_config = {
            "incremental_field": "updated_at",
            "incremental_field_type": case.cursor_type,
            "primary_key_columns": ["id"],
            "cdc_table_mode": case.initial_mode,
        }
        if case.initial_sync_type == ExternalDataSchema.SyncType.INCREMENTAL:
            self.schema.sync_type_config[INCREMENTAL_HISTORY_KEY] = case.initial_mode != "consolidated"
        if case.source_columns:
            self.schema.sync_type_config["schema_metadata"] = {
                "columns": [{"name": name} for name in ("id", "updated_at", *case.source_columns)]
            }
        self.schema.table = DataWarehouseTable.objects.create(
            team=self.team, name="orders", format="Parquet", external_data_source=self.source
        )
        self.schema.save()
        if case.blocking_table == "legacy_history_table":
            DataWarehouseTable.objects.create(
                team=self.team,
                name=build_table_name(self.source, f"{self.schema.name}_cdc"),
                format="DeltaS3Wrapper",
                external_data_source=self.source,
                options={"history_table": True},
            )
        elif case.blocking_table == "sibling_schema":
            ExternalDataSchema.objects.create(
                name=f"{self.schema.name}_history", team=self.team, source=self.source, should_sync=True
            )

        with (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.is_incremental_history_enabled_for_team",
                return_value=case.flag_on,
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.supports_incremental_history",
                new=case.source_supports_history,
            ),
        ):
            self._save_through_serializer(self.schema, case.request_body or {"cdc_table_mode": case.mode})

    # A history-only table is the history table, so leaving it reloads the consolidated table from the start.
    @parameterized.expand([("both", False), ("cdc_only", True)])
    @mock.patch(_PH_HISTORY_NAMING_FLAG, new=lambda *_: True)
    def test_leaving_incremental_drops_the_history_choice(self, mode: str, reloads: bool):
        self.schema.sync_type = ExternalDataSchema.SyncType.INCREMENTAL
        self.schema.sync_type_config = {
            "incremental_field": "updated_at",
            "incremental_field_type": "datetime",
            "primary_key_columns": ["id"],
            "cdc_table_mode": mode,
            INCREMENTAL_HISTORY_KEY: True,
        }
        self.schema.save()

        self._save_through_serializer(self.schema, {"sync_type": "full_refresh"})

        self.schema.refresh_from_db()
        assert INCREMENTAL_HISTORY_KEY not in self.schema.sync_type_config
        assert bool(self.schema.sync_type_config.get("reset_pipeline")) == reloads

    @parameterized.expand(
        [
            ("keeps_history", ExternalDataSchema.SyncType.INCREMENTAL, "both", True, [], ["email"], {}, True),
            ("history_only", ExternalDataSchema.SyncType.INCREMENTAL, "cdc_only", True, [], ["email"], {}, True),
            # The history table stays registered after the schema stops writing it.
            (
                "history_turned_off",
                ExternalDataSchema.SyncType.INCREMENTAL,
                "consolidated",
                False,
                [],
                ["email"],
                {},
                True,
            ),
            ("cdc_left_history", ExternalDataSchema.SyncType.CDC, "consolidated", False, [], ["email"], {}, True),
            # A CDC table that keeps history reseeds it from the new snapshot.
            ("cdc_keeps_history", ExternalDataSchema.SyncType.CDC, "both", False, [], ["email"], {}, False),
            # The same request leaves CDC, so nothing reseeds the history table.
            (
                "cdc_switching_to_incremental",
                ExternalDataSchema.SyncType.CDC,
                "both",
                False,
                [],
                ["email"],
                {"sync_type": "incremental"},
                True,
            ),
            # The same request stops writing history, so nothing reseeds the history table.
            (
                "cdc_turning_history_off",
                ExternalDataSchema.SyncType.CDC,
                "both",
                False,
                [],
                ["email"],
                {"cdc_table_mode": "consolidated"},
                True,
            ),
            # The past versions stay masked, so removing a mask leaks nothing.
            ("removing_a_mask", ExternalDataSchema.SyncType.INCREMENTAL, "both", True, ["email"], [], {}, False),
        ]
    )
    def test_masking_a_column_of_a_table_with_a_history_table(
        self,
        _name: str,
        sync_type: str,
        mode: str,
        chose_history: bool,
        stored_masks: list[str],
        requested_masks: list[str],
        request_extra: dict[str, Any],
        refused: bool,
    ):
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.helpers import build_table_name

        self.schema.sync_type = sync_type
        self.schema.masked_columns = stored_masks
        self.schema.sync_type_config = {
            "incremental_field": "updated_at",
            "incremental_field_type": "datetime",
            "primary_key_columns": ["id"],
            "cdc_table_mode": mode,
            INCREMENTAL_HISTORY_KEY: chose_history,
            "schema_metadata": {
                "columns": [
                    {"name": name, "data_type": "text", "is_nullable": True} for name in ("id", "email", "updated_at")
                ]
            },
        }
        self.schema.save()
        DataWarehouseTable.objects.create(
            team=self.team,
            name=build_table_name(self.source, f"{self.schema.name}_history"),
            format="DeltaS3Wrapper",
            external_data_source=self.source,
            options={"history_table": True, "history_naming": "ph_validity"},
        )

        body = {"masked_columns": requested_masks, **request_extra}
        if refused:
            with pytest.raises(ValidationError, match="history table"):
                self._save_through_serializer(self.schema, body)
        else:
            self._save_through_serializer(self.schema, body)

        self.schema.refresh_from_db()
        assert (self.schema.masked_columns or []) == (stored_masks if refused else requested_masks)

    @parameterized.expand(
        [
            ("both", True),
            ("cdc_only", True),
            # The history table stays queryable after history is turned off.
            ("both", False),
        ]
    )
    def test_unselecting_a_column_hides_it_from_the_incremental_history_table(self, mode: str, keeps_history: bool):
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.helpers import build_table_name

        self.schema.sync_type = ExternalDataSchema.SyncType.INCREMENTAL
        self.schema.sync_type_config = {
            "incremental_field": "updated_at",
            "incremental_field_type": "datetime",
            "primary_key_columns": ["id"],
            "cdc_table_mode": mode,
            INCREMENTAL_HISTORY_KEY: keeps_history,
            "schema_metadata": {
                "columns": [
                    {"name": name, "data_type": "text", "is_nullable": True} for name in ("id", "email", "updated_at")
                ]
            },
        }
        self.schema.save()
        source_columns = dict.fromkeys(("id", "email", "updated_at"), "String")
        history = DataWarehouseTable.objects.create(
            team=self.team,
            name=build_table_name(self.source, f"{self.schema.name}_history"),
            format="DeltaS3Wrapper",
            external_data_source=self.source,
            columns={**source_columns, "_ph_valid_from": "DateTime", "_ph_valid_to": "DateTime"},
            options={"history_table": True, "history_naming": "ph_validity"},
        )
        main = DataWarehouseTable.objects.create(
            team=self.team,
            name="orders",
            format="DeltaS3Wrapper",
            external_data_source=self.source,
            columns=source_columns,
        )
        self.schema.table = history if mode == "cdc_only" else main
        self.schema.save()

        self._save_through_serializer(self.schema, {"enabled_columns": ["id", "updated_at"]})

        history.refresh_from_db()
        main.refresh_from_db()
        assert set(history.columns or {}) == {"id", "updated_at", "_ph_valid_from", "_ph_valid_to"}
        assert set(main.columns or {}) == ({"id", "updated_at"} if mode == "both" else set(source_columns))

    @parameterized.expand(
        [
            ("no_history_table", ExternalDataSchema.SyncType.CDC, "consolidated", False, None),
            ("legacy_naming", ExternalDataSchema.SyncType.CDC, "both", False, "public.orders_cdc"),
            ("new_naming", ExternalDataSchema.SyncType.CDC, "both", True, "public.orders_history"),
            # Leaving CDC keeps the stored table mode, but the table no longer keeps history.
            ("left_cdc", ExternalDataSchema.SyncType.INCREMENTAL, "both", True, None),
            (
                "incremental_history",
                ExternalDataSchema.SyncType.INCREMENTAL,
                "both",
                True,
                "public.orders_history",
                True,
            ),
            (
                "incremental_history_with_the_naming_flag_off",
                ExternalDataSchema.SyncType.INCREMENTAL,
                "both",
                False,
                "public.orders_history",
                True,
            ),
        ]
    )
    def test_history_table_name_names_the_table_the_mode_writes(
        self,
        _name: str,
        sync_type: str,
        mode: str,
        ph_naming: bool,
        storage_name: str | None,
        chose_incremental_history: bool = False,
    ):
        from products.warehouse_sources.backend.presentation.views.external_data_schema import (
            ExternalDataSchemaSerializer,
        )
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.helpers import build_table_name

        self.schema.sync_type = sync_type
        self.schema.sync_type_config["cdc_table_mode"] = mode
        if chose_incremental_history:
            self.schema.sync_type_config[INCREMENTAL_HISTORY_KEY] = True
        self.schema.save()

        with mock.patch(_PH_HISTORY_NAMING_FLAG, new=lambda *_: ph_naming):
            name = ExternalDataSchemaSerializer().get_history_table_name(self.schema)

        assert name == (None if storage_name is None else build_table_name(self.source, storage_name))

    def test_patch_does_not_revert_a_concurrent_delete_data(self):
        from products.warehouse_sources.backend.presentation.views.external_data_schema import (
            ExternalDataSchemaSerializer,
        )

        table = DataWarehouseTable.objects.create(
            team=self.team, name="orders", format="Parquet", external_data_source=self.source
        )
        self.schema.table = table
        self.schema.initial_sync_complete = True
        self.schema.save()

        instance = ExternalDataSchema.objects.get(id=self.schema.id)  # in-memory copy, still linked

        with mock.patch("products.data_warehouse.backend.facade.api.get_s3_client"):
            ExternalDataSchema.objects.get(id=self.schema.id).delete_table()

        serializer = ExternalDataSchemaSerializer(
            instance,
            data={"should_sync": False},
            partial=True,
            context={"team_id": self.team.pk, "post_commit_actions": []},
        )
        serializer.is_valid(raise_exception=True)
        saved = serializer.save()

        self.schema.refresh_from_db()
        table.refresh_from_db()
        assert saved.table_id is None
        assert saved.initial_sync_complete is False
        assert self.schema.should_sync is False
        assert self.schema.table_id is None
        assert self.schema.status is None
        assert self.schema.last_synced_at is None
        assert self.schema.initial_sync_complete is False
        assert table.deleted is True


class TestAvailableColumnsAcrossSqlSources(APIBaseTest):
    """`available_columns` is source-type-agnostic — it reads `schema_metadata.columns`.
    Parameterized across every SQL source to lock in that the serializer doesn't regress
    to Postgres-only behavior."""

    @parameterized.expand(
        [
            (ExternalDataSourceType.POSTGRES,),
            (ExternalDataSourceType.MYSQL,),
            (ExternalDataSourceType.MSSQL,),
            (ExternalDataSourceType.BIGQUERY,),
            (ExternalDataSourceType.SNOWFLAKE,),
            (ExternalDataSourceType.REDSHIFT,),
        ]
    )
    def test_available_columns_populated_from_schema_metadata(self, source_type: ExternalDataSourceType):
        source = ExternalDataSource.objects.create(team=self.team, source_type=source_type)
        schema = ExternalDataSchema.objects.create(
            name="customers",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
            sync_type_config={
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "integer", "is_nullable": False},
                        {"name": "email", "data_type": "text", "is_nullable": True},
                    ],
                    "foreign_keys": [],
                },
            },
        )

        response = self.client.get(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/",
        )
        assert response.status_code == 200, response.json()
        payload = response.json()
        assert payload["available_columns"] == [
            {"name": "id", "data_type": "integer", "is_nullable": False, "sensitivity": None},
            {"name": "email", "data_type": "text", "is_nullable": True, "sensitivity": "email"},
        ]

    @parameterized.expand(
        [
            (ExternalDataSourceType.POSTGRES,),
            (ExternalDataSourceType.MYSQL,),
            (ExternalDataSourceType.MSSQL,),
            (ExternalDataSourceType.BIGQUERY,),
            (ExternalDataSourceType.SNOWFLAKE,),
            (ExternalDataSourceType.REDSHIFT,),
        ]
    )
    def test_available_columns_empty_when_schema_metadata_missing(self, source_type: ExternalDataSourceType):
        source = ExternalDataSource.objects.create(team=self.team, source_type=source_type)
        schema = ExternalDataSchema.objects.create(
            name="customers",
            team=self.team,
            source=source,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
        )

        response = self.client.get(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/",
        )
        assert response.status_code == 200, response.json()
        assert response.json()["available_columns"] == []

    def test_available_columns_falls_back_to_synced_table_for_pipeline_projected_source(self):
        # Non-SQL sources match selections against dlt-normalized Arrow columns, so the synced
        # table remains a safe fallback when observed source metadata is unavailable. Internal
        # plumbing columns (`_dlt_id`, …) stay hidden.
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.HUBSPOT)
        table = DataWarehouseTable.objects.create(
            name="billing_customer",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/data/*",
            columns={
                "id": {"clickhouse": "String"},
                "balance": {"clickhouse": "Nullable(Int64)"},
                "_dlt_id": {"clickhouse": "String"},
            },
        )
        schema = ExternalDataSchema.objects.create(
            name="billing_customer",
            team=self.team,
            source=source,
            table=table,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
        )

        response = self.client.get(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/",
        )
        assert response.status_code == 200, response.json()
        # Sort by name: `columns` is JSONB, which doesn't preserve key insertion order.
        assert sorted(response.json()["available_columns"], key=lambda column: column["name"]) == [
            {"name": "balance", "data_type": "Int64", "is_nullable": True, "sensitivity": None},
            {"name": "id", "data_type": "String", "is_nullable": False, "sensitivity": None},
        ]

    def test_available_columns_fallback_preserves_descriptions_for_source_projection(self):
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        table = DataWarehouseTable.objects.create(
            name="billing_customer",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/data/*",
            columns={"account_id": {"clickhouse": "String"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="billing_customer",
            team=self.team,
            source=source,
            table=table,
            should_sync=True,
            status=ExternalDataSchema.Status.COMPLETED,
        )

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/")

        assert response.status_code == 200, response.json()
        assert response.json()["available_columns"] == [
            {"name": "account_id", "data_type": "String", "is_nullable": False, "sensitivity": None}
        ]
        assert response.json()["source_column_metadata_available"] is False

    @parameterized.expand(
        [
            ("stale_column_dropped", ["email", "total"], ["email", "total", "id"], 200, ["email", "id"]),
            ("only_stale_column_left", ["total"], ["total"], 400, ["total"]),
            ("new_unknown_column_rejected", ["total"], ["email", "nope"], 400, ["total"]),
        ]
    )
    def test_enabled_columns_save_drops_stored_columns_the_source_lost(
        self,
        _name: str,
        stored: list[str],
        sent: list[str],
        expected_status: int,
        expected_enabled_columns: list[str],
    ):
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        schema = ExternalDataSchema.objects.create(
            name="customers",
            team=self.team,
            source=source,
            enabled_columns=stored,
            sync_type_config={
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "integer", "is_nullable": False},
                        {"name": "email", "data_type": "text", "is_nullable": True},
                    ]
                }
            },
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}", data={"enabled_columns": sent}
        )

        assert response.status_code == expected_status, response.json()
        schema.refresh_from_db()
        assert schema.enabled_columns == expected_enabled_columns

    def test_enabled_columns_rejected_without_source_metadata_for_source_projection(self):
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        schema = ExternalDataSchema.objects.create(name="customers", team=self.team, source=source)

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data={"enabled_columns": ["account_id"]},
        )

        assert response.status_code == 400
        assert "Pull new schemas" in str(response.json())

    def test_unchanged_enabled_columns_do_not_block_unrelated_update_without_source_metadata(self):
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        schema = ExternalDataSchema.objects.create(
            name="customers", team=self.team, source=source, enabled_columns=["account_id"], should_sync=True
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data={"enabled_columns": ["account_id"], "should_sync": False},
        )

        assert response.status_code == 200, response.json()
        schema.refresh_from_db()
        assert schema.should_sync is False

    def test_empty_enabled_columns_rejected(self):
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        schema = ExternalDataSchema.objects.create(name="customers", team=self.team, source=source)

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}", data={"enabled_columns": []}
        )

        assert response.status_code == 400, response.json()
        assert "Select at least one column" in str(response.json())

    @parameterized.expand(
        [
            # source_type, expected — column selection is available for every registered source
            # (SQL projects in its SELECT, others drop before the Delta write).
            (ExternalDataSourceType.POSTGRES, True),
            (ExternalDataSourceType.SNOWFLAKE, True),
            (ExternalDataSourceType.CLICKHOUSE, True),
            (ExternalDataSourceType.HUBSPOT, True),
            (ExternalDataSourceType.STRIPE, True),
            (ExternalDataSourceType.PADDLE, True),
            (ExternalDataSourceType.ZENDESK, True),
        ]
    )
    def test_source_supports_column_selection_flag(self, source_type: ExternalDataSourceType, expected: bool):
        source = ExternalDataSource.objects.create(team=self.team, source_type=source_type)

        response = self.client.get(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
        )
        assert response.status_code == 200, response.json()
        assert response.json()["supports_column_selection"] is expected

    @parameterized.expand(
        [
            ("stripe_non_revenue_table", ExternalDataSourceType.STRIPE, "Payout", ["id", "status", "description"]),
            ("paddle_customers", ExternalDataSourceType.PADDLE, "customers", ["id", "email", "status"]),
            ("zendesk_tickets", ExternalDataSourceType.ZENDESK, "tickets", ["id", "subject", "status"]),
        ]
    )
    def test_managed_schema_sources_accept_enabled_and_masked_columns(
        self, _name: str, source_type: ExternalDataSourceType, schema_name: str, columns: list[str]
    ):
        source = ExternalDataSource.objects.create(team=self.team, source_type=source_type)
        schema = ExternalDataSchema.objects.create(
            name=schema_name,
            team=self.team,
            source=source,
            sync_type_config={
                "schema_metadata": {
                    "columns": [{"name": col, "data_type": "string", "is_nullable": True} for col in columns]
                }
            },
        )
        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"enabled_columns": columns[:2], "masked_columns": [columns[1]]},
            )
        assert response.status_code == 200, response.json()
        schema.refresh_from_db()
        assert schema.enabled_columns == columns[:2]
        assert schema.masked_columns == [columns[1]]

    def test_paddle_connector_required_columns_exposed_and_enforced(self):
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.PADDLE)
        schema = ExternalDataSchema.objects.create(
            name="customer_credit_balances",
            team=self.team,
            source=source,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "schema_metadata": {
                    "columns": [
                        {"name": "customer_id", "data_type": "string", "is_nullable": False},
                        {"name": "currency_code", "data_type": "string", "is_nullable": False},
                        {"name": "balance", "data_type": "string", "is_nullable": True},
                    ]
                }
            },
        )

        detail = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/").json()
        assert detail["required_columns"] == ["customer_id", "currency_code"]

        exclude_customer_id = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data={"enabled_columns": ["currency_code", "balance"]},
        )
        assert exclude_customer_id.status_code == 400
        assert "customer_id" in str(exclude_customer_id.json())

        mask_customer_id = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data={"masked_columns": ["customer_id"]},
        )
        assert mask_customer_id.status_code == 400

        keep_required = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data={"enabled_columns": ["customer_id", "currency_code"]},
        )
        assert keep_required.status_code == 200, keep_required.json()
        schema.refresh_from_db()
        assert schema.enabled_columns == ["customer_id", "currency_code"]

    def test_stripe_revenue_analytics_protects_required_columns_when_enabled_and_allows_pii(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        charge_cols = ["id", "created", "customer", "invoice", "currency", "amount_captured", "status", "receipt_email"]
        charge = ExternalDataSchema.objects.create(
            name="Charge",
            team=self.team,
            source=source,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "schema_metadata": {
                    "columns": [{"name": col, "data_type": "string", "is_nullable": True} for col in charge_cols]
                }
            },
        )
        customer_cols = ["id", "created", "name", "email", "phone", "address", "metadata"]
        customer = ExternalDataSchema.objects.create(
            name="Customer",
            team=self.team,
            source=source,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "schema_metadata": {
                    "columns": [{"name": col, "data_type": "string", "is_nullable": True} for col in customer_cols]
                }
            },
        )

        detail = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/{charge.id}/").json()
        assert set(detail["revenue_analytics_protected_columns"]) == {
            "id",
            "created",
            "customer",
            "invoice",
            "currency",
            "amount_captured",
            "status",
        }

        exclude_required = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{charge.id}",
            data={"enabled_columns": ["id", "created", "customer", "invoice", "currency", "status"]},
        )
        assert exclude_required.status_code == 400
        assert "amount_captured" in str(exclude_required.json())

        mask_required = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{charge.id}",
            data={"masked_columns": ["currency"]},
        )
        assert mask_required.status_code == 400
        assert "currency" in str(mask_required.json())

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
        ):
            drop_and_mask_pii = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{customer.id}",
                data={"enabled_columns": ["id", "created", "email"], "masked_columns": ["email"]},
            )
            mask_charge_pii = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{charge.id}",
                data={"masked_columns": ["receipt_email"]},
            )
        assert drop_and_mask_pii.status_code == 200, drop_and_mask_pii.json()
        assert mask_charge_pii.status_code == 200, mask_charge_pii.json()

        source.revenue_analytics_config_safe.enabled = False
        source.revenue_analytics_config_safe.save()

        detail_disabled = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/{charge.id}/").json()
        assert detail_disabled["revenue_analytics_protected_columns"] == []

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
        ):
            unlocked = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{charge.id}",
                data={"enabled_columns": ["id", "created", "currency"], "masked_columns": ["currency"]},
            )
        assert unlocked.status_code == 200, unlocked.json()

        # Simulate a concurrent request enabling Revenue Analytics right before `_save_merging_sync_type_config`
        # acquires the shared source lock: the locked re-check must reject excluding `amount_captured`.
        original_source_lock = ExternalDataSource.objects.select_for_update
        flipped = False

        def enable_ra_before_lock(*args: Any, **kwargs: Any) -> Any:
            nonlocal flipped
            if not flipped:
                flipped = True
                source.revenue_analytics_config_safe.enabled = True
                source.revenue_analytics_config_safe.save()
            return original_source_lock(*args, **kwargs)

        with mock.patch.object(ExternalDataSource.objects, "select_for_update", side_effect=enable_ra_before_lock):
            raced = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{charge.id}",
                data={"enabled_columns": ["id", "created", "customer"]},
            )
        assert raced.status_code == 400
        assert "amount_captured" in str(raced.json())
        charge.refresh_from_db()
        assert charge.enabled_columns == ["id", "created", "currency"]

    def test_stripe_available_columns_fallback_uses_raw_physical_names(self) -> None:
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.STRIPE)
        table = DataWarehouseTable.objects.create(
            name="stripe_charge",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/data/*",
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "created": {"clickhouse": "Int64"},
                "customer": {"clickhouse": "Nullable(String)"},
                "_dlt_id": {"clickhouse": "String"},
            },
        )
        schema = ExternalDataSchema.objects.create(
            name="Charge", team=self.team, source=source, table=table, should_sync=True
        )

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/")
        assert response.status_code == 200, response.json()
        by_name = {col["name"]: col for col in response.json()["available_columns"]}
        assert set(by_name) == {"id", "created", "customer"}
        assert by_name["created"]["hogql_name"] == "created_at"
        assert by_name["customer"]["hogql_name"] == "customer_id"
        assert "hogql_name" not in by_name["id"]

        schema.sync_type_config = {
            "schema_metadata": {
                "columns": [
                    {"name": "id", "data_type": "string", "is_nullable": False},
                    {"name": "created", "data_type": "int64", "is_nullable": False},
                    {"name": "customer", "data_type": "string", "is_nullable": True},
                ]
            }
        }
        schema.save(update_fields=["sync_type_config"])

        from_metadata = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/")
        assert from_metadata.status_code == 200, from_metadata.json()
        meta_by_name = {col["name"]: col for col in from_metadata.json()["available_columns"]}
        assert meta_by_name["created"]["hogql_name"] == "created_at"
        assert meta_by_name["customer"]["hogql_name"] == "customer_id"
        assert "hogql_name" not in meta_by_name["id"]

    def test_stripe_source_detail_preloads_schema_masks_without_extra_table_queries(self) -> None:
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.STRIPE)
        for schema_name, table_name in (("Charge", "stripe_charge"), ("Customer", "stripe_customer")):
            table = DataWarehouseTable.objects.create(
                name=table_name,
                format="DeltaS3Wrapper",
                team=self.team,
                url_pattern=f"https://bucket.s3/{table_name}/*",
                external_data_source=source,
                columns={
                    "id": {"clickhouse": "String"},
                    "created": {"clickhouse": "Int64"},
                },
            )
            ExternalDataSchema.objects.create(
                name=schema_name, team=self.team, source=source, table=table, should_sync=True
            )

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/")

        assert response.status_code == 200, response.json()
        masked_fallback_queries = [
            q["sql"]
            for q in queries
            if q["sql"].lstrip().lower().startswith('select "posthog_externaldataschema"."masked_columns" from')
        ]
        assert masked_fallback_queries == []

    @parameterized.expand(["Discount", "CustomerPaymentMethodHistory"])
    def test_stripe_webhook_only_schema_rejects_masked_columns(self, schema_name: str) -> None:
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.STRIPE)
        schema = ExternalDataSchema.objects.create(
            name=schema_name,
            team=self.team,
            source=source,
            sync_type=ExternalDataSchema.SyncType.WEBHOOK,
            sync_type_config={
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "customer", "data_type": "string", "is_nullable": True},
                    ]
                }
            },
        )

        masked_resp = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data={"masked_columns": ["customer"]},
        )
        assert masked_resp.status_code == 400
        assert "webhook-only" in str(masked_resp.json())

        selected_resp = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data={"enabled_columns": ["id"]},
        )
        assert selected_resp.status_code == 200, selected_resp.json()

    def test_deselecting_column_clears_stored_column_statistics(self) -> None:
        from products.warehouse_sources.backend.models.column_statistics import WarehouseColumnStatistics

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.STRIPE)
        table = DataWarehouseTable.objects.create(
            name="stripe_customer",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/data/*",
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "created": {"clickhouse": "Int64"},
                "email": {"clickhouse": "Nullable(String)"},
            },
        )
        schema = ExternalDataSchema.objects.create(
            name="Customer",
            team=self.team,
            source=source,
            table=table,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "created", "data_type": "int64", "is_nullable": False},
                        {"name": "email", "data_type": "string", "is_nullable": True},
                    ]
                }
            },
        )
        for col, bound in (("id", "cus_1"), ("created", "1700000000"), ("email", "alice@example.com")):
            WarehouseColumnStatistics.objects.for_team(self.team.pk).create(
                team=self.team, table=table, column_name=col, min_value=bound, max_value=bound, has_min_max=True
            )

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"enabled_columns": ["id", "created"]},
            )
        assert response.status_code == 200, response.json()
        remaining = set(
            WarehouseColumnStatistics.objects.for_team(self.team.pk)
            .filter(table=table)
            .values_list("column_name", flat=True)
        )
        assert remaining == {"id", "created"}

    def test_deselecting_column_invalidates_downstream_materialized_views(self) -> None:
        from datetime import timedelta

        from django.utils import timezone

        from products.data_modeling.backend.facade.api import saved_query_blocked_by_mask_rebuild
        from products.data_modeling.backend.facade.models import DataModelingJob, DataWarehouseSavedQuery

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.STRIPE)
        source_table = DataWarehouseTable.objects.create(
            name="stripe_customer",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/customer/*",
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "created": {"clickhouse": "Int64"},
                "email": {"clickhouse": "Nullable(String)"},
            },
        )
        schema = ExternalDataSchema.objects.create(
            name="Customer",
            team=self.team,
            source=source,
            table=source_table,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "created", "data_type": "int64", "is_nullable": False},
                        {"name": "email", "data_type": "string", "is_nullable": True},
                    ]
                }
            },
        )
        backing_table = DataWarehouseTable.objects.create(
            name="stripe.customer_revenue_view",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/matview/*",
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="stripe.customer_revenue_view",
            query={"kind": "HogQLQuery", "query": "SELECT id, email FROM stripe.customer"},
            external_tables=["stripe_customer"],
            is_materialized=True,
            table=backing_table,
            last_run_at=timezone.now(),
        )
        in_flight_job = DataModelingJob.objects.create(team=self.team, saved_query=saved_query)

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"enabled_columns": ["id", "created"]},
            )
        assert response.status_code == 200, response.json()

        saved_query.refresh_from_db()
        backing_table.refresh_from_db()
        source_table.refresh_from_db()
        schema.refresh_from_db()
        assert "email" not in (source_table.columns or {})
        assert saved_query.table_id is None
        assert backing_table.deleted is True
        assert "materialization_invalidated_at" in (schema.sync_type_config or {})
        assert saved_query_blocked_by_mask_rebuild(self.team.pk, saved_query.id, str(in_flight_job.id)) is True

        post_deselect_job = DataModelingJob.objects.create(team=self.team, saved_query=saved_query)
        DataModelingJob.objects.filter(id=post_deselect_job.id).update(created_at=timezone.now() + timedelta(seconds=1))
        assert saved_query_blocked_by_mask_rebuild(self.team.pk, saved_query.id, str(post_deselect_job.id)) is False

    def test_empty_mask_rebuild_retires_old_queryable_snapshot(self) -> None:
        from django.conf import settings
        from django.utils import timezone

        from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
        from products.warehouse_sources.backend.models.column_statistics import WarehouseColumnStatistics
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.load import (
            retire_table_for_empty_mask_rebuild,
        )

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.STRIPE)
        source_table = DataWarehouseTable.objects.create(
            name="stripe_customer",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/customer/*",
            queryable_folder="customer__query_a",
            row_count=42,
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="Customer",
            team=self.team,
            source=source,
            table=source_table,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "mask_rebuild_pending": True,
                "mask_rebuild_generation": 2,
                "query_folder_state": {"customer__query": {"active": "customer__query_a"}},
            },
        )
        WarehouseColumnStatistics.objects.for_team(self.team.pk).create(
            team=self.team,
            table=source_table,
            column_name="email",
            min_value="a@example.com",
            max_value="z@example.com",
        )
        backing_table = DataWarehouseTable.objects.create(
            name="stripe.customer_revenue_view",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/matview/*",
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="stripe.customer_revenue_view",
            query={"kind": "HogQLQuery", "query": "SELECT id, email FROM stripe.customer"},
            external_tables=["stripe_customer"],
            is_materialized=True,
            table=backing_table,
            last_run_at=timezone.now(),
        )

        mock_s3 = mock.MagicMock()
        base = f"{settings.BUCKET_URL}/{schema.folder_path()}"
        mock_s3.ls.return_value = [
            f"{base}/customer",
            f"{base}/customer__query_a",
            f"{base}/customer__query_b",
            f"{base}/other_table",
        ]
        stale_schema_snapshot = ExternalDataSchema(
            id=schema.id, team_id=schema.team_id, sync_type_config=dict(schema.sync_type_config)
        )
        with mock.patch("products.data_warehouse.backend.facade.api.get_s3_client", return_value=mock_s3):
            retire_table_for_empty_mask_rebuild(schema, "Customer", expected_mask_generation=1)
        mock_s3.rm.assert_not_called()
        schema.refresh_from_db()
        assert schema.sync_type_config.get("mask_rebuild_pending") is True

        with mock.patch("products.data_warehouse.backend.facade.api.get_s3_client", return_value=mock_s3):
            retire_table_for_empty_mask_rebuild(schema, "Customer", expected_mask_generation=2)

        mock_s3.rm.assert_called_once_with(
            [f"{base}/customer", f"{base}/customer__query_a", f"{base}/customer__query_b"], recursive=True
        )
        source_table.refresh_from_db()
        schema.refresh_from_db()
        saved_query.refresh_from_db()
        backing_table.refresh_from_db()
        assert source_table.deleted is False
        assert source_table.queryable_folder is None
        assert source_table.row_count == 0
        assert schema.table_id == source_table.id
        assert "mask_rebuild_pending" not in (schema.sync_type_config or {})
        assert "last_mask_rebuild_at" in (schema.sync_type_config or {})
        assert "customer__query" not in (schema.sync_type_config or {}).get("query_folder_state", {})
        assert WarehouseColumnStatistics.objects.for_team(self.team.pk).filter(table=source_table).count() == 0
        assert saved_query.table_id is None
        assert backing_table.deleted is True

        source_table.queryable_folder = "customer__query_fresh"
        source_table.row_count = 10
        source_table.save(update_fields=["queryable_folder", "row_count"])
        mock_s3.rm.reset_mock()
        with mock.patch("products.data_warehouse.backend.facade.api.get_s3_client", return_value=mock_s3):
            retire_table_for_empty_mask_rebuild(stale_schema_snapshot, "Customer", expected_mask_generation=2)
        mock_s3.rm.assert_not_called()
        source_table.refresh_from_db()
        assert source_table.queryable_folder == "customer__query_fresh"
        assert source_table.row_count == 10

    def test_masking_column_invalidates_downstream_materialized_views(self) -> None:
        from datetime import timedelta

        from django.utils import timezone

        from products.data_modeling.backend.facade.api import saved_query_blocked_by_mask_rebuild
        from products.data_modeling.backend.facade.models import DataModelingJob, DataWarehouseSavedQuery
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.load import (
            _invalidate_masked_materializations_for_schema,
        )

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.STRIPE)
        source_table = DataWarehouseTable.objects.create(
            name="stripe_customer",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/customer/*",
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "created": {"clickhouse": "Int64"},
                "email": {"clickhouse": "Nullable(String)"},
            },
        )
        schema = ExternalDataSchema.objects.create(
            name="Customer",
            team=self.team,
            source=source,
            table=source_table,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "created", "data_type": "int64", "is_nullable": False},
                        {"name": "email", "data_type": "string", "is_nullable": True},
                    ]
                }
            },
        )
        backing_table = DataWarehouseTable.objects.create(
            name="stripe.customer_revenue_view",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/matview/*",
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="stripe.customer_revenue_view",
            query={"kind": "HogQLQuery", "query": "SELECT id, email FROM stripe.customer"},
            external_tables=["stripe_customer"],
            is_materialized=True,
            table=backing_table,
            last_run_at=timezone.now(),
        )
        downstream_backing_table = DataWarehouseTable.objects.create(
            name="stripe.customer_summary_view",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/matview_summary/*",
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        downstream_saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="stripe.customer_summary_view",
            query={"kind": "HogQLQuery", "query": "SELECT id, email FROM stripe.customer_revenue_view"},
            external_tables=["stripe.customer_revenue_view"],
            is_materialized=True,
            table=downstream_backing_table,
            last_run_at=timezone.now(),
        )
        in_flight_job = DataModelingJob.objects.create(team=self.team, saved_query=saved_query)

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"masked_columns": ["email"]},
            )
        assert response.status_code == 200, response.json()

        saved_query.refresh_from_db()
        backing_table.refresh_from_db()
        downstream_saved_query.refresh_from_db()
        downstream_backing_table.refresh_from_db()
        schema.refresh_from_db()
        assert saved_query.table_id is None
        assert saved_query.is_materialized is True
        assert backing_table.deleted is True
        assert downstream_saved_query.table_id is None
        assert downstream_backing_table.deleted is True
        assert schema.sync_type_config.get("mask_rebuild_pending") is True
        assert saved_query_blocked_by_mask_rebuild(self.team.pk, saved_query.id, str(in_flight_job.id)) is True

        mid_rebuild_table = DataWarehouseTable.objects.create(
            name="stripe.customer_revenue_view_mid",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/matview2/*",
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        saved_query.table = mid_rebuild_table
        saved_query.save(update_fields=["table"])

        _invalidate_masked_materializations_for_schema(schema, expected_mask_generation=None)
        schema.refresh_from_db()
        assert schema.sync_type_config.get("mask_rebuild_pending") is True

        _invalidate_masked_materializations_for_schema(
            schema, expected_mask_generation=schema.sync_type_config.get("mask_rebuild_generation")
        )

        saved_query.refresh_from_db()
        mid_rebuild_table.refresh_from_db()
        schema.refresh_from_db()
        assert saved_query.table_id is None
        assert mid_rebuild_table.deleted is True
        assert "mask_rebuild_pending" not in (schema.sync_type_config or {})
        assert "last_mask_rebuild_at" in (schema.sync_type_config or {})
        assert saved_query_blocked_by_mask_rebuild(self.team.pk, saved_query.id, str(in_flight_job.id)) is True

        post_rebuild_job = DataModelingJob.objects.create(team=self.team, saved_query=saved_query)
        DataModelingJob.objects.filter(id=post_rebuild_job.id).update(created_at=timezone.now() + timedelta(seconds=1))
        assert saved_query_blocked_by_mask_rebuild(self.team.pk, saved_query.id, str(post_rebuild_job.id)) is False

    def test_masking_column_invalidates_warehouse_link_dependent_models(self) -> None:
        from django.utils import timezone

        from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
        from products.data_tools.backend.facade.models import DataWarehouseJoin

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.STRIPE)
        source_table = DataWarehouseTable.objects.create(
            name="stripe_customer",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/customer/*",
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "created": {"clickhouse": "Int64"},
                "email": {"clickhouse": "Nullable(String)"},
            },
        )
        schema = ExternalDataSchema.objects.create(
            name="Customer",
            team=self.team,
            source=source,
            table=source_table,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "created", "data_type": "int64", "is_nullable": False},
                        {"name": "email", "data_type": "string", "is_nullable": True},
                    ]
                }
            },
        )
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="events",
            source_table_key="distinct_id",
            joining_table_name="stripe.customer",
            joining_table_key="id",
            field_name="customer",
        )
        linked_backing_table = DataWarehouseTable.objects.create(
            name="events_with_customer",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/linked/*",
            columns={"email": {"clickhouse": "Nullable(String)"}},
        )
        linked_model = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="events_with_customer",
            query={"kind": "HogQLQuery", "query": "SELECT e.customer.email FROM events AS e"},
            external_tables=[],
            is_materialized=True,
            table=linked_backing_table,
            last_run_at=timezone.now(),
        )
        unrelated_backing_table = DataWarehouseTable.objects.create(
            name="events_only",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/unrelated/*",
            columns={"event": {"clickhouse": "String"}},
        )
        unrelated_model = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="events_only",
            query={"kind": "HogQLQuery", "query": "SELECT event FROM events"},
            external_tables=[],
            is_materialized=True,
            table=unrelated_backing_table,
            last_run_at=timezone.now(),
        )
        other_table = DataWarehouseTable.objects.create(
            name="other_orders",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/other_orders/*",
            columns={"customer": {"clickhouse": "String"}},
        )
        same_field_unrelated_backing_table = DataWarehouseTable.objects.create(
            name="other_orders_customers",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/other_orders_customers/*",
            columns={"customer": {"clickhouse": "String"}},
        )
        same_field_unrelated_model = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="other_orders_customers",
            query={"kind": "HogQLQuery", "query": f"SELECT customer FROM {other_table.name}"},
            external_tables=[other_table.name],
            is_materialized=True,
            table=same_field_unrelated_backing_table,
            last_run_at=timezone.now(),
        )

        assert "stripe.customer" in linked_model.get_s3_tables()

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"masked_columns": ["email"]},
            )
        assert response.status_code == 200, response.json()

        linked_model.refresh_from_db()
        linked_backing_table.refresh_from_db()
        unrelated_model.refresh_from_db()
        unrelated_backing_table.refresh_from_db()
        same_field_unrelated_model.refresh_from_db()
        same_field_unrelated_backing_table.refresh_from_db()
        assert linked_model.table_id is None
        assert linked_backing_table.deleted is True
        assert unrelated_model.table_id == unrelated_backing_table.id
        assert unrelated_backing_table.deleted is False
        assert same_field_unrelated_model.table_id == same_field_unrelated_backing_table.id
        assert same_field_unrelated_backing_table.deleted is False

        orders_table = DataWarehouseTable.objects.create(
            name="shop_orders",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/shop_orders/*",
            columns={"id": {"clickhouse": "String"}, "customer_id": {"clickhouse": "String"}},
        )
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="events",
            source_table_key="distinct_id",
            joining_table_name=orders_table.name,
            joining_table_key="id",
            field_name="order",
        )
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name=orders_table.name,
            source_table_key="customer_id",
            joining_table_name="stripe.customer",
            joining_table_key="id",
            field_name="customer",
        )
        chained_backing_table = DataWarehouseTable.objects.create(
            name="events_with_order_customer",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/chained/*",
            columns={"email": {"clickhouse": "Nullable(String)"}},
        )
        chained_model = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="events_with_order_customer",
            query={"kind": "HogQLQuery", "query": "SELECT e.order.customer.email FROM events AS e"},
            external_tables=[],
            is_materialized=True,
            table=chained_backing_table,
            last_run_at=timezone.now(),
        )
        unresolvable_origin_backing_table = DataWarehouseTable.objects.create(
            name="broken_events_customer_model",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/broken_origin/*",
            columns={"email": {"clickhouse": "Nullable(String)"}},
        )
        unresolvable_origin_model = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="broken_events_customer_model",
            query={"kind": "HogQLQuery", "query": "SELECT e.customer.email, nonexistent_col FROM events AS e"},
            external_tables=[],
            is_materialized=True,
            table=unresolvable_origin_backing_table,
            last_run_at=timezone.now(),
        )
        unresolvable_unrelated_backing_table = DataWarehouseTable.objects.create(
            name="broken_unrelated_customer_model",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/broken_unrelated/*",
            columns={"email": {"clickhouse": "Nullable(String)"}},
        )
        unresolvable_unrelated_model = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="broken_unrelated_customer_model",
            query={"kind": "HogQLQuery", "query": "SELECT d.customer.email FROM missing_deleted_table AS d"},
            external_tables=[],
            is_materialized=True,
            table=unresolvable_unrelated_backing_table,
            last_run_at=timezone.now(),
        )
        linked_rebuilt_table = DataWarehouseTable.objects.create(
            name="events_with_customer_rebuilt",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/linked_rebuilt/*",
            columns={"email": {"clickhouse": "Nullable(String)"}},
        )
        linked_model.table = linked_rebuilt_table
        linked_model.save(update_fields=["table"])
        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
        ):
            deselect_response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"enabled_columns": ["id", "created"]},
            )
        assert deselect_response.status_code == 200, deselect_response.json()
        linked_model.refresh_from_db()
        chained_model.refresh_from_db()
        unresolvable_origin_model.refresh_from_db()
        unresolvable_unrelated_model.refresh_from_db()
        same_field_unrelated_model.refresh_from_db()
        assert linked_model.table_id is None
        assert chained_model.table_id is None
        assert unresolvable_origin_model.table_id is None
        assert unresolvable_unrelated_model.table_id == unresolvable_unrelated_backing_table.id
        assert same_field_unrelated_model.table_id == same_field_unrelated_backing_table.id

    def test_trino_model_stays_blocked_until_masked_source_lands_in_trino(self) -> None:
        from datetime import timedelta

        from django.utils import timezone

        from products.data_modeling.backend.facade.api import (
            saved_query_blocked_for_trino_by_mask_rebuild,
            trino_invalidated_saved_query_ids,
        )
        from products.data_modeling.backend.facade.models import (
            DataModelingJob,
            DataModelingJobEngine,
            DataModelingJobStatus,
            DataWarehouseSavedQuery,
        )
        from products.managed_warehouse.backend.facade.contracts import (
            ManagedWarehouseSourceJobStatus,
            ManagedWarehouseSourceJobUpdate,
            ManagedWarehouseSourceJobWorkflow,
        )
        from products.managed_warehouse.backend.facade.testing import record_source_job_state
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.load import (
            _invalidate_masked_materializations_for_schema,
        )

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.STRIPE)
        source_table = DataWarehouseTable.objects.create(
            name="stripe_customer",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/customer/*",
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="Customer",
            team=self.team,
            source=source,
            table=source_table,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "email", "data_type": "string", "is_nullable": True},
                    ]
                }
            },
        )
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="stripe.customer_revenue_view",
            query={"kind": "HogQLQuery", "query": "SELECT id, email FROM stripe.customer"},
            external_tables=["stripe_customer"],
            is_materialized=True,
        )
        child_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="stripe.customer_revenue_child",
            query={"kind": "HogQLQuery", "query": "SELECT id, email FROM `stripe.customer_revenue_view`"},
            external_tables=["stripe.customer_revenue_view"],
            is_materialized=True,
        )

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"masked_columns": ["email"]},
            )
        assert response.status_code == 200, response.json()
        schema.refresh_from_db()

        pre_s3_job = DataModelingJob.objects.create(
            team=self.team, saved_query=saved_query, engine=DataModelingJobEngine.MANAGED_WAREHOUSE
        )
        assert trino_invalidated_saved_query_ids(self.team.pk, [saved_query.id, child_query.id]) == {
            saved_query.id,
            child_query.id,
        }
        assert saved_query_blocked_for_trino_by_mask_rebuild(self.team.pk, saved_query.id, str(pre_s3_job.id)) is True

        _invalidate_masked_materializations_for_schema(schema)
        schema.refresh_from_db()
        assert trino_invalidated_saved_query_ids(self.team.pk, [saved_query.id, child_query.id]) == {
            saved_query.id,
            child_query.id,
        }
        assert saved_query_blocked_for_trino_by_mask_rebuild(self.team.pk, saved_query.id, str(pre_s3_job.id)) is True

        trino_started_at = timezone.now() + timedelta(seconds=2)
        trino_finished_at = timezone.now() + timedelta(seconds=5)
        # A completed Gigahog shadow import must not unblock models reading the primary DuckLake catalog.
        record_source_job_state(
            ManagedWarehouseSourceJobUpdate(
                team_id=self.team.pk,
                schema_ids=[schema.id],
                source_job_id="src-shadow-1",
                attempt_id="shadow-attempt-1",
                workflow_type=ManagedWarehouseSourceJobWorkflow.REGISTER_GIGAHOG,
                status=ManagedWarehouseSourceJobStatus.COMPLETED,
                started_at=trino_started_at,
                finished_at=trino_finished_at,
            )
        )
        shadow_only_job = DataModelingJob.objects.create(
            team=self.team,
            saved_query=saved_query,
            engine=DataModelingJobEngine.MANAGED_WAREHOUSE,
        )
        DataModelingJob.objects.filter(id=shadow_only_job.id).update(
            created_at=trino_finished_at + timedelta(seconds=1)
        )
        assert (
            saved_query_blocked_for_trino_by_mask_rebuild(self.team.pk, saved_query.id, str(shadow_only_job.id)) is True
        )

        record_source_job_state(
            ManagedWarehouseSourceJobUpdate(
                team_id=self.team.pk,
                schema_ids=[schema.id],
                source_job_id="src-job-1",
                attempt_id="attempt-1",
                workflow_type=ManagedWarehouseSourceJobWorkflow.REGISTER,
                status=ManagedWarehouseSourceJobStatus.COMPLETED,
                started_at=trino_started_at,
                finished_at=trino_finished_at,
            )
        )
        assert saved_query_blocked_for_trino_by_mask_rebuild(self.team.pk, saved_query.id, str(pre_s3_job.id)) is True
        assert trino_invalidated_saved_query_ids(self.team.pk, [saved_query.id, child_query.id]) == {
            saved_query.id,
            child_query.id,
        }

        # Child Trino build starting after the source landed, but before its materialized parent rebuilt in Trino,
        # must stay blocked so it cannot copy the parent's unmasked Trino rows.
        child_before_parent_job = DataModelingJob.objects.create(
            team=self.team,
            saved_query=child_query,
            engine=DataModelingJobEngine.MANAGED_WAREHOUSE,
        )
        DataModelingJob.objects.filter(id=child_before_parent_job.id).update(
            created_at=trino_finished_at + timedelta(seconds=1)
        )
        assert (
            saved_query_blocked_for_trino_by_mask_rebuild(self.team.pk, child_query.id, str(child_before_parent_job.id))
            is True
        )

        parent_finished_at = trino_finished_at + timedelta(seconds=4)
        post_trino_job = DataModelingJob.objects.create(
            team=self.team,
            saved_query=saved_query,
            engine=DataModelingJobEngine.MANAGED_WAREHOUSE,
            status=DataModelingJobStatus.COMPLETED,
        )
        DataModelingJob.objects.filter(id=post_trino_job.id).update(
            created_at=trino_finished_at + timedelta(seconds=1),
            last_run_at=parent_finished_at,
        )
        assert (
            saved_query_blocked_for_trino_by_mask_rebuild(self.team.pk, saved_query.id, str(post_trino_job.id)) is False
        )
        assert (
            saved_query_blocked_for_trino_by_mask_rebuild(self.team.pk, child_query.id, str(child_before_parent_job.id))
            is True
        )
        assert trino_invalidated_saved_query_ids(self.team.pk, [saved_query.id, child_query.id]) == {child_query.id}

        child_after_parent_job = DataModelingJob.objects.create(
            team=self.team,
            saved_query=child_query,
            engine=DataModelingJobEngine.MANAGED_WAREHOUSE,
            status=DataModelingJobStatus.COMPLETED,
        )
        DataModelingJob.objects.filter(id=child_after_parent_job.id).update(
            created_at=parent_finished_at + timedelta(seconds=1),
            last_run_at=parent_finished_at + timedelta(seconds=3),
        )
        assert (
            saved_query_blocked_for_trino_by_mask_rebuild(self.team.pk, child_query.id, str(child_after_parent_job.id))
            is False
        )
        assert trino_invalidated_saved_query_ids(self.team.pk, [saved_query.id, child_query.id]) == set()

        # Subsequent ordinary source syncs without mask/projection changes must not move the cutoff
        # or drop already-sanitized downstream Trino models.
        later_started_at = trino_finished_at + timedelta(hours=1)
        later_finished_at = later_started_at + timedelta(seconds=10)
        record_source_job_state(
            ManagedWarehouseSourceJobUpdate(
                team_id=self.team.pk,
                schema_ids=[schema.id],
                source_job_id="src-job-2",
                attempt_id="attempt-2",
                workflow_type=ManagedWarehouseSourceJobWorkflow.REGISTER,
                status=ManagedWarehouseSourceJobStatus.COMPLETED,
                started_at=later_started_at,
                finished_at=later_finished_at,
            )
        )
        assert trino_invalidated_saved_query_ids(self.team.pk, [saved_query.id, child_query.id]) == set()
        assert (
            saved_query_blocked_for_trino_by_mask_rebuild(self.team.pk, saved_query.id, str(post_trino_job.id)) is False
        )
        assert (
            saved_query_blocked_for_trino_by_mask_rebuild(self.team.pk, child_query.id, str(child_after_parent_job.id))
            is False
        )

    def test_newly_masked_columns_are_hidden_until_matching_rebuild_generation_finishes(self) -> None:
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.load import (
            _invalidate_masked_materializations_for_schema,
        )

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.STRIPE)
        source_table = DataWarehouseTable.objects.create(
            name="stripe_customer",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/customer/*",
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "created": {"clickhouse": "Int64"},
                "email": {"clickhouse": "Nullable(String)"},
                "phone": {"clickhouse": "Nullable(String)"},
            },
        )
        schema = ExternalDataSchema.objects.create(
            name="Customer",
            team=self.team,
            source=source,
            table=source_table,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "created", "data_type": "int64", "is_nullable": False},
                        {"name": "email", "data_type": "string", "is_nullable": True},
                        {"name": "phone", "data_type": "string", "is_nullable": True},
                    ]
                }
            },
        )

        from posthog.schema import HogQLQuery

        from posthog.hogql_queries.hogql_query_runner import HogQLQueryRunner

        assert "email" in source_table.hogql_definition().fields
        assert "phone" in source_table.hogql_definition().fields
        pre_mask_cache_key = HogQLQueryRunner(
            query=HogQLQuery(query="SELECT email FROM stripe.customer"), team=self.team
        ).get_cache_key()

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"masked_columns": ["email"]},
            )
        assert response.status_code == 200, response.json()
        schema.refresh_from_db()
        assert schema.sync_type_config.get("mask_rebuild_pending") is True
        assert schema.sync_type_config.get("pending_masked_columns") == ["email"]

        pending_mask_cache_key = HogQLQueryRunner(
            query=HogQLQuery(query="SELECT email FROM stripe.customer"), team=self.team
        ).get_cache_key()
        assert pending_mask_cache_key != pre_mask_cache_key

        from posthog.hogql.database.s3_table import DataWarehouseTable as HogQLDataWarehouseTable

        paused_def = source_table.hogql_definition()
        assert isinstance(paused_def, HogQLDataWarehouseTable)
        assert "email" not in paused_def.fields
        assert "email" not in (paused_def.structure or "")
        assert "id" in paused_def.fields
        assert "phone" in paused_def.fields
        assert "email" in {col["name"] for col in source_table.get_user_facing_columns(raw_names=True)}

        # A stale rebuild generation must not expose the newly masked column.
        _invalidate_masked_materializations_for_schema(schema, expected_mask_generation=999)
        schema.refresh_from_db()
        assert "email" not in source_table.hogql_definition().fields

        # Completing the matching rebuild generation exposes the now-masked column again.
        _invalidate_masked_materializations_for_schema(
            schema, expected_mask_generation=schema.sync_type_config.get("mask_rebuild_generation")
        )
        schema.refresh_from_db()
        assert "pending_masked_columns" not in (schema.sync_type_config or {})
        assert "email" in source_table.hogql_definition().fields
        post_rebuild_cache_key = HogQLQueryRunner(
            query=HogQLQuery(query="SELECT email FROM stripe.customer"), team=self.team
        ).get_cache_key()
        assert post_rebuild_cache_key != pending_mask_cache_key
        assert post_rebuild_cache_key != pre_mask_cache_key

        # Masking a second column hides only the newly masked column; already-rebuilt email stays readable.
        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
        ):
            second_response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"masked_columns": ["email", "phone"]},
            )
        assert second_response.status_code == 200, second_response.json()
        schema.refresh_from_db()
        assert schema.sync_type_config.get("pending_masked_columns") == ["phone"]
        second_def = source_table.hogql_definition()
        assert "email" in second_def.fields
        assert "phone" not in second_def.fields

        # Removing masks keeps already-masked columns readable while waiting for the plaintext rebuild.
        _invalidate_masked_materializations_for_schema(
            schema, expected_mask_generation=schema.sync_type_config.get("mask_rebuild_generation")
        )
        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
        ):
            unmask_response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"masked_columns": []},
            )
        assert unmask_response.status_code == 200, unmask_response.json()
        schema.refresh_from_db()
        assert schema.sync_type_config.get("pending_masked_columns") == []
        unmask_def = source_table.hogql_definition()
        assert "email" in unmask_def.fields
        assert "phone" in unmask_def.fields

    def test_cdc_history_table_hides_pending_masks_and_retires_on_empty_rebuild(self) -> None:
        from django.conf import settings

        from posthog.hogql.database.database import _preload_active_external_data_schemas

        from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.load import (
            retire_table_for_empty_mask_rebuild,
        )

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        consolidated = DataWarehouseTable.objects.create(
            name="postgres_orders",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/orders/*",
            queryable_folder="orders__query_1",
            row_count=5,
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        history_table = DataWarehouseTable.objects.create(
            name="postgres_orders_cdc",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/orders_cdc/*",
            queryable_folder="orders_cdc__query_1",
            row_count=5,
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        history_table.mark_as_history_table(ph_naming=False)
        history_table.save(update_fields=["options"])

        schema = ExternalDataSchema.objects.create(
            name="orders",
            team=self.team,
            source=source,
            table=consolidated,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.CDC,
            sync_type_config={
                "cdc_table_mode": "both",
                "primary_key_columns": ["id"],
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "email", "data_type": "string", "is_nullable": True},
                    ]
                },
            },
        )

        assert "email" in history_table.hogql_definition().fields

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"masked_columns": ["email"]},
            )
        assert response.status_code == 200, response.json()
        schema.refresh_from_db()

        assert "email" not in history_table.hogql_definition().fields
        _preload_active_external_data_schemas([consolidated, history_table])
        assert "email" not in history_table.hogql_definition().fields
        assert "id" in history_table.hogql_definition().fields

        from products.data_modeling.backend.facade.api import saved_query_blocked_by_mask_rebuild
        from products.data_modeling.backend.facade.models import DataModelingJob, DataWarehouseSavedQuery

        history_model = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="orders_history_summary",
            query={"kind": "HogQLQuery", "query": "SELECT id, email FROM postgres_orders_cdc"},
            external_tables=["postgres_orders_cdc"],
            is_materialized=True,
        )
        history_job = DataModelingJob.objects.create(team=self.team, saved_query=history_model)
        assert saved_query_blocked_by_mask_rebuild(self.team.pk, history_model.id, str(history_job.id)) is True

        from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.load import (
            _invalidate_masked_materializations_for_schema,
        )

        # Without a confirmed CDC history reseed, finalizing the mask rebuild must keep pending masks hidden.
        _invalidate_masked_materializations_for_schema(
            schema,
            expected_mask_generation=schema.sync_type_config.get("mask_rebuild_generation"),
            history_reseeded=False,
        )
        schema.refresh_from_db()
        assert schema.sync_type_config.get("mask_rebuild_pending") is True
        assert "email" not in history_table.hogql_definition().fields

        mock_s3 = mock.MagicMock()
        base = f"{settings.BUCKET_URL}/{schema.folder_path()}"
        mock_s3.ls.return_value = [
            f"{base}/orders",
            f"{base}/orders__query_1",
            f"{base}/orders_cdc",
            f"{base}/orders_cdc__query_1",
        ]
        with mock.patch("products.data_warehouse.backend.facade.api.get_s3_client", return_value=mock_s3):
            retire_table_for_empty_mask_rebuild(
                schema, "orders", expected_mask_generation=schema.sync_type_config.get("mask_rebuild_generation")
            )
        consolidated.refresh_from_db()
        history_table.refresh_from_db()
        assert consolidated.queryable_folder is None
        assert history_table.queryable_folder is None
        assert history_table.row_count == 0

    def test_empty_mask_removal_preserves_incremental_history_table(self) -> None:
        from django.conf import settings

        from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.load import (
            retire_table_for_empty_mask_rebuild,
        )

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        consolidated = DataWarehouseTable.objects.create(
            name="postgres_events_src",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/events_src/*",
            queryable_folder="events_src__query_1",
            row_count=5,
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        history_table = DataWarehouseTable.objects.create(
            name="postgres_events_src_cdc",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/events_src_cdc/*",
            queryable_folder="events_src_cdc__query_1",
            row_count=12,
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        history_table.mark_as_history_table(ph_naming=False)
        history_table.save(update_fields=["options"])

        schema = ExternalDataSchema.objects.create(
            name="events_src",
            team=self.team,
            source=source,
            table=consolidated,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            masked_columns=["email"],
            sync_type_config={
                "incremental_field": "id",
                "incremental_field_type": "string",
                "primary_key_columns": ["id"],
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "email", "data_type": "string", "is_nullable": True},
                    ]
                },
            },
        )
        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"masked_columns": []},
            )
        assert response.status_code == 200, response.json()
        schema.refresh_from_db()

        mock_s3 = mock.MagicMock()
        base = f"{settings.BUCKET_URL}/{schema.folder_path()}"
        mock_s3.ls.return_value = [
            f"{base}/events_src",
            f"{base}/events_src__query_1",
            f"{base}/events_src_cdc",
            f"{base}/events_src_cdc__query_1",
        ]
        with mock.patch("products.data_warehouse.backend.facade.api.get_s3_client", return_value=mock_s3):
            retire_table_for_empty_mask_rebuild(
                schema, "events_src", expected_mask_generation=schema.sync_type_config.get("mask_rebuild_generation")
            )
        consolidated.refresh_from_db()
        history_table.refresh_from_db()
        assert consolidated.queryable_folder is None
        assert history_table.queryable_folder == "events_src_cdc__query_1"
        assert history_table.row_count == 12
        mock_s3.rm.assert_called_once_with([f"{base}/events_src", f"{base}/events_src__query_1"], recursive=True)

    def test_projection_revision_cache_does_not_pin_stale_digest_on_concurrent_invalidation(self) -> None:
        from products.warehouse_sources.backend.facade.api import (
            invalidate_team_warehouse_projection_revision,
            team_warehouse_projection_revision,
        )

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.STRIPE)
        table = DataWarehouseTable.objects.create(
            name="stripe_customer",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/customer/*",
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="Customer",
            team=self.team,
            source=source,
            table=table,
            should_sync=True,
            masked_columns=None,
        )
        invalidate_team_warehouse_projection_revision(self.team.pk)

        original_filter = ExternalDataSchema.objects.filter
        raced = False

        def racing_filter(*args: Any, **kwargs: Any) -> Any:
            nonlocal raced
            qs = original_filter(*args, **kwargs)
            if not raced and kwargs.get("team_id") == self.team.pk:
                raced = True
                # Evaluate the pre-mask state, then commit a mask and invalidate before cache.set runs.
                ExternalDataSchema.objects.filter(id=schema.id).update(
                    masked_columns=["email"],
                    sync_type_config={"mask_rebuild_pending": True, "mask_rebuild_generation": 1},
                )
                invalidate_team_warehouse_projection_revision(self.team.pk)
                return original_filter(id=uuid.uuid4())
            return qs

        with mock.patch.object(ExternalDataSchema.objects, "filter", side_effect=racing_filter):
            stale_read = team_warehouse_projection_revision(self.team.pk)
        assert stale_read is None
        post_mask_revision = team_warehouse_projection_revision(self.team.pk)
        assert post_mask_revision is not None

        schema.refresh_from_db()
        schema.soft_delete()
        post_delete_revision = team_warehouse_projection_revision(self.team.pk)
        assert post_delete_revision is not None
        assert post_delete_revision != post_mask_revision

    def test_switching_cdc_mode_to_consolidated_keeps_pending_mask_on_retained_history_table(self) -> None:
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.load import (
            _invalidate_masked_materializations_for_schema,
        )

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        consolidated = DataWarehouseTable.objects.create(
            name="postgres_invoices",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/invoices/*",
            queryable_folder="invoices__query_1",
            row_count=5,
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        history_table = DataWarehouseTable.objects.create(
            name="postgres_invoices_cdc",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/invoices_cdc/*",
            queryable_folder="invoices_cdc__query_1",
            row_count=5,
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        history_table.mark_as_history_table(ph_naming=False)
        history_table.save(update_fields=["options"])

        schema = ExternalDataSchema.objects.create(
            name="invoices",
            team=self.team,
            source=source,
            table=consolidated,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.CDC,
            sync_type_config={
                "cdc_table_mode": "both",
                "primary_key_columns": ["id"],
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "email", "data_type": "string", "is_nullable": True},
                    ]
                },
            },
        )

        views = "products.warehouse_sources.backend.presentation.views.external_data_schema"
        with (
            mock.patch(f"{views}.trigger_external_data_workflow"),
            mock.patch(f"{views}.external_data_workflow_exists", return_value=True),
            mock.patch(f"{views}.sync_external_data_job_workflow"),
            mock.patch(f"{views}.unpause_external_data_schedule"),
            mock.patch(f"{views}.sync_cdc_extraction_schedule"),
            mock.patch(f"{views}.ExternalDataSchemaSerializer._handle_cdc_publication_change", return_value=None),
        ):
            mask_resp = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"masked_columns": ["email"]},
            )
            assert mask_resp.status_code == 200, mask_resp.json()
            schema.refresh_from_db()
            history_table.refresh_from_db()
            assert schema.sync_type_config.get("history_pending_masks_by_table_id") == {
                str(history_table.id): ["email"]
            }
            assert "pending_masked_columns" not in (history_table.options or {})

            switch_resp = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"cdc_table_mode": "consolidated", "should_sync": True},
            )
        assert switch_resp.status_code == 200, switch_resp.json()
        schema.refresh_from_db()

        _invalidate_masked_materializations_for_schema(
            schema,
            expected_mask_generation=schema.sync_type_config.get("mask_rebuild_generation"),
            history_reseeded=False,
        )
        schema.refresh_from_db()
        history_table.refresh_from_db()
        assert "mask_rebuild_pending" not in (schema.sync_type_config or {})
        assert "email" in consolidated.hogql_definition().fields
        assert schema.sync_type_config.get("history_pending_masks_by_table_id") == {str(history_table.id): ["email"]}
        assert "email" not in history_table.hogql_definition().fields

        rename_resp = self.client.patch(
            f"/api/projects/{self.team.pk}/warehouse_tables/{history_table.id}/",
            data={"name": "renamed_invoices_history"},
            format="json",
        )
        assert rename_resp.status_code == 400
        assert "history" in str(rename_resp.json()).lower()

        options_resp = self.client.patch(
            f"/api/projects/{self.team.pk}/warehouse_tables/{history_table.id}/",
            data={"options": {}},
            format="json",
        )
        assert options_resp.status_code == 200, options_resp.json()
        history_table.refresh_from_db()
        assert "email" not in history_table.hogql_definition().fields

        # Even if a history table was renamed directly in DB, UUID-bound pending masks still hide the column.
        DataWarehouseTable.objects.filter(id=history_table.id).update(name="renamed_invoices_history")
        history_table.refresh_from_db()
        assert "email" not in history_table.hogql_definition().fields

        from products.warehouse_sources.backend.facade.api import warehouse_table_ids_with_mask_rebuild_state

        states = {state.table_id: state.pending for state in warehouse_table_ids_with_mask_rebuild_state(self.team.pk)}
        assert states.get(consolidated.id) is False
        assert states.get(history_table.id) is True

    def test_surviving_history_table_keeps_enabled_columns_after_schema_delete(self) -> None:
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        consolidated = DataWarehouseTable.objects.create(
            name="postgres_events",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/events/*",
            queryable_folder="events__query_1",
            row_count=5,
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        history_table = DataWarehouseTable.objects.create(
            name="postgres_events_cdc",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/events_cdc/*",
            queryable_folder="events_cdc__query_1",
            row_count=5,
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        history_table.mark_as_history_table(ph_naming=False)
        history_table.save(update_fields=["options"])

        schema = ExternalDataSchema.objects.create(
            name="events",
            team=self.team,
            source=source,
            table=consolidated,
            should_sync=False,
            enabled_columns=["id"],
            sync_type=ExternalDataSchema.SyncType.CDC,
            sync_type_config={"cdc_table_mode": "both", "primary_key_columns": ["id"]},
        )

        schema.soft_delete()
        assert "email" not in history_table.hogql_definition().fields
        assert "id" in history_table.hogql_definition().fields

    def test_deselecting_column_on_cdc_both_schema_prunes_and_invalidates_history_table(self) -> None:
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        consolidated = DataWarehouseTable.objects.create(
            name="postgres_profiles",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/profiles/*",
            queryable_folder="profiles__query_1",
            row_count=5,
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        history_table = DataWarehouseTable.objects.create(
            name="postgres_profiles_cdc",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/profiles_cdc/*",
            queryable_folder="profiles_cdc__query_1",
            row_count=5,
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "email": {"clickhouse": "Nullable(String)"},
                "valid_from": {"clickhouse": "DateTime64(6)"},
                "valid_to": {"clickhouse": "Nullable(DateTime64(6))"},
            },
        )
        history_table.mark_as_history_table(ph_naming=False)
        history_table.save(update_fields=["options"])

        schema = ExternalDataSchema.objects.create(
            name="profiles",
            team=self.team,
            source=source,
            table=consolidated,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.CDC,
            sync_type_config={
                "cdc_table_mode": "both",
                "primary_key_columns": ["id"],
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "email", "data_type": "string", "is_nullable": True},
                    ]
                },
            },
        )

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.data_modeling_api.invalidate_materializations_for_warehouse_table"
        ) as mock_invalidate:
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"enabled_columns": ["id"]},
            )
        assert response.status_code == 200, response.json()

        consolidated.refresh_from_db()
        history_table.refresh_from_db()
        schema.refresh_from_db()
        assert list((consolidated.columns or {}).keys()) == ["id"]
        assert set((history_table.columns or {}).keys()) == {"id", "valid_from", "valid_to"}
        assert "materialization_invalidated_at" in (schema.sync_type_config or {})
        invalidated_ids = {call.args[1] for call in mock_invalidate.call_args_list}
        assert {consolidated.id, history_table.id} <= invalidated_ids

    def test_colliding_schema_names_do_not_bypass_history_table_column_selection(self) -> None:
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        history_table = DataWarehouseTable.objects.create(
            name="postgres_orders_history",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/orders_history/*",
            queryable_folder="orders_history__query_1",
            row_count=5,
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "email": {"clickhouse": "Nullable(String)"},
                "valid_from": {"clickhouse": "Nullable(String)"},
                "_ph_valid_from": {"clickhouse": "DateTime64(6)"},
                "_ph_valid_to": {"clickhouse": "Nullable(DateTime64(6))"},
            },
        )
        history_table.mark_as_history_table(ph_naming=True)
        history_table.save(update_fields=["options"])

        owning = ExternalDataSchema.objects.create(
            name="orders",
            team=self.team,
            source=source,
            should_sync=True,
            enabled_columns=["id"],
            sync_type=ExternalDataSchema.SyncType.CDC,
            sync_type_config={"cdc_table_mode": "both", "primary_key_columns": ["id"]},
        )
        # Unsynced sibling whose name folds to the same companion table name with default enabled_columns=None.
        ExternalDataSchema.objects.create(
            name="Orders",
            team=self.team,
            source=source,
            should_sync=False,
            enabled_columns=None,
            sync_type=None,
        )

        # Legacy name-matched lookup fails closed instead of widening via the colliding sibling,
        # and drops a deselected user `valid_from` column on a ph-named history table.
        legacy_fields = history_table.hogql_definition().fields
        assert "id" in legacy_fields
        assert "_ph_valid_from" in legacy_fields
        assert "email" not in legacy_fields
        assert "valid_from" not in legacy_fields

        # Explicit history_table_id binding resolves the exact owning schema even if the sibling is constrained.
        owning.sync_type_config = {**owning.sync_type_config, "history_table_id": str(history_table.id)}
        owning.enabled_columns = ["id", "email"]
        owning.save(update_fields=["sync_type_config", "enabled_columns"])
        ExternalDataSchema.objects.filter(source=source, name="Orders").update(enabled_columns=["id"])

        bound_fields = history_table.hogql_definition().fields
        assert "id" in bound_fields
        assert "email" in bound_fields
        assert "valid_from" not in bound_fields

    def test_retained_consolidated_table_after_cdc_only_enforces_masks_and_selection(self) -> None:
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.load import (
            _invalidate_masked_materializations_for_schema,
        )

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        consolidated = DataWarehouseTable.objects.create(
            name="postgres_accounts",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/accounts/*",
            queryable_folder="accounts__query_1",
            row_count=5,
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "email": {"clickhouse": "Nullable(String)"},
                "name": {"clickhouse": "Nullable(String)"},
            },
        )
        history_table = DataWarehouseTable.objects.create(
            name="postgres_accounts_cdc",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/accounts_cdc/*",
            queryable_folder="accounts_cdc__query_1",
            row_count=5,
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "email": {"clickhouse": "Nullable(String)"},
                "name": {"clickhouse": "Nullable(String)"},
                "valid_from": {"clickhouse": "DateTime64(6)"},
                "valid_to": {"clickhouse": "Nullable(DateTime64(6))"},
            },
        )
        history_table.mark_as_history_table(ph_naming=False)
        history_table.save(update_fields=["options"])

        schema = ExternalDataSchema.objects.create(
            name="accounts",
            team=self.team,
            source=source,
            table=history_table,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.CDC,
            sync_type_config={
                "cdc_table_mode": "cdc_only",
                "primary_key_columns": ["id"],
                "retained_table_ids": [str(consolidated.id)],
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "email", "data_type": "string", "is_nullable": True},
                        {"name": "name", "data_type": "string", "is_nullable": True},
                    ]
                },
            },
        )

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.data_modeling_api.invalidate_materializations_for_warehouse_table"
        ) as mock_invalidate:
            mask_resp = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"masked_columns": ["email"]},
            )
        assert mask_resp.status_code == 200, mask_resp.json()
        schema.refresh_from_db()
        assert consolidated.id in {call.args[1] for call in mock_invalidate.call_args_list}
        assert "email" not in consolidated.hogql_definition().fields

        # Reseeding the cdc_only history table unmasks history_table but keeps email hidden on retained consolidated.
        _invalidate_masked_materializations_for_schema(
            schema,
            expected_mask_generation=schema.sync_type_config.get("mask_rebuild_generation"),
            history_reseeded=True,
        )
        assert "email" in history_table.hogql_definition().fields
        assert "email" not in consolidated.hogql_definition().fields

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.data_modeling_api.invalidate_materializations_for_warehouse_table"
        ) as mock_invalidate:
            select_resp = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"enabled_columns": ["id"]},
            )
        assert select_resp.status_code == 200, select_resp.json()
        consolidated.refresh_from_db()
        assert list((consolidated.columns or {}).keys()) == ["id"]
        assert "name" not in consolidated.hogql_definition().fields
        assert consolidated.id in {call.args[1] for call in mock_invalidate.call_args_list}

    def test_changing_incremental_field_invalidates_projection_and_cache(self) -> None:
        from products.warehouse_sources.backend.facade.api import team_warehouse_projection_revision

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        table = DataWarehouseTable.objects.create(
            name="postgres_tickets",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/tickets/*",
            queryable_folder="tickets__query_1",
            row_count=5,
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "name": {"clickhouse": "Nullable(String)"},
                "updated_at": {"clickhouse": "DateTime64(6)"},
            },
        )
        schema = ExternalDataSchema.objects.create(
            name="tickets",
            team=self.team,
            source=source,
            table=table,
            should_sync=False,
            enabled_columns=["id", "name"],
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            sync_type_config={
                "primary_key_columns": ["id"],
                "incremental_field": "updated_at",
                "incremental_field_type": "datetime",
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "name", "data_type": "string", "is_nullable": True},
                        {"name": "updated_at", "data_type": "datetime", "is_nullable": False},
                        {"name": "created_at", "data_type": "datetime", "is_nullable": False},
                    ]
                },
            },
        )

        before_rev = team_warehouse_projection_revision(self.team.pk)
        assert before_rev is not None
        assert "updated_at" in table.hogql_definition().fields

        with (
            mock.patch.object(DataWarehouseTable, "get_max_value_for_column", return_value="2026-01-01T00:00:00Z"),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.data_modeling_api.invalidate_materializations_for_warehouse_table"
            ) as mock_invalidate,
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"incremental_field": "created_at", "incremental_field_type": "datetime"},
            )
        assert response.status_code == 200, response.json()

        table.refresh_from_db()
        schema.refresh_from_db()
        assert set((table.columns or {}).keys()) == {"id", "name"}
        assert "updated_at" not in table.hogql_definition().fields
        assert "materialization_invalidated_at" in (schema.sync_type_config or {})
        assert table.id in {call.args[1] for call in mock_invalidate.call_args_list}
        after_rev = team_warehouse_projection_revision(self.team.pk)
        assert after_rev is not None and after_rev != before_rev

    def test_live_only_case_distinct_column_selection_changes_projection_revision(self) -> None:
        from products.warehouse_sources.backend.facade.api import team_warehouse_projection_revision

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        schema = ExternalDataSchema.objects.create(
            name="live_contacts",
            team=self.team,
            source=source,
            table=None,
            should_sync=False,
            live_query_enabled=True,
            enabled_columns=["id", "Email"],
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "enabled_columns_are_source_names": True,
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "integer", "is_nullable": False},
                        {"name": "Email", "data_type": "text", "is_nullable": True},
                        {"name": "email", "data_type": "text", "is_nullable": True},
                    ]
                },
            },
        )

        before_rev = team_warehouse_projection_revision(self.team.pk)
        assert before_rev is not None

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data={"enabled_columns": ["id", "email"]},
        )
        assert response.status_code == 200, response.json()

        schema.refresh_from_db()
        assert schema.sync_type_config["column_selection_generation"] == 1
        after_rev = team_warehouse_projection_revision(self.team.pk)
        assert after_rev is not None
        assert after_rev != before_rev

    def test_mask_dropping_history_table_invalidates_join_linked_materialized_model(self) -> None:
        from datetime import timedelta

        from django.utils import timezone

        from products.data_modeling.backend.facade.api import (
            saved_query_blocked_by_mask_rebuild,
            saved_query_blocked_for_trino_by_mask_rebuild,
            trino_invalidated_saved_query_ids,
        )
        from products.data_modeling.backend.facade.models import DataModelingJob, DataWarehouseSavedQuery
        from products.data_tools.backend.facade.models import DataWarehouseJoin

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        consolidated = DataWarehouseTable.objects.create(
            name="postgres_customers",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/customers/*",
            queryable_folder="customers__query_1",
            row_count=5,
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        history_table = DataWarehouseTable.objects.create(
            name="postgres_customers_cdc",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/customers_cdc/*",
            queryable_folder="customers_cdc__query_1",
            row_count=5,
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        history_table.mark_as_history_table(ph_naming=False)
        history_table.save(update_fields=["options"])

        schema = ExternalDataSchema.objects.create(
            name="customers",
            team=self.team,
            source=source,
            table=consolidated,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "history_table_id": str(history_table.id),
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "text", "is_nullable": False},
                        {"name": "email", "data_type": "text", "is_nullable": True},
                    ]
                },
            },
        )
        join = DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="events",
            source_table_key="distinct_id",
            joining_table_name="postgres_customers_cdc",
            joining_table_key="id",
            field_name="customer_history",
        )
        backing_table = DataWarehouseTable.objects.create(
            name="events_with_customer_history",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/events_with_customer_history/*",
            columns={"email": {"clickhouse": "Nullable(String)"}},
        )
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="events_with_customer_history",
            query={"kind": "HogQLQuery", "query": "SELECT e.customer_history.email FROM events AS e"},
            external_tables=[],
            is_materialized=True,
            table=backing_table,
            last_run_at=timezone.now(),
        )
        in_flight_job = DataModelingJob.objects.create(
            team=self.team,
            saved_query=saved_query,
            status=DataModelingJob.Status.RUNNING,
        )
        DataModelingJob.objects.filter(id=in_flight_job.id).update(created_at=timezone.now() - timedelta(minutes=2))

        from products.warehouse_sources.backend.facade import api as ws_facade_api

        original_invalidate_rev = ws_facade_api.invalidate_team_warehouse_projection_revision
        table_ids_at_cache_invalidation: list[uuid.UUID | None] = []

        def record_model_state_on_cache_invalidation(team_id: int) -> None:
            table_ids_at_cache_invalidation.append(
                DataWarehouseSavedQuery.objects.values_list("table_id", flat=True).get(id=saved_query.id)
            )
            original_invalidate_rev(team_id)

        with (
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.cdc.history_table._delete_history_files"
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
            ),
            mock.patch.object(
                ws_facade_api,
                "invalidate_team_warehouse_projection_revision",
                side_effect=record_model_state_on_cache_invalidation,
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"masked_columns": ["email"], "drop_history_table": True},
            )
        assert response.status_code == 200, response.json()
        assert table_ids_at_cache_invalidation
        assert all(tid is None for tid in table_ids_at_cache_invalidation)

        join.refresh_from_db()
        history_table.refresh_from_db()
        saved_query.refresh_from_db()
        backing_table.refresh_from_db()
        assert join.deleted is True
        assert history_table.deleted is True
        assert saved_query.table_id is None
        assert backing_table.deleted is True

        # Even after the history table and its join are soft-deleted, the persisted per-model cutoff
        # still blocks an in-flight job from relinking or publishing unmasked rows.
        assert saved_query_blocked_by_mask_rebuild(self.team.pk, saved_query.id, str(in_flight_job.id)) is True
        assert (
            saved_query_blocked_for_trino_by_mask_rebuild(self.team.pk, saved_query.id, str(in_flight_job.id)) is True
        )
        assert trino_invalidated_saved_query_ids(self.team.pk, [saved_query.id]) == {saved_query.id}

        post_drop_job = DataModelingJob.objects.create(
            team=self.team,
            saved_query=saved_query,
            status=DataModelingJob.Status.RUNNING,
        )
        DataModelingJob.objects.filter(id=post_drop_job.id).update(created_at=timezone.now() + timedelta(minutes=2))
        assert saved_query_blocked_by_mask_rebuild(self.team.pk, saved_query.id, str(post_drop_job.id)) is False
        assert (
            saved_query_blocked_for_trino_by_mask_rebuild(self.team.pk, saved_query.id, str(post_drop_job.id)) is False
        )

    def test_colliding_column_normalization_uses_source_mapping_and_fails_closed_without_it(self) -> None:
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        table = DataWarehouseTable.objects.create(
            name="postgres_contacts",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/contacts/*",
            queryable_folder="contacts__query_1",
            row_count=5,
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "_email": {"clickhouse": "Nullable(String)"},
                "email": {"clickhouse": "Nullable(String)"},
            },
        )
        schema = ExternalDataSchema.objects.create(
            name="contacts",
            team=self.team,
            source=source,
            table=table,
            should_sync=False,
            enabled_columns=["id", "Email"],
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "Email", "data_type": "string", "is_nullable": True},
                        {"name": "email", "data_type": "string", "is_nullable": True},
                    ]
                }
            },
        )

        # Without a recorded source-to-storage mapping, colliding columns fail closed rather than exposing `email`.
        unmapped_fields = table.hogql_definition().fields
        assert "id" in unmapped_fields
        assert "email" not in unmapped_fields
        assert "_email" not in unmapped_fields

        # With the recorded source-to-storage mapping, selecting "Email" exposes `_email` and hides `email`.
        schema.sync_type_config = {
            **schema.sync_type_config,
            "column_source_names": {"id": "id", "_email": "Email", "email": "email"},
        }
        schema.save(update_fields=["sync_type_config"])

        mapped_fields = table.hogql_definition().fields
        assert "id" in mapped_fields
        assert "_email" in mapped_fields
        assert "email" not in mapped_fields

        # Selecting lowercase "email" exposes `email` and hides `_email`.
        schema.enabled_columns = ["id", "email"]
        schema.save(update_fields=["enabled_columns"])
        lower_fields = table.hogql_definition().fields
        assert "id" in lower_fields
        assert "email" in lower_fields
        assert "_email" not in lower_fields

        # A storage column flagged ambiguous after a conflicting incremental merge stays hidden until full rebuild.
        schema.sync_type_config = {
            **schema.sync_type_config,
            "ambiguous_storage_columns": ["email"],
        }
        schema.save(update_fields=["sync_type_config"])
        ambiguous_fields = table.hogql_definition().fields
        assert "id" in ambiguous_fields
        assert "email" not in ambiguous_fields
        assert "_email" not in ambiguous_fields

    def test_available_columns_exposes_source_names_and_resolves_or_rejects_alias_selections(self) -> None:
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.STRIPE)
        table = DataWarehouseTable.objects.create(
            name="stripe_contacts_aliases",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/contacts_aliases/*",
            queryable_folder="contacts_aliases__query_1",
            row_count=5,
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "email": {"clickhouse": "Nullable(String)"},
                "_email": {"clickhouse": "Nullable(String)"},
            },
        )
        # Legacy schema where `observe_and_project_table` recorded normalized storage names (`email`, `_email`)
        # and the user deselected `_email` -> saved `enabled_columns = ["id", "email"]`.
        schema = ExternalDataSchema.objects.create(
            name="contacts_aliases",
            team=self.team,
            source=source,
            table=table,
            should_sync=False,
            enabled_columns=["id", "email"],
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "column_source_names": {"id": "id", "email": "Email", "_email": "email"},
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "email", "data_type": "string", "is_nullable": True},
                        {"name": "_email", "data_type": "string", "is_nullable": True},
                    ]
                },
            },
        )

        # HogQL resolves the legacy alias-based selection against the snapshot mapping: exposes `email`
        # (source `Email`) and hides `_email` (deselected source `email`).
        legacy_fields = table.hogql_definition().fields
        assert "id" in legacy_fields
        assert "email" in legacy_fields
        assert "_email" not in legacy_fields

        # The schema API translates legacy metadata to exact source identifiers and exposes storage names
        # only as `hogql_name` display labels, while returning resolved `enabled_columns` for the picker.
        get_response = self.client.get(f"/api/projects/{self.team.id}/external_data_schemas/{schema.id}/")
        assert get_response.status_code == 200, get_response.json()
        available_by_name = {col["name"]: col for col in get_response.json()["available_columns"]}
        assert set(available_by_name) == {"id", "Email", "email"}
        assert available_by_name["Email"]["hogql_name"] == "email"
        assert available_by_name["email"]["hogql_name"] == "_email"
        assert get_response.json()["enabled_columns"] == ["id", "Email"]

        # Mixed ambiguous alias PATCH (`["id", "email", "_email"]`) is rejected.
        ambiguous_patch = self.client.patch(
            f"/api/projects/{self.team.id}/external_data_schemas/{schema.id}/",
            {"enabled_columns": ["id", "email", "_email"]},
            format="json",
        )
        assert ambiguous_patch.status_code == 400, ambiguous_patch.json()

        # Switching a legacy storage-alias selection `["id", "email"]` (meaning source `Email`) to exact
        # source column `["id", "email"]` (meaning source `email`, stored at `_email`) submits the same
        # raw list but MUST still prune `email` (source `Email`) and stamp invalidation.
        same_raw_switch_table = DataWarehouseTable.objects.create(
            name="stripe_contacts_aliases_switch",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/contacts_aliases_switch/*",
            queryable_folder="contacts_aliases_switch__query_1",
            row_count=5,
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "email": {"clickhouse": "Nullable(String)"},
                "_email": {"clickhouse": "Nullable(String)"},
            },
        )
        same_raw_switch_schema = ExternalDataSchema.objects.create(
            name="contacts_aliases_switch",
            team=self.team,
            source=source,
            table=same_raw_switch_table,
            should_sync=False,
            enabled_columns=["id", "email"],
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "column_source_names": {"id": "id", "email": "Email", "_email": "email"},
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "email", "data_type": "string", "is_nullable": True},
                        {"name": "_email", "data_type": "string", "is_nullable": True},
                    ]
                },
            },
        )
        switch_response = self.client.patch(
            f"/api/projects/{self.team.id}/external_data_schemas/{same_raw_switch_schema.id}/",
            {"enabled_columns": ["id", "email"]},
            format="json",
        )
        assert switch_response.status_code == 200, switch_response.json()
        same_raw_switch_schema.refresh_from_db()
        assert same_raw_switch_schema.sync_type_config.get("enabled_columns_are_source_names") is True
        assert same_raw_switch_schema.sync_type_config.get("materialization_invalidated_at") is not None
        same_raw_switch_table.refresh_from_db()
        assert set(same_raw_switch_table.columns or {}) == {"id", "_email"}
        assert "_email" in same_raw_switch_table.hogql_definition().fields
        assert "email" not in same_raw_switch_table.hogql_definition().fields

        # Submitting exact source identifier `["id", "Email"]` succeeds, marks source-identifier space,
        # and keeps `_email` hidden in HogQL.
        patch_response = self.client.patch(
            f"/api/projects/{self.team.id}/external_data_schemas/{schema.id}/",
            {"enabled_columns": ["id", "Email"]},
            format="json",
        )
        assert patch_response.status_code == 200, patch_response.json()
        schema.refresh_from_db()
        assert schema.enabled_columns == ["id", "Email"]
        assert schema.sync_type_config.get("enabled_columns_are_source_names") is True
        table.refresh_from_db()
        assert set(table.columns or {}) == {"id", "email"}
        assert "email" in table.hogql_definition().fields
        assert "_email" not in table.hogql_definition().fields

        # Whitespace-padded source identifiers (e.g. " email " vs "email") must not be trimmed on save.
        ws_table = DataWarehouseTable.objects.create(
            name="stripe_contacts_ws",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/contacts_ws/*",
            queryable_folder="contacts_ws__query_1",
            row_count=5,
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "email": {"clickhouse": "Nullable(String)"},
                "_email": {"clickhouse": "Nullable(String)"},
            },
        )
        ws_schema = ExternalDataSchema.objects.create(
            name="contacts_ws",
            team=self.team,
            source=source,
            table=ws_table,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "column_source_names": {"id": "id", "_email": " email ", "email": "email"},
                "schema_metadata": {
                    "observed_source_names": True,
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": " email ", "data_type": "string", "is_nullable": True, "storage_name": "_email"},
                        {"name": "email", "data_type": "string", "is_nullable": True},
                    ],
                },
            },
        )
        ws_patch = self.client.patch(
            f"/api/projects/{self.team.id}/external_data_schemas/{ws_schema.id}/",
            {"enabled_columns": ["id", " email "]},
            format="json",
        )
        assert ws_patch.status_code == 200, ws_patch.json()
        ws_schema.refresh_from_db()
        assert ws_schema.enabled_columns == ["id", " email "]
        ws_table.refresh_from_db()
        assert set(ws_table.columns or {}) == {"id", "_email"}
        assert "_email" in ws_table.hogql_definition().fields
        assert "email" not in ws_table.hogql_definition().fields

    def test_pending_mask_hides_prefixed_storage_alias_and_suppresses_bounds(self) -> None:
        from products.warehouse_sources.backend.models.column_statistics import (
            WarehouseColumnStatistics,
            clear_masked_column_bounds,
            masked_stat_columns_by_table,
        )

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        table = DataWarehouseTable.objects.create(
            name="postgres_contacts_mask",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/contacts_mask/*",
            queryable_folder="contacts_mask__query_1",
            row_count=5,
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "_email": {"clickhouse": "Nullable(String)"},
                "email": {"clickhouse": "Nullable(String)"},
            },
        )
        schema = ExternalDataSchema.objects.create(
            name="contacts_mask",
            team=self.team,
            source=source,
            table=table,
            should_sync=False,
            enabled_columns=["id", "Email", "email"],
            masked_columns=["Email"],
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "mask_rebuild_pending": True,
                "pending_masked_columns": ["Email"],
                "column_source_names": {"id": "id", "_email": "Email", "email": "email"},
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "Email", "data_type": "string", "is_nullable": True},
                        {"name": "email", "data_type": "string", "is_nullable": True},
                    ]
                },
            },
        )
        WarehouseColumnStatistics.objects.for_team(self.team.pk).create(
            team=self.team,
            table=table,
            column_name="_email",
            min_value="a@example.com",
            max_value="z@example.com",
            has_min_max=True,
        )
        WarehouseColumnStatistics.objects.for_team(self.team.pk).create(
            team=self.team,
            table=table,
            column_name="email",
            min_value="other@example.com",
            max_value="other2@example.com",
            has_min_max=True,
        )

        # With column_source_names, pending mask on "Email" hides `_email` while leaving unmasked `email` visible.
        fields = table.hogql_definition().fields
        assert "id" in fields
        assert "_email" not in fields
        assert "email" in fields

        masked_stats = masked_stat_columns_by_table(self.team.pk, [table.id])
        assert "_email" in masked_stats[table.id]
        assert "email" not in masked_stats[table.id]

        # Even if Postgres later dropped lowercase `email`, `_email` remains hidden via column_source_names.
        schema.enabled_columns = ["id", "Email"]
        schema.sync_type_config = {
            "mask_rebuild_pending": True,
            "pending_masked_columns": ["Email"],
            "column_source_names": {"id": "id", "_email": "Email"},
            "schema_metadata": {
                "columns": [
                    {"name": "id", "data_type": "string", "is_nullable": False},
                    {"name": "Email", "data_type": "string", "is_nullable": True},
                ]
            },
        }
        schema.save(update_fields=["enabled_columns", "sync_type_config"])
        dropped_fields = table.hogql_definition().fields
        assert "id" in dropped_fields
        assert "_email" not in dropped_fields

        # Clearing bounds with column_source_names wipes `_email` while keeping unmasked `email` bounds intact.
        clear_masked_column_bounds(
            self.team.pk,
            table.id,
            ["Email"],
            column_source_names={"id": "id", "_email": "Email", "email": "email"},
        )
        alias_stat = WarehouseColumnStatistics.objects.for_team(self.team.pk).get(table=table, column_name="_email")
        plain_stat = WarehouseColumnStatistics.objects.for_team(self.team.pk).get(table=table, column_name="email")
        assert alias_stat.has_min_max is False
        assert alias_stat.min_value is None
        assert plain_stat.has_min_max is True

        # Without column_source_names (legacy snapshot), `_email` fails closed while `"Email"` is pending mask rebuild.
        schema.enabled_columns = None
        schema.sync_type_config = {
            "mask_rebuild_pending": True,
            "pending_masked_columns": ["Email"],
        }
        schema.save(update_fields=["enabled_columns", "sync_type_config"])
        legacy_fields = table.hogql_definition().fields
        assert "id" in legacy_fields
        assert "_email" not in legacy_fields
        assert "email" not in legacy_fields
        legacy_masked_stats = masked_stat_columns_by_table(self.team.pk, [table.id])
        assert "_email" in legacy_masked_stats[table.id]
        assert "email" in legacy_masked_stats[table.id]

    def test_replacing_only_synced_column_with_unsynced_column_invalidates_materializations(self) -> None:
        from products.warehouse_sources.backend.models.column_statistics import WarehouseColumnStatistics

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        table = DataWarehouseTable.objects.create(
            name="postgres_single_col",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/single_col/*",
            queryable_folder="single_col__query_1",
            row_count=5,
            external_data_source=source,
            columns={"old_col": {"clickhouse": "Nullable(String)"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="single_col",
            team=self.team,
            source=source,
            table=table,
            should_sync=False,
            enabled_columns=["old_col"],
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "schema_metadata": {
                    "columns": [
                        {"name": "old_col", "data_type": "string", "is_nullable": True},
                        {"name": "unsynced_col", "data_type": "string", "is_nullable": True},
                    ]
                }
            },
        )
        WarehouseColumnStatistics.objects.for_team(self.team.pk).create(
            team=self.team,
            table=table,
            column_name="old_col",
            min_value="secret_a",
            max_value="secret_z",
            has_min_max=True,
        )

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.data_modeling_api.invalidate_materializations_for_warehouse_table"
        ) as mock_invalidate:
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"enabled_columns": ["unsynced_col"]},
            )

        assert response.status_code == 200, response.json()
        table.refresh_from_db()
        schema.refresh_from_db()
        assert table.columns == {}
        assert "old_col" not in table.hogql_definition().fields
        assert not WarehouseColumnStatistics.objects.for_team(self.team.pk).filter(table=table).exists()
        assert "materialization_invalidated_at" in (schema.sync_type_config or {})
        assert table.id in {call.args[1] for call in mock_invalidate.call_args_list}

    def test_deleted_schema_retains_mask_rebuild_and_invalidation_guards_for_surviving_tables(self) -> None:
        from products.warehouse_sources.backend.facade.api import warehouse_table_ids_with_mask_rebuild_state

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        main_table = DataWarehouseTable.objects.create(
            name="postgres_orders_deleted_guard",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/orders_deleted_guard/*",
            queryable_folder="orders_deleted_guard__query_1",
            row_count=5,
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
            deleted=True,
        )
        history_table = DataWarehouseTable.objects.create(
            name="postgres_orders_deleted_guard_cdc",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/orders_deleted_guard_cdc/*",
            queryable_folder="orders_deleted_guard_cdc__query_1",
            row_count=5,
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        history_table.mark_as_history_table(ph_naming=True)
        history_table.save(update_fields=["options"])
        retained_table = DataWarehouseTable.objects.create(
            name="postgres_orders_deleted_guard_retained",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/orders_deleted_guard_retained/*",
            queryable_folder="orders_deleted_guard_retained__query_1",
            row_count=5,
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        ExternalDataSchema.objects.create(
            name="orders_deleted_guard",
            team=self.team,
            source=source,
            table=main_table,
            deleted=True,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.CDC,
            sync_type_config={
                "history_table_id": str(history_table.id),
                "retained_table_ids": [str(retained_table.id)],
                "history_pending_masks_by_table_id": {str(history_table.id): ["email"]},
                "materialization_invalidated_at": "2026-01-01T12:00:00+00:00",
            },
        )

        states_by_table = {state.table_id: state for state in warehouse_table_ids_with_mask_rebuild_state(self.team.pk)}
        assert main_table.id not in states_by_table
        assert history_table.id in states_by_table
        assert states_by_table[history_table.id].pending is True
        assert states_by_table[history_table.id].rebuilt_at is not None
        assert retained_table.id in states_by_table
        assert states_by_table[retained_table.id].rebuilt_at is not None

    def test_projection_edit_requires_editor_access_on_companion_history_table(self) -> None:
        from products.access_control.backend.facade.user_access_control import UserAccessControl

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        consolidated = DataWarehouseTable.objects.create(
            name="postgres_leads",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/leads/*",
            queryable_folder="leads__query_1",
            row_count=5,
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        history_table = DataWarehouseTable.objects.create(
            name="postgres_leads_cdc",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/leads_cdc/*",
            queryable_folder="leads_cdc__query_1",
            row_count=5,
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "email": {"clickhouse": "Nullable(String)"},
                "valid_from": {"clickhouse": "DateTime64(6)"},
                "valid_to": {"clickhouse": "Nullable(DateTime64(6))"},
            },
        )
        history_table.mark_as_history_table(ph_naming=False)
        history_table.save(update_fields=["options"])

        schema = ExternalDataSchema.objects.create(
            name="leads",
            team=self.team,
            source=source,
            table=consolidated,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.CDC,
            sync_type_config={
                "cdc_table_mode": "both",
                "primary_key_columns": ["id"],
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "email", "data_type": "string", "is_nullable": True},
                    ]
                },
            },
        )

        def _access_level(_self: Any, obj: Any) -> str:
            if getattr(obj, "id", None) == history_table.id:
                return "viewer"
            return "editor"

        with mock.patch.object(UserAccessControl, "get_user_access_level", new=_access_level):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"enabled_columns": ["id"]},
            )

        assert response.status_code == 403
        consolidated.refresh_from_db()
        history_table.refresh_from_db()
        schema.refresh_from_db()
        assert "email" in (consolidated.columns or {})
        assert "email" in (history_table.columns or {})
        assert schema.enabled_columns is None

    def test_hogql_definition_enforces_current_enabled_columns(self) -> None:
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.STRIPE)
        table = DataWarehouseTable.objects.create(
            name="stripe_customer",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/customer/*",
            queryable_folder="customer__query_1",
            row_count=5,
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        ExternalDataSchema.objects.create(
            name="Customer",
            team=self.team,
            source=source,
            table=table,
            should_sync=True,
            enabled_columns=["id"],
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        # Even if stale columns remain on the table row, hogql_definition enforces enabled_columns.
        assert "email" not in table.hogql_definition().fields
        assert "id" in table.hogql_definition().fields

    def test_webhook_discovery_failure_rejects_mask_edit(self) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.SLACK,
            job_inputs={"integration_id": 1},
        )
        schema = ExternalDataSchema.objects.create(
            name="C12345",
            team=self.team,
            source=source,
            sync_type=ExternalDataSchema.SyncType.WEBHOOK,
            sync_type_config={
                "schema_metadata": {
                    "columns": [
                        {"name": "ts", "data_type": "string", "is_nullable": False},
                        {"name": "text", "data_type": "string", "is_nullable": True},
                    ]
                }
            },
        )
        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.discover_existing_schema",
            side_effect=RuntimeError("slack unavailable"),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
                data={"masked_columns": ["text"]},
            )
        assert response.status_code == 400
        assert "verify" in str(response.json()).lower()

    def test_revenuecat_events_webhook_only_rejects_masked_columns(self) -> None:
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.REVENUECAT)
        schema = ExternalDataSchema.objects.create(
            name="events",
            team=self.team,
            source=source,
            sync_type=ExternalDataSchema.SyncType.WEBHOOK,
            sync_type_config={
                "schema_metadata": {
                    "columns": [
                        {"name": "id", "data_type": "string", "is_nullable": False},
                        {"name": "app_user_id", "data_type": "string", "is_nullable": True},
                    ]
                }
            },
        )
        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data={"masked_columns": ["app_user_id"]},
        )
        assert response.status_code == 400
        assert "webhook-only" in str(response.json()).lower()


class TestExternalDataSchemaRetrieveSource(APIBaseTest):
    def _create(
        self, source_type: ExternalDataSourceType = ExternalDataSourceType.STRIPE, direct_query_enabled: bool = False
    ):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=source_type,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
            direct_query_enabled=direct_query_enabled,
        )
        schema = ExternalDataSchema.objects.create(name="Customers", team=self.team, source=source)
        return source, schema

    @parameterized.expand(
        [
            # source_type, expected supports_column_selection, expected supports_row_filters, direct_query_enabled,
            # whether the self-managed table migration made the source.
            (ExternalDataSourceType.STRIPE, True, False, False, False),
            (ExternalDataSourceType.POSTGRES, True, True, True, False),
            (ExternalDataSourceType.AMAZONS3, True, False, False, True),
        ]
    )
    def test_retrieve_includes_source_summary(
        self,
        source_type: ExternalDataSourceType,
        expected_column_selection: bool,
        expected_row_filters: bool,
        direct_query_enabled: bool,
        migrated: bool,
    ):
        source, schema = self._create(source_type=source_type, direct_query_enabled=direct_query_enabled)
        if migrated:
            source.connection_metadata = {"self_managed_migration": {"group_key": "s3/us-east-1/example-bucket"}}
            source.save(update_fields=["connection_metadata"])
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/")
        assert response.status_code == 200, response.json()
        summary = response.json()["source"]
        assert summary["id"] == str(source.id)
        assert summary["source_type"] == source_type.value
        # The schema page reads this to hide sync-history UI on direct-query sources.
        assert summary["access_method"] == source.access_method
        assert summary["supports_column_selection"] is expected_column_selection
        assert summary["supports_row_filters"] is expected_row_filters
        assert summary["direct_query_enabled"] is direct_query_enabled
        # The schema page hides "Pull new schemas" on a source that reads a whole bucket.
        assert summary["supports_table_discovery"] is not migrated
        assert "user_access_level" in summary

    @parameterized.expand(
        [
            ("pinned_and_unsynced", True, False, True),
            ("pinned_but_synced_table_set", True, True, False),
            ("no_pin", False, False, False),
        ]
    )
    def test_pending_self_managed_table(self, _name: str, pinned: bool, has_table: bool, expected: bool):
        _source, schema = self._create()
        if pinned:
            schema.sync_type_config = {
                "schema_metadata": {
                    "self_managed_table": {
                        "table_id": str(uuid.uuid4()),
                        "url_pattern": "https://example.com/a/*.parquet",
                        "format": "Parquet",
                    }
                }
            }
            schema.save()
        if has_table:
            schema.table = DataWarehouseTable.objects.create(
                name="orders", format="Parquet", team=self.team, url_pattern="https://example.com/a/*.parquet"
            )
            schema.save()

        detail = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/").json()
        listed = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/").json()["results"]

        assert detail["pending_self_managed_table"] is expected
        assert [row["pending_self_managed_table"] for row in listed] == [expected]

    def test_list_serializer_batches_pinned_table_lookups(self) -> None:
        source, _ = self._create()
        schemas = []
        expected = {}
        for index in range(3):
            table = DataWarehouseTable.objects.create(
                team=self.team, name=f"orders_{index}", format="Parquet", url_pattern="https://example.com/a/*.parquet"
            )
            schema = ExternalDataSchema.objects.create(
                team=self.team,
                source=source,
                name=table.name,
                sync_type_config={
                    "schema_metadata": {
                        "self_managed_table": {
                            "table_id": str(table.pk),
                            "url_pattern": table.url_pattern,
                            "format": table.format,
                        }
                    }
                },
            )
            schemas.append(schema)
            expected[str(schema.pk)] = table.pk
        view = ExternalDataSchemaViewset()
        view.team_id = self.team.pk

        with self.assertNumQueries(1):
            rows = view.get_serializer(schemas, many=True, context={"include_columns": False}).data

        assert {row["id"]: row["table_id"] for row in rows} == expected

    def _webhook_source(
        self,
        *,
        with_webhook: bool,
        function_inputs: dict | None = None,
        source_type: ExternalDataSourceType = ExternalDataSourceType.STRIPE,
    ) -> tuple[ExternalDataSource, list[ExternalDataSchema]]:
        source, _ = self._create(source_type)
        ExternalDataSchema.objects.filter(source=source).delete()
        schemas = [
            ExternalDataSchema.objects.create(
                name=name, team=self.team, source=source, should_sync=True, sync_type="webhook"
            )
            for name in ("Customer", "Invoice")
        ]
        if with_webhook:
            HogFunction.objects.create(
                team=self.team,
                type="warehouse_source_webhook",
                hog="return event",
                enabled=True,
                inputs_schema=[
                    {"key": "source_id", "type": "string"},
                    {"key": "schema_mapping", "type": "json"},
                    {"key": "signing_secret", "type": "string", "secret": True},
                    {"key": "signing_secrets_complete", "type": "boolean"},
                    {"key": "bypass_signature_check", "type": "boolean"},
                ],
                inputs={"source_id": {"value": str(source.pk)}, **self._resolve_routes(function_inputs, schemas)},
            )
        return source, schemas

    @staticmethod
    def _resolve_routes(function_inputs: dict | None, schemas: list[ExternalDataSchema]) -> dict:
        # Fixtures name the route target "self" to mean the first table's own id.
        inputs = dict(function_inputs or {})
        if "schema_mapping" in inputs:
            routes = inputs["schema_mapping"]["value"]
            inputs["schema_mapping"] = {
                "value": {key: str(schemas[0].id) if value == "self" else value for key, value in routes.items()}
            }
        return inputs

    @parameterized.expand([("no_webhook", False, True), ("enabled_webhook", True, False)])
    def test_retrieve_webhook_not_registered(self, _name: str, with_webhook: bool, expected: bool) -> None:
        _, schemas = self._webhook_source(with_webhook=with_webhook)

        detail = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/{schemas[0].id}/").json()

        assert detail["webhook_not_registered"] is expected

    @parameterized.expand(
        [
            ("no_webhook", False, {}, "not_registered"),
            # The webhook answers 200 and drops every delivery while the signing secret is unset.
            ("no_signing_secret", True, {"schema_mapping": {"value": {"customer": "self"}}}, "missing_inputs"),
            # With the signature check bypassed, a missing secret drops nothing.
            (
                "bypassed_signature_check",
                True,
                {"bypass_signature_check": {"value": True}, "schema_mapping": {"value": {"customer": "self"}}},
                None,
            ),
            # A table enabled after the webhook was set up has no route, so its events are dropped.
            (
                "table_not_routed",
                True,
                {"signing_secret": {"value": "whsec_1"}, "schema_mapping": {"value": {}}},
                "not_routed",
            ),
            # A route left by a deleted table of the same name points at a dead schema.
            (
                "routed_to_another_table",
                True,
                {"signing_secret": {"value": "whsec_1"}, "schema_mapping": {"value": {"customer": "old-id"}}},
                "not_routed",
            ),
            (
                "routed",
                True,
                {"signing_secret": {"value": "whsec_1"}, "schema_mapping": {"value": {"customer": "self"}}},
                None,
            ),
            # A function saves an unset input as None; Webflow's input check must not crash on it.
            ("unset_input_webflow", True, {}, "missing_inputs", ExternalDataSourceType.WEBFLOW),
        ]
    )
    def test_retrieve_webhook_issue(
        self,
        _name: str,
        with_webhook: bool,
        function_inputs: dict,
        expected: str | None,
        source_type: ExternalDataSourceType = ExternalDataSourceType.STRIPE,
    ) -> None:
        _, schemas = self._webhook_source(
            with_webhook=with_webhook, function_inputs=function_inputs, source_type=source_type
        )

        detail = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/{schemas[0].id}/").json()

        assert detail["webhook_issue"] == expected

    def test_list_serializer_looks_up_webhooks_once_for_all_sources(self) -> None:
        _, with_webhook = self._webhook_source(with_webhook=True)
        _, without_webhook = self._webhook_source(with_webhook=False)
        view = ExternalDataSchemaViewset()
        view.team_id = self.team.pk

        # One lookup for the enabled functions and one for the source types, whatever the number of sources.
        with self.assertNumQueries(2):
            rows = view.get_serializer(
                [*with_webhook, *without_webhook], many=True, context={"include_columns": False}
            ).data

        assert [row["webhook_not_registered"] for row in rows] == [False, False, True, True]
        assert [row["webhook_issue"] for row in rows] == [
            "missing_inputs",
            "missing_inputs",
            "not_registered",
            "not_registered",
        ]

    @parameterized.expand(
        [
            ("default", "", False),
            ("compact_false", "?compact=false", False),
            ("compact", "?compact=true", True),
            ("compact_with_search", "?compact=true&search=Cust", True),
        ]
    )
    def test_list_compact_shape(self, _name: str, query: str, compact: bool) -> None:
        source, schema = self._create()
        schema.status = ExternalDataSchema.Status.FAILED
        schema.should_sync = True
        schema.latest_error = "failed for key 123 " + "y" * 2000
        # Every run found nothing new, so only the check stamp exists.
        schema.last_synced_at = None
        schema.last_checked_at = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
        # A completion time, later than the stored check; it must not replace it.
        schema.sync_type_config = {"last_full_run_at": "2026-11-20T08:10:00+00:00"}
        schema.save()

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/{query}")

        assert response.status_code == status.HTTP_200_OK, response.content
        rows = response.json()["results"]
        assert len(rows) == 1
        row = rows[0]
        if compact:
            assert set(row) == {
                "id",
                "name",
                "source_id",
                "should_sync",
                "live_query_enabled",
                "sync_type",
                "status",
                "last_synced_at",
                "last_checked_at",
                "latest_error",
            }
            assert row["source_id"] == str(source.id)
            assert row["status"] == ExternalDataSchema.Status.FAILED
            assert row["latest_error"].endswith("[truncated, 2019 characters]")
            assert len(row["latest_error"]) < 600
        else:
            assert {"table", "sync_frequency", "incremental_field", "webhook_not_registered"} <= set(row)
            assert len(row["latest_error"]) > 2000
        assert row["last_synced_at"] is None
        assert row["last_checked_at"] == "2026-11-20T08:00:00Z"

    def test_last_checked_at_ignores_the_legacy_completion_stamp(self) -> None:
        # Before the column existed, a run that loaded rows stamped its start in `last_synced_at` and its
        # finish in `last_full_run_at`. Reading the finish would show that run as a later empty one.
        _, schema = self._create()
        schema.last_synced_at = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
        schema.sync_type_config = {"last_full_run_at": "2026-11-20T08:10:00+00:00"}
        schema.save()

        detail = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/").json()

        assert detail["last_checked_at"] == detail["last_synced_at"]

    def test_list_compact_rejects_invalid_flag(self) -> None:
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/?compact=nope")

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_list_compact_query_count_does_not_scale_with_failed_sources(self) -> None:
        source, schema = self._create()
        schema.latest_error = "err"
        schema.save()
        url = f"/api/environments/{self.team.pk}/external_data_schemas/?compact=true"
        self.client.get(url)  # warm

        with CaptureQueriesContext(connection) as before:
            assert self.client.get(url).status_code == status.HTTP_200_OK

        for index in range(4):
            other_source, other_schema = self._create()
            other_schema.name = f"Other {index}"
            other_schema.latest_error = f"err {index}"
            other_schema.save()

        with CaptureQueriesContext(connection) as after:
            response = self.client.get(url)
            assert response.status_code == status.HTTP_200_OK

        assert len(response.json()["results"]) == 5
        assert len(after.captured_queries) == len(before.captured_queries)

    def test_list_omits_source_summary(self):
        self._create()
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/")
        assert response.status_code == 200
        results = response.json()["results"]
        assert len(results) > 0
        assert all(item["source"] is None for item in results)

    def test_unrestricted_list_applies_pagination_before_loading_rows(self):
        source, _ = self._create()
        ExternalDataSchema.objects.bulk_create(
            [ExternalDataSchema(name=f"schema_{index}", team=self.team, source=source) for index in range(10)]
        )

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/?limit=5")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 11
        assert len(response.json()["results"]) == 5
        schema_table = ExternalDataSchema._meta.db_table
        row_queries = [
            query["sql"]
            for query in queries.captured_queries
            if f'FROM "{schema_table}"' in query["sql"]
            and f'ORDER BY "{schema_table}"."created_at" DESC' in query["sql"]
        ]
        assert row_queries
        assert all("LIMIT 5" in query for query in row_queries)

    def test_retrieve_cross_team_is_404(self):
        other_team = create_team(organization=self.organization)
        source = ExternalDataSource.objects.create(
            team=other_team, source_type=ExternalDataSourceType.STRIPE, job_inputs={}
        )
        schema = ExternalDataSchema.objects.create(name="Customers", team=other_team, source=source)
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/")
        assert response.status_code == 404


class TestExternalDataSchemaRowFilters(APIBaseTest):
    """PATCH-level validation for the row_filters field. A plain row_filters update needs no
    source DB connection or temporal schedule — it only reads the schema's discovered columns."""

    SCHEMA_METADATA = {
        "columns": [
            {"name": "id", "data_type": "integer", "is_nullable": False},
            {"name": "created_at", "data_type": "timestamp", "is_nullable": True},
            {"name": "name", "data_type": "varchar(255)", "is_nullable": True},
            {"name": "geom", "data_type": "geometry", "is_nullable": True},
        ]
    }

    def _create(self) -> ExternalDataSchema:
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={"host": "h", "port": "5432", "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        # schema_metadata is a read-only property backed by sync_type_config.
        return ExternalDataSchema.objects.create(
            name="Customers",
            team=self.team,
            source=source,
            sync_type_config={"schema_metadata": self.SCHEMA_METADATA},
        )

    def _patch(self, schema: ExternalDataSchema, row_filters: Any):
        return self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data={"row_filters": row_filters},
        )

    def test_valid_row_filters_persist(self):
        schema = self._create()
        filters = [
            {"column": "id", "operator": ">", "value": 10},
            {"column": "created_at", "operator": ">=", "value": "2026-01-01"},
        ]
        response = self._patch(schema, filters)
        assert response.status_code == 200, response.json()
        schema.refresh_from_db()
        assert schema.row_filters == filters

    @parameterized.expand(
        [
            ("enabled_columns", ["id", "name"], "enabled_columns"),
            ("row_filters", [{"column": "id", "operator": ">", "value": 10}], "row_filters"),
            # Column names only: the log must never carry a masked value or digest.
            ("masked_columns", ["name"], "masked columns"),
        ]
    )
    def test_selection_change_is_written_to_the_activity_log(self, field: str, value: Any, logged_field: str):
        schema = self._create()

        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.trigger_external_data_workflow"
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}", data={field: value}
            )
        assert response.status_code == 200, response.json()

        log = ActivityLog.objects.get(scope="ExternalDataSchema", item_id=str(schema.id), activity="updated")
        assert log.user == self.user
        assert log.detail is not None
        assert [c for c in log.detail["changes"] if c["field"] == logged_field] == [
            {"type": "ExternalDataSchema", "field": logged_field, "action": "created", "before": None, "after": value}
        ]

    def test_null_clears_row_filters(self):
        schema = self._create()
        schema.row_filters = [{"column": "id", "operator": ">", "value": 1}]
        schema.save(update_fields=["row_filters"])
        response = self._patch(schema, None)
        assert response.status_code == 200, response.json()
        schema.refresh_from_db()
        assert schema.row_filters is None

    def test_row_filters_returned_in_serializer(self):
        schema = self._create()
        filters = [{"column": "id", "operator": "<=", "value": 5}]
        schema.row_filters = filters
        schema.save(update_fields=["row_filters"])
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/")
        assert response.status_code == 200
        assert response.json()["row_filters"] == filters

    @parameterized.expand(
        [
            ("unknown_column", [{"column": "does_not_exist", "operator": ">", "value": 1}], "Unknown column"),
            ("disallowed_operator", [{"column": "id", "operator": "LIKE", "value": 1}], None),
            ("type_mismatch", [{"column": "id", "operator": ">", "value": "not-an-int"}], None),
            ("bad_date_value", [{"column": "created_at", "operator": ">", "value": "nope"}], None),
            ("unsupported_column_type", [{"column": "geom", "operator": "=", "value": "x"}], None),
        ]
    )
    def test_invalid_row_filter_rejected(self, _name, row_filters, expected_message):
        schema = self._create()
        response = self._patch(schema, row_filters)
        assert response.status_code == 400
        if expected_message:
            assert expected_message in str(response.json())

    @parameterized.expand(
        [
            ("postgres", ExternalDataSourceType.POSTGRES),
            ("mysql", ExternalDataSourceType.MYSQL),
            ("snowflake", ExternalDataSourceType.SNOWFLAKE),
        ]
    )
    def test_row_filters_rejected_for_direct_query_sources(self, _name, source_type):
        # No direct-query executor enforces row filters (they all read the table live), so accepting
        # a filter for any direct engine would silently leave excluded rows visible.
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=source_type,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"host": "h", "port": "5432", "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        schema = ExternalDataSchema.objects.create(
            name="Customers",
            team=self.team,
            source=source,
            sync_type_config={"schema_metadata": self.SCHEMA_METADATA},
        )
        response = self._patch(schema, [{"column": "id", "operator": ">", "value": 10}])
        assert response.status_code == 400
        assert "not supported for direct-query sources" in str(response.json())

    def test_row_filters_rejected_for_source_without_pushdown(self):
        # Only sources that push filters into their query (SQL WHERE) honor them — accepting a
        # filter for an API source would save it and then silently sync unfiltered rows.
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="Customers",
            team=self.team,
            source=source,
            sync_type_config={"schema_metadata": self.SCHEMA_METADATA},
        )
        response = self._patch(schema, [{"column": "id", "operator": ">", "value": 10}])
        assert response.status_code == 400
        assert "not supported for this source type" in str(response.json())

    def _create_shopify_schema(self, name: str) -> ExternalDataSchema:
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.SHOPIFY,
            job_inputs={"shopify_store_id": "store", "auth_method": {"selection": "access_token"}},
        )
        return ExternalDataSchema.objects.create(name=name, team=self.team, source=source)

    @parameterized.expand(
        [
            ("declared_column", "orders", [{"column": "created_at", "operator": ">=", "value": "2024-01-01"}], 200),
            ("other_column", "orders", [{"column": "updated_at", "operator": ">=", "value": "2024-01-01"}], 400),
            ("other_operator", "orders", [{"column": "created_at", "operator": "!=", "value": "2024-01-01"}], 400),
            (
                "schema_without_columns",
                "collections",
                [{"column": "created_at", "operator": ">=", "value": "2024-01-01"}],
                400,
            ),
        ]
    )
    def test_row_filters_limited_to_columns_the_source_declares(self, _name, schema_name, row_filters, expected):
        schema = self._create_shopify_schema(schema_name)
        response = self._patch(schema, row_filters)
        assert response.status_code == expected, response.json()
        schema.refresh_from_db()
        assert schema.row_filters == (row_filters if expected == 200 else None)

    def test_row_filter_columns_returned_in_serializer(self):
        shopify_schema = self._create_shopify_schema("orders")
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/{shopify_schema.id}/")
        assert response.json()["row_filter_columns"] == [
            {"name": "created_at", "data_type": "timestamp", "operators": [">", ">=", "<", "<="]}
        ]
        # A SQL source filters on any discovered column, which the API reports as null.
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/{self._create().id}/")
        assert response.json()["row_filter_columns"] is None

    def test_row_filters_rejected_for_cdc_schema(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={"host": "h", "port": "5432", "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        schema = ExternalDataSchema.objects.create(
            name="Customers",
            team=self.team,
            source=source,
            sync_type=ExternalDataSchema.SyncType.CDC,
            sync_type_config={"schema_metadata": self.SCHEMA_METADATA},
        )
        response = self._patch(schema, [{"column": "id", "operator": ">", "value": 10}])
        assert response.status_code == 400
        assert "not supported for CDC" in str(response.json())


class TestExternalDataSchemaResyncHistoryLimit(APIBaseTest):
    @parameterized.expand(
        [
            ("amplitude_events", ExternalDataSourceType.AMPLITUDE, "events", 30),
            ("amplitude_cohorts", ExternalDataSourceType.AMPLITUDE, "cohorts", None),
            ("stripe_customers", ExternalDataSourceType.STRIPE, "Customer", None),
        ]
    )
    def test_resync_history_limit_days_names_the_window_a_resync_restores(
        self, _name, source_type, schema_name, expected
    ):
        source = ExternalDataSource.objects.create(team=self.team, source_type=source_type, job_inputs={})
        schema = ExternalDataSchema.objects.create(name=schema_name, team=self.team, source=source)

        detail = self.client.get(f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/")
        assert detail.status_code == 200, detail.json()
        assert detail.json()["resync_history_limit_days"] == expected

        # The source page reads its schemas from the nested source payload.
        nested = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/")
        assert nested.status_code == 200, nested.json()
        assert [s["resync_history_limit_days"] for s in nested.json()["schemas"]] == [expected]


class TestMaskedColumnsError(SimpleTestCase):
    @parameterized.expand(
        [
            ("valid", ["password"], None),
            ("source_casing_of_a_known_column", ["Password"], None),
            ("unknown_column", ["does_not_exist"], "Unknown columns in masked_columns"),
            ("primary_key", ["id"], "can't be masked"),
            ("primary_key_in_another_case", ["ID"], "can't be masked"),
            ("incremental_field", ["created_at"], "can't be masked"),
            ("partition_column", ["region"], "can't be masked"),
            ("two_source_columns_fold_to_one_name", ["Email"], "collide after normalization"),
            ("direct_query_source", ["password"], "direct query", ExternalDataSourceType.POSTGRES, True),
            ("webhook_only_schema", ["password"], "webhook-only", ExternalDataSourceType.STRIPE, False, True),
            ("managed_schema_source_allowed", ["password"], None, ExternalDataSourceType.STRIPE),
            (
                "unknown_source_type",
                ["password"],
                "not supported for this source type",
                "UnknownSource",
            ),
        ]
    )
    def test_masked_columns_error(
        self,
        _name: str,
        masked_columns: list[str],
        expected: str | None,
        source_type: str = ExternalDataSourceType.POSTGRES,
        is_direct_query: bool = False,
        is_webhook_only: bool = False,
    ) -> None:
        error = masked_columns_error(
            masked_columns,
            source_type=source_type,
            is_direct_query=is_direct_query,
            source_columns=["id", "created_at", "password", "email", "Email", "region"],
            primary_key_columns=["id"],
            incremental_fields=["created_at"],
            partition_keys=["region"],
            is_webhook_only=is_webhook_only,
        )
        if expected is None:
            assert error is None
        else:
            assert error is not None and expected in error

    def test_a_mask_is_refused_while_no_columns_are_known(self) -> None:
        # A mask that matches no column hashes nothing, so the column it meant would sync in plaintext.
        error = masked_columns_error(
            ["anything"],
            source_type=ExternalDataSourceType.POSTGRES,
            is_direct_query=False,
            source_columns=[],
            primary_key_columns=None,
            incremental_fields=[],
        )
        assert error is not None and "columns are known" in error


class TestLiveQueryUnavailableReason(SimpleTestCase):
    @parameterized.expand(
        [
            ("allowed", {}, None),
            ("source_without_live_queries", {"source_serves_live_queries": False}, "live queries turned on"),
            ("engine_without_live_tables", {"engine_supports_live_tables": False}, "type of source"),
            ("row_filters", {"has_row_filters": True}, "row filters"),
            ("masked_columns", {"has_masked_columns": True}, "masked columns"),
            ("no_column_metadata", {"has_column_metadata": False}, "Pull new schemas"),
        ]
    )
    def test_live_query_unavailable_reason(self, _name: str, overrides: dict[str, bool], expected: str | None) -> None:
        inputs = {
            "source_serves_live_queries": True,
            "engine_supports_live_tables": True,
            "has_row_filters": False,
            "has_masked_columns": False,
            "has_column_metadata": True,
            **overrides,
        }

        reason = live_query_unavailable_reason(**inputs)

        if expected is None:
            assert reason is None
        else:
            assert reason is not None and expected in reason


class TestExternalDataSchemaLiveQuery(APIBaseTest):
    def _create(
        self,
        *,
        direct_query_enabled: bool = True,
        source_type: str = ExternalDataSourceType.POSTGRES,
        **schema_fields: Any,
    ) -> ExternalDataSchema:
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=source_type,
            access_method=ExternalDataSource.AccessMethod.WAREHOUSE,
            direct_query_enabled=direct_query_enabled,
            job_inputs={"host": "h", "port": "5432", "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        return ExternalDataSchema.objects.create(
            name="invoices",
            team=self.team,
            source=source,
            should_sync=False,
            sync_type_config={"schema_metadata": {"columns": [{"name": "id", "data_type": "integer"}]}},
            **schema_fields,
        )

    @parameterized.expand(
        [
            ("live_queries_on", True, ExternalDataSourceType.POSTGRES, 200),
            ("live_queries_off", False, ExternalDataSourceType.POSTGRES, 400),
            ("engine_without_live_tables", True, ExternalDataSourceType.TRINO, 400),
        ]
    )
    def test_patch_live_query_enabled(
        self, _name: str, direct_query_enabled: bool, source_type: str, expected_status: int
    ) -> None:
        schema = self._create(direct_query_enabled=direct_query_enabled, source_type=source_type)
        url = f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}"

        response = self.client.patch(url, data={"live_query_enabled": True})

        assert response.status_code == expected_status, response.json()
        schema.refresh_from_db()
        assert schema.live_query_enabled is (expected_status == 200)
        reason = self.client.get(url).json()["live_query_unavailable_reason"]
        if expected_status == 400:
            assert response.json()["attr"] == "live_query_enabled"
            assert response.json()["detail"] == reason
        else:
            assert reason is None

    def test_saving_row_filters_turns_live_queries_off(self) -> None:
        schema = self._create(live_query_enabled=True)

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data={"row_filters": [{"column": "id", "operator": ">", "value": 10}]},
        )

        assert response.status_code == 200, response.json()
        schema.refresh_from_db()
        assert schema.live_query_enabled is False

    def test_enabling_is_refused_when_the_table_changed_while_saving(self) -> None:
        from products.warehouse_sources.backend.presentation.views.external_data_schema import (
            ExternalDataSchemaSerializer,
        )

        table = DataWarehouseTable.objects.create(
            name="invoices", format="Parquet", team=self.team, url_pattern="s3://bucket/invoices/*"
        )
        schema = self._create(table=table)
        serializer = ExternalDataSchemaSerializer(
            schema,
            data={"live_query_enabled": True},
            partial=True,
            context={"team_id": self.team.pk, "post_commit_actions": []},
        )
        serializer.is_valid(raise_exception=True)
        # A concurrent data delete unlinks the table, and its access rules, after the request was checked.
        ExternalDataSchema.objects.filter(id=schema.id).update(table=None)

        with self.assertRaises(ValidationError):
            serializer.save()

        schema.refresh_from_db()
        assert schema.live_query_enabled is False


class TestExternalDataSchemaMaskedColumns(APIBaseTest):
    VIEWS = "products.warehouse_sources.backend.presentation.views.external_data_schema"
    SCHEMA_METADATA = {
        "columns": [
            {"name": "id", "data_type": "integer", "is_nullable": False},
            {"name": "created_at", "data_type": "timestamp", "is_nullable": True},
            {"name": "password", "data_type": "varchar(255)", "is_nullable": True},
            {"name": "email", "data_type": "varchar(255)", "is_nullable": True},
        ]
    }

    def _create(self, access_method: str | None = None, **schema_kwargs: Any) -> ExternalDataSchema:
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={"host": "h", "port": "5432", "database": "d", "user": "u", "password": "p", "schema": "public"},
            **({"access_method": access_method} if access_method else {}),
        )
        return ExternalDataSchema.objects.create(
            name="Customers",
            team=self.team,
            source=source,
            sync_type_config={
                "schema_metadata": self.SCHEMA_METADATA,
                "primary_key_columns": ["id"],
                "incremental_field": "created_at",
            },
            **schema_kwargs,
        )

    def _patch(self, schema: ExternalDataSchema, data: dict[str, Any]):
        return self.client.patch(f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}", data=data)

    @parameterized.expand(
        [
            ("mask_added", None, ["password"], True, True, True, [True], True),
            ("mask_removed", ["password"], [], True, True, True, [True], True),
            ("mask_swapped", ["password"], ["email"], True, True, True, [True], True),
            ("same_mask_in_another_case", ["password"], ["Password"], True, True, False, [], False),
            ("mask_added_with_no_sync_running", None, ["password"], False, True, True, [False], False),
            ("mask_added_on_a_disabled_table", None, ["password"], True, False, True, [], True),
        ]
    )
    def test_a_mask_change_resyncs_the_table(
        self,
        _name: str,
        stored: list[str] | None,
        requested: list[str],
        sync_running: bool,
        should_sync: bool,
        resets: bool,
        triggers_with_buffer_one: list[bool],
        cancels: bool,
    ) -> None:
        schema = self._create(masked_columns=stored, should_sync=should_sync)
        if sync_running:
            # The schedule skips a trigger while a sync runs, so the rebuild would wait a whole interval.
            ExternalDataJob.objects.create(
                team=self.team,
                pipeline=schema.source,
                schema=schema,
                status=ExternalDataJob.Status.RUNNING,
                workflow_id="running-workflow-id",
            )
        with (
            mock.patch(f"{self.VIEWS}.trigger_external_data_workflow") as mock_trigger,
            mock.patch(f"{self.VIEWS}.cancel_external_data_workflow") as mock_cancel,
        ):
            response = self._patch(schema, {"masked_columns": requested})

        assert response.status_code == 200, response.json()
        schema.refresh_from_db()
        # Stored under the source column's own name, which the UI compares exactly.
        assert schema.masked_columns == [column.lower() for column in requested]
        assert schema.sync_type_config.get("reset_pipeline") is (True if resets else None)
        assert mock_trigger.call_args_list == [
            mock.call(mock.ANY, buffer_one=buffer_one) for buffer_one in triggers_with_buffer_one
        ]
        assert mock_cancel.call_args_list == ([mock.call("running-workflow-id")] if cancels else [])

    # Some sources record their columns after normalization, so the metadata holds the alias too.
    @parameterized.expand([("synced_table",), ("normalized_metadata",)])
    def test_a_source_checks_masks_against_its_synced_columns(self, columns_from: str) -> None:
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.HUBSPOT)
        names = ["id", "email", "_email"]
        table = DataWarehouseTable.objects.create(
            team=self.team, name="hubspot_contacts", columns={name: {"clickhouse": "String"} for name in names}
        )
        config = (
            {"schema_metadata": {"columns": [{"name": name, "data_type": "text"} for name in names]}}
            if columns_from == "normalized_metadata"
            else {}
        )
        schema = ExternalDataSchema.objects.create(
            name="contacts", team=self.team, source=source, table=table, sync_type_config=config
        )
        with mock.patch(f"{self.VIEWS}.trigger_external_data_workflow"):
            unknown = self._patch(schema, {"masked_columns": ["phone"]})
            # `_email` is where the pipeline put the later of two colliding source columns.
            alias = self._patch(schema, {"masked_columns": ["_email"]})
            accepted = self._patch(schema, {"masked_columns": ["EMAIL"]})

        assert unknown.status_code == 400
        assert "Unknown columns" in str(unknown.json())
        assert alias.status_code == 400
        assert "renamed" in str(alias.json())
        assert accepted.status_code == 200, accepted.json()
        schema.refresh_from_db()
        assert schema.masked_columns == ["email"]

    def test_a_mask_change_clears_the_cached_bounds_of_masked_columns(self) -> None:
        table = DataWarehouseTable.objects.create(team=self.team)
        schema = self._create(table=table)
        for column in ("password", "email"):
            WarehouseColumnStatistics.objects.for_team(self.team.id).create(
                team=self.team, table=table, column_name=column, min_value="a", max_value="z", has_min_max=True
            )
        with mock.patch(f"{self.VIEWS}.trigger_external_data_workflow"):
            response = self._patch(schema, {"masked_columns": ["Password"]})

        assert response.status_code == 200, response.json()
        bounds = {
            name: (low, high)
            for name, low, high in WarehouseColumnStatistics.objects.for_team(self.team.id).values_list(
                "column_name", "min_value", "max_value"
            )
        }
        assert bounds == {"password": (None, None), "email": ("a", "z")}

    @parameterized.expand(
        [
            ("unrelated_edit", {"incremental_field": "created_at", "incremental_field_type": "datetime"}),
            ("new_mask_next_to_it", {"masked_columns": ["gone", "password"]}),
        ]
    )
    def test_a_stored_mask_on_a_column_that_left_the_source_does_not_block_edits(
        self, _name: str, data: dict[str, Any]
    ) -> None:
        schema = self._create(masked_columns=["gone"], sync_type=ExternalDataSchema.SyncType.INCREMENTAL)
        with mock.patch(f"{self.VIEWS}.trigger_external_data_workflow"):
            response = self._patch(schema, data)

        assert response.status_code == 200, response.json()

    def test_a_patch_without_the_field_keeps_the_masks(self) -> None:
        schema = self._create(masked_columns=["password"])
        with mock.patch(f"{self.VIEWS}.trigger_external_data_workflow") as mock_trigger:
            response = self._patch(schema, {"enabled_columns": ["id", "created_at", "password"]})

        assert response.status_code == 200, response.json()
        schema.refresh_from_db()
        assert schema.masked_columns == ["password"]
        assert schema.sync_type_config.get("reset_pipeline") is None
        mock_trigger.assert_not_called()

    def test_a_mask_change_on_a_disabled_table_waits_for_the_next_sync(self) -> None:
        schema = self._create(should_sync=False)
        with mock.patch(f"{self.VIEWS}.trigger_external_data_workflow") as mock_trigger:
            response = self._patch(schema, {"masked_columns": ["password"]})

        assert response.status_code == 200, response.json()
        schema.refresh_from_db()
        assert schema.sync_type_config.get("reset_pipeline") is True
        mock_trigger.assert_not_called()

    @parameterized.expand(
        [
            ("syncing", True, 1),
            ("disabled_stages_the_snapshot_in_the_save", False, 0),
            ("syncing_with_a_table_mode_change", True, 1, {"cdc_table_mode": "both"}),
        ]
    )
    def test_a_cdc_table_resets_through_a_new_snapshot(
        self, _name: str, should_sync: bool, resets: int, other_changes: dict[str, Any] | None = None
    ) -> None:
        schema = self._create(sync_type=ExternalDataSchema.SyncType.CDC, should_sync=should_sync)
        facade = "products.data_warehouse.backend.facade.api"
        with (
            mock.patch(f"{self.VIEWS}.source_type_supports_cdc", return_value=False),
            mock.patch(f"{self.VIEWS}.sync_cdc_extraction_schedule"),
            mock.patch(f"{facade}.pause_external_data_schedule") as mock_pause,
            mock.patch(f"{facade}.trigger_cdc_extraction_schedule") as mock_start_capture,
            mock.patch(f"{self.VIEWS}._reset_cdc_for_full_resnapshot") as mock_resnapshot,
            mock.patch(f"{self.VIEWS}.trigger_external_data_workflow") as mock_trigger,
        ):
            response = self._patch(schema, {"masked_columns": ["password"], **(other_changes or {})})

        assert response.status_code == 200, response.json()
        assert mock_pause.call_count == resets
        assert mock_start_capture.call_count == resets
        mock_resnapshot.assert_not_called()
        mock_trigger.assert_not_called()
        schema.refresh_from_db()
        # Saved with the mask, so capture still resets the table if the hand-over fails.
        assert ("cdc_reset_pending" in schema.sync_type_config) is should_sync
        if should_sync:
            # One staged generation: a second one would make capture take a second snapshot.
            assert schema.sync_type_config["cdc_reset_pending"]["generation"] == 1
        if not should_sync:
            assert schema.sync_type_config["cdc_mode"] == "snapshot"
            assert schema.sync_type_config["reset_pipeline"] is True
            assert schema.initial_sync_complete is False

    @parameterized.expand(
        [
            (
                "repair_staged_a_reset_that_waits_for_a_slot",
                ExternalDataSchema.SyncType.CDC,
                {"cdc_reset_pending": {"trigger": True, "awaiting_slot": True, "generation": 3}},
                [],
                {"cdc_reset_pending": {"trigger": True, "awaiting_slot": True, "generation": 4}},
            ),
            (
                "a_run_cleared_an_earlier_reset",
                ExternalDataSchema.SyncType.FULL_REFRESH,
                {},
                ["reset_pipeline"],
                {"reset_pipeline": True},
            ),
        ]
    )
    def test_a_mask_rebuild_survives_a_config_write_before_the_save(
        self,
        _name: str,
        sync_type: str,
        concurrent_updates: dict[str, Any],
        concurrent_removes: list[str],
        expected: dict[str, Any],
    ) -> None:
        schema = self._create(sync_type=sync_type, should_sync=True)
        update_sync_type_config_keys(schema.id, schema.team_id, updates={"reset_pipeline": True})
        original_save = ExternalDataSchemaSerializer._save_merging_sync_type_config

        def concurrent_write_first(serializer: ExternalDataSchemaSerializer, *args: Any) -> ExternalDataSchema:
            update_sync_type_config_keys(
                schema.id, schema.team_id, updates=concurrent_updates, removes=concurrent_removes
            )
            return original_save(serializer, *args)

        with (
            mock.patch.object(
                ExternalDataSchemaSerializer,
                "_save_merging_sync_type_config",
                autospec=True,
                side_effect=concurrent_write_first,
            ),
            mock.patch(f"{self.VIEWS}.source_type_supports_cdc", return_value=False),
            mock.patch(f"{self.VIEWS}.sync_cdc_extraction_schedule"),
            mock.patch(f"{self.VIEWS}.hand_reset_to_capture"),
            mock.patch(f"{self.VIEWS}.trigger_external_data_workflow"),
        ):
            response = self._patch(schema, {"masked_columns": ["password"]})

        assert response.status_code == 200, response.json()
        schema.refresh_from_db()
        assert {key: schema.sync_type_config.get(key) for key in expected} == expected

    def test_stale_resubmitted_mask_is_rejected_after_concurrent_mask_removal(self) -> None:
        schema = self._create(sync_type=ExternalDataSchema.SyncType.FULL_REFRESH, should_sync=True)
        ExternalDataSchema.objects.filter(pk=schema.pk).update(masked_columns=["password"])
        schema.refresh_from_db()
        original_save = ExternalDataSchemaSerializer._save_merging_sync_type_config

        def concurrent_remove_mask(serializer: ExternalDataSchemaSerializer, *args: Any) -> ExternalDataSchema:
            ExternalDataSchema.objects.filter(pk=schema.pk).update(masked_columns=[])
            return original_save(serializer, *args)

        with mock.patch.object(
            ExternalDataSchemaSerializer,
            "_save_merging_sync_type_config",
            autospec=True,
            side_effect=concurrent_remove_mask,
        ):
            response = self._patch(schema, {"masked_columns": ["password"], "sync_frequency": "1hour"})

        assert response.status_code == 400
        schema.refresh_from_db()
        assert schema.masked_columns == []

    def test_pending_column_mapping_stays_isolated_until_snapshot_pointer_switches(self) -> None:
        from asgiref.sync import async_to_sync, sync_to_async

        from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_sync import (
            PENDING_COLUMN_SOURCE_NAMES_KEY,
            validate_schema_and_update_table,
        )
        from products.warehouse_sources.backend.types import DataWarehouseTableFormat

        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.POSTGRES)
        table = DataWarehouseTable.objects.create(
            name="postgres_contacts_atomic_map",
            format=DataWarehouseTableFormat.DeltaS3Wrapper,
            team=self.team,
            url_pattern="https://bucket.s3/contacts_atomic_map/*",
            queryable_folder="contacts_atomic_map__query_1",
            row_count=5,
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "_email": {"clickhouse": "Nullable(String)"},
                "email": {"clickhouse": "Nullable(String)"},
            },
            # Even if a table editor writes a spoofed mapping into `table.options`, it must be ignored.
            options={"column_source_names": {"id": "Email", "_email": "harmless"}},
        )
        schema = ExternalDataSchema.objects.create(
            name="contacts_atomic_map",
            team=self.team,
            source=source,
            table=table,
            should_sync=True,
            masked_columns=["Email"],
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={
                "mask_rebuild_pending": True,
                "pending_masked_columns": ["Email"],
                "column_source_names": {"id": "id", "_email": "Email", "email": "email"},
                "column_source_names_by_table_id": {str(table.id): {"id": "id", "_email": "Email", "email": "email"}},
            },
        )
        job = ExternalDataJob.objects.create(
            team=self.team,
            pipeline=source,
            schema=schema,
            status=ExternalDataJob.Status.RUNNING,
        )

        # Extract stages the new mapping (after Postgres dropped lowercase `email`) without
        # mutating the active mapping before the queryable snapshot pointer switches.
        schema.sync_type_config = {
            **schema.sync_type_config,
            PENDING_COLUMN_SOURCE_NAMES_KEY: {
                str(job.id): {
                    "mapping": {"id": "id", "email": "Email"},
                    "ambiguous": [],
                    "is_full_replace": True,
                }
            },
        }
        schema.save(update_fields=["sync_type_config"])

        # While the old queryable folder is still active, `_email` must remain hidden despite spoofed `table.options`.
        pre_switch_fields = table.hogql_definition().fields
        assert "_email" not in pre_switch_fields

        with (
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_sync.database_sync_to_async_pool",
                side_effect=lambda fn: sync_to_async(fn, thread_sensitive=True),
            ),
            mock.patch.object(
                DataWarehouseTable,
                "get_columns",
                return_value={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
            ),
            mock.patch.object(DataWarehouseTable, "get_count", return_value=5),
        ):
            async_to_sync(validate_schema_and_update_table)(
                run_id=str(job.id),
                team_id=self.team.pk,
                schema_id=schema.id,
                table_schema_dict={"id": "StringDatabaseField", "email": "StringDatabaseField"},
                row_count=5,
                table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
                queryable_folder="contacts_atomic_map__query_2",
            )

        table.refresh_from_db()
        schema.refresh_from_db()
        assert table.queryable_folder == "contacts_atomic_map__query_2"
        assert schema.sync_type_config.get("column_source_names_by_table_id") == {
            str(table.id): {"id": "id", "email": "Email"}
        }
        assert schema.sync_type_config.get("column_source_names") == {"id": "id", "email": "Email"}
        assert PENDING_COLUMN_SOURCE_NAMES_KEY not in schema.sync_type_config

        # A stale in-memory table holding the pre-rebuild queryable_folder (loaded before the rebuild
        # committed) paired with the newly-loaded schema still hides `_email` via the folder-bound mapping.
        stale_table = DataWarehouseTable(
            id=table.id,
            team=self.team,
            name=table.name,
            format=table.format,
            url_pattern=table.url_pattern,
            queryable_folder="contacts_atomic_map__query_1",
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "_email": {"clickhouse": "Nullable(String)"},
                "email": {"clickhouse": "Nullable(String)"},
            },
        )
        stale_fields = stale_table.hogql_definition().fields
        assert "_email" not in stale_fields
        assert "email" in stale_fields

        # Even if the old folder's mapping was evicted, a folder mismatch rejects the newer mapping and fails closed.
        evicted_table = DataWarehouseTable(
            id=table.id,
            team=self.team,
            name=table.name,
            format=table.format,
            url_pattern=table.url_pattern,
            queryable_folder="contacts_atomic_map__query_0",
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "_email": {"clickhouse": "Nullable(String)"},
                "email": {"clickhouse": "Nullable(String)"},
            },
        )
        evicted_fields = evicted_table.hogql_definition().fields
        assert "_email" not in evicted_fields
        assert "email" not in evicted_fields

    def test_rejected_when_no_masking_key_is_set(self) -> None:
        schema = self._create()
        with mock.patch(f"{self.VIEWS}.masking_key_unavailable", return_value=True):
            response = self._patch(schema, {"masked_columns": ["password"]})

        assert response.status_code == 400
        assert "WAREHOUSE_COLUMN_MASKING_KEY" in str(response.json())

    def test_rejected_for_a_direct_query_source(self) -> None:
        schema = self._create(access_method=ExternalDataSource.AccessMethod.DIRECT)
        response = self._patch(schema, {"masked_columns": ["password"]})

        assert response.status_code == 400
        assert "direct query" in str(response.json())

    def test_rejected_on_a_synced_webhook_table(self) -> None:
        table = DataWarehouseTable.objects.create(team=self.team)
        schema = self._create(masked_columns=["password"], sync_type=ExternalDataSchema.SyncType.WEBHOOK, table=table)
        response = self._patch(schema, {"masked_columns": []})

        assert response.status_code == 400
        assert "webhook" in str(response.json())
        schema.refresh_from_db()
        assert schema.masked_columns == ["password"]

    def test_rejected_while_syncs_are_paused_for_billing(self) -> None:
        schema = self._create()
        with mock.patch(f"{self.VIEWS}.is_any_external_data_schema_paused", return_value=True):
            response = self._patch(schema, {"masked_columns": ["password"]})

        assert response.status_code == 400
        schema.refresh_from_db()
        assert schema.masked_columns is None

    @parameterized.expand(
        [
            ("mask_on_the_primary_key", {"masked_columns": ["id"]}, ExternalDataSchema.SyncType.INCREMENTAL),
            (
                "incremental_field_moved_onto_a_masked_column",
                {"incremental_field": "password"},
                ExternalDataSchema.SyncType.INCREMENTAL,
            ),
            (
                "primary_key_moved_onto_a_masked_column",
                {"primary_key_columns": ["password"]},
                ExternalDataSchema.SyncType.INCREMENTAL,
            ),
            # A CDC table keeps its stored cursor whatever the request sends for it.
            (
                "stored_cursor_with_a_null_cursor_in_the_request",
                {"masked_columns": ["created_at"], "incremental_field": None},
                ExternalDataSchema.SyncType.CDC,
            ),
            # With no stored key, a sync merges and partitions on `id`.
            (
                "mask_on_id_with_no_stored_key",
                {"masked_columns": ["id"]},
                ExternalDataSchema.SyncType.FULL_REFRESH,
                False,
            ),
        ]
    )
    def test_a_mask_never_shares_a_column_with_the_key_or_cursor(
        self, _name: str, data: dict[str, Any], sync_type: str, key_stored: bool = True
    ) -> None:
        schema = self._create(masked_columns=["password"], sync_type=sync_type)
        if not key_stored:
            update_sync_type_config_keys(schema.id, schema.team_id, removes=["primary_key_columns"])
        response = self._patch(schema, {"incremental_field_type": "integer", **data})

        assert response.status_code == 400
        assert "can't be masked" in str(response.json())

    def test_a_full_refresh_table_can_mask_the_cursor_of_its_earlier_sync_method(self) -> None:
        schema = self._create(sync_type=ExternalDataSchema.SyncType.FULL_REFRESH)
        with mock.patch(f"{self.VIEWS}.trigger_external_data_workflow"):
            response = self._patch(schema, {"masked_columns": ["created_at"]})

        assert response.status_code == 200, response.json()
        schema.refresh_from_db()
        assert schema.masked_columns == ["created_at"]


class TestExternalDataSchemaApiVersionOverride(APIBaseTest):
    def _create_schema(self, sync_type=ExternalDataSchema.SyncType.FULL_REFRESH, api_version=None):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            api_version=StripeSource.default_version,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        return ExternalDataSchema.objects.create(
            name="Customer",
            team=self.team,
            source=source,
            should_sync=True,
            sync_type=sync_type,
            api_version=api_version,
        )

    def _patch(self, schema, payload):
        return self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}",
            data=payload,
        )

    def test_create_via_api_is_blocked(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "123"}},
        )
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_schemas/",
            data={"name": "Customer", "source": str(source.id), "api_version": "not-validated"},
        )
        assert response.status_code == 405

    def test_set_and_clear_api_version_override(self):
        schema = self._create_schema()

        response = self._patch(schema, {"api_version": StripeSource.default_version})
        assert response.status_code == 200, response.json()
        schema.refresh_from_db()
        assert schema.api_version == StripeSource.default_version
        assert response.json()["api_version"] == StripeSource.default_version

        response = self._patch(schema, {"api_version": None})
        assert response.status_code == 200, response.json()
        schema.refresh_from_db()
        assert schema.api_version is None

    @parameterized.expand(
        [
            ("unsupported_version", ExternalDataSchema.SyncType.FULL_REFRESH, "1999-01-01"),
            ("webhook_schema", ExternalDataSchema.SyncType.WEBHOOK, None),  # None -> uses a supported version
        ]
    )
    def test_api_version_override_rejected(self, _name, sync_type, version):
        schema = self._create_schema(sync_type=sync_type)
        response = self._patch(schema, {"api_version": version or StripeSource.default_version})
        assert response.status_code == 400
        schema.refresh_from_db()
        assert schema.api_version is None

    def test_switching_to_webhook_blocked_while_override_present(self):
        schema = self._create_schema(api_version=StripeSource.default_version)
        response = self._patch(schema, {"sync_type": "webhook"})
        assert response.status_code == 400
        schema.refresh_from_db()
        assert schema.sync_type == ExternalDataSchema.SyncType.FULL_REFRESH

    def test_unchanged_override_is_not_revalidated_on_full_payload_patch(self):
        schema = self._create_schema(api_version="2001-retired")
        response = self._patch(schema, {"api_version": "2001-retired", "should_sync": False})
        assert response.status_code == 200, response.json()
        schema.refresh_from_db()
        assert schema.api_version == "2001-retired"
        assert schema.should_sync is False

    def test_setting_override_on_unregistered_source_type_returns_400(self):
        schema = self._create_schema()
        schema.source.source_type = "NoSuchVendor"
        schema.source.save(update_fields=["source_type"])
        response = self._patch(schema, {"api_version": "v2"})
        assert response.status_code == 400

    @mock.patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.cancel_external_data_workflow"
    )
    def test_repin_cancels_running_sync(self, mock_cancel):
        from products.warehouse_sources.backend.facade.models import ExternalDataJob

        schema = self._create_schema()
        ExternalDataJob.objects.create(
            team=self.team,
            pipeline=schema.source,
            schema=schema,
            status=ExternalDataJob.Status.RUNNING,
            workflow_id="test-workflow-id",
        )

        response = self._patch(schema, {"api_version": StripeSource.default_version})
        assert response.status_code == 200, response.json()
        mock_cancel.assert_called_once_with("test-workflow-id")

        # An unrelated edit (no version change) must not cancel anything.
        mock_cancel.reset_mock()
        response = self._patch(schema, {"api_version": StripeSource.default_version, "should_sync": False})
        assert response.status_code == 200, response.json()
        mock_cancel.assert_not_called()

    def test_api_version_deprecation_surfaces_for_deprecated_override_only(self):
        schema = self._create_schema(api_version="1999-legacy")
        url = f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}"

        assert self.client.get(url).json()["api_version_deprecation"] is None

        deprecated = (VersionDeprecation(version="1999-legacy", sunset_at=None),)
        with mock.patch.object(StripeSource, "deprecated_versions", deprecated):
            payload = self.client.get(url).json()
        assert payload["api_version_deprecation"] == {
            "version": "1999-legacy",
            "sunset_at": None,
            "default_version": StripeSource.default_version,
        }


class TestFanoutParentSelection(APIBaseTest):
    """Fan-out parents and children are selected independently.

    Warehouse parent reuse is an optimization the run-time gate applies when it can, so the
    API constrains nothing here: no selection is refused and no parent is enabled as a side
    effect. Deliberately not in TestExternalDataSchema: its autouse fixture needs a live
    Temporal server, while every Temporal touchpoint here is behind a mock.
    """

    def _create_fanout_pair(self, parent_sync_type, child_should_sync=False, parent_should_sync=False):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.STRIPE,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"}},
        )
        parent = ExternalDataSchema.objects.create(
            name=STRIPE_CUSTOMER_RESOURCE_NAME,
            team=self.team,
            source=source,
            should_sync=parent_should_sync,
            sync_type=parent_sync_type,
        )
        child = ExternalDataSchema.objects.create(
            name=STRIPE_CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME,
            team=self.team,
            source=source,
            should_sync=child_should_sync,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )
        return source, parent, child

    def _temporal_patches(self):
        return (
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=False,
            ),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
            ),
            mock.patch("products.data_warehouse.backend.facade.api.external_data_workflow_exists", return_value=False),
            mock.patch("products.data_warehouse.backend.facade.api.sync_external_data_job_workflow"),
            mock.patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.pause_external_data_schedule"
            ),
            mock.patch("products.data_warehouse.backend.facade.api.pause_external_data_schedule"),
        )

    def _patch_schema(self, schema_id, data):
        with contextlib.ExitStack() as stack:
            for p in self._temporal_patches():
                stack.enter_context(p)
            return self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema_id}",
                data=data,
            )

    @parameterized.expand(
        [
            ("unconfigured_parent", None, False),
            ("disabled_parent", ExternalDataSchema.SyncType.INCREMENTAL, False),
            ("append_parent", ExternalDataSchema.SyncType.APPEND, True),
            ("enabled_parent", ExternalDataSchema.SyncType.INCREMENTAL, True),
        ]
    )
    def test_enabling_child_never_blocks_on_or_touches_its_parent(self, _name, parent_sync_type, parent_should_sync):
        # These are the configurations teams already run, so enabling the child has to keep
        # working. The parent must come out byte-identical either way: enabling one bills its
        # rows, and even a redundant write would churn its Temporal schedule.
        _, parent, child = self._create_fanout_pair(
            parent_sync_type=parent_sync_type, parent_should_sync=parent_should_sync
        )
        parent_updated_at = parent.updated_at

        response = self._patch_schema(child.id, {"should_sync": True})

        assert response.status_code == 200, response.json()
        child.refresh_from_db()
        assert child.should_sync is True
        parent.refresh_from_db()
        assert parent.should_sync is parent_should_sync
        assert parent.updated_at == parent_updated_at

    @parameterized.expand([("disable",), ("delete",)])
    def test_parent_stays_editable_while_a_child_syncs_from_it(self, action):
        # The child degrades to the parent-API path instead of stranding, so neither write is
        # protected against.
        _, parent, _child = self._create_fanout_pair(
            parent_sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            parent_should_sync=True,
            child_should_sync=True,
        )

        if action == "disable":
            response = self._patch_schema(parent.id, {"should_sync": False})
            assert response.status_code == 200, response.json()
            parent.refresh_from_db()
            assert parent.should_sync is False
        else:
            with contextlib.ExitStack() as stack:
                for p in self._temporal_patches():
                    stack.enter_context(p)
                response = self.client.delete(f"/api/environments/{self.team.pk}/external_data_schemas/{parent.id}")
            assert response.status_code == 204


class TestSchemaDisplayStatus(SimpleTestCase):
    @parameterized.expand(
        [
            (ExternalDataSchema.Status.BILLING_LIMIT_REACHED, "Billing limits"),
            (ExternalDataSchema.Status.BILLING_LIMIT_TOO_LOW, "Billing limits too low"),
            (ExternalDataSchema.Status.RUNNING, ExternalDataSchema.Status.RUNNING),
            (None, None),
        ]
    )
    def test_maps_billing_statuses_to_labels(self, raw_status, expected):
        assert schema_display_status(ExternalDataSchema(status=raw_status)) == expected


class TestExternalDataSchemaLogs(ClickhouseTestMixin, APIBaseTest):
    @time_machine.travel("2023-09-23 12:00:00", tick=False)
    def test_pages_logs_by_offset(self) -> None:
        source = ExternalDataSource.objects.create(team=self.team, source_type=ExternalDataSourceType.STRIPE)
        schema = ExternalDataSchema.objects.create(name="customers", team=self.team, source=source)
        for hour in range(1, 4):
            create_log_entry(
                team_id=self.team.pk,
                log_source="external_data_jobs",
                log_source_id=str(schema.id),
                message=f"entry {hour}",
                level="INFO",
                timestamp=f"2023-09-22 0{hour}:00:00",
            )

        url = f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/logs/"
        with mock.patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.Database.create_for"
        ) as database:
            second_page = self.client.get(url, {"limit": 2, "offset": 2}).json()

        database.assert_not_called()
        assert second_page["count"] == 3
        assert [entry["message"] for entry in second_page["results"]] == ["entry 1"]


MIGRATED_ORDERS_METADATA = TableDefinition(
    name="orders",
    kind="files",
    path="tables/orders",
    scope="glob",
    file_format="csv",
    csv=CsvOptions(null_marker=True, delimiter=","),
    pattern="tables/orders/*.csv",
    source_format="csv",
).schema_metadata()


class TestPinnedSchemaIncrementalFields(APIBaseTest):
    @parameterized.expand(
        [
            # The key can list the table's own prefix but not the bucket root.
            ("pinned_key_scoped_to_the_table", True, "tables/orders/", None),
            ("pinned_key_denied_the_table", True, "tables/other/", "'example-bucket/tables/orders'"),
            # A schema without the pin still checks the whole bucket, as before.
            ("unpinned", False, "tables/orders/", "'example-bucket'"),
        ]
    )
    @mock.patch("products.warehouse_sources.backend.presentation.views.external_data_schema.capture_exception")
    def test_a_pinned_schema_is_checked_at_its_own_location(
        self, _name: str, pinned: bool, allowed_prefix: str, denied_location: str | None, mock_capture: mock.MagicMock
    ) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type=ExternalDataSourceType.AMAZONS3,
            job_inputs={
                "url_pattern": "https://s3.us-east-1.amazonaws.com/example-bucket/",
                "access_key_id": "AKIAEXAMPLE",
                "secret_access_key": "c2VjcmV0",
                "file_format": "infer",
            },
        )
        metadata = (
            {**MIGRATED_ORDERS_METADATA, SCHEMA_PINNED_METADATA_KEY: True} if pinned else MIGRATED_ORDERS_METADATA
        )
        schema = ExternalDataSchema.objects.create(
            name="orders",
            team=self.team,
            source=source,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={"schema_metadata": metadata},
        )
        client = PrefixScopedS3Client(["tables/orders/2024-01.csv", "tables/other/x.csv"], allowed_prefix)

        with mock.patch.object(AmazonS3Source, "open_store", return_value=bucket_root_store(client)):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/incremental_fields",
            )

        if denied_location is None:
            assert response.status_code == status.HTTP_200_OK, response.json()
            assert [field["field"] for field in response.json()["incremental_fields"]] == [FILE_MODIFIED_AT_COLUMN]
            assert client.listed_prefixes == ["tables/orders/"]
        else:
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert response.json()["message"].startswith(f"{ACCESS_DENIED_ERROR} {denied_location}.")
        mock_capture.assert_not_called()
