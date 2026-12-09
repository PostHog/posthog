from datetime import timedelta
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import ValidationError

from posthog.auth import (
    DelegatedOAuthAccessTokenAuthentication,
    DelegatedPersonalAPIKeyAuthentication,
    IDJagAccessTokenAuthentication,
    OAuthAccessTokenAuthentication,
    PersonalAPIKeyAuthentication,
    SessionAuthentication,
    WorkloadAccessTokenAuthentication,
)
from posthog.constants import AvailableFeature
from posthog.models.integration import Integration
from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.models.organization import OrganizationMembership
from posthog.models.team import Team
from posthog.rate_limit import BurstRateThrottle
from posthog.redis import TEST_clear_clients
from posthog.token_bucket import BucketUnavailable, Budget, TEST_reset_scripts

from products.access_control.backend.facade.testing import PropertyAccess, set_member_property_access
from products.access_control.backend.models.access_control import AccessControl
from products.messaging.backend.facade.provider_imports import DomainSetupCheckResult, ProviderImportRejected
from products.messaging.backend.models.provider_import_run import ProviderImportRun
from products.messaging.backend.presentation import provider_key_budget
from products.messaging.backend.presentation.views.provider_imports import ProviderImportViewSet
from products.messaging.backend.services.customerio_client import CustomerIOAPIError
from products.messaging.backend.services.customerio_import_service import CustomerIOImportService

DOMAIN_CHECK = DomainSetupCheckResult(
    fits=("a.example.com",), wont_fit=(), unverified_slots_left=3, unverified_limit=3, checked_all=True
)


