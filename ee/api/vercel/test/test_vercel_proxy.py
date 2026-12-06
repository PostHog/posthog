from datetime import UTC, datetime, timedelta

from posthog.test.base import APIBaseTest, BaseTest
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

import jwt
import requests as req
import responses
from parameterized import parameterized
from prometheus_client import REGISTRY
from rest_framework import status
from rest_framework.test import APIClient

from posthog.models.organization import Organization
from posthog.models.organization_integration import OrganizationIntegration
from posthog.test.authentication_checks import covers_authentication

from ee.api.authentication import BillingServiceAuthentication
from ee.api.vercel.test.base import VERCEL_TEST_ACCESS_TOKEN, fake_vercel_token_endpoint
from ee.api.vercel.vercel_proxy import forward_to_vercel
from ee.models import License
from ee.vercel.client import VERCEL_OAUTH_TOKEN_URL


@patch("ee.api.authentication.get_cached_instance_license")
class TestVercelProxyAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.license_key = "test_license_id::test_license_secret"
        self.license = License.objects.create(key=self.license_key, plan="enterprise", valid_until=datetime.now(UTC))

        self.installation_id = "icfg_9bceb8ccT32d3U417ezb5c8p"
        self.vercel_access_token = VERCEL_TEST_ACCESS_TOKEN
        self.vercel = fake_vercel_token_endpoint(self)

        self.integration = OrganizationIntegration.objects.create(
            organization=self.organization,
            kind=OrganizationIntegration.OrganizationIntegrationKind.VERCEL,
            integration_id=self.installation_id,
            config={
                "billing_plan_id": "free",
                "scopes": ["read", "write"],
            },
            created_by=self.user,
        )

        # Use unauthenticated client for these tests
        self.unauthenticated_client = APIClient()

    def _create_billing_service_token(
        self,
        organization_id: str | None = None,
        audience: str = BillingServiceAuthentication.EXPECTED_AUDIENCE,
        expired: bool = False,
    ) -> str:
        secret = self.license_key.split("::")[1]
        exp = datetime.now(UTC) + timedelta(minutes=-5 if expired else 15)

        payload = {
            "exp": exp,
            "aud": audience,
        }
        if organization_id is not None:
            payload["organization_id"] = organization_id

        return jwt.encode(payload, secret, algorithm="HS256")

    def _get_auth_headers(self, token: str | None = None) -> dict:
        if token is None:
            token = self._create_billing_service_token(organization_id=str(self.organization.id))
        return {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    @patch("ee.api.vercel.vercel_proxy.forward_to_vercel")
    def test_proxy_forwards_request_to_vercel(self, mock_forward, mock_license):
        mock_license.return_value = self.license

        mock_response = MagicMock()
        mock_response.ok = True
        mock_response.status_code = 200
        mock_response.json.return_value = {"invoice_id": "inv_123"}
        mock_forward.return_value = mock_response

        response = self.unauthenticated_client.post(
            "/api/vercel/proxy/",
            {
                "path": "/billing/invoices",
                "method": "POST",
                "body": {"amount": 100},
            },
            format="json",
            **self._get_auth_headers(),
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"invoice_id": "inv_123"}

        mock_forward.assert_called_once_with(
            config_id=self.installation_id,
            access_token=self.vercel_access_token,
            path="/billing/invoices",
            method="POST",
            body={"amount": 100},
        )

    @patch("ee.api.vercel.vercel_proxy.forward_to_vercel")
    def test_proxy_returns_vercel_error_status(self, mock_forward, mock_license):
        mock_license.return_value = self.license

        mock_response = MagicMock()
        mock_response.ok = False
        mock_response.status_code = 400
        mock_response.text = "Bad request"
        mock_response.json.return_value = {"error": "Invalid invoice data"}
        mock_forward.return_value = mock_response

        response = self.unauthenticated_client.post(
            "/api/vercel/proxy/",
            {
                "path": "/billing/invoices",
                "method": "POST",
                "body": {},
            },
            format="json",
            **self._get_auth_headers(),
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {"error": "Invalid invoice data"}

    @patch("ee.api.vercel.vercel_proxy.forward_to_vercel")
    def test_proxy_returns_vercel_204_without_body(self, mock_forward, mock_license):
        mock_license.return_value = self.license

        vercel_response = req.Response()
        vercel_response.status_code = status.HTTP_204_NO_CONTENT
        vercel_response._content = b""
        mock_forward.return_value = vercel_response

        response = self.unauthenticated_client.post(
            "/api/vercel/proxy/",
            {
                "path": "/billing/invoices/inv_123/actions",
                "method": "POST",
                "body": {"action": "refund", "reason": "Duplicate charge", "total": "10.00"},
            },
            format="json",
            **self._get_auth_headers(),
        )

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert response.headers.get("Content-Length", "0") == "0"

    def _finalize(self, pending: bool = True):
        if pending:
            self.integration.config = {**self.integration.config, "pending_finalization": True}
            self.integration.save()
        return self.unauthenticated_client.post(
            "/api/vercel/proxy/",
            {"path": "/billing/finalize", "method": "POST", "body": {}},
            format="json",
            **self._get_auth_headers(),
        )

    def _vercel_answers(self, mock_forward, status_code: int) -> None:
        vercel_response = req.Response()
        vercel_response.status_code = status_code
        vercel_response._content = b"" if status_code == status.HTTP_204_NO_CONTENT else b'{"error": {}}'
        mock_forward.return_value = vercel_response

    @parameterized.expand(
        [
            ("finalized", status.HTTP_204_NO_CONTENT, status.HTTP_204_NO_CONTENT),
            ("already_finalized", status.HTTP_410_GONE, status.HTTP_410_GONE),
            ("token_already_revoked", status.HTTP_403_FORBIDDEN, status.HTTP_410_GONE),
        ]
    )
    @patch("ee.api.vercel.vercel_proxy.forward_to_vercel")
    def test_finalize_deletes_the_installation_once_vercel_lets_it_go(
        self, _name, vercel_status, expected_status, mock_forward, mock_license
    ):
        mock_license.return_value = self.license
        self._vercel_answers(mock_forward, vercel_status)

        response = self._finalize()

        assert response.status_code == expected_status
        mock_forward.assert_called_once_with(
            config_id=self.installation_id,
            access_token=self.vercel_access_token,
            path="/billing/finalize",
            method="POST",
            body={},
        )
        assert not OrganizationIntegration.objects.filter(pk=self.integration.pk).exists()

    @patch("ee.api.vercel.vercel_proxy.forward_to_vercel")
    def test_finalize_keeps_the_installation_when_vercel_fails(self, mock_forward, mock_license):
        mock_license.return_value = self.license
        self._vercel_answers(mock_forward, status.HTTP_502_BAD_GATEWAY)

        response = self._finalize()

        assert response.status_code == status.HTTP_502_BAD_GATEWAY
        assert OrganizationIntegration.objects.filter(pk=self.integration.pk).exists()

    @patch("ee.api.vercel.vercel_proxy.forward_to_vercel")
    def test_finalize_deletes_an_installation_vercel_already_finalized(self, mock_forward, mock_license):
        # Vercel issues no token once it has finalized the installation itself, for example after its 24-hour wait.
        mock_license.return_value = self.license
        self.vercel.replace(
            responses.POST,
            VERCEL_OAUTH_TOKEN_URL,
            status=400,
            json={"error": {"code": "invalid_grant", "message": "Installation not found"}},
        )

        response = self._finalize()

        assert response.status_code == status.HTTP_410_GONE
        assert not OrganizationIntegration.objects.filter(pk=self.integration.pk).exists()

    @patch("ee.api.vercel.vercel_proxy.forward_to_vercel")
    def test_finalize_keeps_the_installation_when_the_token_request_fails_transiently(self, mock_forward, mock_license):
        mock_license.return_value = self.license
        self.vercel.replace(responses.POST, VERCEL_OAUTH_TOKEN_URL, status=503)

        response = self._finalize()

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert OrganizationIntegration.objects.filter(pk=self.integration.pk).exists()

    @patch("ee.api.vercel.vercel_proxy.forward_to_vercel")
    def test_finalize_refuses_an_installation_no_uninstall_left_pending(self, mock_forward, mock_license):
        mock_license.return_value = self.license

        response = self._finalize(pending=False)

        assert response.status_code == status.HTTP_409_CONFLICT
        assert OrganizationIntegration.objects.filter(pk=self.integration.pk).exists()

    def test_proxy_rejects_missing_token(self, mock_license):
        mock_license.return_value = self.license

        response = self.unauthenticated_client.post(
            "/api/vercel/proxy/",
            {
                "path": "/billing/invoices",
                "method": "POST",
                "body": {},
            },
            format="json",
        )

        # DRF may return 401 or 403 depending on auth flow
        assert response.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)

    def test_proxy_rejects_expired_token(self, mock_license):
        mock_license.return_value = self.license

        token = self._create_billing_service_token(organization_id=str(self.organization.id), expired=True)

        response = self.unauthenticated_client.post(
            "/api/vercel/proxy/",
            {
                "path": "/billing/invoices",
                "method": "POST",
                "body": {},
            },
            format="json",
            **self._get_auth_headers(token),
        )

        # DRF may return 401 or 403 depending on auth flow
        assert response.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)

    def test_proxy_rejects_wrong_audience(self, mock_license):
        mock_license.return_value = self.license

        token = self._create_billing_service_token(
            organization_id=str(self.organization.id),
            audience="wrong:audience",
        )

        response = self.unauthenticated_client.post(
            "/api/vercel/proxy/",
            {
                "path": "/billing/invoices",
                "method": "POST",
                "body": {},
            },
            format="json",
            **self._get_auth_headers(token),
        )

        # DRF may return 401 or 403 depending on auth flow
        assert response.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)

    def test_proxy_rejects_missing_organization_id(self, mock_license):
        mock_license.return_value = self.license

        token = self._create_billing_service_token(organization_id=None)

        response = self.unauthenticated_client.post(
            "/api/vercel/proxy/",
            {
                "path": "/billing/invoices",
                "method": "POST",
                "body": {},
            },
            format="json",
            **self._get_auth_headers(token),
        )

        # DRF may return 401 or 403 depending on auth flow
        assert response.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)

    def test_proxy_returns_404_when_no_vercel_integration(self, mock_license):
        mock_license.return_value = self.license

        other_org = Organization.objects.create(name="Other Org")
        token = self._create_billing_service_token(organization_id=str(other_org.id))

        response = self.unauthenticated_client.post(
            "/api/vercel/proxy/",
            {
                "path": "/billing/invoices",
                "method": "POST",
                "body": {},
            },
            format="json",
            **self._get_auth_headers(token),
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json() == {"error": "No Vercel integration found for this organization"}

    def _proxy_with_refused_token(self, code: str):
        self.vercel.replace(
            responses.POST,
            VERCEL_OAUTH_TOKEN_URL,
            status=400,
            json={"error": {"code": code, "message": "Refused"}},
        )
        return self.unauthenticated_client.post(
            "/api/vercel/proxy/",
            {"path": "/billing/invoices", "method": "POST", "body": {}},
            format="json",
            **self._get_auth_headers(),
        )

    def test_proxy_returns_410_when_vercel_no_longer_knows_the_installation(self, mock_license):
        mock_license.return_value = self.license

        response = self._proxy_with_refused_token("invalid_grant")

        assert response.status_code == status.HTTP_410_GONE
        assert response.json() == {"error": "Vercel installation is finalized"}

    def test_proxy_returns_500_when_vercel_refuses_our_credentials(self, mock_license):
        mock_license.return_value = self.license

        response = self._proxy_with_refused_token("invalid_client")

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert response.json() == {"error": "Failed to retrieve Vercel credentials"}

    def test_proxy_validates_request_body(self, mock_license):
        mock_license.return_value = self.license

        response = self.unauthenticated_client.post(
            "/api/vercel/proxy/",
            {
                "path": "/billing/invoices",
            },
            format="json",
            **self._get_auth_headers(),
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "method" in response.json()

    def test_proxy_validates_http_method(self, mock_license):
        mock_license.return_value = self.license

        response = self.unauthenticated_client.post(
            "/api/vercel/proxy/",
            {
                "path": "/billing/invoices",
                "method": "INVALID",
                "body": {},
            },
            format="json",
            **self._get_auth_headers(),
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "method" in response.json()

    def test_proxy_rejects_path_not_in_allowlist(self, mock_license):
        mock_license.return_value = self.license

        response = self.unauthenticated_client.post(
            "/api/vercel/proxy/",
            {
                "path": "/some/other/path",
                "method": "POST",
                "body": {},
            },
            format="json",
            **self._get_auth_headers(),
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "path" in response.json()
        assert "allowlist" in str(response.json()["path"])

    def test_proxy_rejects_path_traversal(self, mock_license):
        mock_license.return_value = self.license

        response = self.unauthenticated_client.post(
            "/api/vercel/proxy/",
            {
                "path": "/billing/../../../etc/passwd",
                "method": "GET",
                "body": {},
            },
            format="json",
            **self._get_auth_headers(),
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "path" in response.json()

    def test_proxy_rejects_url_encoded_path_traversal(self, mock_license):
        mock_license.return_value = self.license

        response = self.unauthenticated_client.post(
            "/api/vercel/proxy/",
            {
                "path": "/billing/%2e%2e/%2e%2e/etc/passwd",
                "method": "GET",
                "body": {},
            },
            format="json",
            **self._get_auth_headers(),
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "path" in response.json()

    @patch("ee.api.vercel.vercel_proxy.forward_to_vercel")
    def test_proxy_handles_network_errors(self, mock_forward, mock_license):
        mock_license.return_value = self.license
        mock_forward.side_effect = req.RequestException("Network error")

        response = self.unauthenticated_client.post(
            "/api/vercel/proxy/",
            {"path": "/billing/invoices", "method": "POST", "body": {}},
            format="json",
            **self._get_auth_headers(),
        )

        assert response.status_code == status.HTTP_502_BAD_GATEWAY
        assert response.json() == {"error": "Failed to reach Vercel API"}


@patch("ee.api.authentication.get_cached_instance_license")
class TestBillingServiceAuthentication(BaseTest):
    def setUp(self):
        super().setUp()
        self.license_key = "test_license_id::test_license_secret"
        self.license = License.objects.create(key=self.license_key, plan="enterprise", valid_until=datetime.now(UTC))
        self.auth = BillingServiceAuthentication()

    def _create_token(
        self,
        organization_id: str = "test-org-id",
        audience: str = BillingServiceAuthentication.EXPECTED_AUDIENCE,
        expired: bool = False,
        secret: str | None = None,
    ) -> str:
        if secret is None:
            secret = self.license_key.split("::")[1]

        exp = datetime.now(UTC) + timedelta(minutes=-5 if expired else 15)

        payload = {
            "exp": exp,
            "organization_id": organization_id,
            "aud": audience,
        }

        return jwt.encode(payload, secret, algorithm="HS256")

    @covers_authentication(BillingServiceAuthentication)
    def test_valid_token_authenticates(self, mock_license):
        mock_license.return_value = self.license

        token = self._create_token(organization_id="org_123")
        request = MagicMock()
        request.headers = {"authorization": f"Bearer {token}"}

        result = self.auth.authenticate(request)

        assert result is not None
        user, _ = result
        assert user.organization_id == "org_123"
        assert user.is_authenticated is True

    def test_expired_token_fails(self, mock_license):
        mock_license.return_value = self.license

        token = self._create_token(expired=True)
        request = MagicMock()
        request.headers = {"authorization": f"Bearer {token}"}

        from rest_framework.exceptions import AuthenticationFailed

        with self.assertRaises(AuthenticationFailed) as context:
            self.auth.authenticate(request)

        assert "expired" in str(context.exception.detail).lower()

    def test_wrong_audience_fails(self, mock_license):
        mock_license.return_value = self.license

        token = self._create_token(audience="wrong:audience")
        request = MagicMock()
        request.headers = {"authorization": f"Bearer {token}"}

        from rest_framework.exceptions import AuthenticationFailed

        with self.assertRaises(AuthenticationFailed) as context:
            self.auth.authenticate(request)

        assert "audience" in str(context.exception.detail).lower()

    def test_wrong_secret_fails(self, mock_license):
        mock_license.return_value = self.license

        token = self._create_token(secret="wrong_secret")
        request = MagicMock()
        request.headers = {"authorization": f"Bearer {token}"}

        from rest_framework.exceptions import AuthenticationFailed

        with self.assertRaises(AuthenticationFailed):
            self.auth.authenticate(request)

    def test_missing_token_fails(self, mock_license):
        mock_license.return_value = self.license

        request = MagicMock()
        request.headers = {}

        from rest_framework.exceptions import AuthenticationFailed

        with self.assertRaises(AuthenticationFailed) as context:
            self.auth.authenticate(request)

        assert "missing" in str(context.exception.detail).lower()

    def test_no_license_fails(self, mock_license):
        mock_license.return_value = None

        token = self._create_token()
        request = MagicMock()
        request.headers = {"authorization": f"Bearer {token}"}

        from rest_framework.exceptions import AuthenticationFailed

        with self.assertRaises(AuthenticationFailed) as context:
            self.auth.authenticate(request)

        assert "license" in str(context.exception.detail).lower()


class TestForwardToVercelEndpointLabel(SimpleTestCase):
    @parameterized.expand(
        [
            ("allowlisted_path", "/billing/invoices", "/v1/installations/{id}/billing/invoices"),
            ("invoice", "/billing/invoices/inv_example", "/v1/installations/{id}/billing/invoices/{id}/*"),
            ("deeper_suffix", "/billing/invoices/inv_example/a/b", "/v1/installations/{id}/billing/invoices/{id}/*"),
            ("other_prefix", "/billing/usage/usage_example", "/v1/installations/{id}/billing/usage/{id}/*"),
        ]
    )
    @patch("ee.api.vercel.vercel_proxy.ALLOWED_VERCEL_PATH_PREFIXES", ("/billing/invoices/", "/billing/usage/"))
    @responses.activate
    def test_endpoint_label_is_bounded(self, _name: str, path: str, expected_endpoint: str) -> None:
        responses.add(responses.GET, f"https://api.vercel.com/v1/installations/icfg_example{path}", json={})
        labels = {
            "installation": "icfg_example",
            "method": "GET",
            "endpoint": expected_endpoint,
            "status_code": "200",
            "source": "billing_proxy",
        }
        before = REGISTRY.get_sample_value("vercel_api_requests_total", labels) or 0

        forward_to_vercel(config_id="icfg_example", access_token="vercel_token", path=path, method="GET", body={})

        assert REGISTRY.get_sample_value("vercel_api_requests_total", labels) == before + 1
