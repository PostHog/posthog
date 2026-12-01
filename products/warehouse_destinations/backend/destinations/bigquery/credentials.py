import random
import asyncio
from dataclasses import field

from django.conf import settings

import boto3
import requests
import google.auth.aws
import google.auth.impersonated_credentials
from google.api_core.exceptions import (
    DeadlineExceeded,
    InternalServerError,
    NotFound,
    PermissionDenied,
    ServiceUnavailable,
)
from google.auth.credentials import Credentials
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.cloud import iam_admin_v1
from google.oauth2 import service_account
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from posthog.credentials_service.callers import CredentialsCaller
from posthog.credentials_service.settings_fallback import get_or_settings
from posthog.dataclasses import frozen
from posthog.integrations import IntegrationManager
from posthog.models.integration.google_cloud import GoogleCloudServiceAccountIntegration
from posthog.models.team import Team

BIGQUERY_SCOPE = "https://www.googleapis.com/auth/bigquery"
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


@frozen
class BigQueryCredentials:
    project_id: str
    credentials: Credentials = field(repr=False)


class Boto3CredentialsSupplier(google.auth.aws.AwsSecurityCredentialsSupplier):
    """Implementation of credential supplier for `google.auth` using `boto3`.

    The default credential supplier provided by `google.auth` tries to manually execute
    requests, but it's more straight forward for us to rely on `boto3` to resolve
    credentials.

    The interface requires all methods to be blocking, but we assume credentials are
    lazily loaded, and only fetched within some method wrapped by `asyncio.to_thread`.

    Moreover, `boto3` claims to automatically refresh credentials, so we delegate to it
    for that.

    All methods in the interface require raising `google.auth.exceptions.RefreshError`
    indicating to the Google SDK whether the error can be retried or not, so we comply.
    """

    def __init__(self, session: boto3.Session | None = None) -> None:
        self.session = session or boto3.Session()

    def get_aws_security_credentials(
        self, context: google.auth.external_account.SupplierContext, request: google.auth.transport.Request
    ) -> google.auth.aws.AwsSecurityCredentials:
        session_credentials = self.session.get_credentials()
        if session_credentials is None:
            raise RefreshError("Cannot obtain AWS credentials", retryable=False)

        credentials = session_credentials.get_frozen_credentials()
        if credentials.access_key is None or credentials.secret_key is None:
            raise RefreshError("Cannot obtain AWS credentials", retryable=False)

        return google.auth.aws.AwsSecurityCredentials(credentials.access_key, credentials.secret_key, credentials.token)

    def get_aws_region(
        self, context: google.auth.external_account.SupplierContext, request: google.auth.transport.Request
    ) -> str:
        region_name = self.session.region_name
        if not region_name:
            raise RefreshError("AWS region not populated", retryable=False)
        return region_name


class ServiceAccountNotFoundError(Exception):
    def __init__(self, email: str) -> None:
        super().__init__(f"Google service account '{email}' was not found")


class ServiceAccountOwnershipError(Exception):
    def __init__(self, email: str, organization_id: str) -> None:
        super().__init__(
            f"Could not verify that service account '{email}' is owned by your organization. "
            f"Have you added 'posthog:{organization_id}' to your service account's description?"
        )


class MissingRequiredPermissionsError(Exception):
    """PostHog cannot read the service account description to verify ownership."""


class GoogleCloudCredentialsError(Exception):
    """Raised when we cannot acquire PostHog Google Cloud credentials."""


