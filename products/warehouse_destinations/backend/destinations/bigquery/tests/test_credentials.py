import os
import datetime as dt
from uuid import UUID

import pytest
from unittest.mock import AsyncMock, patch

from django.test import override_settings

import boto3
import requests
import responses
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from google.api_core.exceptions import ServiceUnavailable
from google.auth.exceptions import RefreshError
from google.auth.external_account import SupplierContext
from google.auth.transport.requests import Request
from google.cloud import iam_admin_v1

from posthog.credentials_service.callers import CredentialsCaller
from posthog.integrations import IntegrationNotFound
from posthog.integrations.testing import fake_integrations_backend
from posthog.models.integration.google_cloud import InvalidGoogleTokenUriError
from posthog.models.team import Team

from products.warehouse_destinations.backend.destinations.bigquery.credentials import (
    BigQueryCredentialsManager,
    Boto3CredentialsSupplier,
    ServiceAccountOwnershipError,
)
from products.warehouse_destinations.backend.facade.api import open_bigquery_client
from products.warehouse_destinations.backend.facade.contracts import TableReference

TEAM_ID = 17
ORGANIZATION = UUID("00000000-0000-4000-8000-000000000017")
EMAIL = "warehouse@example.com"
CONFIG = {"project_id": "example-project", "service_account_email": EMAIL}
TOKEN_URI = "https://oauth2.googleapis.com/token"
MODULE = "products.warehouse_destinations.backend.destinations.bigquery.credentials"


@pytest.mark.asyncio
async def test_key_file_resolves_only_for_its_team_and_can_refresh() -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_info = {
        "private_key": key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode(),
        "private_key_id": "test-key",
        "token_uri": TOKEN_URI,
    }

    with fake_integrations_backend() as backend:
        row = backend.seed(
            team_id=TEAM_ID,
            kind="google-cloud-service-account",
            external_id=EMAIL,
            config=CONFIG,
            sensitive_config=key_info,
        )
        manager = BigQueryCredentialsManager(CredentialsCaller.WAREHOUSE_SOURCES)
        with pytest.raises(IntegrationNotFound):
            async with open_bigquery_client(
                team_id=TEAM_ID + 1, integration_id=row.id, caller=CredentialsCaller.WAREHOUSE_SOURCES
            ):
                pytest.fail("opened another team's integration")

        result = await manager.resolve(team_id=TEAM_ID, integration_id=row.id)
        assert result.project_id == "example-project"

        with responses.RequestsMock() as google, requests.Session() as session:
            google.post(TOKEN_URI, json={"access_token": "first", "expires_in": 3600})
            google.post(TOKEN_URI, json={"access_token": "second", "expires_in": 3600})
            result.credentials.refresh(Request(session=session))
            assert result.credentials.token == "first"
            result.credentials.refresh(Request(session=session))
            assert result.credentials.token == "second"

            google.post(
                "https://bigquery.googleapis.com/bigquery/v2/projects/target-project/datasets/ds/tables/events:testIamPermissions",
                json={"permissions": ["bigquery.tables.getData"]},
            )
            async with open_bigquery_client(
                team_id=TEAM_ID, integration_id=row.id, caller=CredentialsCaller.WAREHOUSE_SOURCES
            ) as client:
                assert client.project_id == result.project_id
                assert await client.test_permissions(
                    TableReference("events", ("target-project", "ds")), ["bigquery.tables.getData"]
                )
            assert google.calls[-1].request.headers["Authorization"].startswith("Bearer ")

        bad_key = backend.seed(
            team_id=TEAM_ID,
            kind="google-cloud-service-account",
            external_id="other",
            config=CONFIG,
            sensitive_config={**key_info, "token_uri": "https://example.com/token"},
        )
        with pytest.raises(InvalidGoogleTokenUriError):
            await manager.resolve(team_id=TEAM_ID, integration_id=bad_key.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", [True, False])
async def test_impersonation_requires_ownership_before_issuing_refreshable_credentials(owned: bool) -> None:
    platform_email = "platform@example.com"
    iam_tokens = "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts"
    expiry = (dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    description = f"posthog:{ORGANIZATION}" if owned else "unrelated organization"

    with (
        fake_integrations_backend() as backend,
        override_settings(
            BATCH_EXPORT_BIGQUERY_STS_AUDIENCE_FIELD="//iam.googleapis.com/projects/1/locations/global/workloadIdentityPools/test/providers/test"
        ),
        patch.dict(
            os.environ,
            {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_DEFAULT_REGION": "us-east-1"},
        ),
        patch(f"{MODULE}.get_or_settings", return_value=platform_email),
        patch.object(
            Team.objects, "aget", new_callable=AsyncMock, return_value=Team(id=TEAM_ID, organization_id=ORGANIZATION)
        ),
        patch("asyncio.sleep", new_callable=AsyncMock),
        patch.object(iam_admin_v1, "IAMAsyncClient", autospec=True) as iam,
        responses.RequestsMock() as google,
    ):
        row = backend.seed(team_id=TEAM_ID, kind="google-cloud-service-account", external_id=EMAIL, config=CONFIG)
        api = iam.return_value.__aenter__.return_value
        account = iam_admin_v1.ServiceAccount(description=description)
        api.get_service_account.side_effect = [ServiceUnavailable("test"), account, account, account]
        manager = BigQueryCredentialsManager(CredentialsCaller.BATCH_EXPORTS)

        if not owned:
            with pytest.raises(ServiceAccountOwnershipError, match=str(ORGANIZATION)):
                await manager.resolve(team_id=TEAM_ID, integration_id=row.id)
            assert not google.calls
        else:
            google.post(
                "https://sts.googleapis.com/v1/token",
                json={"access_token": "federated", "expires_in": 3600, "token_type": "Bearer"},
            )
            google.post(
                f"{iam_tokens}/{platform_email}:generateAccessToken",
                json={"accessToken": "platform", "expireTime": expiry},
            )
            customer = google.post(
                f"{iam_tokens}/{EMAIL}:generateAccessToken", json={"accessToken": "customer", "expireTime": expiry}
            )
            result = await manager.resolve(team_id=TEAM_ID, integration_id=row.id)
            assert result.project_id == CONFIG["project_id"]
            assert customer.call_count == 0
            with requests.Session() as session:
                result.credentials.refresh(Request(session=session))
            assert result.credentials.token == "customer"

        assert api.get_service_account.await_args.kwargs["request"].name == f"projects/-/serviceAccounts/{EMAIL}"
        iam.return_value.__aexit__.assert_awaited_once()


def test_aws_supplier_cannot_refresh_without_aws_credentials() -> None:
    with patch.object(boto3.Session, "get_credentials", return_value=None), requests.Session() as session:
        with pytest.raises(RefreshError, match="Cannot obtain AWS credentials"):
            Boto3CredentialsSupplier().get_aws_security_credentials(
                SupplierContext(subject_token_type="urn:ietf:params:aws:token-type:aws4_request", audience="test"),
                Request(session=session),
            )
