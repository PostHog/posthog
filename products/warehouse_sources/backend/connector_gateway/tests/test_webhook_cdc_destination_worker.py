"""The `webhook.*`, `cdc.*` and `destination.*` handlers under the worker's own Django settings.

The settings give the process a dummy database. Each test runs `worker_runner.py` in a fresh interpreter, because
`django.setup()` runs once per process and this process already runs it with the test settings. The end-to-end
tests use a local Postgres server with `wal_level=logical` and skip when there is none.
"""

import uuid
import secrets
from typing import Any

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.models.integration.postgres import MISSING_CERT_PATH

from products.warehouse_sources.backend.connector_gateway import destination_checks
from products.warehouse_sources.backend.connector_gateway.contract import (
    ActionArgs,
    ActionResponse,
    CdcAlterTablesArgs,
    CdcCheckPrerequisitesArgs,
    CdcPrerequisitesResult,
    CdcRecreateStreamArgs,
    CdcSetupResourcesArgs,
    CdcSourceArgs,
    CdcSourceFieldsResult,
    CdcStatusResult,
    ConnectorAction,
    DestinationCheckFailure,
    DestinationCheckResult,
    DestinationTestStepArgs,
    NoArgs,
    NoResult,
    SourceError,
    SourceErrorCode,
    WebhookArgs,
    WebhookInputsUpdatedArgs,
    WebhookSyncEventsArgs,
    decode_response,
    encode_request,
)
from products.warehouse_sources.backend.connector_gateway.tests.worker_harness import (
    TEAM_ID,
    dispatch_requests,
    local_postgres_database,
    request_of,
    run_runner,
)
from products.warehouse_sources.backend.logic.destination_check_messages import FAILURE_MESSAGES, CheckFailure
from products.warehouse_sources.backend.temporal.data_imports.cdc.adapters import get_cdc_adapter_for_type
from products.warehouse_sources.backend.temporal.data_imports.cdc.target import CDCTarget
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry
from products.warehouse_sources.backend.types import ExternalDataSourceType

URL = "https://hooks.example.com/w/1"
POSTGRES_PLACEHOLDER = {"host": "db.example.com", "port": "5432", "database": "app", "user": "u", "password": "p"}
SOURCE_ID = str(uuid.uuid4())
CDC = {"source_id": SOURCE_ID, "cdc_settings": {}, "require_ssl": True}

# An action, the source type of its request and the args that it reads.
_ORM_CASES: list[tuple[ConnectorAction, str, ActionArgs]] = [
    (ConnectorAction.WEBHOOK_GET_INFO, "GatewayWebhookProbe", WebhookArgs(webhook_url=URL)),
    (ConnectorAction.WEBHOOK_CREATE, "GatewayWebhookProbe", WebhookArgs(webhook_url=URL)),
    (
        ConnectorAction.WEBHOOK_SYNC_EVENTS,
        "GatewayWebhookProbe",
        WebhookSyncEventsArgs(webhook_url=URL, eligible_schema_names=["a"]),
    ),
    (ConnectorAction.WEBHOOK_DELETE, "GatewayWebhookProbe", WebhookArgs(webhook_url=URL)),
    (
        ConnectorAction.WEBHOOK_INPUTS_UPDATED,
        "GatewayWebhookProbe",
        WebhookInputsUpdatedArgs(webhook_url=URL, inputs={}),
    ),
    (
        ConnectorAction.CDC_CHECK_PREREQUISITES,
        "Postgres",
        CdcCheckPrerequisitesArgs(management_mode="posthog", tables=[], setup={}),
    ),
    (
        ConnectorAction.CDC_CHECK_PREREQUISITES,
        "Postgres",
        CdcCheckPrerequisitesArgs(management_mode="posthog", tables=[], setup={}, source_id=SOURCE_ID),
    ),
    (ConnectorAction.CDC_GET_STATUS, "Postgres", CdcSourceArgs(**CDC)),
    (
        ConnectorAction.CDC_SETUP_RESOURCES,
        "Postgres",
        CdcSetupResourcesArgs(source_id=SOURCE_ID, setup={}, require_ssl=True),
    ),
    (ConnectorAction.CDC_CLEANUP_RESOURCES, "Postgres", CdcSourceArgs(**CDC)),
    (
        ConnectorAction.CDC_RECREATE_STREAM,
        "Postgres",
        CdcRecreateStreamArgs(**CDC, default_schema="public", tables=[]),
    ),
    (
        ConnectorAction.CDC_ALTER_TABLES,
        "Postgres",
        CdcAlterTablesArgs(
            **CDC, default_schema="public", table_schema="public", table="orders", add=True, active_cdc_tables=[]
        ),
    ),
    (ConnectorAction.DESTINATION_CHECK_CONNECTION, "Postgres", NoArgs()),
    (
        ConnectorAction.DESTINATION_RUN_TEST_STEP,
        "S3",
        DestinationTestStepArgs(destination_type="S3", config={}, step=0),
    ),
]


