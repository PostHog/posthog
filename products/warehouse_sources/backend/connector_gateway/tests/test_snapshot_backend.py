import time
from collections.abc import Callable
from typing import Any

import pytest

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.integrations import IntegrationManager, IntegrationNotFound, IntegrationPatch
from posthog.integrations.backend import use_backend
from posthog.integrations.contracts import SOURCE_MARKER_CONFIG_KEY
from posthog.models.integration.oauth import OauthIntegration

from products.warehouse_sources.backend.connector_gateway.contract import IntegrationSnapshot, TokenRefreshRequired
from products.warehouse_sources.backend.connector_gateway.snapshot_backend import (
    SnapshotBackend,
    UnsupportedSnapshotOperation,
)

TEAM_ID = 7
OTHER_TEAM_ID = 8
SECRET_TOKEN = "fake-access-token-9d2c71"
SECRET_REFRESH_TOKEN = "fake-refresh-token-5e0b33"


def _snapshot(**overrides: Any) -> IntegrationSnapshot:
    values: dict[str, Any] = {
        "id": 11,
        "reference": "integration:11",
        "kind": "resend",
        "integration_id": "acct-1",
        "auth_type": "oauth",
        "config": {"expires_in": 3600, "refreshed_at": int(time.time())},
        "sensitive_config": {"access_token": SECRET_TOKEN, "refresh_token": SECRET_REFRESH_TOKEN},
        "errors": "",
    }
    return IntegrationSnapshot(**{**values, **overrides})


