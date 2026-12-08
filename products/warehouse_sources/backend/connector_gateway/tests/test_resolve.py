import math
import time
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from parameterized import parameterized

from posthog.integrations import IntegrationManager, IntegrationPatch, IntegrationRecord
from posthog.models import Team
from posthog.models.integration import MetaGraphIntegration
from posthog.models.integration.oauth import OauthIntegration

from products.managed_warehouse.backend.facade.contracts import ManagedWarehouseTarget
from products.warehouse_sources.backend.connector_gateway.contract import (
    ACTIONS,
    ConnectorAction,
    MalformedPayload,
    ManagedWarehouseEndpoint,
    ResolvedConfig,
)
from products.warehouse_sources.backend.connector_gateway.resolve import (
    REFRESH_MARGIN_SECONDS,
    build_team_context,
    refresh_integrations,
    resolve_config,
)

_TARGET_READ = "products.managed_warehouse.backend.facade.api.get_managed_warehouse_target"
ACTION = ConnectorAction.SOURCE_VALIDATE
OLD_TOKEN = "fake-old-access-token-4c1d"
NEW_TOKEN = "fake-new-access-token-8a7e"
_WINDOW = ACTIONS[ACTION].max_timeout_seconds + REFRESH_MARGIN_SECONDS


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

    def _resolve(self, job_inputs: dict[str, Any], **kwargs: Any) -> ResolvedConfig:
        return resolve_config(self.team, "Resend", job_inputs, action=ACTION, api_version="v1", **kwargs)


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

    def test_a_pointer_under_an_option_that_is_not_selected_gets_no_snapshot(self) -> None:
        row = self._row(refreshed_ago=2000)
        job_inputs = {"auth_method": {"selection": "api_key", "api_key": "fake-key", "resend_integration_id": row.id}}

        assert self._resolve(job_inputs).integrations == []
        assert self.refreshes == []

    def test_a_pointer_to_a_row_of_another_kind_gets_no_snapshot(self) -> None:
        row = IntegrationManager.linear.oauth.create(
            self.team.id,
            external_id="acct-1",
            config={"expires_in": 3600, "refreshed_at": int(time.time()) - 2000},
            sensitive_config={"access_token": OLD_TOKEN, "refresh_token": "fake-refresh-token"},
        )

        assert self._resolve(_inputs(row.id)).integrations == []
        assert self._resolve({}, integration_ids=[row.id]).integrations == []
        assert self.refreshes == []

    @parameterized.expand(
        [
            ("only_the_action_args", {}, ["named"]),
            ("the_args_and_the_inputs", "pointed", ["pointed", "named"]),
            ("the_same_row_twice", "named", ["named"]),
        ]
    )
    def test_rows_that_the_action_args_name_are_resolved(
        self, _name: str, pointed: dict[str, Any] | str, expected: list[str]
    ) -> None:
        rows = {
            "named": self._row(external_id="acct-1", refreshed_ago=2000),
            "pointed": self._row(external_id="acct-2"),
        }
        job_inputs = _inputs(rows[pointed].id) if isinstance(pointed, str) else pointed

        config = resolve_config(
            self.team,
            "Resend",
            job_inputs,
            action=ConnectorAction.SOURCE_LIST_ACCOUNTS,
            integration_ids=[rows["named"].id, rows["named"].id],
        )

        assert [s.id for s in config.integrations] == [rows[name].id for name in expected]
        assert self.refreshes == [rows["named"].id]

    def test_a_terminal_grant_is_not_refreshed(self) -> None:
        row = self._row(refreshed_ago=4000, refresh_terminal=True)

        [snapshot] = self._resolve(_inputs(row.id)).integrations

        assert self.refreshes == []
        assert snapshot.sensitive_config["access_token"] == OLD_TOKEN

    def test_a_meta_token_is_swapped_by_its_own_adapter(self) -> None:
        row = IntegrationManager.meta_ads.oauth.create(
            self.team.id,
            external_id="acct-1",
            config={"expires_in": 3600, "refreshed_at": int(time.time()) - 4000},
            sensitive_config={"access_token": OLD_TOKEN},
        )

        with patch.object(MetaGraphIntegration, "refresh_access_token", autospec=True) as meta_refresh:
            config = resolve_config(
                self.team, "MetaAds", {"meta_ads_integration_id": row.id, "account_id": "1"}, action=ACTION
            )
            assert refresh_integrations(self.team.id, config).integrations == config.integrations

        assert [s.id for s in config.integrations] == [row.id]
        assert meta_refresh.call_count == 1
        assert self.refreshes == []

    def test_an_invalid_config_raises_without_its_values(self) -> None:
        with self.assertRaises(MalformedPayload) as error:
            self._resolve({**_inputs(), "not_finite": math.inf})

        assert "fake-api-key-not-a-pointer" not in str(error.exception)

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
        second_snapshots = self._resolve(_inputs(second.id)).integrations
        config = config.model_copy(update={"integrations": [*config.integrations, *second_snapshots]})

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

    @parameterized.expand([("named", True), ("not_named", False)])
    def test_a_row_of_another_team_is_dropped(self, _name: str, named: bool) -> None:
        row = self._row()
        config = self._resolve(_inputs(row.id))
        other_team = Team.objects.create(organization=self.organization, name="Other")

        refreshed = refresh_integrations(other_team.id, config, integration_ids=[row.id] if named else [])

        assert refreshed.integrations == []
        assert self.refreshes == []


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
