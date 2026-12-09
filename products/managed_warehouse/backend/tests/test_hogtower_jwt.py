from __future__ import annotations

import time
import base64
import hashlib

import pytest
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.test import override_settings

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

from products.managed_warehouse.backend.presentation import hogtower
from products.managed_warehouse.backend.presentation.hogtower_jwt import (
    HOGTOWER_JWT_AUDIENCE,
    HOGTOWER_JWT_TYP,
    hogtower_request_context,
    mint_hogtower_jwt,
)
from products.managed_warehouse.backend.service_credentials import mint_service_credential

ORG = "0192a3b4-0000-7000-8000-000000000001"
BASE = "http://hogtower.invalid"

# Matches Go internal/s2sauth/verify_test.go `pythonCrossLangVector`.
_EXPECTED_CROSS_LANG_VECTOR = (
    "eyJhbGciOiJFZERTQSIsImtpZCI6ImUyNWJhOWZjZTg3ZmQwZDAiLCJ0eXAiOiJob2d0b3dlci1zMnMrand0In0."
    "eyJhdWQiOiJwb3N0aG9nOmhvZ3Rvd2VyIiwiaWF0IjoxNzY1MjM2MDAwLCJleHAiOjE3NjUyMzYwNjAsImp0aSI6IjAxMjM0NTY3ODlhYmNkZWYwMTIzNDU2Nzg5YWJjZGVmIiwic2NvcGUiOiJ0ZWFtIiwib3JnX2lkIjoiMDE5MmEzYjQtMDAwMC03MDAwLTgwMDAtMDAwMDAwMDAwMDAxIiwidGVhbV9pZHMiOls0Miw5OV0sInVzZXJfdXVpZCI6IjAxOTNjNWQ2LTAwMDAtNzAwMC04MDAwLTAwMDAwMDAwMDAwMiIsImNhbGxlciI6InBvc3Rob2ctd2ViIn0."
    "Whna6YszWBRZFi1YsEPqeg8vY1wj6Z20uG9kQ4xUykRYYB6VLBIgw23dlEclq3jjTamtAK2WWoJar9TZ-8OfCg"
)


def _key_pair_from_label(label: str) -> tuple[str, str, Ed25519PrivateKey]:
    seed = hashlib.sha256(label.encode("utf-8")).digest()
    priv = Ed25519PrivateKey.from_private_bytes(seed)
    pub = priv.public_key()
    raw_pub = pub.public_bytes(Encoding.Raw, PublicFormat.Raw)
    kid = hashlib.sha256(raw_pub).hexdigest()[:16]
    encoded = "ed25519:" + base64.urlsafe_b64encode(seed).decode("ascii").rstrip("=")
    return encoded, kid, priv


def _http(status_code: int, body: object) -> MagicMock:
    resp = MagicMock(status_code=status_code, text=str(body))
    resp.json.return_value = body
    return resp


def _decode_bearer(headers: dict[str, str], priv: Ed25519PrivateKey) -> tuple[dict, dict]:
    auth = headers["Authorization"]
    assert auth.startswith("Bearer ")
    token = auth.removeprefix("Bearer ")
    hdr = jwt.get_unverified_header(token)
    claims = jwt.decode(
        token,
        priv.public_key(),
        algorithms=["EdDSA"],
        audience=HOGTOWER_JWT_AUDIENCE,
    )
    return hdr, claims


class TestHogtowerJWTMinting:
    def test_cross_language_vector_parity(self) -> None:
        with override_settings(HOGTOWER_JWT_SIGNING_KEYS=settings.DEV_HOGTOWER_JWT_SIGNING_KEY):
            token = mint_hogtower_jwt(
                scope="team",
                org_id="0192a3b4-0000-7000-8000-000000000001",
                team_ids=[42, 99],
                user_uuid="0193c5d6-0000-7000-8000-000000000002",
                caller="posthog-web",
                ttl_seconds=60,
                now=1765236000,
                jti="0123456789abcdef0123456789abcdef",
            )

        assert token == _EXPECTED_CROSS_LANG_VECTOR
        assert jwt.get_unverified_header(token)["kid"] == "e25ba9fce87fd0d0"

    def test_pem_format_escaped_newlines_and_rotation_prefers_first_key(self) -> None:
        new_str, new_kid, new_priv = _key_pair_from_label("rot-new")
        old_str, _old_kid, _old_priv = _key_pair_from_label("rot-old")

        pem_bytes = new_priv.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        pem_escaped = pem_bytes.decode("utf-8").replace("\n", "\\n")

        now = int(time.time())
        with override_settings(HOGTOWER_JWT_SIGNING_KEYS=pem_escaped):
            pem_token = mint_hogtower_jwt(scope="global", now=now, jti="jti_pem_0123456789")

        assert pem_token is not None
        assert jwt.get_unverified_header(pem_token) == {"alg": "EdDSA", "typ": HOGTOWER_JWT_TYP, "kid": new_kid}
        decoded = jwt.decode(pem_token, new_priv.public_key(), algorithms=["EdDSA"], audience=HOGTOWER_JWT_AUDIENCE)
        assert decoded["scope"] == "global"

        with override_settings(HOGTOWER_JWT_SIGNING_KEYS=f"{new_str},{old_str}"):
            rot_token = mint_hogtower_jwt(scope="org", org_id=ORG, now=now, jti="jti_rot_0123456789")

        assert rot_token is not None
        assert jwt.get_unverified_header(rot_token)["kid"] == new_kid
        decoded_rot = jwt.decode(rot_token, new_priv.public_key(), algorithms=["EdDSA"], audience=HOGTOWER_JWT_AUDIENCE)
        assert decoded_rot["org_id"] == ORG
        assert "team_ids" not in decoded_rot

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"scope": "global", "org_id": ORG},
            {"scope": "global", "team_ids": [1]},
            {"scope": "org", "org_id": None},
            {"scope": "org", "org_id": ORG, "team_ids": [1]},
            {"scope": "team", "org_id": None, "team_ids": [1]},
            {"scope": "team", "org_id": ORG, "team_ids": []},
            {"scope": "team", "org_id": ORG, "team_ids": [0]},
            {"scope": "team", "org_id": ORG, "team_ids": [-3]},
        ],
    )
    def test_invalid_scope_claim_combinations_raise(self, kwargs: dict) -> None:
        key_str, _, _ = _key_pair_from_label("validation")
        with override_settings(HOGTOWER_JWT_SIGNING_KEYS=key_str):
            with pytest.raises(ValueError):
                mint_hogtower_jwt(**kwargs)