class TestWorkerSettings(SimpleTestCase):
    @parameterized.expand(
        [
            (f"{action}_{index}", action, source_type, args)
            for index, (action, source_type, args) in enumerate(_ORM_CASES)
        ]
    )
    def test_a_call_that_reads_the_database_fails_loudly_and_the_attempt_is_recorded(
        self, _name: str, action: ConnectorAction, source_type: str, args: ActionArgs
    ) -> None:
        job_inputs = POSTGRES_PLACEHOLDER if source_type == "Postgres" else {}
        request = request_of(action, source_type, job_inputs, args)

        outcome = run_runner({"mode": "orm_action", "request": encode_request(request).decode()})

        error = decode_response(outcome["response"].encode()).error
        assert isinstance(error, SourceError)
        assert error.code == SourceErrorCode.UNEXPECTED
        assert error.exception_type == "ImproperlyConfigured"
        assert {event["kind"] for event in outcome["events"]} == {"database"}

    def test_no_webhook_source_reads_the_database_before_it_tries_the_network(self) -> None:
        report = run_runner({"mode": "webhook_sweep"})

        ran = {name: result for name, result in report.items() if result["outcome"] == "ran"}
        calls = [(name, action, call) for name, result in ran.items() for action, call in result["calls"].items()]
        touched_database = [
            (name, action, [e["detail"] for e in call["events"] if e["kind"] == "database"])
            for name, action, call in calls
            if any(event["kind"] == "database" for event in call["events"])
        ]
        failed = [
            (name, action, call)
            for name, action, call in calls
            if call["outcome"] == "crashed" or call["outcome"].startswith("transport:")
        ]

        assert touched_database == []
        assert failed == []
        # The sweep must still be a sweep: the webhook sources are in it.
        assert {"Stripe", "Github", "CustomerIO"} <= set(ran), sorted(report)


