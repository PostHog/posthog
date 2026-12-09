from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from products.managed_warehouse.backend.presentation import hogtower, hogtower_auth


def test_build_headers_reads_oidc_token_file_and_rotates(tmp_path: Path, settings):
    token_file = tmp_path / "token"
    token_file.write_text("jwt-token-v1\n", encoding="utf-8")
    settings.HOGTOWER_API_TOKEN_FILE = str(token_file)
    settings.HOGTOWER_INTERNAL_SECRET = "legacy-secret"

    with hogtower_auth.hogtower_request_context(user_uuid="user-123"):
        headers = hogtower_auth.build_headers(org_id="org-1", team_ids=[42, 7, 42])

    assert headers == {
        "Authorization": "Bearer jwt-token-v1",
        "X-PostHog-Org-Id": "org-1",
        "X-PostHog-Team-Id": "7,42",
        "X-PostHog-User-UUID": "user-123",
    }
    assert hogtower_auth.INTERNAL_SECRET_HEADER not in headers

    # Simulate kubelet rotating the projected token file on disk.
    token_file.write_text("jwt-token-v2", encoding="utf-8")
    headers_v2 = hogtower_auth.build_headers(org_id="org-1")
    assert headers_v2 == {
        "Authorization": "Bearer jwt-token-v2",
        "X-PostHog-Org-Id": "org-1",
    }


def test_build_headers_fails_closed_when_token_file_missing_or_empty(tmp_path: Path, settings):
    settings.HOGTOWER_INTERNAL_SECRET = "legacy-secret"
    settings.HOGTOWER_API_TOKEN_FILE = str(tmp_path / "missing")
    with pytest.raises(RuntimeError, match="Failed to read HOGTOWER_API_TOKEN_FILE"):
        hogtower_auth.build_headers(org_id="org-1")

    empty_file = tmp_path / "empty"
    empty_file.write_text("   \n", encoding="utf-8")
    settings.HOGTOWER_API_TOKEN_FILE = str(empty_file)
    with pytest.raises(RuntimeError, match="is empty"):
        hogtower_auth.build_headers(org_id="org-1")


def test_build_headers_falls_back_to_legacy_secret_when_token_file_unset(settings):
    settings.HOGTOWER_API_TOKEN_FILE = None
    settings.HOGTOWER_INTERNAL_SECRET = "legacy-secret"

    headers = hogtower_auth.build_headers(org_id="org-1")
    assert headers == {
        hogtower_auth.INTERNAL_SECRET_HEADER: "legacy-secret",
        "X-PostHog-Org-Id": "org-1",
    }


def test_build_headers_rejects_team_ids_without_org_id(settings):
    settings.HOGTOWER_API_TOKEN_FILE = None
    settings.HOGTOWER_INTERNAL_SECRET = "legacy-secret"

    with pytest.raises(ValueError, match="team_ids requires org_id"):
        hogtower_auth.build_headers(team_ids=[42])


def test_hogtower_routes_send_expected_tenancy_headers(tmp_path: Path, settings):
    token_file = tmp_path / "token"
    token_file.write_text("oidc-jwt", encoding="utf-8")
    settings.HOGTOWER_API_URL = "https://hogtower.example.invalid"
    settings.HOGTOWER_API_TOKEN_FILE = str(token_file)
    settings.HOGTOWER_INTERNAL_SECRET = "legacy-secret"

    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {"warehouses": []}

    with patch.object(hogtower.internal_requests, "request", return_value=fake_resp) as mock_req:
        hogtower.list_warehouses()
        _, kwargs = mock_req.call_args
        assert kwargs["headers"] == {"Authorization": "Bearer oidc-jwt"}

        hogtower.request("GET", "", "/warehouses")
        _, kwargs = mock_req.call_args
        assert kwargs["headers"] == {"Authorization": "Bearer oidc-jwt"}

        hogtower.list_members("org-99")
        _, kwargs = mock_req.call_args
        assert kwargs["headers"] == {
            "Authorization": "Bearer oidc-jwt",
            "X-PostHog-Org-Id": "org-99",
        }

        hogtower.put_project_login("org-99", 55, "reader")
        _, kwargs = mock_req.call_args
        assert kwargs["headers"] == {
            "Authorization": "Bearer oidc-jwt",
            "X-PostHog-Org-Id": "org-99",
            "X-PostHog-Team-Id": "55",
        }
