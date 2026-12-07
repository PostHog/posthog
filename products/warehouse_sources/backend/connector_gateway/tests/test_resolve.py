import time
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import PropertyMock, patch

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from parameterized import parameterized

from posthog.integrations import IntegrationManager, IntegrationPatch, IntegrationRecord
from posthog.models import Team
from posthog.models.integration.oauth import OauthIntegration

from products.managed_warehouse.backend.facade.contracts import ManagedWarehouseTarget
from products.warehouse_sources.backend.connector_gateway.contract import (
    ACTIONS,
    ConnectorAction,
    ManagedWarehouseEndpoint,
    ResolvedConfig,
)
from products.warehouse_sources.backend.connector_gateway.resolve import (
    REFRESH_MARGIN_SECONDS,
    build_team_context,
    refresh_integrations,
    resolve_config,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry

_TARGET_READ = "products.managed_warehouse.backend.facade.api.get_managed_warehouse_target"
ACTION = ConnectorAction.SOURCE_VALIDATE_CREDENTIALS
OLD_TOKEN = "fake-old-access-token-4c1d"
NEW_TOKEN = "fake-new-access-token-8a7e"
_WINDOW = ACTIONS[ACTION].timeout_seconds + REFRESH_MARGIN_SECONDS


def _inputs(*integration_ids: int | str) -> dict[str, Any]:
    pointers = {"resend_integration_id": integration_ids[0]} if integration_ids else {}
    return {"auth_method": {"selection": "oauth", **pointers}, "api_key": "fake-api-key-not-a-pointer"}


class _ProviderRefreshTest(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.refreshes: list[int] = []
        self.enterContext(
            patch.object(OauthIntegration, "token_refresh_patch", autospec=True, side_effect=self._provider_refresh)
        )

    def _provider_refresh(self, oauth: OauthIntegration) -> IntegrationPatch:
        self.refreshes.append(oauth.integration.id)
        if oauth.integration.config.get("fail_refresh"):
            return IntegrationPatch(errors="TOKEN_REFRESH_FAILED")
        return IntegrationPatch(
            config_patch={"refreshed_at": int(time.time())},
            sensitive_config_patch={"access_token": NEW_TOKEN},
            errors="",
        )

    def _row(
        self, *, expires_in: int = 3600, refreshed_ago: int = 0, external_id: str = "acct-1", **config: Any
    ) -> IntegrationRecord:
        return IntegrationManager.resend.oauth.create(
            self.team.id,
            external_id=external_id,
            config={"expires_in": expires_in, "refreshed_at": int(time.time()) - refreshed_ago, **config},
            sensitive_config={"access_token": OLD_TOKEN, "refresh_token": "fake-refresh-token"},
        )

    def _resolve(self, job_inputs: dict[str, Any]) -> ResolvedConfig:
        return resolve_config(self.team, "Resend", job_inputs, action=ACTION, api_version="v1")


class TestResolveConfig(_ProviderRefreshTest):
    def test_inputs_without_a_pointer_resolve_to_no_integration(self) -> None:
        self._row()

        config = self._resolve(_inputs())

        assert (config.source_type, config.job_inputs, config.integrations, config.api_version) == (
            "Resend",
            _inputs(),
            [],
            "v1",
        )

    @parameterized.expand(
        [
            ("far_from_expiry", 3600, 10, OLD_TOKEN),
            ("past_half_of_its_lifetime", 3600, 2000, NEW_TOKEN),
            # Not yet at half of its lifetime, but it ends before the action's timeout and the margin.
            ("ends_before_the_call_can_end", int(1.5 * _WINDOW), int(0.6 * _WINDOW), NEW_TOKEN),
        ]
    )
    def test_one_integration_is_refreshed_only_when_it_expires_soon(
        self, _name: str, expires_in: int, refreshed_ago: int, token: str
    ) -> None:
        row = self._row(expires_in=expires_in, refreshed_ago=refreshed_ago)

        with CaptureQueriesContext(connection) as queries:
            config = self._resolve(_inputs(row.id))

        [snapshot] = config.integrations
        assert (snapshot.id, snapshot.reference, snapshot.kind, snapshot.auth_type) == (
            row.id,
            row.reference,
            "resend",
            "oauth",
        )
        assert (snapshot.sensitive_config["access_token"], snapshot.errors) == (token, "")
        refreshed = token == NEW_TOKEN
        assert self.refreshes == ([row.id] if refreshed else [])
        assert any("FOR UPDATE" in query["sql"] for query in queries.captured_queries) == refreshed
        assert IntegrationManager.resend.oauth.get(self.team.id, row.id).access_token == token

    def test_a_failed_refresh_keeps_the_old_token_and_the_error(self) -> None:
        row = self._row(refreshed_ago=2000, fail_refresh=True)

        [snapshot] = self._resolve(_inputs(row.id)).integrations

        assert self.refreshes == [row.id]
        assert (snapshot.sensitive_config["access_token"], snapshot.errors) == (OLD_TOKEN, "TOKEN_REFRESH_FAILED")

    @parameterized.expand([("missing_row", 999_999), ("not_an_integration_id", "not-a-number")])
    def test_a_pointer_without_a_row_gets_no_snapshot(self, _name: str, pointer: int | str) -> None:
        config = self._resolve(_inputs(pointer))

        assert config.integrations == []

    def test_a_row_of_another_team_gets_no_snapshot(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        row = IntegrationManager.resend.oauth.create(other_team.id, external_id="acct-1", config={})

        assert self._resolve(_inputs(row.id)).integrations == []

    def test_several_integrations_are_resolved_in_one_call(self) -> None:
        fresh = self._row(external_id="acct-1")
        expiring = self._row(external_id="acct-2", refreshed_ago=2000)
        job_inputs = {
            "auth_method": {"selection": "oauth", "resend_integration_id": expiring.id},
            "backup": {"resend_integration_id": fresh.id},
            "duplicate": {"resend_integration_id": expiring.id},
        }
        paths = frozenset(
            {
                ("auth_method", "resend_integration_id"),
                ("backup", "resend_integration_id"),
                ("duplicate", "resend_integration_id"),
            }
        )
        source_class = type(SourceRegistry.get_source("Resend"))

        with patch.object(source_class, "oauth_pointer_paths", new_callable=PropertyMock, return_value=paths):
            config = self._resolve(job_inputs)

        assert [(s.id, s.sensitive_config["access_token"]) for s in config.integrations] == [
            (expiring.id, NEW_TOKEN),
            (fresh.id, OLD_TOKEN),
        ]
        assert self.refreshes == [expiring.id]

    def test_repr_hides_secrets(self) -> None:
        row = self._row()

        text = repr(self._resolve(_inputs(row.id)))

        assert OLD_TOKEN not in text
        assert "fake-api-key-not-a-pointer" not in text


class TestRefreshIntegrations(_ProviderRefreshTest):
    @parameterized.expand(
        [
            ("the_service_held_the_stored_token", None, NEW_TOKEN, True),
            ("another_worker_refreshed_the_row", NEW_TOKEN, NEW_TOKEN, False),
        ]
    )
    def test_refreshes_once_only_while_the_row_stores_the_held_token(
        self, _name: str, stored_before: str | None, token: str, refreshed: bool
    ) -> None:
        row = self._row()
        config = self._resolve(_inputs(row.id))
        if stored_before is not None:
            IntegrationManager.resend.oauth.update(
                self.team.id, row.id, sensitive_config_patch={"access_token": stored_before}
            )

        [snapshot] = refresh_integrations(self.team.id, config).integrations

        assert snapshot.sensitive_config["access_token"] == token
        assert self.refreshes == ([row.id] if refreshed else [])

    def test_refreshes_only_the_named_integrations(self) -> None:
        first = self._row(external_id="acct-1")
        second = self._row(external_id="acct-2")
        config = self._resolve(_inputs(first.id))
        config = ResolvedConfig(
            source_type=config.source_type,
            job_inputs=config.job_inputs,
            integrations=[*config.integrations, *self._resolve(_inputs(second.id)).integrations],
            api_version=config.api_version,
        )

        refreshed = refresh_integrations(self.team.id, config, integration_ids=[second.id])

        assert [(s.id, s.sensitive_config["access_token"]) for s in refreshed.integrations] == [
            (first.id, OLD_TOKEN),
            (second.id, NEW_TOKEN),
        ]
        assert self.refreshes == [second.id]

    def test_a_deleted_row_is_dropped(self) -> None:
        row = self._row()
        config = self._resolve(_inputs(row.id))
        IntegrationManager.any.delete(self.team.id, row.id, ignore_usages=True)

        assert refresh_integrations(self.team.id, config).integrations == []


class TestBuildTeamContext(BaseTest):
    @parameterized.expand(
        [
            (
                "cloud_with_a_managed_warehouse",
                "US",
                "Postgres",
                ManagedWarehouseTarget(host="acme.dw.example.com", ports=frozenset({8443, 5432})),
                ManagedWarehouseEndpoint(
                    host="acme.dw.example.com", ports=[5432, 8443], ingress_ips=["10.1.0.1", "10.1.0.2"]
                ),
            ),
            ("cloud_without_a_managed_warehouse", "US", "Postgres", None, None),
            ("cloud_without_a_source_type", "US", None, ManagedWarehouseTarget(host="h", ports=frozenset({1})), None),
            ("self_hosted", None, "Postgres", ManagedWarehouseTarget(host="h", ports=frozenset({1})), None),
        ]
    )
    def test_team_context(
        self,
        _name: str,
        cloud_deployment: str | None,
        source_type: str | None,
        target: ManagedWarehouseTarget | None,
        expected: ManagedWarehouseEndpoint | None,
    ) -> None:
        with (
            override_settings(CLOUD_DEPLOYMENT=cloud_deployment, MANAGED_WAREHOUSE_INGRESS_IPS="10.1.0.1,10.1.0.2"),
            patch(_TARGET_READ, return_value=target),
        ):
            context = build_team_context(self.team, source_type=source_type)

        assert (context.team_id, context.organization_id, context.region) == (
            self.team.id,
            str(self.organization.id),
            cloud_deployment or "",
        )
        assert context.managed_warehouse_target == expected