@patch("products.messaging.backend.provider_imports.runs.start_provider_import_workflow")
@patch("products.messaging.backend.services.customerio_import_service.CustomerIOClient")
class TestProviderImportsAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        # Saving a provider key adds a project integration, which only project admins can do.
        self._set_level(OrganizationMembership.Level.ADMIN)

    def _set_level(self, level: int) -> None:
        self.organization_membership.level = level
        self.organization_membership.save(update_fields=["level"])

    def _url(self) -> str:
        return f"/api/projects/{self.team.id}/messaging_provider_imports/"

    def test_start_runs_the_selected_steps_in_provider_order(
        self, _mock_client_class: MagicMock, start_workflow: MagicMock
    ) -> None:
        response = self.client.post(
            self._url(), {"provider": "customerio", "steps": ["opt_outs", "suppressions"], "api_key": "app-key"}
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["status"] == "queued"
        assert [step["key"] for step in response.json()["steps"]] == ["suppressions", "opt_outs"]
        start_workflow.assert_called_once()
        assert start_workflow.call_args.kwargs["steps"] == ["suppressions", "opt_outs"]
        assert Integration.objects.get(team_id=self.team.id, kind="customerio-app").sensitive_config == {
            "app_api_key": "app-key"
        }
        assert self.client.get(f"{self._url()}{response.json()['id']}/").json()["id"] == response.json()["id"]

    def test_rejects_a_second_import_while_one_is_running(
        self, _mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        body = {"provider": "customerio", "steps": ["suppressions"]}
        assert self.client.post(self._url(), {**body, "api_key": "app-key"}).status_code == status.HTTP_201_CREATED

        response = self.client.post(self._url(), body)

        assert response.status_code == status.HTTP_409_CONFLICT
        assert "already running" in response.json()["detail"]

    @parameterized.expand(
        [
            ("without_cohort_write", ["hog_flow:write", "person:read"], ["automations"], False, 403),
            ("with_cohort_write", ["hog_flow:write", "person:read", "cohort:write"], ["automations"], False, 400),
            ("full_access_key", ["*"], ["automations"], False, 400),
            ("other_steps_need_no_cohort_write", ["hog_flow:write", "person:read"], ["templates"], False, 400),
            (
                "contacts_without_person_write",
                ["hog_flow:write", "person:read", "cohort:write"],
                ["contacts"],
                False,
                403,
            ),
            ("new_people_without_cohort_write", ["hog_flow:write", "person:write"], ["new_people"], False, 403),
            ("contacts_with_both", ["hog_flow:write", "cohort:write", "person:write"], ["contacts"], False, 400),
            ("domains_without_integration_write", ["hog_flow:write", "person:read"], ["domain_setup"], True, 403),
            (
                "domains_as_a_member",
                ["hog_flow:write", "person:read", "integration:write"],
                ["domain_setup"],
                False,
                403,
            ),
            (
                "domains_as_an_admin",
                ["hog_flow:write", "person:read", "integration:write"],
                ["domain_setup"],
                True,
                400,
            ),
        ]
    )
    def test_steps_that_write_beyond_workflows_need_the_access_for_it(
        self,
        _mock_client_class: MagicMock,
        start_workflow: MagicMock,
        _name: str,
        scopes: list[str],
        steps: list[str],
        is_admin: bool,
        expected: int,
    ) -> None:
        self._set_level(OrganizationMembership.Level.MEMBER)
        if is_admin:
            self.organization_membership.level = OrganizationMembership.Level.ADMIN
            self.organization_membership.save()
        key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()

        response = self.client.post(
            self._url(),
            {"provider": "resend", "steps": steps, "api_key": "re_key"},
            HTTP_AUTHORIZATION=f"Bearer {key}",
        )

        assert response.status_code == expected, response.json()
        start_workflow.assert_not_called()

    @parameterized.expand(
        [
            ("restricted_automations", "restricted", "automations", 403),
            ("granted_automations", "granted", "automations", 400),
            ("restricted_suppressions", "restricted", "suppressions", 400),
        ]
    )
    def test_importing_automations_follows_property_access(
        self,
        _mock_client_class: MagicMock,
        start_workflow: MagicMock,
        _name: str,
        access: PropertyAccess,
        step: str,
        expected: int,
    ) -> None:
        set_member_property_access(team=self.team, membership=self.organization_membership, access=access)

        response = self.client.post(self._url(), {"provider": "resend", "steps": [step], "api_key": "re_key"})

        assert response.status_code == expected, response.json()
        start_workflow.assert_not_called()

    @parameterized.expand(
        [
            ("person_viewer", "contacts", "person", "viewer", 403),
            ("person_editor", "contacts", "person", "editor", 400),
            ("integration_viewer", "domain_setup", "integration", "viewer", 403),
            ("integration_editor", "domain_setup", "integration", "editor", 400),
        ]
    )
    def test_steps_need_edit_access_to_what_they_write(
        self,
        _mock_client_class: MagicMock,
        start_workflow: MagicMock,
        _name: str,
        step: str,
        resource: str,
        access: str,
        expected: int,
    ) -> None:
        self._set_level(OrganizationMembership.Level.MEMBER)
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        AccessControl.objects.create(
            team=self.team,
            resource="project",
            resource_id=str(self.team.id),
            organization_member=self.organization_membership,
            access_level="admin",
        )
        AccessControl.objects.create(team=self.team, resource=resource, resource_id=None, access_level=access)

        response = self.client.post(self._url(), {"provider": "resend", "steps": [step], "api_key": "re_key"})

        assert response.status_code == expected, response.json()
        start_workflow.assert_not_called()

    @parameterized.expand(
        [("member", OrganizationMembership.Level.MEMBER, 403), ("admin", OrganizationMembership.Level.ADMIN, 201)]
    )
    def test_only_admins_save_a_new_customerio_key(
        self, _mock_client_class: MagicMock, start_workflow: MagicMock, _name: str, level: int, expected: int
    ) -> None:
        self.organization_membership.level = level
        self.organization_membership.save(update_fields=["level"])

        response = self.client.post(
            self._url(), {"provider": "customerio", "steps": ["suppressions"], "api_key": "app-key"}
        )

        assert response.status_code == expected, response.json()
        assert Integration.objects.filter(team=self.team, kind="customerio-app").exists() == (expected == 201)

    @parameterized.expand(
        [("member", OrganizationMembership.Level.MEMBER, 403), ("admin", OrganizationMembership.Level.ADMIN, 201)]
    )
    def test_only_admins_import_customerio_contacts_with_the_stored_key(
        self, mock_client_class: MagicMock, start_workflow: MagicMock, _name: str, level: int, expected: int
    ) -> None:
        mock_client_class.return_value.get_subscription_topics.return_value = []
        Integration.objects.create(team=self.team, kind="customerio-app", sensitive_config={"app_api_key": "app-key"})
        self.organization_membership.level = level
        self.organization_membership.save(update_fields=["level"])
        steps = ["categories", "suppressions", "opt_outs", "contacts"]

        response = self.client.post(self._url(), {"provider": "customerio", "steps": steps})

        assert response.status_code == expected, response.json()

    def test_lists_a_run_whose_provider_this_deploy_does_not_know(
        self, _mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        ProviderImportRun.objects.for_team(self.team.id).create(
            team=self.team, provider="retired", steps=["contacts"], status="completed"
        )

        response = self.client.get(self._url())

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [step["key"] for step in response.json()[0]["steps"]] == ["contacts"]

    def test_the_list_leaves_out_items_that_getting_the_run_returns(
        self, _mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        items = [{"label": f"Template {i}", "status": "created", "url": None, "notes": ["Check it."]} for i in range(3)]
        run = ProviderImportRun.objects.for_team(self.team.id).create(
            team=self.team,
            provider="customerio",
            steps=["suppressions"],
            status="completed",
            progress={"suppressions": {"status": "completed", "items": items, "items_omitted": 7}},
        )

        listed = self.client.get(self._url()).json()[0]["steps"][0]
        detail = self.client.get(f"{self._url()}{run.id}/").json()["steps"][0]

        assert (listed["items"], listed["items_omitted"]) == ([], 10)
        assert ([item["label"] for item in detail["items"]], detail["items_omitted"]) == (
            ["Template 0", "Template 1", "Template 2"],
            7,
        )

    @parameterized.expand(
        [
            (
                "unknown_step",
                {"steps": ["automations"], "api_key": "app-key"},
                None,
                status.HTTP_400_BAD_REQUEST,
                "no step named automations",
                None,
            ),
            (
                "no_key",
                {"steps": ["suppressions"]},
                None,
                status.HTTP_400_BAD_REQUEST,
                "API key",
                "missing_credentials",
            ),
            (
                "rejected_key",
                {"steps": ["suppressions"], "api_key": "app-key"},
                401,
                status.HTTP_400_BAD_REQUEST,
                "Customer.io rejected the App API key",
                "invalid_credentials",
            ),
            (
                "unknown_setting",
                {"steps": ["suppressions"], "api_key": "app-key", "settings": {"colour": "blue"}},
                None,
                status.HTTP_400_BAD_REQUEST,
                "no setting named colour",
                "invalid_settings",
            ),
            (
                "provider_down",
                {"steps": ["suppressions"], "api_key": "app-key"},
                503,
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "returned HTTP 503",
                None,
            ),
        ]
    )
    def test_does_not_start_an_import_that_cannot_run(
        self,
        mock_client_class: MagicMock,
        start_workflow: MagicMock,
        _name: str,
        body: dict,
        topics_status: int | None,
        expected_status: int,
        expected_detail: str,
        expected_reason: str | None,
    ) -> None:
        if topics_status is not None:
            mock_client_class.return_value.get_subscription_topics.side_effect = CustomerIOAPIError(
                "Customer.io API error", status_code=topics_status
            )

        with patch("products.messaging.backend.presentation.views.provider_imports.report_user_action") as report:
            response = self.client.post(self._url(), {"provider": "customerio", **body})

        assert response.status_code == expected_status, response.json()
        assert expected_detail in response.json()["detail"]
        assert [call.args[2].get("reason") for call in report.call_args_list] == (
            [expected_reason] if expected_reason else []
        )
        start_workflow.assert_not_called()
        assert not Integration.objects.filter(team_id=self.team.id, kind="customerio-app").exists()

    @parameterized.expand(
        [
            ("providers", "providers/", ["hog_flow:read"], status.HTTP_200_OK),
            ("runs_need_person_read", "", ["hog_flow:read"], status.HTTP_403_FORBIDDEN),
            ("runs", "", ["hog_flow:read", "person:read"], status.HTTP_200_OK),
        ]
    )
    def test_reads_with_a_personal_api_key(
        self,
        _mock_client_class: MagicMock,
        _start_workflow: MagicMock,
        _name: str,
        path: str,
        scopes: list[str],
        expected: int,
    ) -> None:
        key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()

        response = self.client.get(f"{self._url()}{path}", HTTP_AUTHORIZATION=f"Bearer {key}")

        assert response.status_code == expected, response.json()

    @patch(
        "products.messaging.backend.presentation.views.provider_imports.DOMAIN_CHECK_BUDGET",
        Budget(burst=1, per_hour=1),
    )
    @patch(
        "products.messaging.backend.presentation.views.provider_imports.check_domain_setup",
        return_value=DOMAIN_CHECK,
    )
    def test_checking_domains_for_a_provider_that_cannot_add_them_is_a_bad_request(
        self, _check: MagicMock, _mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        TEST_clear_clients()
        responses = [
            self.client.post(f"{self._url()}domain_setup_check/", {"provider": "customerio", "api_key": "app-key"})
            for _ in range(2)
        ]
        resend = self.client.post(f"{self._url()}domain_setup_check/", {"provider": "resend", "api_key": "re_key"})

        assert [response.status_code for response in responses] == [status.HTTP_400_BAD_REQUEST] * 2
        assert "can't add sending domains" in responses[0].json()["detail"]
        assert resend.status_code == status.HTTP_200_OK, resend.content

    @patch(
        "products.messaging.backend.presentation.views.provider_imports.DOMAIN_CHECK_BUDGET",
        Budget(burst=2, per_hour=1),
    )
    @patch(
        "products.messaging.backend.presentation.views.provider_imports.DOMAIN_CHECK_FALLBACK_BUDGET",
        Budget(burst=2, per_hour=1),
    )
    @patch(
        "products.messaging.backend.presentation.views.provider_imports.check_domain_setup",
        return_value=DOMAIN_CHECK,
    )
    def test_domain_checks_share_a_project_budget_that_is_on_by_default(
        self,
        _check: MagicMock,
        _mock_client_class: MagicMock,
        _start_workflow: MagicMock,
    ) -> None:
        self._set_level(OrganizationMembership.Level.MEMBER)
        TEST_clear_clients()
        TEST_reset_scripts()
        self.addCleanup(TEST_reset_scripts)
        body = {"provider": "resend", "api_key": "re_key"}
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        viewer_only = AccessControl.objects.create(
            team=self.team, resource="hog_flow", resource_id=None, access_level="viewer"
        )

        # Calls the check refuses don't spend the project's budget.
        for _ in range(3):
            assert self.client.post(f"{self._url()}domain_setup_check/", body).status_code == 403
        viewer_only.delete()
        for _ in range(2):
            assert self.client.post(f"{self._url()}domain_setup_check/", body).status_code == 200
        throttled = self.client.post(f"{self._url()}domain_setup_check/", body)
        other_actions = self.client.get(f"{self._url()}providers/")

        assert throttled.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert throttled.json()["detail"].startswith(
            "This project checked its sending domains too many times. Try again in"
        )
        assert throttled.headers["Retry-After"]
        assert other_actions.status_code == status.HTTP_200_OK

    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    @patch(
        "products.messaging.backend.presentation.views.provider_imports.DOMAIN_CHECK_BUDGET",
        Budget(burst=1, per_hour=1),
    )
    @patch(
        "products.messaging.backend.presentation.views.provider_imports.check_domain_setup",
        return_value=DOMAIN_CHECK,
    )
    def test_a_per_key_limit_on_the_domain_check_does_not_spend_the_project_budget(
        self, _check: MagicMock, _enabled: MagicMock, _mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        TEST_clear_clients()
        key = self.create_personal_api_key_with_scopes(["hog_flow:read"])
        self.client.logout()
        body = {"provider": "resend", "api_key": "re_key"}

        with patch.object(BurstRateThrottle, "rate", "0/minute"):
            per_key = self.client.post(f"{self._url()}domain_setup_check/", body, HTTP_AUTHORIZATION=f"Bearer {key}")
        allowed = self.client.post(f"{self._url()}domain_setup_check/", body, HTTP_AUTHORIZATION=f"Bearer {key}")

        assert per_key.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert per_key.json()["detail"].startswith("Request was throttled.")
        assert allowed.status_code == status.HTTP_200_OK

    @patch.object(provider_key_budget, "PERSON_BUDGET", Budget(burst=3, per_hour=3))
    def test_a_person_runs_out_of_key_checks_while_teammates_keep_theirs(
        self, _mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        check = {"provider": "customerio", "api_key": "app-key"}
        url = f"{self._url()}domain_setup_check/"

        mine = [self.client.post(url, check).status_code for _ in range(4)]
        self.client.force_login(self._create_user("teammate@example.com"))
        teammate = self.client.post(url, check)

        assert mine == [400, 400, 400, 429]
        assert teammate.status_code == status.HTTP_400_BAD_REQUEST

    @patch.object(provider_key_budget, "PROJECT_BUDGET", Budget(burst=3, per_hour=3))
    def test_only_requests_that_reach_the_provider_spend_the_project_budget(
        self, mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        mock_client_class.return_value.get_subscription_topics.side_effect = CustomerIOAPIError(
            "Customer.io API error", status_code=401
        )
        rejected_locally = [
            self.client.post(f"{self._url()}domain_setup_check/", {"provider": "customerio", "api_key": "key"})
            for _ in range(2)
        ] + [self.client.post(self._url(), {"provider": "customerio", "steps": ["suppressions"]}) for _ in range(2)]
        start = {"provider": "customerio", "steps": ["suppressions"], "api_key": "rejected-key"}

        reached_customerio = [self.client.post(self._url(), start).status_code for _ in range(4)]
        self.client.force_login(self._create_user("teammate@example.com", level=OrganizationMembership.Level.ADMIN))
        teammate = self.client.post(self._url(), start)

        assert [response.status_code for response in rejected_locally] == [400] * 4
        assert reached_customerio == [400, 400, 400, 429]
        assert teammate.status_code == status.HTTP_429_TOO_MANY_REQUESTS

    @patch.object(provider_key_budget, "PROJECT_BUDGET", Budget(burst=1, per_hour=1))
    def test_domain_checks_cannot_use_up_the_budget_for_starting_imports(
        self, mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        mock_client_class.return_value.get_subscription_topics.side_effect = CustomerIOAPIError(
            "Customer.io API error", status_code=401
        )
        check = {"provider": "resend", "api_key": "re_rejected"}
        url = f"{self._url()}domain_setup_check/"

        with patch(
            "products.messaging.backend.presentation.views.provider_imports.check_domain_setup",
            side_effect=ProviderImportRejected("Resend rejected this API key.", "invalid_credentials"),
        ):
            checks = [self.client.post(url, check).status_code for _ in range(2)]
        start = self.client.post(self._url(), {"provider": "customerio", "steps": ["suppressions"], "api_key": "key"})

        assert checks == [400, 429]
        assert start.status_code == status.HTTP_400_BAD_REQUEST, start.json()

    @parameterized.expand(
        [
            ("start", "", {"provider": "customerio", "steps": ["suppressions"]}),
            ("domain_check", "domain_setup_check/", {"provider": "resend"}),
        ]
    )
    def test_refuses_a_key_with_a_line_break_before_any_charge(
        self, _mock_client_class: MagicMock, start_workflow: MagicMock, _name: str, path: str, body: dict
    ) -> None:
        with (
            patch.object(provider_key_budget, "PROJECT_BUDGET", Budget(burst=1, per_hour=1)),
            patch(
                "products.messaging.backend.presentation.views.provider_imports.check_domain_setup",
                side_effect=ProviderImportRejected("Resend rejected this API key.", "invalid_credentials"),
            ),
        ):
            broken = self.client.post(f"{self._url()}{path}", {**body, "api_key": "re_key\r\nX-Injected: 1"})
            reaching = self.client.post(f"{self._url()}{path}", {**body, "api_key": "  re_key\n"})

        assert broken.status_code == status.HTTP_400_BAD_REQUEST, broken.json()
        assert broken.json()["attr"] == "api_key"
        assert reaching.status_code != status.HTTP_429_TOO_MANY_REQUESTS, reaching.json()
        assert not Integration.objects.filter(
            team_id=self.team.id, kind="customerio-app", sensitive_config__app_api_key="re_key\r\nX-Injected: 1"
        ).exists()

    @patch.object(provider_key_budget, "PERSON_START_BUDGET", Budget(burst=1, per_hour=1))
    def test_tokens_share_one_budget_apart_from_their_owner_in_the_app(
        self, _mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        Integration.objects.create(
            team=self.team, kind="customerio-app", sensitive_config={"app_api_key": "stored"}, created_by=self.user
        )
        ProviderImportRun.objects.for_team(self.team.id).create(
            team=self.team, provider="customerio", steps=["suppressions"], status="queued"
        )
        tokens = [
            {"Authorization": f"Bearer {self.create_personal_api_key_with_scopes(['hog_flow:write', 'person:read'])}"}
            for _ in range(2)
        ]
        start = {"provider": "customerio", "steps": ["suppressions"]}

        by_token = [self.client.post(self._url(), start, headers=token).status_code for token in tokens]
        in_the_app = self.client.post(self._url(), start)

        assert by_token == [409, 429]
        assert in_the_app.status_code == status.HTTP_409_CONFLICT, in_the_app.json()

    def test_a_second_start_waits_out_the_key_check_of_the_first(
        self, mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        start = {"provider": "customerio", "steps": ["suppressions"], "api_key": "app-key"}
        second: list[int] = []

        def a_second_start_arrives_while_the_first_checks_the_key(*args: object, **kwargs: object) -> MagicMock:
            if not second:
                second.append(self.client.post(self._url(), start).status_code)
            return MagicMock()

        mock_client_class.side_effect = a_second_start_arrives_while_the_first_checks_the_key

        first = self.client.post(self._url(), start)

        assert (first.status_code, second) == (status.HTTP_201_CREATED, [status.HTTP_409_CONFLICT])

    def test_a_person_starts_only_a_few_imports_an_hour(
        self, mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        mock_client_class.return_value.get_subscription_topics.side_effect = CustomerIOAPIError(
            "Customer.io API error", status_code=401
        )
        start = {"provider": "customerio", "steps": ["suppressions"], "api_key": "rejected-key"}

        statuses = [self.client.post(self._url(), start).status_code for _ in range(6)]

        assert statuses == [400] * 5 + [429]

    @patch.object(provider_key_budget, "PROJECT_BUDGET", Budget(burst=1, per_hour=1))
    def test_ordinary_starts_cannot_use_up_the_budget_for_sending_domain_imports(
        self, _mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        ordinary = {"provider": "resend", "steps": ["suppressions"], "api_key": "re_key"}
        with_domains = {"provider": "resend", "steps": ["suppressions", "domain_setup"], "api_key": "re_key"}

        with patch(
            "products.messaging.backend.presentation.views.provider_imports.start_provider_import",
            side_effect=ProviderImportRejected("Resend rejected this API key.", "invalid_credentials"),
        ):
            ordinary_starts = [self.client.post(self._url(), ordinary).status_code for _ in range(2)]
            domain_start = self.client.post(self._url(), with_domains)

        assert ordinary_starts == [400, 429]
        assert domain_start.status_code == status.HTTP_400_BAD_REQUEST, domain_start.json()

    @patch.object(provider_key_budget, "PERSON_BUDGET", Budget(burst=1, per_hour=1))
    def test_a_person_has_a_separate_budget_in_each_project(
        self, _mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        other = Team.objects.create_with_data(initiating_user=self.user, organization=self.organization)
        check = {"provider": "customerio", "api_key": "app-key"}

        here = [self.client.post(f"{self._url()}domain_setup_check/", check).status_code for _ in range(2)]
        there = self.client.post(f"/api/projects/{other.id}/messaging_provider_imports/domain_setup_check/", check)

        assert here == [400, 429]
        assert there.status_code == status.HTTP_400_BAD_REQUEST, there.json()

    @patch.object(provider_key_budget, "PERSON_BUDGET", Budget(burst=1, per_hour=1))
    def test_a_refused_token_check_does_not_spend_the_person_budget(
        self, _mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        url = f"{self._url()}domain_setup_check/"
        check = {"provider": "customerio", "api_key": "app-key"}
        token = self._oauth_header("hog_flow:read")

        by_token = [self.client.post(url, check, headers=token).status_code for _ in range(2)]
        in_the_app = self.client.post(url, check)

        assert by_token == [400, 400]
        assert in_the_app.status_code == status.HTTP_400_BAD_REQUEST, in_the_app.json()
        assert "can't add sending domains" in in_the_app.json()["detail"]

    @patch(
        "products.messaging.backend.presentation.provider_key_budget.consume",
        return_value=BucketUnavailable(error="Connection refused"),
    )
    def test_refuses_key_checks_while_the_limits_cannot_be_read(
        self, _consume: MagicMock, _mock_client_class: MagicMock, start_workflow: MagicMock
    ) -> None:
        response = self.client.post(self._url(), {"provider": "customerio", "steps": ["suppressions"], "api_key": "k"})

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.json()
        start_workflow.assert_not_called()

    @patch.object(provider_key_budget, "PROJECT_BUDGET", Budget(burst=1, per_hour=1))
    def test_a_start_that_loses_the_race_to_another_start_keeps_its_charge(
        self, mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        def another_start_claims_the_run(*args: object, **kwargs: object) -> MagicMock:
            ProviderImportRun.objects.for_team(self.team.id).create(
                team=self.team, provider="customerio", steps=["suppressions"], status="queued"
            )
            return MagicMock()

        # The concurrent start lands while this one is checking the key with Customer.io.
        mock_client_class.side_effect = another_start_claims_the_run
        start = {"provider": "customerio", "steps": ["suppressions"], "api_key": "app-key"}

        lost_race = self.client.post(self._url(), start)
        mock_client_class.side_effect = None
        next_start = self.client.post(self._url(), start)

        assert lost_race.status_code == status.HTTP_409_CONFLICT, lost_race.json()
        assert next_start.status_code == status.HTTP_429_TOO_MANY_REQUESTS, next_start.json()

    def _oauth_header(self, scope: str) -> dict[str, str]:
        application = OAuthApplication.objects.create(
            name="Agent",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            organization=self.organization,
            user=self.user,
        )
        token = OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token="pha_provider_import_test_token",
            expires=timezone.now() + timedelta(hours=1),
            scope=scope,
        )
        return {"Authorization": f"Bearer {token.token}"}

    @parameterized.expand(
        [
            ("oauth_token_from_an_agent", "oauth", "posthog/mcp-server", True, status.HTTP_400_BAD_REQUEST),
            ("oauth_token_reusing_the_stored_key", "oauth", "posthog/mcp-server", False, status.HTTP_201_CREATED),
            ("personal_api_key_from_a_script", "token", "python-requests/2.32", True, status.HTTP_201_CREATED),
            (
                "personal_api_key_that_cannot_add_integrations",
                "token_without_integration_write",
                "python-requests/2.32",
                True,
                status.HTTP_403_FORBIDDEN,
            ),
            ("person_in_the_import_window", "session", "Mozilla/5.0", True, status.HTTP_201_CREATED),
        ]
    )
    def test_refuses_a_provider_key_sent_with_an_oauth_token(
        self,
        _mock_client_class: MagicMock,
        start_workflow: MagicMock,
        _name: str,
        auth: str,
        user_agent: str,
        sends_key: bool,
        expected: int,
    ) -> None:
        if not sends_key:
            Integration.objects.create(
                team=self.team, kind="customerio-app", sensitive_config={"app_api_key": "stored"}, created_by=self.user
            )
        headers = {"User-Agent": user_agent}
        if auth.startswith("token"):
            scopes = ["hog_flow:write", "person:read"]
            if auth == "token":
                scopes.append("integration:write")
            headers["Authorization"] = f"Bearer {self.create_personal_api_key_with_scopes(scopes)}"
            self.client.logout()
        elif auth == "oauth":
            headers.update(self._oauth_header("hog_flow:write person:read"))
            self.client.logout()

        response = self.client.post(
            self._url(),
            {"provider": "customerio", "steps": ["suppressions"], **({"api_key": "app-key"} if sends_key else {})},
            headers=headers,
        )

        assert response.status_code == expected, response.json()
        assert start_workflow.called == (expected == status.HTTP_201_CREATED)

    def test_a_stored_key_deleted_while_an_import_starts_is_not_saved_again(
        self, _mock_client_class: MagicMock, start_workflow: MagicMock
    ) -> None:
        Integration.objects.create(
            team=self.team, kind="customerio-app", sensitive_config={"app_api_key": "stored"}, created_by=self.user
        )

        def deleted_while_checking(*_args: Any, **_kwargs: Any) -> bool:
            Integration.objects.filter(team=self.team, kind="customerio-app").delete()
            return True

        with patch.object(CustomerIOImportService, "connect", side_effect=deleted_while_checking):
            response = self.client.post(self._url(), {"provider": "customerio", "steps": ["suppressions"]})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "was deleted" in response.json()["detail"]
        assert not Integration.objects.filter(team=self.team, kind="customerio-app").exists()
        start_workflow.assert_not_called()

    def test_starting_an_import_with_a_key_needs_person_read(
        self, _mock_client_class: MagicMock, start_workflow: MagicMock
    ) -> None:
        key = self.create_personal_api_key_with_scopes(["hog_flow:write"])
        self.client.logout()

        response = self.client.post(
            self._url(),
            {"provider": "customerio", "steps": ["suppressions"], "api_key": "app-key"},
            HTTP_AUTHORIZATION=f"Bearer {key}",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        start_workflow.assert_not_called()


class TestProviderKeyAuthenticators(SimpleTestCase):
    @parameterized.expand(
        [
            ("session", SessionAuthentication, True),
            ("personal_api_key", PersonalAPIKeyAuthentication, True),
            ("oauth_token", OAuthAccessTokenAuthentication, False),
            ("id_jag_token", IDJagAccessTokenAuthentication, False),
            ("workload_token", WorkloadAccessTokenAuthentication, False),
            ("delegated_personal_api_key", DelegatedPersonalAPIKeyAuthentication, False),
            ("delegated_oauth_token", DelegatedOAuthAccessTokenAuthentication, False),
        ]
    )
    def test_only_a_person_or_personal_api_key_can_send_a_provider_key(self, _name, authenticator, allowed) -> None:
        request = MagicMock(successful_authenticator=authenticator.__new__(authenticator))

        if allowed:
            ProviderImportViewSet._refuse_key_from_a_token(MagicMock(), request, "provider-key")
        else:
            with self.assertRaises(ValidationError):
                ProviderImportViewSet._refuse_key_from_a_token(MagicMock(), request, "provider-key")


class TestProviderImportOptions(APIBaseTest):
    def test_offers_every_provider_and_its_contact_steps(self) -> None:
        url = f"/api/projects/{self.team.id}/messaging_provider_imports/"

        providers = {row["key"]: row for row in self.client.get(f"{url}providers/").json()}

        assert sorted(providers) == [
            "brevo",
            "customerio",
            "loops",
            "mailchimp",
            "mailgun",
            "postmark",
            "resend",
            "sendgrid",
        ]
        for key in ("brevo", "customerio", "mailgun", "sendgrid"):
            assert {"contacts", "new_people"} <= {step["key"] for step in providers[key]["steps"]}, key
        # Imported blocks and unsubscribes take a few minutes to reach every server that sends email.
        assert any(step.startswith("Wait 5 minutes") for step in providers["brevo"]["next_steps"])
        # A draft carries no consent group, so the sender is told to choose its category.
        assert any("consent group" in step for step in providers["brevo"]["next_steps"])

    def test_mailgun_needs_a_region(self) -> None:
        url = f"/api/projects/{self.team.id}/messaging_provider_imports/"
        mailgun = next(row for row in self.client.get(f"{url}providers/").json() if row["key"] == "mailgun")

        response = self.client.post(url, {"provider": "mailgun", "steps": ["bounces"], "api_key": "key"})

        assert [setting["key"] for setting in mailgun["settings"]] == ["region", "template_versions", "mailing_lists"]
        assert any("names on the email preferences page" in step for step in mailgun["next_steps"])
        assert response.status_code == 400
        assert "Mailgun region" in response.json()["detail"]