class TestHogtowerTransportAndScopes:
    def test_falls_back_to_internal_secret_when_signing_keys_empty(self) -> None:
        with (
            override_settings(
                HOGTOWER_API_URL=BASE,
                HOGTOWER_INTERNAL_SECRET="ht-secret",
                HOGTOWER_JWT_SIGNING_KEYS="",
            ),
            patch(
                "products.managed_warehouse.backend.presentation.hogtower.internal_requests.request",
                return_value=_http(200, {"warehouses": []}),
            ) as mock_req,
        ):
            hogtower.list_warehouses()

        headers = mock_req.call_args.kwargs["headers"]
        assert headers == {"X-Hogtower-Internal-Secret": "ht-secret"}
        assert "Authorization" not in headers

    def test_bearer_jwt_omits_internal_secret_and_rotates_jti_per_call(self) -> None:
        key_str, kid, priv = _key_pair_from_label("transport")
        with (
            override_settings(
                HOGTOWER_API_URL=BASE,
                HOGTOWER_INTERNAL_SECRET="ht-secret",
                HOGTOWER_JWT_SIGNING_KEYS=key_str,
            ),
            patch(
                "products.managed_warehouse.backend.presentation.hogtower.internal_requests.request",
                side_effect=[
                    _http(200, {"teams": [], "data_imports_table_naming_version": "copy_v1"}),
                    _http(200, {"teams": [], "data_imports_table_naming_version": "copy_v1"}),
                ],
            ) as mock_req,
        ):
            hogtower.request("GET", ORG, "/teams")
            hogtower.request("GET", ORG, "/teams")

        h1 = mock_req.call_args_list[0].kwargs["headers"]
        h2 = mock_req.call_args_list[1].kwargs["headers"]
        assert "X-Hogtower-Internal-Secret" not in h1
        assert "X-Hogtower-Internal-Secret" not in h2
        hdr1, c1 = _decode_bearer(h1, priv)
        _hdr2, c2 = _decode_bearer(h2, priv)
        assert hdr1["kid"] == kid
        assert c1["jti"] != c2["jti"]
        assert c1["exp"] - c1["iat"] == 60

    def test_global_scoped_routes(self) -> None:
        key_str, _, priv = _key_pair_from_label("global-routes")
        captured: list[dict] = []

        def fake_req(method, url, *, json=None, params=None, headers=None, timeout=None):
            captured.append({"method": method, "url": url, "headers": headers})
            if url.endswith("/warehouses") or url.endswith("/discovery/warehouses"):
                return _http(200, {"warehouses": []})
            if url.endswith("/teams"):
                return _http(200, {"teams": []})
            return _http(200, {"name": "acme", "available": True})

        with (
            override_settings(HOGTOWER_API_URL=BASE, HOGTOWER_JWT_SIGNING_KEYS=key_str),
            patch(
                "products.managed_warehouse.backend.presentation.hogtower.internal_requests.request",
                side_effect=fake_req,
            ),
        ):
            hogtower.list_warehouses()
            hogtower.request("GET", "", "teams")
            hogtower.request("GET", "", "warehouses")
            hogtower.request("GET", "", "database-name/check", params={"name": "acme"})

        assert len(captured) == 4
        for item in captured:
            _, claims = _decode_bearer(item["headers"], priv)
            assert claims["scope"] == "global"
            assert "org_id" not in claims
            assert "team_ids" not in claims

    def test_org_scoped_routes(self) -> None:
        key_str, _, priv = _key_pair_from_label("org-routes")
        captured: list[dict] = []

        def fake_req(method, url, *, json=None, params=None, headers=None, timeout=None):
            captured.append({"method": method, "url": url, "headers": headers})
            return _http(200, {"warehouse": {"org_id": ORG, "state": "ready"}, "members": [], "users": []})

        with (
            override_settings(HOGTOWER_API_URL=BASE, HOGTOWER_JWT_SIGNING_KEYS=key_str),
            patch(
                "products.managed_warehouse.backend.presentation.hogtower.internal_requests.request",
                side_effect=fake_req,
            ),
        ):
            hogtower.request("GET", ORG, "/warehouse/status")
            hogtower.request("POST", ORG, "/deprovision")
            hogtower.list_members(ORG)
            hogtower.put_member_teams(ORG, "user-1", {7: "read"}, version=1)
            hogtower.create_user(ORG, "alice")
            hogtower.request("POST", ORG, "/hoglake-credentials", json_body={"name": "org-key", "scope": "read"})

        assert len(captured) == 6
        for item in captured:
            _, claims = _decode_bearer(item["headers"], priv)
            assert claims["scope"] == "org"
            assert claims["org_id"] == ORG
            assert "team_ids" not in claims

    def test_team_scoped_routes_and_service_credential_forwarding(self) -> None:
        key_str, _, priv = _key_pair_from_label("team-routes")
        captured: list[dict] = []

        def fake_req(method, url, *, json=None, params=None, headers=None, timeout=None):
            captured.append({"method": method, "url": url, "headers": headers})
            if method == "GET" and url.endswith("/teams"):
                return _http(200, {"teams": [{"team_id": 7, "schema_name": "acme_prod"}]})
            if url.endswith("/service-credentials"):
                return _http(
                    200,
                    {
                        "credential_id": "svc_a1b2c3d4e5f60718293a4b5c",
                        "credential_secret": "test-secret",
                        "expires_at": "2026-08-11T13:00:00Z",
                        "connect": {
                            "host": "acme.dw.us.postwh.com",
                            "port": 5432,
                            "database": "ducklake",
                            "sslmode": "require",
                        },
                    },
                )
            return _http(200, {"ok": True})

        with (
            override_settings(HOGTOWER_API_URL=BASE, HOGTOWER_JWT_SIGNING_KEYS=key_str),
            patch(
                "products.managed_warehouse.backend.presentation.hogtower.internal_requests.request",
                side_effect=fake_req,
            ),
        ):
            hogtower.request(
                "POST", ORG, "/provision", json_body={"database_name": "acme", "team_id": 7, "schema_name": "s"}
            )
            hogtower.request("POST", ORG, "/teams", json_body={"team_id": 7, "schema_name": "s"})
            hogtower.request("PUT", ORG, "/teams/7", json_body={"earliest_event_date": "2024-01-02"})
            hogtower.request("DELETE", ORG, "/teams/7")
            hogtower.put_project_login(ORG, 7, "reader")
            hogtower.request(
                "POST",
                ORG,
                "/hoglake-credentials",
                json_body={"name": "personal", "scope": "read", "team_ids": [7, 9]},
            )
            mint_service_credential(ORG, 7, principal="dagster:events-backfill")

        expected_team_sets = [
            [7],  # _provision
            [7],  # _upsert_team
            [7],  # _update_team pre-GET
            [7],  # _update_team PUT
            [7],  # _delete_team
            [7],  # put_project_login
            [7, 9],  # personal _create_hoglake_credential
            [7],  # mint_service_credential
        ]
        assert len(captured) == len(expected_team_sets)
        for item, want_teams in zip(captured, expected_team_sets, strict=True):
            _, claims = _decode_bearer(item["headers"], priv)
            assert claims["scope"] == "team"
            assert claims["org_id"] == ORG
            assert claims["team_ids"] == want_teams

    def test_contextvars_propagate_and_reset_audit_metadata(self) -> None:
        key_str, _, priv = _key_pair_from_label("ctx")
        captured: list[dict[str, str]] = []

        def fake_req(method, url, *, json=None, params=None, headers=None, timeout=None):
            captured.append(headers or {})
            return _http(200, {"teams": [], "data_imports_table_naming_version": "copy_v1"})

        with (
            override_settings(HOGTOWER_API_URL=BASE, HOGTOWER_JWT_SIGNING_KEYS=key_str, HOGTOWER_CALLER_NAME=""),
            patch(
                "products.managed_warehouse.backend.presentation.hogtower.internal_requests.request",
                side_effect=fake_req,
            ),
        ):
            with hogtower_request_context(user_uuid="user-uuid-123", caller="posthog-web"):
                hogtower.request("GET", ORG, "/teams")
            hogtower.request("GET", ORG, "/teams")

        _, inside_claims = _decode_bearer(captured[0], priv)
        _, outside_claims = _decode_bearer(captured[1], priv)
        assert inside_claims["user_uuid"] == "user-uuid-123"
        assert inside_claims["caller"] == "posthog-web"
        assert "user_uuid" not in outside_claims
        assert "caller" not in outside_claims