class BigQueryCredentialsManager:
    def __init__(self, caller: CredentialsCaller) -> None:
        self.caller = caller

    def _platform_credentials(self) -> google.auth.impersonated_credentials.Credentials:
        """Return our own Google Cloud credentials, using AWS authentication."""
        return google.auth.impersonated_credentials.Credentials(
            source_credentials=google.auth.aws.Credentials(
                audience=settings.BATCH_EXPORT_BIGQUERY_STS_AUDIENCE_FIELD,
                subject_token_type="urn:ietf:params:aws:token-type:aws4_request",
                token_url="https://sts.googleapis.com/v1/token",
                aws_security_credentials_supplier=Boto3CredentialsSupplier(),
                scopes=[CLOUD_PLATFORM_SCOPE],
            ),
            target_principal=get_or_settings("BATCH_EXPORT_BIGQUERY_SERVICE_ACCOUNT", self.caller),
            target_scopes=[CLOUD_PLATFORM_SCOPE],
            lifetime=3600,
        )

    @staticmethod
    def _validate_platform_credentials(credentials: Credentials) -> None:
        retry = Retry(
            backoff_factor=1.0,
            connect=5,
            status=5,
            status_forcelist=[429, 500, 502, 503],
            allowed_methods=(*Retry.DEFAULT_ALLOWED_METHODS, "POST"),
        )
        try:
            with requests.Session() as session:
                session.mount("https://", HTTPAdapter(max_retries=retry))
                credentials.refresh(Request(session=session))
        except Exception as err:
            raise GoogleCloudCredentialsError("Failed to acquire PostHog Google Cloud credentials") from err

    @staticmethod
    async def _account_description(client: iam_admin_v1.IAMAsyncClient, email: str) -> str:
        request = iam_admin_v1.GetServiceAccountRequest(name=f"projects/-/serviceAccounts/{email}")
        attempt = 1
        while True:
            try:
                account = await client.get_service_account(request=request, retry=None)
                return account.description
            except PermissionDenied as err:
                raise MissingRequiredPermissionsError(
                    f"Cannot verify ownership of '{email}' without iam.serviceAccounts.get"
                ) from err
            except NotFound as err:
                raise ServiceAccountNotFoundError(email) from err
            except (InternalServerError, DeadlineExceeded, ServiceUnavailable):
                if attempt >= 5:
                    raise
                await asyncio.sleep(min(32, 2 * attempt**2) + random.uniform(0, 3))
                attempt += 1

    async def _verify_ownership(self, email: str, team_id: int, platform_credentials: Credentials) -> None:
        """Verify the service account is owned by the organization `team_id` belongs to.

        The account email alone is not proof of ownership. Before impersonating it, read
        its description with PostHog's credentials and check the organization marker.
        IAM can take time to propagate a recently edited description.
        """
        team = await Team.objects.aget(id=team_id)
        organization_id = str(team.organization_id)

        async with iam_admin_v1.IAMAsyncClient(credentials=platform_credentials) as client:
            for attempt in range(3):
                description = await self._account_description(client, email)
                if f"posthog:{organization_id}" in description:
                    return

                if attempt < 2:
                    await asyncio.sleep(3 * 2**attempt)

        raise ServiceAccountOwnershipError(email, organization_id)

    async def resolve(self, *, team_id: int, integration_id: int) -> BigQueryCredentials:
        """Resolve the team's integration without retaining a client, transport, or cached access token."""
        row = await IntegrationManager.google_cloud_service_account.credentials.aget(team_id, integration_id)
        integration = GoogleCloudServiceAccountIntegration(row)

        if integration.has_key():
            credentials: Credentials = await asyncio.to_thread(
                service_account.Credentials.from_service_account_info,
                integration.service_account_info,
                scopes=[CLOUD_PLATFORM_SCOPE],
            )
        else:
            platform_credentials = await asyncio.to_thread(self._platform_credentials)
            await self._verify_ownership(integration.service_account_email, team_id, platform_credentials)
            await asyncio.to_thread(self._validate_platform_credentials, platform_credentials)
            credentials = google.auth.impersonated_credentials.Credentials(
                source_credentials=platform_credentials,
                target_principal=integration.service_account_email,
                target_scopes=[BIGQUERY_SCOPE],
                lifetime=3600,
            )

        return BigQueryCredentials(project_id=integration.project_id, credentials=credentials)
