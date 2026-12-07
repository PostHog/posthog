import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from django.test import SimpleTestCase

from parameterized import parameterized

from products.warehouse_sources.backend.connector_gateway.contract import (
    CustomOAuth2RefreshError,
    CustomOAuth2Snapshot,
    TokenRefreshRequired,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.testing import (
    ScriptedResponse,
    always,
    scripted_network,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.custom.oauth2_snapshots import (
    CustomOAuth2SnapshotMismatch,
    use_custom_oauth2_snapshots,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.custom.source import (
    _OAUTH2_TOKEN_ERROR_MESSAGES,
    OAUTH2_CREDENTIALS_GONE_MESSAGE,
    CustomSource,
    ManifestValidationError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.custom import CustomSourceConfig

TEAM_ID = 7
OWNER_ID = 11
OTHER_USER_ID = 12
ROW_ID = "0190a1b2-0000-4000-8000-0000000000aa"
SOURCE_ID = "0190a1b2-0000-4000-8000-0000000000bb"
OTHER_SOURCE_ID = "0190a1b2-0000-4000-8000-0000000000cc"
SNAPSHOT_TOKEN = "fake-snapshot-access-token-3e9d"
NOW = datetime.now(UTC)
CLIENT_CONFIG = {"client_id": "cid", "token_url": "https://auth.example.com/token", "grant_type": "refresh_token"}


def _manifest(**auth_overrides: Any) -> dict[str, Any]:
    return {
        "client": {
            "base_url": "https://api.example.com",
            "auth": {"type": "oauth2", **CLIENT_CONFIG, **auth_overrides},
        },
        "resources": [{"name": "users", "primary_key": "id", "endpoint": {"path": "/users", "data_selector": "data"}}],
    }


def _config(**overrides: Any) -> CustomSourceConfig:
    values: dict[str, Any] = {"manifest_json": json.dumps(_manifest()), "auth_oauth2_integration_id": ROW_ID}
    return CustomSourceConfig(**{**values, **overrides})


def _snapshot(**overrides: Any) -> CustomOAuth2Snapshot:
    values: dict[str, Any] = {
        "id": ROW_ID,
        "external_data_source_id": None,
        "created_by_id": OWNER_ID,
        "config": {**CLIENT_CONFIG, "refreshed_at": int((NOW - timedelta(minutes=5)).timestamp())},
        "access_token": SNAPSHOT_TOKEN,
        "token_expiry": (NOW + timedelta(hours=1)).isoformat(),
        "refresh_error": None,
    }
    return CustomOAuth2Snapshot(**{**values, **overrides})


def _validate(config: CustomSourceConfig, *, source_id: str | None = None, owner_user_id: int | None = OWNER_ID) -> Any:
    return CustomSource().validate_credentials(config, TEAM_ID, source_id=source_id, owner_user_id=owner_user_id)


def _preview(config: CustomSourceConfig) -> Any:
    return CustomSource().preview_resource(config, TEAM_ID, "users", owner_user_id=OWNER_ID)


def _schemas(config: CustomSourceConfig) -> Any:
    return CustomSource().get_schemas(config, TEAM_ID)


_ROWS = always(ScriptedResponse(json={"data": [{"id": 1}]}))


class TestCustomSourceReadsSnapshots(SimpleTestCase):
    @parameterized.expand(
        [
            ("validate_credentials", _validate, 1),
            ("preview_resource", _preview, 1),
            ("get_schemas", _schemas, 0),
        ]
    )
    def test_call_uses_the_snapshot_token_without_a_database(
        self, _name: str, call: Callable[..., Any], expected_requests: int
    ) -> None:
        with (
            use_custom_oauth2_snapshots(team_id=TEAM_ID, snapshots=[_snapshot()]),
            scripted_network(_ROWS) as network,
        ):
            call(_config())

        assert network.blocked_database_reads == 0
        assert len(network.requests_log) == expected_requests
        assert all(request.headers["authorization"] == f"Bearer {SNAPSHOT_TOKEN}" for request in network.requests_log)
        assert all(request.origin == "https://api.example.com" for request in network.requests_log)

    @parameterized.expand(
        [
            ("create_own_unbound_row", None, OWNER_ID, None, OWNER_ID, True),
            ("create_without_owner", None, None, None, None, True),
            ("update_row_bound_to_this_source", SOURCE_ID, OWNER_ID, SOURCE_ID, OWNER_ID, True),
            ("update_row_bound_to_this_source_by_teammate", SOURCE_ID, OWNER_ID, SOURCE_ID, OTHER_USER_ID, True),
            ("create_row_bound_to_a_source", SOURCE_ID, OWNER_ID, None, OWNER_ID, False),
            ("create_teammates_unbound_row", None, OTHER_USER_ID, None, OWNER_ID, False),
            ("update_row_bound_to_another_source", OTHER_SOURCE_ID, OWNER_ID, SOURCE_ID, OWNER_ID, False),
            ("update_teammates_unbound_row", None, OTHER_USER_ID, SOURCE_ID, OWNER_ID, False),
            # Django claims an unbound row before the call. A row that is still unbound fails closed.
            ("update_unclaimed_row", None, OWNER_ID, SOURCE_ID, OWNER_ID, False),
        ]
    )
    def test_validate_credentials_applies_the_owner_and_binding_checks(
        self,
        _name: str,
        bound_source_id: str | None,
        created_by_id: int | None,
        source_id: str | None,
        owner_user_id: int | None,
        accepted: bool,
    ) -> None:
        snapshot = _snapshot(external_data_source_id=bound_source_id, created_by_id=created_by_id)
        with (
            use_custom_oauth2_snapshots(team_id=TEAM_ID, snapshots=[snapshot]),
            scripted_network(_ROWS) as network,
        ):
            ok, error = _validate(_config(), source_id=source_id, owner_user_id=owner_user_id)

        if accepted:
            assert (ok, error) == (True, None)
            assert len(network.requests_log) == 1
        else:
            assert (ok, error) == (False, OAUTH2_CREDENTIALS_GONE_MESSAGE)
            assert network.requests_log == []

    @parameterized.expand(
        [
            ("row_bound_to_a_source", _snapshot(external_data_source_id=SOURCE_ID)),
            ("teammates_unbound_row", _snapshot(created_by_id=OTHER_USER_ID)),
            ("row_not_resolved", None),
        ]
    )
    def test_preview_rejects_a_row_it_may_not_use(self, _name: str, snapshot: CustomOAuth2Snapshot | None) -> None:
        with (
            use_custom_oauth2_snapshots(team_id=TEAM_ID, snapshots=[snapshot] if snapshot else []),
            scripted_network(_ROWS) as network,
            pytest.raises(ManifestValidationError, match="no longer available"),
        ):
            _preview(_config())

        assert network.requests_log == []

    @parameterized.expand([("validate_credentials", _validate), ("preview_resource", _preview)])
    def test_token_due_for_refresh_asks_django_for_a_new_one(self, _name: str, call: Callable[..., Any]) -> None:
        # Half of the token lifetime has passed, so Django would refresh it before it sends the token.
        snapshot = _snapshot(
            config={**CLIENT_CONFIG, "refreshed_at": int((NOW - timedelta(minutes=50)).timestamp())},
            token_expiry=(NOW + timedelta(minutes=10)).isoformat(),
        )
        with (
            use_custom_oauth2_snapshots(team_id=TEAM_ID, snapshots=[snapshot]),
            scripted_network(_ROWS) as network,
            pytest.raises(TokenRefreshRequired) as raised,
        ):
            call(_config())

        assert raised.value.integration_id == ROW_ID
        assert network.requests_log == []

    @parameterized.expand(
        [
            (
                "validate_permanent",
                _validate,
                True,
                (False, _OAUTH2_TOKEN_ERROR_MESSAGES["invalid_grant"]),
            ),
            ("validate_transient", _validate, False, (True, None)),
            ("preview_permanent", _preview, True, "Token request failed: invalid_grant"),
            ("preview_transient", _preview, False, "Token request failed: invalid_grant"),
        ]
    )
    def test_refresh_error_from_django_gives_the_usual_result(
        self, _name: str, call: Callable[..., Any], is_permanent: bool, expected: Any
    ) -> None:
        refresh_error = CustomOAuth2RefreshError(
            message="Token request failed: invalid_grant", error_code="invalid_grant", is_permanent=is_permanent
        )
        snapshot = _snapshot(token_expiry=(NOW - timedelta(minutes=1)).isoformat(), refresh_error=refresh_error)
        with (
            use_custom_oauth2_snapshots(team_id=TEAM_ID, snapshots=[snapshot]),
            scripted_network(_ROWS) as network,
        ):
            result = call(_config())

        assert (result.error if call is _preview else result) == expected
        assert network.requests_log == []

    @parameterized.expand(
        [
            (
                "static_secrets_not_adopted",
                _config(auth_oauth2_integration_id=None, auth_oauth2_client_secret="fake-client-secret"),
                OWNER_ID,
            ),
            ("re_entered_secret_not_adopted", _config(auth_oauth2_refresh_token="fake-new-refresh-token"), OWNER_ID),
            (
                "client_config_not_stored",
                _config(manifest_json=json.dumps(_manifest(token_url="https://other.example.com/token"))),
                OWNER_ID,
            ),
            ("no_row_to_read_the_token_from", _config(auth_oauth2_integration_id=None), OWNER_ID),
            (
                "static_secrets_without_an_owner",
                _config(auth_oauth2_integration_id=None, auth_oauth2_client_secret="fake-client-secret"),
                None,
            ),
        ]
    )
    def test_row_write_that_django_skipped_fails_closed(
        self, _name: str, config: CustomSourceConfig, owner_user_id: int | None
    ) -> None:
        with (
            use_custom_oauth2_snapshots(team_id=TEAM_ID, snapshots=[_snapshot()]),
            scripted_network(_ROWS) as network,
            pytest.raises(CustomOAuth2SnapshotMismatch),
        ):
            _validate(config, owner_user_id=owner_user_id)

        assert network.requests_log == []
