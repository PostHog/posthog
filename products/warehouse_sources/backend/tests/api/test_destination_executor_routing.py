from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import DEFAULT, MagicMock, patch

from parameterized import parameterized
from rest_framework import status

from posthog.models.integration import Integration

from products.batch_exports.backend.facade.contracts import (
    DestinationTest,
    DestinationTestStep,
    DestinationTestStepResult,
)
from products.warehouse_sources.backend.models.external_data_destination import ExternalDataDestination
from products.warehouse_sources.backend.presentation.destination_connection_check import (
    FAILURE_MESSAGES,
    MOTHERDUCK_FAILURE_MESSAGES,
    CheckFailure,
)
from products.warehouse_sources.backend.temporal.data_imports.schema_flags import WAREHOUSE_SOURCES_PAUSED_FLAG

CHECK_MODULE = "products.warehouse_sources.backend.presentation.destination_connection_check"
TESTING_MODULE = "products.warehouse_sources.backend.presentation.destination_connection_testing"

POSTGRES = (
    ExternalDataDestination.Type.POSTGRES,
    Integration.IntegrationKind.POSTGRESQL,
    {"host": "db.example.com", "port": 5432, "user": "writer", "ssl_mode": "require"},
    {"password": "hunter2"},
    FAILURE_MESSAGES,
)
MOTHERDUCK = (
    ExternalDataDestination.Type.MOTHERDUCK,
    Integration.IntegrationKind.MOTHERDUCK,
    {"name": "warehouse"},
    {"access_token": "md-token"},
    MOTHERDUCK_FAILURE_MESSAGES,
)


class TestDestinationExecutorRouting(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        flag_patcher = patch(
            "products.warehouse_sources.backend.temporal.data_imports.destinations.enablement.posthoganalytics.feature_enabled",
            side_effect=lambda flag, *_, **__: False if flag == WAREHOUSE_SOURCES_PAUSED_FLAG else DEFAULT,
            return_value=True,
        )
        flag_patcher.start()
        self.addCleanup(flag_patcher.stop)
        executor = MagicMock()
        executor.destination_check_connection.return_value = None
        self.executor = executor
        for module in (CHECK_MODULE, TESTING_MODULE):
            patcher = patch(f"{module}.get_executor", return_value=executor)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.base = f"/api/projects/{self.team.pk}/external_data_destinations"

    def _integration(self, kind: str, config: dict[str, Any], sensitive_config: dict[str, Any]) -> Integration:
        return Integration.objects.create(
            team=self.team, kind=kind, integration_id=f"{kind}-1", config=config, sensitive_config=sensitive_config
        )

    @parameterized.expand(
        [
            ("postgres_usable", POSTGRES, None, status.HTTP_201_CREATED, None),
            ("postgres_unknown_database", POSTGRES, "unknown_database", status.HTTP_400_BAD_REQUEST, "config"),
            ("postgres_unreachable", POSTGRES, "unreachable", status.HTTP_400_BAD_REQUEST, "integration"),
            ("motherduck_usable", MOTHERDUCK, None, status.HTTP_201_CREATED, None),
            ("motherduck_missing_privilege", MOTHERDUCK, "missing_privilege", status.HTTP_400_BAD_REQUEST, "config"),
            ("motherduck_busy", MOTHERDUCK, "busy", status.HTTP_400_BAD_REQUEST, "integration"),
        ]
    )
    def test_creating_a_destination_validates_through_the_executor(
        self, _name: str, destination: tuple, failure: str | None, expected_status: int, expected_field: str | None
    ) -> None:
        destination_type, kind, config, sensitive_config, messages = destination
        self.executor.destination_check_connection.return_value = failure

        response = self.client.post(
            self.base,
            {
                "type": destination_type,
                "name": "routed",
                "integration": self._integration(kind, config, sensitive_config).pk,
                "config": {"database": "analytics", "schema": "synced"},
            },
            format="json",
        )

        assert response.status_code == expected_status, response.json()
        if failure is not None:
            assert response.json()["attr"] == expected_field
            assert response.json()["detail"] == messages[CheckFailure(failure)]
        sent_type, sent_config, sent_team_id = self.executor.destination_check_connection.call_args.args
        assert (sent_type, sent_team_id) == (destination_type, self.team.pk)
        assert (sent_config["database"], sent_config["schema"]) == ("analytics", "synced")

    @parameterized.expand(
        [
            ("postgres_passes", POSTGRES, None, "Passed"),
            ("postgres_fails", POSTGRES, "authentication", "Failed"),
            ("motherduck_passes", MOTHERDUCK, None, "Passed"),
            ("motherduck_fails", MOTHERDUCK, "authentication", "Failed"),
        ]
    )
    def test_test_connection_checks_through_the_executor(
        self, _name: str, destination: tuple, failure: str | None, expected_status: str
    ) -> None:
        destination_type, kind, config, sensitive_config, messages = destination
        integration = self._integration(kind, config, sensitive_config)
        created = self.client.post(
            self.base,
            {"type": destination_type, "name": "routed", "integration": integration.pk},
            format="json",
        )
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        saved_id = created.json()["id"]
        self.executor.destination_check_connection.reset_mock()
        self.executor.destination_check_connection.return_value = failure

        response = self.client.post(f"{self.base}/{saved_id}/test_connection")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [step["status"] for step in response.json()["steps"]] == [expected_status]
        self.executor.destination_check_connection.assert_called_once()
        sent_type, _, sent_team_id = self.executor.destination_check_connection.call_args.args
        assert (sent_type, sent_team_id) == (destination_type, self.team.pk)

    def test_batch_exports_test_steps_run_through_the_executor(self) -> None:
        integration = self._integration(Integration.IntegrationKind.AWS_S3, {}, {})
        steps = tuple(DestinationTestStep(name=f"Step {i}", description="", result=None) for i in range(2))
        self.executor.destination_run_test_step.side_effect = lambda *_args, step, **_kwargs: DestinationTestStep(
            name=f"Step {step}",
            description="",
            result=DestinationTestStepResult(status="Failed" if step == 1 else "Passed", message="no access"),
        )

        resolved = {"bucket_name": "exports", "resolved": True}
        with (
            patch(f"{TESTING_MODULE}.batch_exports_api.describe_destination_test", return_value=DestinationTest(steps)),
            patch(
                f"{TESTING_MODULE}.batch_exports_api.resolve_destination_test_config", return_value=resolved
            ) as resolve,
        ):
            response = self.client.post(
                self.base,
                {
                    "type": ExternalDataDestination.Type.S3,
                    "name": "routed",
                    "integration": integration.pk,
                    "config": {"bucket": "exports"},
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"] == "Step 1: no access"
        resolve.assert_called_once()
        assert resolve.call_args.kwargs["integration_id"] == integration.pk
        calls = self.executor.destination_run_test_step.call_args_list
        assert [(call.args, call.kwargs) for call in calls] == [
            (("AwsS3", resolved, self.team.pk), {"step": 0}),
            (("AwsS3", resolved, self.team.pk), {"step": 1}),
        ]
