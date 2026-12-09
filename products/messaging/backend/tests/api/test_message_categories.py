from uuid import UUID

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.core.files.uploadedfile import SimpleUploadedFile

from parameterized import parameterized
from rest_framework import status

from posthog.models import Team
from posthog.models.integration import Integration
from posthog.models.organization import OrganizationMembership
from posthog.redis import get_client
from posthog.token_bucket import Budget

from products.authorization.backend.facade.enums import ResourceType
from products.messaging.backend.models.message_category import MessageCategory
from products.messaging.backend.models.optout_sync_config import OptOutSyncConfig
from products.messaging.backend.presentation import provider_key_budget


class TestMessageCategoryAPI(APIBaseTest):
    def test_list_messaging_categories_for_team(self):
        """
        Tests that GET /messaging_categories only retrieves categories for the current team.
        """
        # Category for the current team
        MessageCategory.objects.create(team=self.team, name="Team 1 Category", key="team1_cat")

        # Category for another team
        other_team = Team.objects.create(organization=self.organization)
        MessageCategory.objects.create(team=other_team, name="Team 2 Category", key="team2_cat")

        response = self.client.get(f"/api/environments/{self.team.id}/messaging_categories/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(len(response_data["results"]), 1)
        self.assertEqual(response_data["results"][0]["name"], "Team 1 Category")

    def test_list_pages_categories_by_ascending_id(self):
        ids = [UUID(int=n) for n in (3, 2, 1)]
        for category_id in ids:
            MessageCategory.objects.create(id=category_id, team=self.team, name=str(category_id), key=str(category_id))

        pages = [
            [
                row["id"]
                for row in self.client.get(
                    f"/api/environments/{self.team.id}/messaging_categories/?limit=2&offset={offset}"
                ).json()["results"]
            ]
            for offset in (0, 2)
        ]

        assert pages == [[str(ids[2]), str(ids[1])], [str(ids[0])]]

    def test_get_message_category(self):
        """
        Tests GET /messaging_categories/:id works as expected.
        """
        category = MessageCategory.objects.create(team=self.team, name="My Category", key="my_cat")
        response = self.client.get(f"/api/environments/{self.team.id}/messaging_categories/{category.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["name"], "My Category")

        # Test getting a category from another team
        other_team = Team.objects.create(organization=self.organization)
        other_category = MessageCategory.objects.create(team=other_team, name="Other Category", key="other_cat")
        response = self.client.get(f"/api/environments/{self.team.id}/messaging_categories/{other_category.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_update_message_category(self):
        """
        Tests PUT and PATCH /messaging_categories/:id work as expected.
        """
        category = MessageCategory.objects.create(team=self.team, name="Initial Name", key="initial_key")

        # PATCH
        patch_response = self.client.patch(
            f"/api/environments/{self.team.id}/messaging_categories/{category.id}/", {"name": "Patched Name"}
        )
        self.assertEqual(patch_response.status_code, status.HTTP_200_OK)
        category.refresh_from_db()
        self.assertEqual(category.name, "Patched Name")

        # PUT
        put_response = self.client.put(
            f"/api/environments/{self.team.id}/messaging_categories/{category.id}/",
            {"name": "Put Name", "key": "initial_key", "category_type": "marketing"},
        )
        self.assertEqual(put_response.status_code, status.HTTP_200_OK)
        category.refresh_from_db()
        self.assertEqual(category.name, "Put Name")

        # Test PATCH without key field - should work
        patch_no_key_response = self.client.patch(
            f"/api/environments/{self.team.id}/messaging_categories/{category.id}/", {"name": "Patched Without Key"}
        )
        self.assertEqual(patch_no_key_response.status_code, status.HTTP_200_OK)
        category.refresh_from_db()
        self.assertEqual(category.name, "Patched Without Key")
        self.assertEqual(category.key, "initial_key")  # Key should remain unchanged

    def test_cannot_update_key_field(self):
        """
        Tests that attempting to update the key field via PUT or PATCH succeeds but the key remains unchanged.
        """
        category = MessageCategory.objects.create(team=self.team, name="Test Category", key="original_key")

        # Attempt to change key via PATCH
        patch_response = self.client.patch(
            f"/api/environments/{self.team.id}/messaging_categories/{category.id}/",
            {"name": "Updated Name", "key": "new_key"},
        )
        # The request should fail and the key should not change
        self.assertEqual(patch_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("The key field cannot be updated after creation.", str(patch_response.json()))
        category.refresh_from_db()
        self.assertEqual(category.name, "Test Category")
        self.assertEqual(category.key, "original_key")

        # Attempt to change key via PUT
        put_response = self.client.put(
            f"/api/environments/{self.team.id}/messaging_categories/{category.id}/",
            {"name": "Put Updated Name", "key": "another_new_key", "category_type": "marketing"},
        )
        # The request should fail and the key should not change
        self.assertEqual(put_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("The key field cannot be updated after creation.", str(put_response.json()))
        category.refresh_from_db()
        self.assertEqual(category.name, "Test Category")
        self.assertEqual(category.key, "original_key")

    def test_create_message_category(self):
        """
        Tests that creating a category automatically sets team_id and created_by.
        """
        response = self.client.post(
            f"/api/environments/{self.team.id}/messaging_categories/",
            {"name": "New Category", "key": "new_cat", "category_type": "marketing"},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        response_data = response.json()
        category = MessageCategory.objects.get(id=response_data["id"])
        self.assertEqual(category.team, self.team)
        self.assertEqual(category.created_by, self.user)
        self.assertEqual(category.name, "New Category")

    def test_cant_create_category_with_duplicate_key(self):
        """
        Tests that creating a category with a duplicate key for the same team is not allowed,
        but it is allowed for a different team.
        """
        MessageCategory.objects.create(team=self.team, name="Category 1", key="duplicate-key")

        # Attempt to create with the same key for the same team
        response = self.client.post(
            f"/api/environments/{self.team.id}/messaging_categories/",
            {"name": "Category 2", "key": "duplicate-key", "category_type": "marketing"},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual("key", response.json()["attr"])
        self.assertIn("already exists", response.json()["detail"])

        # Verify it's possible to create with the same key for a different team
        other_team = Team.objects.create(organization=self.organization)
        response = self.client.post(
            f"/api/environments/{other_team.id}/messaging_categories/",
            {"name": "Category 3", "key": "duplicate-key", "category_type": "marketing"},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_delete_is_forbidden(self):
        """
        Tests that DELETE /messaging_categories/:id is forbidden.
        """
        category = MessageCategory.objects.create(team=self.team, name="To Delete", key="to_delete")
        response = self.client.delete(f"/api/environments/{self.team.id}/messaging_categories/{category.id}/")
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_import_preferences_csv_missing_file(self):
        """Test CSV import fails when file is missing"""
        response = self.client.post(
            f"/api/environments/{self.team.id}/messaging_categories/import_preferences_csv/",
            {},
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("No file provided", response.json()["error"])

    def test_import_preferences_csv_wrong_file_type(self):
        """Test CSV import rejects non-CSV files"""
        # Try to upload a text file
        txt_file = SimpleUploadedFile(
            "test.txt",
            b"This is not a CSV file",
            content_type="text/plain",
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/messaging_categories/import_preferences_csv/",
            {"csv_file": txt_file},
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("File must be a CSV", response.json()["error"])

    def test_import_preferences_csv_large_file(self):
        """Test CSV import handles large files"""
        # Create a large CSV (over 10MB limit)
        large_content = b"email,id,cio_subscription_preferences\n"
        row = b'user@example.com,1,"{""topics"": {""1"": false}}"\n'
        # Create ~11MB file
        large_content += row * 300000

        csv_file = SimpleUploadedFile(
            "large.csv",
            large_content,
            content_type="text/csv",
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/messaging_categories/import_preferences_csv/",
            {"csv_file": csv_file},
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("File too large", response.json()["error"])

    def test_import_preferences_csv_without_categories(self):
        """Test CSV import when no categories exist"""
        with patch(
            "products.messaging.backend.services.customerio_config.CustomerIOImportService"
        ) as mock_service_class:
            mock_service = MagicMock()
            mock_service_class.return_value = mock_service
            mock_service.process_preferences_csv.return_value = {
                "status": "failed",
                "details": "No categories found. Please run API import first.",
            }

            csv_file = SimpleUploadedFile(
                "test.csv",
                b'email,id,cio_subscription_preferences\nuser@example.com,1,"{}"',
                content_type="text/csv",
            )

            response = self.client.post(
                f"/api/environments/{self.team.id}/messaging_categories/import_preferences_csv/",
                {"csv_file": csv_file},
                format="multipart",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(response.json()["status"], "failed")
            self.assertIn("No categories found", response.json()["details"])

    def test_import_endpoints_require_authentication(self):
        """Test that import endpoints require authentication"""
        self.client.logout()

        # Test API import endpoint
        response = self.client.post(
            f"/api/environments/{self.team.id}/messaging_categories/import_from_customerio/",
            {"app_api_key": "test_key"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

        # Test CSV import endpoint
        csv_file = SimpleUploadedFile(
            "test.csv",
            b"test",
            content_type="text/csv",
        )
        response = self.client.post(
            f"/api/environments/{self.team.id}/messaging_categories/import_preferences_csv/",
            {"csv_file": csv_file},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class TestMessageCategoryPersonalAPIKeyAccess(APIBaseTest):
    @parameterized.expand(
        [
            ("list_with_read_scope", ["hog_flow:read"], "get", "", status.HTTP_200_OK),
            ("create_with_write_scope", ["hog_flow:write"], "post", "", status.HTTP_201_CREATED),
            ("update_with_write_scope", ["hog_flow:write"], "patch", "{id}/", status.HTTP_200_OK),
            ("create_with_read_scope_forbidden", ["hog_flow:read"], "post", "", status.HTTP_403_FORBIDDEN),
            ("update_with_read_scope_forbidden", ["hog_flow:read"], "patch", "{id}/", status.HTTP_403_FORBIDDEN),
            ("list_with_unrelated_scope_forbidden", ["insight:read"], "get", "", status.HTTP_403_FORBIDDEN),
            (
                "customerio_credentials_stay_session_only",
                ["hog_flow:write"],
                "post",
                "save_track_config/",
                status.HTTP_403_FORBIDDEN,
            ),
        ]
    )
    def test_personal_api_key_scope_enforcement(self, _name, scopes, method, path, expected_status):
        category = MessageCategory.objects.create(team=self.team, name="Newsletter", key="newsletter")
        api_key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")

        url = f"/api/projects/{self.team.id}/messaging_categories/{path.format(id=category.id)}"
        data = {"name": "Product updates", "key": "product_updates"} if method == "post" else {"name": "Renamed"}

        response = getattr(self.client, method)(url, data=data if method != "get" else None, format="json")

        assert response.status_code == expected_status, response.json()
        if expected_status == status.HTTP_201_CREATED:
            created = MessageCategory.objects.get(id=response.json()["id"])
            assert (created.team_id, created.created_by_id) == (self.team.id, self.user.id)


class TestOptOutSyncConfigAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        OptOutSyncConfig.objects.filter(team=self.team).delete()
        Integration.objects.filter(team=self.team, kind="customerio-app").delete()
        # Saving a Customer.io key adds a project integration, which only project admins can do.
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save(update_fields=["level"])

    def _url(self, action: str) -> str:
        return f"/api/environments/{self.team.id}/messaging_categories/{action}/"

    def test_optout_sync_config_returns_defaults_when_no_config_exists(self):
        response = self.client.get(self._url("optout_sync_config"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "app_integration_id": None,
                "app_import_result": None,
                "csv_import_result": None,
                "webhook_enabled": False,
                "has_webhook_secret": False,
                "track_enabled": False,
                "has_track_credentials": False,
            },
        )

    def test_optout_sync_config_returns_stored_state(self):
        integration = Integration.objects.create(
            team=self.team,
            kind="customerio-app",
            sensitive_config={"app_api_key": "test_key"},
            created_by=self.user,
        )
        OptOutSyncConfig.objects.create(
            team=self.team,
            app_integration=integration,
            app_import_result={
                "status": "completed",
                "imported_at": "2026-04-13T10:00:00Z",
                "categories_created": 6,
                "globally_unsubscribed_count": 42,
            },
        )

        response = self.client.get(self._url("optout_sync_config"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["app_integration_id"], integration.id)
        self.assertEqual(data["app_import_result"]["status"], "completed")
        self.assertEqual(data["app_import_result"]["categories_created"], 6)
        self.assertIsNone(data["csv_import_result"])

    @patch("products.messaging.backend.services.customerio_config.CustomerIOImportService")
    def test_import_from_customerio_stores_integration_and_result(self, mock_service_class):
        mock_service = MagicMock()
        mock_service_class.return_value = mock_service
        mock_service.import_api_data.return_value = {
            "status": "completed",
            "categories_created": 3,
            "globally_unsubscribed_count": 10,
            "topics_found": 3,
            "errors": [],
        }

        response = self.client.post(
            self._url("import_from_customerio"),
            {"app_api_key": "my_secret_key"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["status"], "completed")

        integration = Integration.objects.get(team=self.team, kind="customerio-app")
        self.assertEqual(integration.sensitive_config["app_api_key"], "my_secret_key")

        config = OptOutSyncConfig.objects.get(team=self.team)
        self.assertEqual(config.app_integration, integration)
        assert config.app_import_result is not None
        self.assertEqual(config.app_import_result["status"], "completed")
        self.assertEqual(config.app_import_result["categories_created"], 3)

    @patch("products.messaging.backend.services.customerio_config.CustomerIOImportService")
    def test_import_from_customerio_stores_failure_result(self, mock_service_class):
        mock_service = MagicMock()
        mock_service_class.return_value = mock_service
        mock_service.import_api_data.return_value = {
            "status": "failed",
            "errors": ["Invalid API key"],
        }

        response = self.client.post(
            self._url("import_from_customerio"),
            {"app_api_key": "bad_key"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["status"], "failed")

        config = OptOutSyncConfig.objects.get(team=self.team)
        assert config.app_import_result is not None
        self.assertEqual(config.app_import_result["status"], "failed")
        self.assertIn("Invalid API key", config.app_import_result["error"])

    @patch("products.messaging.backend.services.customerio_config.CustomerIOImportService")
    def test_import_from_customerio_reuses_stored_key(self, mock_service_class):
        Integration.objects.create(
            team=self.team,
            kind="customerio-app",
            sensitive_config={"app_api_key": "stored_key"},
            created_by=self.user,
        )

        mock_service = MagicMock()
        mock_service_class.return_value = mock_service
        mock_service.import_api_data.return_value = {"status": "completed", "errors": []}

        response = self.client.post(
            self._url("import_from_customerio"),
            {},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_service_class.assert_called_once_with(
            team_id=self.team.id, api_key="stored_key", created_by_id=self.user.id
        )

    @patch.object(provider_key_budget, "PERSON_START_BUDGET", Budget(burst=10, per_hour=10))
    @patch.object(provider_key_budget, "PROJECT_BUDGET", Budget(burst=2, per_hour=2))
    @patch("products.messaging.backend.services.customerio_config.CustomerIOImportService")
    def test_import_from_customerio_spends_the_project_key_check_budget(self, mock_service_class):
        mock_service_class.return_value.import_api_data.return_value = {"status": "completed", "errors": []}
        url = self._url("import_from_customerio")

        without_a_key = [self.client.post(url, {}, format="json").status_code for _ in range(2)]
        Integration.objects.create(
            team=self.team, kind="customerio-app", sensitive_config={"app_api_key": "stored_key"}, created_by=self.user
        )
        with_the_stored_key = [self.client.post(url, {}, format="json").status_code for _ in range(3)]
        Integration.objects.filter(team=self.team, kind="customerio-app").delete()
        a_new_key = self.client.post(url, {"app_api_key": "new_key"}, format="json")

        assert without_a_key == [400, 400]
        assert with_the_stored_key == [200, 200, 429]
        assert a_new_key.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert not Integration.objects.filter(team=self.team, kind="customerio-app").exists()

    @parameterized.expand(
        [
            ("a_second_legacy_import", "import_from_customerio", 409),
            ("a_background_import", "background", 201),
        ]
    )
    @patch("products.messaging.backend.services.customerio_import_service.CustomerIOClient")
    @patch("products.messaging.backend.provider_imports.runs.start_provider_import_workflow")
    @patch("products.messaging.backend.services.customerio_config.CustomerIOImportService")
    def test_import_from_customerio_while_it_syncs(
        self, _name, second, expected, mock_service_class, _start_workflow, _client_class
    ):
        url = self._url("import_from_customerio")
        Integration.objects.create(
            team=self.team, kind="customerio-app", sensitive_config={"app_api_key": "stored_key"}, created_by=self.user
        )
        statuses: list[int] = []

        def another_start_arrives_during_the_sync(*args, **kwargs):
            if second == "background":
                response = self.client.post(
                    f"/api/projects/{self.team.id}/messaging_provider_imports/",
                    {"provider": "customerio", "steps": ["suppressions"]},
                )
            else:
                response = self.client.post(url, {}, format="json")
            statuses.append(response.status_code)
            return {"status": "completed", "errors": []}

        mock_service_class.return_value.import_api_data.side_effect = another_start_arrives_during_the_sync

        first = self.client.post(url, {}, format="json")

        assert (first.status_code, statuses) == (200, [expected])

    @patch("products.messaging.backend.services.customerio_config.CustomerIOImportService")
    def test_import_from_customerio_leaves_a_newer_claim_alone_when_its_own_expired(self, mock_service_class):
        Integration.objects.create(
            team=self.team, kind="customerio-app", sensitive_config={"app_api_key": "stored_key"}, created_by=self.user
        )
        claim = f"messaging_legacy_customerio_import:{self.team.id}"

        def claim_expires_and_another_import_takes_it(*args, **kwargs):
            get_client().set(claim, "newer-import")
            return {"status": "completed", "errors": []}

        mock_service_class.return_value.import_api_data.side_effect = claim_expires_and_another_import_takes_it

        response = self.client.post(self._url("import_from_customerio"), {}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert get_client().get(claim) == b"newer-import"

    @patch.object(provider_key_budget, "PROJECT_BUDGET", Budget(burst=1, per_hour=1))
    @patch("products.messaging.backend.services.customerio_config.CustomerIOImportService")
    def test_import_from_customerio_spends_nothing_on_a_body_it_cannot_read(self, mock_service_class):
        mock_service_class.return_value.import_api_data.return_value = {"status": "completed", "errors": []}
        url = self._url("import_from_customerio")
        Integration.objects.create(
            team=self.team, kind="customerio-app", sensitive_config={"app_api_key": "stored_key"}, created_by=self.user
        )

        unreadable = [
            self.client.post(url, "{", content_type="application/json").status_code,
            self.client.post(url, {"app_api_key": ["not", "a", "key"]}, format="json").status_code,
        ]
        readable = self.client.post(url, {}, format="json")

        assert unreadable == [400, 400]
        assert readable.status_code == status.HTTP_200_OK, readable.json()

    @parameterized.expand(
        [
            ("a_line_break", "key\r\nX-Injected: 1", False, True, True),
            ("too_long_a_key", "k" * 513, False, True, True),
            ("a_key_sent_with_a_personal_api_key", "app-key", True, True, True),
            ("no_edit_access_to_integrations", "app-key", False, False, True),
            ("a_member_who_is_not_a_project_admin", "app-key", False, True, False),
        ]
    )
    @patch("products.messaging.backend.services.customerio_config.CustomerIOImportService")
    def test_import_from_customerio_refuses_a_key_with(
        self, _name, key, with_token, can_edit_integrations, project_admin, mock_service_class
    ):
        if not can_edit_integrations:
            edits = patch(
                "products.messaging.backend.presentation.views.message_categories.authorization.check",
                side_effect=lambda resource, action, **_: resource.type != ResourceType.INTEGRATION,
            )
            edits.start()
            self.addCleanup(edits.stop)
        if not project_admin:
            self.organization_membership.level = OrganizationMembership.Level.MEMBER
            self.organization_membership.save(update_fields=["level"])
        if with_token:
            token = self.create_personal_api_key_with_scopes(["hog_flow:write"])
            self.client.logout()
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        response = self.client.post(self._url("import_from_customerio"), {"app_api_key": key}, format="json")

        assert response.status_code in (status.HTTP_400_BAD_REQUEST, status.HTTP_403_FORBIDDEN), response.json()
        assert not Integration.objects.filter(team=self.team, kind="customerio-app").exists()
        mock_service_class.assert_not_called()

    @patch("products.messaging.backend.services.customerio_import_service.CustomerIOClient")
    @patch("products.messaging.backend.provider_imports.runs.start_provider_import_workflow")
    @patch("products.messaging.backend.services.customerio_config.CustomerIOImportService")
    def test_import_from_customerio_waits_for_a_background_import_checking_its_key(
        self, _service_class, _start_workflow, client_class
    ):
        legacy: list[int] = []

        def the_legacy_import_starts_while_the_key_is_checked(*args, **kwargs):
            if not legacy:
                legacy.append(
                    self.client.post(
                        self._url("import_from_customerio"), {"app_api_key": "legacy_key"}, format="json"
                    ).status_code
                )
            return MagicMock()

        client_class.side_effect = the_legacy_import_starts_while_the_key_is_checked

        background = self.client.post(
            f"/api/projects/{self.team.id}/messaging_provider_imports/",
            {"provider": "customerio", "steps": ["suppressions"], "api_key": "background_key"},
        )

        assert (background.status_code, legacy) == (201, [409])
        assert Integration.objects.get(team=self.team, kind="customerio-app").sensitive_config == {
            "app_api_key": "background_key"
        }

    def test_import_from_customerio_fails_without_key(self):
        response = self.client.post(
            self._url("import_from_customerio"),
            {},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("No API key", response.json()["error"])

    def test_import_from_customerio_rejects_key_when_integration_exists(self):
        Integration.objects.create(
            team=self.team,
            kind="customerio-app",
            sensitive_config={"app_api_key": "original_key"},
            created_by=self.user,
        )

        response = self.client.post(
            self._url("import_from_customerio"),
            {"app_api_key": "different_key"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        integration = Integration.objects.get(team=self.team, kind="customerio-app")
        self.assertEqual(integration.sensitive_config["app_api_key"], "original_key")

    def test_remove_app_config_clears_integration_and_result(self):
        integration = Integration.objects.create(
            team=self.team,
            kind="customerio-app",
            sensitive_config={"app_api_key": "test_key"},
            created_by=self.user,
        )
        OptOutSyncConfig.objects.create(
            team=self.team,
            app_integration=integration,
            app_import_result={
                "status": "completed",
                "imported_at": "2026-04-13T10:00:00Z",
                "categories_created": 6,
            },
        )

        response = self.client.delete(self._url("remove_customerio_app_config"))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        self.assertFalse(Integration.objects.filter(team=self.team, kind="customerio-app").exists())

        config = OptOutSyncConfig.objects.get(team=self.team)
        self.assertIsNone(config.app_integration)
        self.assertIsNone(config.app_import_result)

    def test_remove_app_config_succeeds_when_no_config_exists(self):
        response = self.client.delete(self._url("remove_customerio_app_config"))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_optout_sync_config_includes_webhook_fields(self):
        integration = Integration.objects.create(
            team=self.team,
            kind="customerio-webhook",
            sensitive_config={"webhook_signing_secret": "secret123"},
            created_by=self.user,
        )
        OptOutSyncConfig.objects.create(
            team=self.team,
            webhook_integration=integration,
            webhook_enabled=True,
        )

        response = self.client.get(self._url("optout_sync_config"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertTrue(data["webhook_enabled"])
        self.assertTrue(data["has_webhook_secret"])

    def test_optout_sync_config_webhook_fields_default_false(self):
        response = self.client.get(self._url("optout_sync_config"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertFalse(data["webhook_enabled"])
        self.assertFalse(data["has_webhook_secret"])

    def test_save_webhook_config_creates_integration(self):
        response = self.client.post(
            self._url("save_webhook_config"),
            {"webhook_signing_secret": "my_secret", "webhook_enabled": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.json()["webhook_enabled"])
        self.assertTrue(response.json()["has_webhook_secret"])

        integration = Integration.objects.get(team=self.team, kind="customerio-webhook")
        self.assertEqual(integration.sensitive_config["webhook_signing_secret"], "my_secret")

        config = OptOutSyncConfig.objects.get(team=self.team)
        self.assertEqual(config.webhook_integration, integration)
        self.assertTrue(config.webhook_enabled)

    def test_save_webhook_config_requires_secret_to_enable(self):
        response = self.client.post(
            self._url("save_webhook_config"),
            {"webhook_enabled": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_save_webhook_config_rejects_secret_when_integration_exists(self):
        Integration.objects.create(
            team=self.team,
            kind="customerio-webhook",
            sensitive_config={"webhook_signing_secret": "original"},
            created_by=self.user,
        )

        response = self.client.post(
            self._url("save_webhook_config"),
            {"webhook_signing_secret": "new_secret", "webhook_enabled": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        integration = Integration.objects.get(team=self.team, kind="customerio-webhook")
        self.assertEqual(integration.sensitive_config["webhook_signing_secret"], "original")

    def test_save_webhook_config_toggles_without_secret(self):
        Integration.objects.create(
            team=self.team,
            kind="customerio-webhook",
            sensitive_config={"webhook_signing_secret": "secret"},
            created_by=self.user,
        )

        response = self.client.post(
            self._url("save_webhook_config"),
            {"webhook_enabled": False},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.json()["webhook_enabled"])

        config = OptOutSyncConfig.objects.get(team=self.team)
        self.assertFalse(config.webhook_enabled)
        integration = Integration.objects.get(team=self.team, kind="customerio-webhook")
        self.assertEqual(integration.sensitive_config["webhook_signing_secret"], "secret")

    @patch("products.messaging.backend.services.customerio_config.CustomerIOImportService")
    def test_csv_import_stores_success_result(self, mock_service_class):
        mock_service = MagicMock()
        mock_service_class.return_value = mock_service
        mock_service.process_preferences_csv.return_value = {
            "status": "completed",
            "total_rows": 100,
            "users_with_optouts": 60,
            "users_skipped": 40,
            "parse_errors": 2,
        }

        csv_file = SimpleUploadedFile("prefs.csv", b"email,id,cio_subscription_preferences\n", content_type="text/csv")
        response = self.client.post(
            self._url("import_preferences_csv"),
            {"csv_file": csv_file},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        config = OptOutSyncConfig.objects.get(team=self.team)
        assert config.csv_import_result is not None
        self.assertEqual(config.csv_import_result["status"], "completed")
        self.assertEqual(config.csv_import_result["total_rows"], 100)
        self.assertEqual(config.csv_import_result["users_with_optouts"], 60)

    @patch("products.messaging.backend.services.customerio_config.CustomerIOImportService")
    def test_csv_import_stores_failure_result(self, mock_service_class):
        mock_service = MagicMock()
        mock_service_class.return_value = mock_service
        mock_service.process_preferences_csv.return_value = {
            "status": "failed",
            "details": "No categories found. Please run API import first.",
        }

        csv_file = SimpleUploadedFile("prefs.csv", b"email,id,cio_subscription_preferences\n", content_type="text/csv")
        response = self.client.post(
            self._url("import_preferences_csv"),
            {"csv_file": csv_file},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        config = OptOutSyncConfig.objects.get(team=self.team)
        assert config.csv_import_result is not None
        self.assertEqual(config.csv_import_result["status"], "failed")
        self.assertIn("No categories found", config.csv_import_result["error"])

    def test_save_track_config_creates_integration(self):
        response = self.client.post(
            self._url("save_track_config"),
            {"site_id": "site_abc", "api_key": "key_123", "region": "us", "track_enabled": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.json()["track_enabled"])
        self.assertTrue(response.json()["has_track_credentials"])

        integration = Integration.objects.get(team=self.team, kind="customerio-track")
        self.assertEqual(integration.sensitive_config["site_id"], "site_abc")
        self.assertEqual(integration.sensitive_config["api_key"], "key_123")
        self.assertEqual(integration.config["region"], "us")
        self.assertNotIn("track_enabled", integration.config)

        config = OptOutSyncConfig.objects.get(team=self.team)
        self.assertEqual(config.track_integration, integration)
        self.assertTrue(config.track_enabled)

    def test_save_track_config_rejects_new_creds_when_integration_exists(self):
        Integration.objects.create(
            team=self.team,
            kind="customerio-track",
            sensitive_config={"site_id": "site_abc", "api_key": "key_123"},
            config={"region": "us"},
            created_by=self.user,
        )

        response = self.client.post(
            self._url("save_track_config"),
            {"site_id": "site_xyz", "api_key": "key_999", "track_enabled": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def test_save_track_config_requires_credentials_to_enable(self):
        response = self.client.post(
            self._url("save_track_config"),
            {"track_enabled": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_save_track_config_toggles_with_stored_credentials(self):
        integration = Integration.objects.create(
            team=self.team,
            kind="customerio-track",
            sensitive_config={"site_id": "site_abc", "api_key": "key_123"},
            config={"region": "us"},
            created_by=self.user,
        )

        response = self.client.post(
            self._url("save_track_config"),
            {"track_enabled": False},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        config = OptOutSyncConfig.objects.get(team=self.team)
        self.assertFalse(config.track_enabled)
        self.assertEqual(config.track_integration, integration)
        integration.refresh_from_db()
        self.assertEqual(integration.config, {"region": "us"})

    def test_remove_track_config(self):
        integration = Integration.objects.create(
            team=self.team,
            kind="customerio-track",
            sensitive_config={"site_id": "s", "api_key": "k"},
            config={"region": "us"},
            created_by=self.user,
        )
        OptOutSyncConfig.objects.create(
            team=self.team,
            track_integration=integration,
            track_enabled=True,
        )

        response = self.client.delete(self._url("remove_track_config"))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Integration.objects.filter(team=self.team, kind="customerio-track").exists())

        config = OptOutSyncConfig.objects.get(team=self.team)
        self.assertIsNone(config.track_integration)
        self.assertFalse(config.track_enabled)

    def test_remove_track_config_succeeds_without_config(self):
        response = self.client.delete(self._url("remove_track_config"))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_optout_sync_config_includes_track_fields(self):
        integration = Integration.objects.create(
            team=self.team,
            kind="customerio-track",
            sensitive_config={"site_id": "s", "api_key": "k"},
            config={"region": "us"},
            created_by=self.user,
        )
        OptOutSyncConfig.objects.create(
            team=self.team,
            track_integration=integration,
            track_enabled=True,
        )

        response = self.client.get(self._url("optout_sync_config"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertTrue(data["track_enabled"])
        self.assertTrue(data["has_track_credentials"])

    def test_optout_sync_config_track_fields_default_false(self):
        response = self.client.get(self._url("optout_sync_config"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertFalse(data["track_enabled"])
        self.assertFalse(data["has_track_credentials"])
