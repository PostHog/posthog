from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.models.integration import Integration
from posthog.models.organization import OrganizationMembership

from products.access_control.backend.facade.testing import PropertyAccess, set_member_property_access
from products.access_control.backend.models.access_control import AccessControl
from products.messaging.backend.facade.provider_imports import ProviderImportRejected
from products.messaging.backend.models.provider_import_run import ProviderImportRun
from products.messaging.backend.services.customerio_client import CustomerIOAPIError


@patch("products.messaging.backend.provider_imports.runs.start_provider_import_workflow")
@patch("products.messaging.backend.services.customerio_import_service.CustomerIOClient")
class TestProviderImportsAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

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

    @parameterized.expand(
        [
            ("member", OrganizationMembership.Level.MEMBER, False, status.HTTP_403_FORBIDDEN),
            ("member_with_project_admin", OrganizationMembership.Level.MEMBER, True, status.HTTP_403_FORBIDDEN),
            ("admin", OrganizationMembership.Level.ADMIN, False, status.HTTP_201_CREATED),
        ]
    )
    def test_only_organization_admins_can_start_an_import_that_stores_the_key(
        self,
        _mock_client_class: MagicMock,
        _start_workflow: MagicMock,
        _name: str,
        level: OrganizationMembership.Level,
        project_admin: bool,
        expected_status: int,
    ) -> None:
        self.organization_membership.level = level
        self.organization_membership.save()
        if project_admin:
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save()
            AccessControl.objects.create(
                team=self.team,
                resource="project",
                resource_id=str(self.team.id),
                organization_member=self.organization_membership,
                access_level="admin",
            )

        response = self.client.post(
            self._url(), {"provider": "customerio", "steps": ["suppressions"], "api_key": "app-key"}
        )

        assert response.status_code == expected_status, response.json()
        started = expected_status == status.HTTP_201_CREATED
        assert Integration.objects.filter(team_id=self.team.id, kind="customerio-app").exists() == started
        assert ProviderImportRun.objects.for_team(self.team.id).exists() == started

    @patch("products.messaging.backend.provider_imports.resend.ResendClient")
    @patch("products.messaging.backend.facade.provider_imports.feature_enabled_or_false", return_value=True)
    def test_members_can_start_an_import_that_does_not_keep_the_key(
        self, _flag: MagicMock, _resend_client: MagicMock, _mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

        response = self.client.post(self._url(), {"provider": "resend", "steps": ["suppressions"], "api_key": "re_key"})

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert not Integration.objects.filter(team_id=self.team.id).exists()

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
        self.organization_membership.level = (
            OrganizationMembership.Level.ADMIN if is_admin else OrganizationMembership.Level.MEMBER
        )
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
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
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
    def test_only_admins_import_customerio_contacts_with_the_stored_key(
        self, mock_client_class: MagicMock, start_workflow: MagicMock, _name: str, level: int, expected: int
    ) -> None:
        mock_client_class.return_value.get_subscription_topics.return_value = []
        Integration.objects.create(team=self.team, kind="customerio-app", sensitive_config={"app_api_key": "app-key"})
        self.organization_membership.level = level
        self.organization_membership.save(update_fields=["level"])
        steps = ["categories", "suppressions", "opt_outs", "contacts"]

        with patch("products.messaging.backend.facade.provider_imports.feature_enabled_or_false", return_value=True):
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

    def test_checking_domains_for_a_provider_that_cannot_add_them_is_a_bad_request(
        self, _mock_client_class: MagicMock, _start_workflow: MagicMock
    ) -> None:
        response = self.client.post(
            f"{self._url()}domain_setup_check/", {"provider": "customerio", "api_key": "app-key"}
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "can't add sending domains" in response.json()["detail"]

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


@patch("products.messaging.backend.facade.provider_imports.feature_enabled_or_false", return_value=False)
class TestProviderImportFlag(APIBaseTest):
    @parameterized.expand([("resend",), ("postmark",), ("mailchimp",)])
    def test_a_flagged_provider_stays_hidden_and_refused_while_its_flag_is_off(
        self, _flag: MagicMock, provider: str
    ) -> None:
        url = f"/api/projects/{self.team.id}/messaging_provider_imports/"

        providers = self.client.get(f"{url}providers/").json()
        response = self.client.post(url, {"provider": provider, "steps": ["suppressions"], "api_key": "a_key"})

        assert [provider["key"] for provider in providers] == ["customerio"]
        assert response.status_code == 400
        assert f"Unknown import provider: {provider}" in str(response.json())

    def test_mailgun_needs_its_flag_and_a_region(self, flag: MagicMock) -> None:
        url = f"/api/projects/{self.team.id}/messaging_provider_imports/"
        body = {"provider": "mailgun", "steps": ["bounces"], "api_key": "key"}
        flag.return_value = False
        assert "mailgun" not in [row["key"] for row in self.client.get(f"{url}providers/").json()]
        assert self.client.post(url, body).status_code == 400

        flag.return_value = True
        mailgun = next(row for row in self.client.get(f"{url}providers/").json() if row["key"] == "mailgun")
        response = self.client.post(url, body)

        assert [setting["key"] for setting in mailgun["settings"]] == ["region", "template_versions", "mailing_lists"]
        assert any("names on the email preferences page" in step for step in mailgun["next_steps"])
        assert response.status_code == 400
        assert "Mailgun region" in response.json()["detail"]

    def test_mailgun_contacts_need_their_own_flag(self, flag: MagicMock) -> None:
        flag.side_effect = lambda key, *_args, **_kwargs: key == "workflows-mailgun-import"
        url = f"/api/projects/{self.team.id}/messaging_provider_imports/"

        [mailgun] = [row for row in self.client.get(f"{url}providers/").json() if row["key"] == "mailgun"]
        response = self.client.post(
            url,
            {
                "provider": "mailgun",
                "steps": ["bounces", "complaints", "unsubscribes", "mailing_lists", "contacts"],
                "settings": {"region": "us"},
                "api_key": "key",
            },
        )

        assert not {"contacts", "new_people"} & {step["key"] for step in mailgun["steps"]}
        assert response.status_code == 400
        assert "no step named contacts" in response.json()["detail"]

    @parameterized.expand([("contacts_off", False), ("contacts_on", True)])
    @patch("products.messaging.backend.presentation.views.provider_imports.start_provider_import")
    def test_a_flagged_step_stays_hidden_and_refused_while_its_flag_is_off(
        self, _name: str, contacts_on: bool, start: MagicMock, flag: MagicMock
    ) -> None:
        flag.side_effect = lambda key, *_args, **_kwargs: contacts_on or key == "workflows-sendgrid-import"
        start.side_effect = ProviderImportRejected("started", "invalid_credentials")
        url = f"/api/projects/{self.team.id}/messaging_provider_imports/"

        sendgrid = next(row for row in self.client.get(f"{url}providers/").json() if row["key"] == "sendgrid")
        body = {"provider": "sendgrid", "steps": ["suppressions", "contacts"], "api_key": "a_key"}
        response = self.client.post(url, body)

        assert ("contacts" in [step["key"] for step in sendgrid["steps"]]) == contacts_on
        assert ("Contacts don't become people" in sendgrid["not_imported"]) != contacts_on
        assert response.status_code == 400
        assert response.json()["detail"] == ("started" if contacts_on else "SendGrid has no step named contacts.")
