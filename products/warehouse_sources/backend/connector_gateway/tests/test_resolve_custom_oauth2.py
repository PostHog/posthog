import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from parameterized import parameterized

from posthog.models import Team, User
from posthog.models.integration import ERROR_TOKEN_REFRESH_FAILED

from products.warehouse_sources.backend.connector_gateway.contract import (
    ACTIONS,
    ConnectorAction,
    PreviewResourceArgs,
    ResolvedConfig,
    build_request,
    encode_request,
)
from products.warehouse_sources.backend.connector_gateway.resolve import (
    build_team_context,
    refresh_integrations,
    resolve_config,
    resolve_source_config,
)
from products.warehouse_sources.backend.logic.source_inputs import SourceInputsStore
from products.warehouse_sources.backend.models import ExternalDataSource
from products.warehouse_sources.backend.models.custom_oauth2_integration import CustomOAuth2Integration
from products.warehouse_sources.backend.temporal.data_imports.sources.common.testing import (
    FakeNetwork,
    ScriptedResponse,
    always,
    scripted_network,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.custom.oauth2_snapshots import (
    use_custom_oauth2_snapshots,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.custom.source import (
    OAUTH2_CREDENTIALS_GONE_MESSAGE,
    OAUTH2_TOKEN_ERROR_MESSAGES,
    CustomSource,
)

AUTH_MODULE = "products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.auth"
VALIDATE = ConnectorAction.SOURCE_VALIDATE
PREVIEW = ConnectorAction.SOURCE_PREVIEW_RESOURCE
STORED_TOKEN = "fake-stored-access-token-51c2"
MINTED_TOKEN = "fake-minted-access-token-9b0f"
OTHER_WORKER_TOKEN = "fake-other-worker-token-77ad"
CLIENT_CONFIG = {"client_id": "cid", "token_url": "https://auth.example.com/token", "grant_type": "refresh_token"}


@dataclass(frozen=True)
class _CallOutcome:
    result: Any
    network: FakeNetwork


def _token_response(status_code: int = 200, payload: dict[str, Any] | None = None) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.raw.read.return_value = json.dumps(payload or {}).encode()
    return response


def _manifest(*, endpoint: dict[str, Any] | None = None, **auth_overrides: Any) -> str:
    return json.dumps(
        {
            "client": {
                "base_url": "https://api.example.com",
                "auth": {"type": "oauth2", **CLIENT_CONFIG, **auth_overrides},
            },
            "resources": [
                {
                    "name": "users",
                    "primary_key": "id",
                    "endpoint": endpoint or {"path": "/users", "data_selector": "data"},
                }
            ],
        }
    )


TYPED_SECRETS = {"auth_oauth2_client_secret": "fake-client-secret", "auth_oauth2_refresh_token": "fake-refresh-token"}
# The call rejects this manifest before its row writes: the resolve param names no parent resource.
REJECTED_MANIFEST = _manifest(endpoint={"path": "/users/{id}", "params": {"id": {"type": "resolve", "field": "id"}}})


class TestResolveCustomOAuth2(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.token_endpoint = self.enterContext(patch(f"{AUTH_MODULE}.make_tracked_session")).return_value.post
        self.token_endpoint.return_value = _token_response(
            payload={"access_token": MINTED_TOKEN, "expires_in": 3600, "refresh_token": "fake-rotated-refresh-token"}
        )

    def _source(self, name: str) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team=self.team,
            source_id=f"sid-{name}",
            connection_id=f"cid-{name}",
            status="Completed",
            source_type="Custom",
        )

    def _row(
        self,
        *,
        source: ExternalDataSource | None = None,
        created_by: User | None = None,
        expires_in: timedelta = timedelta(hours=1),
        minted_ago: timedelta = timedelta(minutes=5),
        access_token: str | None = STORED_TOKEN,
    ) -> CustomOAuth2Integration:
        now = datetime.now(UTC)
        return CustomOAuth2Integration.objects.for_team(self.team.pk).create(
            team=self.team,
            external_data_source=source,
            created_by=created_by or self.user,
            config={**CLIENT_CONFIG, "refreshed_at": int((now - minted_ago).timestamp())},
            sensitive_config={
                "client_secret": "fake-client-secret",
                "refresh_token": "fake-refresh-token",
                "access_token": access_token,
                "token_expiry": (now + expires_in).isoformat(),
            },
        )

    def _reload(self, row: CustomOAuth2Integration) -> CustomOAuth2Integration:
        return CustomOAuth2Integration.objects.for_team(self.team.pk).get(pk=row.pk)

    def _resolve(
        self,
        job_inputs: dict[str, Any],
        *,
        action: ConnectorAction = VALIDATE,
        source_id: str | None = None,
        with_owner: bool = True,
    ) -> ResolvedConfig:
        return resolve_config(
            self.team,
            "Custom",
            job_inputs,
            action=action,
            source_id=source_id,
            owner_user_id=self.user.pk if with_owner else None,
        )

    def _call(self, resolved: ResolvedConfig, call: Callable[[Any], Any]) -> _CallOutcome:
        source = CustomSource()
        with (
            use_custom_oauth2_snapshots(team_id=self.team.pk, snapshots=resolved.custom_oauth2_integrations),
            scripted_network(always(ScriptedResponse(json={"data": [{"id": 1}]}))) as network,
        ):
            result = call(source.parse_config(resolved.job_inputs))
        assert network.blocked_database_reads == 0
        return _CallOutcome(result=result, network=network)

    def _validate(self, source_id: str | None = None) -> Callable[[Any], Any]:
        return lambda config: CustomSource().validate_credentials(
            config, self.team.pk, source_id=source_id, owner_user_id=self.user.pk
        )

    def _preview(self) -> Callable[[Any], Any]:
        return lambda config: CustomSource().preview_resource(config, self.team.pk, "users", owner_user_id=self.user.pk)

    @parameterized.expand([("validate_credentials", VALIDATE), ("preview_resource", PREVIEW)])
    def test_typed_secrets_are_stored_before_a_call_that_needs_no_database(
        self, _name: str, action: ConnectorAction
    ) -> None:
        job_inputs = {
            "manifest_json": _manifest(),
            "auth_oauth2_client_secret": "fake-client-secret",
            "auth_oauth2_refresh_token": "fake-refresh-token",
        }

        resolved = self._resolve(job_inputs, action=action)

        row = CustomOAuth2Integration.objects.for_team(self.team.pk).get()
        assert row.created_by_id == self.user.pk
        assert row.external_data_source_id is None
        assert row.sensitive_config["refresh_token"] == "fake-rotated-refresh-token"
        assert resolved.job_inputs == {"manifest_json": _manifest(), "auth_oauth2_integration_id": str(row.pk)}
        [snapshot] = resolved.custom_oauth2_integrations
        assert (snapshot.id, snapshot.access_token) == (str(row.pk), MINTED_TOKEN)

        call = self._validate() if action == VALIDATE else self._preview()
        outcome = self._call(resolved, call)

        if action == VALIDATE:
            assert outcome.result == (True, None)
        else:
            assert (outcome.result.error, outcome.result.rows) == (None, [{"id": 1}])
        assert [request.headers["authorization"] for request in outcome.network.requests_log] == [
            f"Bearer {MINTED_TOKEN}"
        ]
        assert self.token_endpoint.call_count == 1

    @parameterized.expand(
        [
            ("fresh_token", timedelta(hours=1), timedelta(minutes=5), STORED_TOKEN, 0),
            ("no_token", timedelta(hours=1), timedelta(minutes=5), None, 1),
            ("half_of_the_lifetime_passed", timedelta(minutes=20), timedelta(minutes=40), STORED_TOKEN, 1),
            # The token is new, but it ends before a call that starts now can end.
            ("ends_within_the_call", timedelta(seconds=80), timedelta(seconds=10), STORED_TOKEN, 1),
            ("expired", -timedelta(minutes=1), timedelta(hours=1), STORED_TOKEN, 1),
        ]
    )
    def test_token_is_refreshed_in_django_when_it_would_expire_during_the_call(
        self, _name: str, expires_in: timedelta, minted_ago: timedelta, access_token: str | None, mints: int
    ) -> None:
        row = self._row(expires_in=expires_in, minted_ago=minted_ago, access_token=access_token)

        resolved = self._resolve({"manifest_json": _manifest(), "auth_oauth2_integration_id": str(row.pk)})

        assert self.token_endpoint.call_count == mints
        expected_token = MINTED_TOKEN if mints else STORED_TOKEN
        assert resolved.custom_oauth2_integrations[0].access_token == expected_token
        assert self._reload(row).access_token == expected_token
        result = self._call(resolved, self._validate()).result
        assert result == (True, None)

    def test_failed_refresh_in_django_gives_the_call_its_usual_error(self) -> None:
        self.token_endpoint.return_value = _token_response(
            400, {"error": "invalid_grant", "error_description": "rejected fake-client-secret and fake-refresh-token"}
        )
        row = self._row(expires_in=-timedelta(minutes=1))

        resolved = self._resolve({"manifest_json": _manifest(), "auth_oauth2_integration_id": str(row.pk)})

        assert self._reload(row).errors == ERROR_TOKEN_REFRESH_FAILED
        refresh_error = resolved.custom_oauth2_integrations[0].refresh_error
        assert refresh_error is not None
        assert "rejected *** and ***" in refresh_error.message
        outcome = self._call(resolved, self._validate())
        assert outcome.result == (False, OAUTH2_TOKEN_ERROR_MESSAGES["invalid_grant"])
        assert outcome.network.requests_log == []

    @parameterized.expand(
        [
            ("update_with_another_sources_row", "owner", "attacker", None),
            ("create_with_a_bound_row", "owner", None, None),
            ("create_with_a_teammates_unbound_row", None, None, "teammate"),
        ]
    )
    def test_row_the_call_may_not_use_is_not_written_or_sent(
        self, _name: str, bound_to: str | None, updated_source: str | None, created_by: str | None
    ) -> None:
        teammate = User.objects.create_and_join(self.organization, "teammate@example.com", None)
        row = self._row(
            source=self._source(bound_to) if bound_to else None,
            created_by=teammate if created_by else None,
            expires_in=-timedelta(minutes=1),
        )
        source_id = str(self._source(updated_source).pk) if updated_source else None
        job_inputs = {
            "manifest_json": _manifest(token_url="https://other.example.com/token"),
            "auth_oauth2_integration_id": str(row.pk),
            "auth_oauth2_refresh_token": "fake-re-entered-refresh-token",
        }

        resolved = self._resolve(job_inputs, source_id=source_id)

        assert resolved.job_inputs == {
            "manifest_json": job_inputs["manifest_json"],
            "auth_oauth2_integration_id": str(row.pk),
        }
        assert resolved.custom_oauth2_integrations == []
        stored = self._reload(row)
        assert (stored.config, stored.external_data_source_id) == (row.config, row.external_data_source_id)
        self.token_endpoint.assert_not_called()
        outcome = self._call(resolved, self._validate(source_id))
        assert outcome.result == (False, OAUTH2_CREDENTIALS_GONE_MESSAGE)
        assert outcome.network.requests_log == []

    def test_update_claims_the_unbound_row_before_the_call(self) -> None:
        row = self._row()
        source_id = str(self._source("a").pk)

        resolved = self._resolve(
            {"manifest_json": _manifest(), "auth_oauth2_integration_id": str(row.pk)}, source_id=source_id
        )

        assert str(self._reload(row).external_data_source_id) == source_id
        assert resolved.custom_oauth2_integrations[0].external_data_source_id == source_id
        result = self._call(resolved, self._validate(source_id)).result
        assert result == (True, None)

    @parameterized.expand(
        [
            ("schema_listing", ConnectorAction.SOURCE_DISCOVER_SCHEMAS, _manifest(), True),
            ("manifest_the_call_rejects", VALIDATE, REJECTED_MANIFEST, True),
            ("validate_without_an_owner_or_a_source", VALIDATE, _manifest(), False),
            ("preview_without_an_owner", PREVIEW, _manifest(), False),
        ]
    )
    def test_typed_secrets_that_django_did_not_store_are_not_sent(
        self, _name: str, action: ConnectorAction, manifest_json: str, with_owner: bool
    ) -> None:
        resolved = self._resolve(
            {"manifest_json": manifest_json, **TYPED_SECRETS}, action=action, with_owner=with_owner
        )

        args = PreviewResourceArgs(resource_name="users") if action == PREVIEW else ACTIONS[action].args_model()
        request = build_request(
            action=action, args=args, request_id="req-1", team=build_team_context(self.team), config=resolved
        )
        wire = encode_request(request).decode()
        assert [secret for secret in TYPED_SECRETS.values() if secret in wire] == []
        assert resolved.job_inputs == {"manifest_json": manifest_json}
        assert resolved.custom_oauth2_integrations == []
        assert not CustomOAuth2Integration.objects.for_team(self.team.pk).exists()
        self.token_endpoint.assert_not_called()

    @parameterized.expand([("validate_credentials", VALIDATE), ("preview_resource", PREVIEW)])
    def test_call_without_an_owner_gets_no_unbound_row(self, _name: str, action: ConnectorAction) -> None:
        teammate = User.objects.create_and_join(self.organization, "teammate@example.com", None)
        row = self._row(created_by=teammate, expires_in=-timedelta(minutes=1))

        resolved = self._resolve(
            {"manifest_json": _manifest(), "auth_oauth2_integration_id": str(row.pk)}, action=action, with_owner=False
        )

        assert resolved.custom_oauth2_integrations == []
        assert self._reload(row).access_token == STORED_TOKEN
        self.token_endpoint.assert_not_called()

    def test_stored_source_validation_reads_its_own_bound_row(self) -> None:
        source = self._source("stored")
        row = self._row(source=source)
        SourceInputsStore.save(source, {"manifest_json": _manifest(), "auth_oauth2_integration_id": str(row.pk)})

        resolved = resolve_source_config(source, action=VALIDATE)

        assert [snapshot.id for snapshot in resolved.custom_oauth2_integrations] == [str(row.pk)]
        result = self._call(resolved, self._validate(str(source.pk))).result
        assert result == (True, None)

    @parameterized.expand([("first_resolution", False), ("refresh_after_token_refresh_required", True)])
    def test_row_bound_to_a_source_before_the_locked_refresh_is_not_minted_or_sent(
        self, _name: str, after_token_refresh_required: bool
    ) -> None:
        row = self._row(expires_in=timedelta(hours=1) if after_token_refresh_required else -timedelta(minutes=1))
        job_inputs = {"manifest_json": _manifest(), "auth_oauth2_integration_id": str(row.pk)}
        other_source = self._source("other")
        refresh_and_persist = CustomOAuth2Integration.refresh_and_persist

        def bound_by_another_request(integration: CustomOAuth2Integration, **kwargs: Any) -> str:
            CustomOAuth2Integration.objects.for_team(self.team.pk).filter(pk=row.pk).update(
                external_data_source=other_source
            )
            return refresh_and_persist(integration, **kwargs)

        resolved = self._resolve(job_inputs, action=PREVIEW) if after_token_refresh_required else None
        with patch.object(
            CustomOAuth2Integration, "refresh_and_persist", autospec=True, side_effect=bound_by_another_request
        ):
            if resolved is None:
                resolved = self._resolve(job_inputs, action=PREVIEW)
            else:
                resolved = refresh_integrations(self.team.pk, resolved)

        assert resolved.custom_oauth2_integrations == []
        self.token_endpoint.assert_not_called()

    @parameterized.expand(
        [
            ("row_still_holds_the_stale_token", None, False, 1, MINTED_TOKEN),
            ("another_worker_refreshed_the_row", OTHER_WORKER_TOKEN, False, 0, OTHER_WORKER_TOKEN),
            ("only_another_row_is_named", None, True, 0, STORED_TOKEN),
        ]
    )
    def test_refresh_after_token_refresh_required(
        self, _name: str, stored_by_other_worker: str | None, name_other_row: bool, mints: int, expected: str
    ) -> None:
        row = self._row()
        resolved = self._resolve({"manifest_json": _manifest(), "auth_oauth2_integration_id": str(row.pk)})
        if stored_by_other_worker:
            row.sensitive_config["access_token"] = stored_by_other_worker
            row.save(update_fields=["sensitive_config"])

        refreshed = refresh_integrations(
            self.team.pk, resolved, integration_ids=["0190a1b2-0000-4000-8000-0000000000ff"] if name_other_row else None
        )

        assert self.token_endpoint.call_count == mints
        assert [snapshot.access_token for snapshot in refreshed.custom_oauth2_integrations] == [expected]

    @parameterized.expand([("named_row", None), ("unnamed_row", ["0190a1b2-0000-4000-8000-0000000000ff"])])
    def test_refresh_drops_a_row_of_another_team(self, _name: str, integration_ids: list[str] | None) -> None:
        row = self._row()
        resolved = self._resolve({"manifest_json": _manifest(), "auth_oauth2_integration_id": str(row.pk)})
        other_team = Team.objects.create(organization=self.organization)

        refreshed = refresh_integrations(other_team.pk, resolved, integration_ids=integration_ids)

        assert refreshed.custom_oauth2_integrations == []
        self.token_endpoint.assert_not_called()

    def test_refresh_drops_a_deleted_row(self) -> None:
        row = self._row()
        resolved = self._resolve({"manifest_json": _manifest(), "auth_oauth2_integration_id": str(row.pk)})
        CustomOAuth2Integration.objects.for_team(self.team.pk).filter(pk=row.pk).delete()

        refreshed = refresh_integrations(self.team.pk, resolved)

        assert refreshed.custom_oauth2_integrations == []
        result = self._call(refreshed, self._validate()).result
        assert result == (False, OAUTH2_CREDENTIALS_GONE_MESSAGE)