# SimpleTestCase fails any database query, so every test here also proves that the backend makes none.
class TestSnapshotBackend(SimpleTestCase):
    def _install(self, *snapshots: IntegrationSnapshot) -> SnapshotBackend:
        backend = SnapshotBackend(team_id=TEAM_ID, snapshots=snapshots)
        self.enterContext(use_backend(backend))
        return backend

    @parameterized.expand(
        [
            ("any_reader", lambda: IntegrationManager.any.get(TEAM_ID, 11)),
            ("kind_and_auth_type", lambda: IntegrationManager.resend.oauth.get(TEAM_ID, 11)),
            ("many", lambda: IntegrationManager.any.get_many(TEAM_ID, [11, 99])[11]),
            ("find_by_external_id", lambda: IntegrationManager.resend.oauth.find(TEAM_ID, external_id="acct-1")),
        ]
    )
    def test_reads_return_the_snapshot(self, _name: str, read: Callable[[], Any]) -> None:
        self._install(_snapshot(errors="TOKEN_REFRESH_FAILED"))

        record = read()

        assert (record.id, record.team_id, record.kind, record.integration_id, record.auth_type) == (
            11,
            TEAM_ID,
            "resend",
            "acct-1",
            "oauth",
        )
        assert (record.access_token, record.refresh_token, record.errors) == (
            SECRET_TOKEN,
            SECRET_REFRESH_TOKEN,
            "TOKEN_REFRESH_FAILED",
        )

    def test_reads_see_every_snapshot(self) -> None:
        self._install(_snapshot(), _snapshot(id=12, reference="integration:12", integration_id="acct-2"))

        assert [row.id for row in IntegrationManager.resend.oauth.list(TEAM_ID)] == [11, 12]
        assert IntegrationManager.any.get(TEAM_ID, 12).integration_id == "acct-2"

    @parameterized.expand(
        [
            ("unknown_id", lambda: IntegrationManager.any.get(TEAM_ID, 99)),
            ("other_team", lambda: IntegrationManager.any.get(OTHER_TEAM_ID, 11)),
            ("other_kind", lambda: IntegrationManager.github.oauth.get(TEAM_ID, 11)),
            ("other_auth_type", lambda: IntegrationManager.resend.token.get(TEAM_ID, 11)),
        ]
    )
    def test_reads_outside_the_snapshot_raise_not_found(self, _name: str, read: Callable[[], Any]) -> None:
        self._install(_snapshot())

        with pytest.raises(IntegrationNotFound):
            read()

    def test_source_rows_keep_the_scope_rules_of_the_sdk(self) -> None:
        self._install(_snapshot(config={SOURCE_MARKER_CONFIG_KEY: "Resend"}))

        with pytest.raises(IntegrationNotFound):
            IntegrationManager.any.get(TEAM_ID, 11)
        assert IntegrationManager.source("resend").oauth.get(TEAM_ID, 11).id == 11

    def test_a_change_to_a_returned_row_does_not_change_the_snapshot(self) -> None:
        self._install(_snapshot())

        first = IntegrationManager.any.get(TEAM_ID, 11)
        assert isinstance(first.config, dict) and isinstance(first.sensitive_config, dict)
        first.config["expires_in"] = 1
        first.sensitive_config["access_token"] = "changed"

        second = IntegrationManager.any.get(TEAM_ID, 11)
        assert (second.config["expires_in"], second.access_token) == (3600, SECRET_TOKEN)

    @parameterized.expand(
        [
            ("past_half_of_its_lifetime", 2000, None),
            ("refused_by_the_provider", 10, SECRET_TOKEN),
            ("held_token_without_a_stored_token", 10, ""),
        ]
    )
    def test_refresh_that_needs_the_provider_raises_token_refresh_required(
        self, _name: str, refreshed_ago: int, stale_access_token: str | None
    ) -> None:
        sensitive_config = {"refresh_token": SECRET_REFRESH_TOKEN}
        if stale_access_token != "":
            sensitive_config["access_token"] = SECRET_TOKEN
        backend = self._install(
            _snapshot(
                config={"expires_in": 3600, "refreshed_at": int(time.time()) - refreshed_ago},
                sensitive_config=sensitive_config,
            )
        )
        assert backend.refresh_requested_ids == frozenset()

        with pytest.raises(TokenRefreshRequired) as error:
            IntegrationManager.resend.oauth.refresh_access_token(TEAM_ID, 11, stale_access_token=stale_access_token)

        assert error.value.integration_id == 11
        assert backend.refresh_requested_ids == frozenset({11})

    @parameterized.expand(
        [
            ("past_half_of_its_lifetime", 2000, None),
            ("refused_by_the_provider", 10, SECRET_TOKEN),
        ]
    )
    def test_refresh_of_a_row_whose_refresh_failed_returns_the_failed_row(
        self, _name: str, refreshed_ago: int, stale_access_token: str | None
    ) -> None:
        backend = self._install(
            _snapshot(
                config={"expires_in": 3600, "refreshed_at": int(time.time()) - refreshed_ago},
                errors="TOKEN_REFRESH_FAILED",
            )
        )

        record = IntegrationManager.resend.oauth.refresh_access_token(
            TEAM_ID, 11, stale_access_token=stale_access_token
        )

        assert (record.access_token, record.errors) == (SECRET_TOKEN, "TOKEN_REFRESH_FAILED")
        assert backend.refresh_requested_ids == frozenset()

    def test_a_refresh_request_that_the_connector_swallows_is_still_recorded(self) -> None:
        backend = self._install(_snapshot(config={"expires_in": 3600, "refreshed_at": int(time.time()) - 2000}))
        record = IntegrationManager.resend.oauth.get(TEAM_ID, 11)

        try:
            OauthIntegration(record).refresh_access_token()
        except Exception:
            # Some connectors turn every exception into a failed validation.
            pass

        assert backend.refresh_requested_ids == frozenset({11})

    @parameterized.expand([("no_held_token", None), ("another_token_was_refused", "an-older-token")])
    def test_refresh_of_a_fresh_token_returns_the_snapshot(self, _name: str, stale_access_token: str | None) -> None:
        self._install(_snapshot())

        record = IntegrationManager.resend.oauth.refresh_access_token(
            TEAM_ID, 11, stale_access_token=stale_access_token
        )

        assert record.access_token == SECRET_TOKEN

    def test_a_connector_refresh_raises_token_refresh_required(self) -> None:
        self._install(_snapshot())
        record = IntegrationManager.resend.oauth.get(TEAM_ID, 11)

        # A connector refreshes with the token it holds, which the snapshot still stores.
        with pytest.raises(TokenRefreshRequired):
            OauthIntegration(record).refresh_access_token()

    @parameterized.expand(
        [
            ("update", lambda: IntegrationManager.resend.oauth.update(TEAM_ID, 11, errors="x")),
            ("upsert", lambda: IntegrationManager.resend.oauth.upsert(TEAM_ID, "acct-1", config={})),
            (
                "create",
                lambda: IntegrationManager.resend.oauth.create(TEAM_ID, external_id="acct-2", config={}),
            ),
            (
                "update_by_external_id",
                lambda: IntegrationManager.resend.oauth.update_by_external_id("acct-1", IntegrationPatch(errors="x")),
            ),
            ("count_across_teams", lambda: IntegrationManager.resend.oauth.count_by_external_id("acct-1")),
            ("exists_across_teams", lambda: IntegrationManager.resend.oauth.exists_by_external_id("acct-1")),
            ("find_in_other_teams", lambda: IntegrationManager.any.find(team_ids=[TEAM_ID, OTHER_TEAM_ID])),
        ]
    )
    def test_writes_and_reads_of_every_team_raise(self, _name: str, call: Callable[[], Any]) -> None:
        self._install(_snapshot())

        with pytest.raises(UnsupportedSnapshotOperation):
            call()

    def test_repr_hides_secrets(self) -> None:
        self._install(_snapshot())

        text = repr(IntegrationManager.any.get(TEAM_ID, 11))

        assert SECRET_TOKEN not in text
        assert SECRET_REFRESH_TOKEN not in text