class TestPostgresEndToEnd(SimpleTestCase):
    """The handlers against a real Postgres server give what the code gives in this process."""

    def setUp(self) -> None:
        super().setUp()
        self.source: Any = SourceRegistry.get_source(ExternalDataSourceType.POSTGRES)
        self.adapter: Any = get_cdc_adapter_for_type(ExternalDataSourceType.POSTGRES)
        self.password = "correct-" + secrets.token_hex(6)
        self.database = self.enterContext(local_postgres_database(password=self.password, replication=True))
        self.allow_hosts = [self.database["host"]]

    def _dispatch(self, action: ConnectorAction, args: ActionArgs, **job_inputs: Any) -> ActionResponse:
        request = request_of(action, "Postgres", {**self.database, **job_inputs}, args)
        (response,) = dispatch_requests([request], allow_hosts=self.allow_hosts)
        assert response.error is None, response.error
        return response

    def _target(self, source_id: str | None, cdc_settings: dict[str, Any], **overrides: Any) -> CDCTarget:
        return CDCTarget(
            source_id=source_id,
            source_type="Postgres",
            team_id=TEAM_ID,
            config=self.source.parse_config(self.database),
            require_ssl=False,
            cdc_settings=cdc_settings,
            **overrides,
        )

    @parameterized.expand(
        [
            ("posthog_mode", {"management_mode": "posthog", "tables": ["orders"], "setup": {}}),
            ("missing_table", {"management_mode": "posthog", "tables": ["nowhere"], "setup": {}}),
            (
                "self_managed_without_publication",
                {
                    "management_mode": "self_managed",
                    "tables": ["orders"],
                    "setup": {"cdc_slot_name": "slot_x", "cdc_publication_name": "pub_missing"},
                },
            ),
        ]
    )
    def test_checking_the_prerequisites_of_a_new_source_gives_the_same_problems(
        self, _name: str, values: dict[str, Any]
    ) -> None:
        args = CdcCheckPrerequisitesArgs(**values, require_ssl=False)
        expected = self.source.check_cdc_prerequisites(
            self.source.parse_config(self.database),
            management_mode=args.management_mode,
            tables=args.tables,
            setup=args.setup,
            require_ssl=False,
            team_id=TEAM_ID,
        )

        response = self._dispatch(ConnectorAction.CDC_CHECK_PREREQUISITES, args)

        assert response.result == CdcPrerequisitesResult(errors=expected)

    def test_checking_the_prerequisites_of_an_existing_source_gives_the_same_problems(self) -> None:
        args = CdcCheckPrerequisitesArgs(
            management_mode="posthog", tables=["orders"], setup={}, require_ssl=False, source_id=SOURCE_ID
        )
        expected = self.adapter.validate_prerequisites(
            self._target(SOURCE_ID, {}), management_mode="posthog", tables=["orders"], schema="public", setup={}
        )

        response = self._dispatch(ConnectorAction.CDC_CHECK_PREREQUISITES, args)

        assert response.result == CdcPrerequisitesResult(errors=expected)

    def _status(self, status: CdcStatusResult | dict[str, Any]) -> dict[str, Any]:
        """The status without the lag, which changes between two reads, and a check that it is there."""
        values = status.model_dump() if isinstance(status, CdcStatusResult) else dict(status)
        assert values["lag_bytes"] is None or values["lag_bytes"] >= 0
        return {key: value for key, value in values.items() if key != "lag_bytes"}

    def test_setting_up_reading_and_cleaning_up_the_resources_gives_what_the_adapter_gives(self) -> None:
        names = {"cdc_slot_name": "gateway_slot", "cdc_publication_name": "gateway_pub"}
        setup = CdcSetupResourcesArgs(source_id=SOURCE_ID, setup=names, require_ssl=False)

        # The worker sets up the resources, then the adapter reads them back and sets them up again.
        created = self._dispatch(ConnectorAction.CDC_SETUP_RESOURCES, setup).result
        assert isinstance(created, CdcSourceFieldsResult)
        assert created.error is None
        assert created.source_fields["cdc_slot_name"] == "gateway_slot"
        assert created.source_fields["cdc_consistent_point"]
        # Django stores the fields with the flag that turns CDC on, and sends them as `cdc_settings`.
        settings = {**created.source_fields, "cdc_enabled": True}
        settings.pop("cdc_consistent_point")
        target = self._target(SOURCE_ID, settings)
        status_args = CdcSourceArgs(source_id=SOURCE_ID, cdc_settings=settings, require_ssl=False)

        remote_status = self._dispatch(ConnectorAction.CDC_GET_STATUS, status_args).result
        assert isinstance(remote_status, CdcStatusResult)
        assert self._status(remote_status) == self._status(self.adapter.get_status(target))
        assert remote_status.slot_exists and remote_status.publication_exists

        repeated = self._dispatch(ConnectorAction.CDC_SETUP_RESOURCES, setup).result
        assert isinstance(repeated, CdcSourceFieldsResult)
        local_fields, local_error = self.adapter.setup_resources(self._target(SOURCE_ID, {}), dict(names))
        assert (repeated.source_fields, repeated.error) == (local_fields, local_error)
        assert repeated.error and "already exists" in repeated.error

        # A table joins the publication and leaves it, as through the adapter.
        alter = CdcAlterTablesArgs(
            **status_args.model_dump(),
            default_schema="public",
            table_schema="public",
            table="orders",
            add=True,
            active_cdc_tables=["public.orders"],
        )
        assert self._dispatch(ConnectorAction.CDC_ALTER_TABLES, alter).result == NoResult()
        added = self._dispatch(ConnectorAction.CDC_GET_STATUS, status_args).result
        assert isinstance(added, CdcStatusResult)
        assert self._status(added) == self._status(self.adapter.get_status(target))
        assert added.published_tables
        removal = CdcAlterTablesArgs(**{**alter.model_dump(), "add": False})
        assert self._dispatch(ConnectorAction.CDC_ALTER_TABLES, removal).result == NoResult()
        removed = self._dispatch(ConnectorAction.CDC_GET_STATUS, status_args).result
        assert isinstance(removed, CdcStatusResult)
        assert removed.published_tables == []

        # Cleaning up drops the slot and the publication, and a setup with the adapter finds none.
        assert self._dispatch(ConnectorAction.CDC_CLEANUP_RESOURCES, status_args).result == NoResult()
        gone = self._dispatch(ConnectorAction.CDC_GET_STATUS, status_args).result
        assert isinstance(gone, CdcStatusResult)
        assert self._status(gone) == self._status(self.adapter.get_status(target))
        assert (gone.slot_exists, gone.publication_exists) == (False, False)

        local_fields, local_error = self.adapter.setup_resources(self._target(SOURCE_ID, {}), dict(names))
        assert local_error is None
        assert {k: v for k, v in local_fields.items() if k != "cdc_consistent_point"} == created.model_copy(
            update={"source_fields": {k: v for k, v in created.source_fields.items() if k != "cdc_consistent_point"}}
        ).source_fields
        self.adapter.cleanup_resources(target)

    def test_recreating_the_stream_gives_the_same_fields_as_the_adapter(self) -> None:
        names = {"cdc_slot_name": "gateway_slot_re", "cdc_publication_name": "gateway_pub_re"}
        created = self._dispatch(
            ConnectorAction.CDC_SETUP_RESOURCES,
            CdcSetupResourcesArgs(source_id=SOURCE_ID, setup=names, require_ssl=False),
        ).result
        assert isinstance(created, CdcSourceFieldsResult)
        settings = {**created.source_fields, "cdc_enabled": True}
        settings.pop("cdc_consistent_point")
        recreate = CdcRecreateStreamArgs(
            source_id=SOURCE_ID,
            cdc_settings=settings,
            default_schema="public",
            tables=["public.orders"],
            require_ssl=False,
        )
        target = self._target(SOURCE_ID, settings)
        try:
            remote = self._dispatch(ConnectorAction.CDC_RECREATE_STREAM, recreate).result
            local = self.adapter.recreate_stream(target, ["public.orders"])
        finally:
            self.adapter.cleanup_resources(target)

        assert isinstance(remote, CdcSourceFieldsResult)
        assert set(remote.source_fields) == set(local) == {"cdc_consistent_point"}
        assert remote.source_fields["cdc_consistent_point"] and local["cdc_consistent_point"]

    def _destination_config(self, **overrides: Any) -> dict[str, Any]:
        return {
            "host": self.database["host"],
            "port": int(self.database["port"]),
            "user": self.database["user"],
            "password": self.password,
            "ssl_mode": "require",
            "ssl_root_cert": MISSING_CERT_PATH,
            "database": self.database["database"],
            "schema": "posthog_exports",
            **overrides,
        }

    @parameterized.expand(
        [
            ("usable", {}, None),
            ("wrong_password", {"password": "wrong-password"}, CheckFailure.AUTHENTICATION),
            ("unknown_database", {"database": "no_such_database"}, CheckFailure.UNKNOWN_DATABASE),
            ("missing_privilege", {"user": "{readonly}"}, CheckFailure.MISSING_PRIVILEGE),
            ("unreachable", {"port": 1}, CheckFailure.UNREACHABLE),
        ]
    )
    def test_checking_a_postgres_destination_gives_the_same_failure_as_the_probe(
        self, _name: str, overrides: dict[str, Any], expected: CheckFailure | None
    ) -> None:
        overrides = {
            key: f"{self.database['user']}_ro" if value == "{readonly}" else value for key, value in overrides.items()
        }
        config = self._destination_config(**overrides)
        local = destination_checks.check_connection("Postgres", config, TEAM_ID)
        request = request_of(ConnectorAction.DESTINATION_CHECK_CONNECTION, "Postgres", config, NoArgs())

        (response,) = dispatch_requests([request], allow_hosts=self.allow_hosts)

        assert response.error is None
        assert isinstance(response.result, DestinationCheckResult)
        remote = None if response.result.failure is None else response.result.failure.value
        assert remote == local
        if expected in {CheckFailure.AUTHENTICATION, CheckFailure.UNKNOWN_DATABASE}:
            # A driver that reports no SQLSTATE for a failed connection gives "unreachable" here, in both paths.
            assert remote in {expected.value, CheckFailure.UNREACHABLE.value}
        else:
            assert remote == (None if expected is None else expected.value)
        if response.result.failure is None:
            assert response.result.message is None
        else:
            assert response.result.message == FAILURE_MESSAGES[CheckFailure(response.result.failure.value)]
            assert isinstance(response.result.failure, DestinationCheckFailure)
