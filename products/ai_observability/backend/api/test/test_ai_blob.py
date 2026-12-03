from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature

from products.access_control.backend.facade.contracts import PropertyAccessLevel
from products.access_control.backend.models.access_control import AccessControl
from products.access_control.backend.models.property_access_control import PropertyAccessControl
from products.event_definitions.backend.models import PropertyDefinition

HASH = "a" * 64


class TestAIBlobRouting(SimpleTestCase):
    @parameterized.expand([("non_hex", "zz" * 32), ("too_short", "abc")])
    def test_bad_hash_is_404_via_routing(self, _name: str, hash: str) -> None:
        with patch("posthog.rate_limit.is_rate_limit_enabled", return_value=False):
            response = self.client.get(f"/api/projects/1/ai_blob/v1/sha256/{hash}")
        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestAIBlobEndpoint(APIBaseTest):
    def _url(self, team_id: int | None = None, hash: str = HASH) -> str:
        return f"/api/projects/{team_id or self.team.pk}/ai_blob/v1/sha256/{hash}"

    def _restrict(self, property_name: str) -> None:
        reader = self._create_user("restricted-reader@example.com")
        self.client.force_login(reader)
        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        definition = PropertyDefinition.objects.create(
            team=self.team, name=property_name, type=PropertyDefinition.Type.EVENT
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=definition,
            organization_member=reader.organization_memberships.get(organization=self.organization),
            access_level=PropertyAccessLevel.NONE.value,
        )

    @parameterized.expand(
        [
            (name,)
            for name in (
                "$ai_input",
                "$ai_output",
                "$ai_output_choices",
                "$ai_input_state",
                "$ai_output_state",
                "$ai_tools",
                "$ai_input.content",
            )
        ]
    )
    @patch("products.ai_observability.backend.api.ai_blob.object_storage.read_object")
    def test_restricted_ai_content_is_denied_before_storage(self, property_name: str, mock_read) -> None:
        self._restrict(property_name)
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_403_FORBIDDEN
        mock_read.assert_not_called()

    @patch("posthog.permissions.posthog_feature_flag_enabled", return_value=True)
    @patch("products.ai_observability.backend.api.ai_blob.object_storage.read_object")
    def test_object_grant_without_resource_access_is_denied(self, mock_read, _mock_flag) -> None:
        mock_read.return_value = (b"png-bytes", "image/png")
        self.organization.available_product_features = [
            {"name": AvailableFeature.ACCESS_CONTROL, "key": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        reader = self._create_user("object-grant-reader@example.com")
        membership = reader.organization_memberships.get(organization=self.organization)
        AccessControl.objects.create(
            team=self.team,
            resource="llm_analytics",
            resource_id=None,
            access_level="none",
            organization_member=membership,
        )
        AccessControl.objects.create(
            team=self.team,
            resource="llm_analytics",
            resource_id="1",
            access_level="viewer",
            organization_member=membership,
        )
        self.client.force_login(reader)

        response = self.client.get(self._url())

        assert response.status_code == status.HTTP_403_FORBIDDEN
        mock_read.assert_not_called()

    @patch("products.ai_observability.backend.api.ai_blob.object_storage.read_object")
    def test_restriction_on_other_property_still_serves(self, mock_read) -> None:
        mock_read.return_value = (b"png-bytes", "image/png")
        self._restrict("$current_url")
        assert self.client.get(self._url()).status_code == status.HTTP_200_OK

    @patch("products.ai_observability.backend.api.ai_blob.object_storage.read_object")
    def test_serves_inline_image_with_immutable_caching(self, mock_read) -> None:
        mock_read.return_value = (b"png-bytes", "image/png")
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_200_OK
        assert response.content == b"png-bytes"
        assert response["Content-Type"] == "image/png"
        assert response["Cache-Control"] == "private, max-age=86400, immutable"
        assert response["ETag"] == f'"{HASH}"'
        assert response["X-Content-Type-Options"] == "nosniff"
        assert mock_read.call_args.args[0] == f"aio/{self.team.pk}/sha256/{HASH}"
        assert mock_read.call_args.kwargs["bucket"] == "ai-blobs"

    @parameterized.expand(
        [
            ("image/heic", "image/heic", None),
            ("image/heif", "image/heif", None),
            ("image/avif", "image/avif", None),
            ("image/svg+xml", "application/octet-stream", "attachment"),
            ("application/pdf", "application/octet-stream", "attachment"),
        ]
    )
    @patch("products.ai_observability.backend.api.ai_blob.object_storage.read_object")
    def test_disposition_follows_stored_mime(
        self, stored_mime: str, expected_content_type: str, expected_disposition: str | None, mock_read
    ) -> None:
        mock_read.return_value = (b"blob-bytes", stored_mime)
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_200_OK
        assert response["Content-Type"] == expected_content_type
        assert response.headers.get("Content-Disposition") == expected_disposition

    @patch("products.ai_observability.backend.api.ai_blob.object_storage.read_object")
    def test_missing_object_is_404(self, mock_read) -> None:
        mock_read.return_value = None
        assert self.client.get(self._url()).status_code == status.HTTP_404_NOT_FOUND

    def test_other_team_is_denied(self) -> None:
        other_team = self.create_team_with_organization(organization=self.create_organization_with_features([]))
        response = self.client.get(self._url(team_id=other_team.pk))
        assert response.status_code in (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND)

    def test_unauthenticated_is_denied(self) -> None:
        self.client.logout()
        response = self.client.get(self._url())
        assert response.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)
