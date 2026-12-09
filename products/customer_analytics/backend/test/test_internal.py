from datetime import timedelta
from uuid import uuid4

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import override_settings

from parameterized import parameterized
from prometheus_client import REGISTRY
from rest_framework import status
from rest_framework.test import APIClient

from posthog.constants import AvailableFeature
from posthog.jwt import PosthogJwtAudience
from posthog.models import Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.organization import OrganizationMembership
from posthog.models.utils import generate_random_token_secret
from posthog.scoped_service_jwt import ScopedServiceJwtPurpose
from posthog.test.authentication_checks import covers_authentication

from products.access_control.backend.models.access_control import AccessControl
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.customer_analytics.backend.facade import contracts
from products.customer_analytics.backend.facade.api import AccountConflictError
from products.customer_analytics.backend.models import Account, CustomPropertyValue
from products.customer_analytics.backend.presentation.views.internal import (
    CUSTOMER_ANALYTICS_ACCOUNTS_PURPOSE,
    CustomerAnalyticsAccountJWTAuthentication,
)
from products.customer_analytics.backend.test.factories import create_account, create_custom_property_definition
from products.workflows.backend.facade.testing import create_workflow_for_test

# Signed with this route's key but carrying another surface's audience — a token minted for a
# different purpose must never authenticate here even when the signing key checks out.
OTHER_AUDIENCE_PURPOSE = ScopedServiceJwtPurpose(
    audience=PosthogJwtAudience.CONVERSATIONS_TICKETS,
    settings_name="CUSTOMER_ANALYTICS_ACCOUNTS_JWT_SECRETS",
)


class TestInternalAccountAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.legacy_secret_token = generate_random_token_secret()
        self.client = APIClient()
        self.account = create_account(team_id=self.team.id, name="Acme Corp", external_id="acme-1")
        self.workflow = create_workflow_for_test(team_id=self.team.id, created_by_id=self.user.id)
        self.url = f"/api/projects/{self.team.id}/internal/customer_analytics/account"
        csp_enabled = patch(
            "products.customer_analytics.backend.presentation.views.external.posthoganalytics.feature_enabled",
            return_value=True,
        )
        self.mock_csp_enabled = csp_enabled.start()
        self.addCleanup(csp_enabled.stop)

    def _claims(self, external_id: str = "acme-1") -> dict:
        return {
            "team_id": self.team.id,
            "external_id": external_id,
            "hog_flow_id": self.workflow.id,
            "execution_mode": "workflow",
        }

    @parameterized.expand(
        [
            ("test_denied", "test", "none", False, 403),
            ("test_allowed", "test", "viewer", False, 200),
            ("test_hidden", "test", "viewer", True, 403),
            ("caller_denied", "caller", "none", False, 403),
            ("caller_allowed", "caller", "viewer", False, 200),
            ("caller_hidden", "caller", "viewer", True, 403),
        ]
    )
    def test_live_account_action_uses_test_callers_access(
        self, _name: str, execution_mode: str, level: str, hidden: bool, expected: int
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        caller = User.objects.create_and_join(self.organization, "tester@example.com", None)
        membership = OrganizationMembership.objects.get(organization=self.organization, user=caller)
        AccessControl.objects.create(
            team=self.team, resource="customer_analytics", access_level=level, organization_member=membership
        )
        if hidden:
            AccessControl.objects.create(
                team=self.team,
                resource="account",
                resource_id=str(self.account.pk),
                access_level="none",
                organization_member=membership,
            )
        claims = {**self._claims(), "execution_mode": execution_mode, "actor_user_id": str(caller.pk)}

        response = self.client.get(self.url, {"external_id": "acme-1"}, **self._headers(claims))

        self.assertEqual(expected, response.status_code, response.json())

    @parameterized.expand([("missing", None), ("invalid", "other"), ("test_without_actor", "test")])
    def test_account_action_requires_execution_identity(self, _name: str, execution_mode: str | None) -> None:
        claims = {**self._claims("acme-new"), "execution_mode": execution_mode}

        response = self.client.post(self.url, {"external_id": "acme-new"}, format="json", **self._headers(claims))

        self.assertEqual(403, response.status_code, response.json())
        self.assertFalse(Account.objects.for_team(self.team.id).filter(external_id="acme-new").exists())

    def _set_account_access(self, access_level: str) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save(update_fields=["level"])
        AccessControl.objects.create(
            team=self.team, resource="project", resource_id=str(self.team.id), access_level="member"
        )
        AccessControl.objects.create(team=self.team, resource="customer_analytics", access_level=access_level)

    def _headers(self, claims: dict | None = None) -> dict:
        return self._bearer(CUSTOMER_ANALYTICS_ACCOUNTS_PURPOSE.mint(claims if claims is not None else self._claims()))

    @staticmethod
    def _bearer(token: str) -> dict:
        return {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    @covers_authentication(CustomerAnalyticsAccountJWTAuthentication)
    def test_get_returns_account_for_minted_token(self):
        response = self.client.get(self.url, data={"external_id": "acme-1"}, **self._headers())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["external_id"], "acme-1")

    def test_post_creates_account_pinned_to_the_claim(self):
        response = self.client.post(
            self.url,
            {"external_id": "acme-new"},
            format="json",
            **self._headers(self._claims("acme-new")),
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["external_id"], "acme-new")

    def test_post_cannot_set_email_matching(self) -> None:
        response = self.client.post(
            self.url,
            {"external_id": "acme-new", "properties": {"email_domains": ["example.com"]}},
            format="json",
            **self._headers(self._claims("acme-new")),
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Account.objects.for_team(self.team.id).filter(external_id="acme-new").exists())

    @parameterized.expand(
        [
            ("hidden_existing", "none", "acme-1", status.HTTP_403_FORBIDDEN),
            ("hidden_new", "none", "acme-new", status.HTTP_403_FORBIDDEN),
            ("viewer_existing", "viewer", "acme-1", status.HTTP_200_OK),
            ("viewer_new", "viewer", "acme-new", status.HTTP_403_FORBIDDEN),
            ("editor_new", "editor", "acme-new", status.HTTP_201_CREATED),
        ]
    )
    def test_create_checks_workflow_owner_account_access(
        self, _name: str, access_level: str, external_id: str, expected_status: int
    ) -> None:
        self._set_account_access(access_level)

        response = self.client.post(
            self.url, {"external_id": external_id}, format="json", **self._headers(self._claims(external_id))
        )

        self.assertEqual(expected_status, response.status_code, response.json())
        self.assertEqual(
            expected_status == status.HTTP_201_CREATED,
            Account.objects.for_team(self.team.id).filter(external_id="acme-new").exists(),
        )

    @parameterized.expand(
        [
            ("hidden_existing", "acme-1", "member", "none", status.HTTP_403_FORBIDDEN),
            ("hidden_new", "acme-new", "member", "none", status.HTTP_403_FORBIDDEN),
            ("project_hidden_existing", "acme-1", "none", "editor", status.HTTP_403_FORBIDDEN),
            ("project_hidden_new", "acme-new", "none", "editor", status.HTTP_403_FORBIDDEN),
            ("viewer_existing", "acme-1", "member", "viewer", status.HTTP_200_OK),
            ("editor_new", "acme-new", "member", "editor", status.HTTP_201_CREATED),
        ]
    )
    def test_environment_workflow_checks_parent_account_access(
        self, _name: str, external_id: str, project_access: str, account_access: str, expected_status: int
    ) -> None:
        self._set_account_access(account_access)
        AccessControl.objects.filter(team=self.team, resource="project").update(access_level=project_access)
        environment = Team.objects.create(organization=self.organization, parent_team=self.team, name="Environment")
        AccessControl.objects.create(
            team=environment, resource="project", resource_id=str(environment.id), access_level="member"
        )
        workflow = create_workflow_for_test(team_id=environment.id, created_by_id=self.user.id)
        claims = {
            "team_id": environment.id,
            "external_id": external_id,
            "hog_flow_id": workflow.id,
            "execution_mode": "workflow",
        }

        response = self.client.post(
            f"/api/projects/{environment.id}/internal/customer_analytics/account",
            {"external_id": external_id},
            format="json",
            **self._headers(claims),
        )

        self.assertEqual(expected_status, response.status_code, response.json())
        self.assertEqual(
            expected_status == status.HTTP_201_CREATED,
            Account.objects.for_team(self.team.id).filter(external_id="acme-new").exists(),
        )

    @parameterized.expand([("missing", None), ("malformed", "invalid")])
    def test_create_requires_verified_workflow(self, _name: str, workflow_id: str | None) -> None:
        claims = self._claims("acme-new")
        claims["hog_flow_id"] = workflow_id

        response = self.client.post(self.url, {"external_id": "acme-new"}, format="json", **self._headers(claims))

        self.assertEqual(status.HTTP_403_FORBIDDEN, response.status_code, response.json())
        self.assertFalse(Account.objects.for_team(self.team.id).filter(external_id="acme-new").exists())

    @parameterized.expand([("unknown",), ("other_team",), ("owner_missing",), ("owner_inactive",)])
    def test_workflow_identity_must_have_an_active_owner_in_the_team(self, case: str) -> None:
        claims = self._claims("acme-new")
        if case == "unknown":
            claims["hog_flow_id"] = str(uuid4())
        elif case == "other_team":
            other_team = Team.objects.create(organization=self.organization)
            claims["hog_flow_id"] = create_workflow_for_test(team_id=other_team.id, created_by_id=self.user.id).id
        elif case == "owner_missing":
            claims["hog_flow_id"] = create_workflow_for_test(team_id=self.team.id).id
        else:
            self.user.is_active = False
            self.user.save(update_fields=["is_active"])

        response = self.client.post(self.url, {"external_id": "acme-new"}, format="json", **self._headers(claims))

        self.assertEqual(status.HTTP_403_FORBIDDEN, response.status_code, response.json())
        self.assertFalse(Account.objects.for_team(self.team.id).filter(external_id="acme-new").exists())

    @parameterized.expand([("get", ""), ("post", ""), ("patch", ""), ("patch", "/custom_property_values")])
    def test_workflow_actions_respect_account_visibility(self, method: str, suffix: str) -> None:
        self._set_account_access("editor")
        AccessControl.objects.create(
            team=self.team,
            resource="account",
            resource_id=str(self.account.pk),
            access_level="none",
            organization_member=self.organization_membership,
        )

        response = getattr(self.client, method)(
            f"{self.url}{suffix}", {"external_id": "acme-1", "properties": {}}, format="json", **self._headers()
        )

        self.assertEqual(status.HTTP_403_FORBIDDEN, response.status_code, response.json())

    @parameterized.expand([("",), ("/custom_property_values",)])
    def test_workflow_viewer_cannot_change_account(self, suffix: str) -> None:
        self._set_account_access("viewer")

        response = self.client.patch(
            f"{self.url}{suffix}",
            {"external_id": "acme-1", "tags": ["vip"], "properties": {}},
            format="json",
            **self._headers(),
        )

        self.assertEqual(status.HTTP_403_FORBIDDEN, response.status_code, response.json())
        self.assertEqual(self.account.tagged_items.count(), 0)

    def test_concurrent_create_checks_existing_account_visibility(self) -> None:
        self._set_account_access("editor")

        def create_concurrently(*args: object, **kwargs: object) -> None:
            authorization.check(
                resource=Resource(type=ResourceType.ACCOUNT, project_id=self.team.id, id=str(self.account.pk)),
                action=Action.VIEW,
                subject=Subject(user_id=self.user.pk),
            )
            account = create_account(team_id=self.team.id, external_id="acme-new")
            AccessControl.objects.bulk_create(
                [
                    AccessControl(
                        team=self.team,
                        resource="account",
                        resource_id=str(account.pk),
                        access_level="none",
                        organization_member=self.organization_membership,
                    )
                ]
            )
            raise AccountConflictError()

        with patch(
            "products.customer_analytics.backend.presentation.views.account_actions.facade.create_external_account",
            side_effect=create_concurrently,
        ):
            response = self.client.post(
                self.url, {"external_id": "acme-new"}, format="json", **self._headers(self._claims("acme-new"))
            )

        self.assertEqual(status.HTTP_403_FORBIDDEN, response.status_code, response.json())

    @parameterized.expand([("missing", False), ("different", True)])
    def test_account_activity_uses_verified_workflow(self, _name: str, include_header: bool) -> None:
        headers = self._headers(self._claims("attributed"))
        if include_header:
            headers["HTTP_X_POSTHOG_HOG_FLOW_ID"] = str(uuid4())

        response = self.client.post(self.url, {"external_id": "attributed"}, format="json", **headers)

        self.assertEqual(201, response.status_code, response.json())
        log = ActivityLog.objects.get(team_id=self.team.id, scope="Account", activity="created")
        assert log.detail is not None
        self.assertEqual(self.workflow.id, log.detail["trigger"]["job_id"])

    @parameterized.expand([("get", ""), ("post", ""), ("patch", ""), ("patch", "/custom_property_values")])
    def test_account_action_checks_the_row_used_by_the_handler(self, method: str, suffix: str) -> None:
        self._set_account_access("editor")
        replacement = create_account(team_id=self.team.id, external_id="replacement")
        AccessControl.objects.create(
            team=self.team,
            resource="account",
            resource_id=str(replacement.pk),
            access_level="none",
            organization_member=self.organization_membership,
        )

        with patch(
            "products.customer_analytics.backend.facade.api._get_external_account_by_external_id",
            return_value=replacement,
        ):
            response = getattr(self.client, method)(
                f"{self.url}{suffix}",
                {"external_id": "acme-1", "tags": ["vip"], "properties": {}},
                format="json",
                **self._headers(),
            )

        self.assertEqual(status.HTTP_403_FORBIDDEN, response.status_code, response.json())
        self.assertEqual(replacement.tagged_items.count(), 0)

    def test_create_rechecks_permission_when_existing_account_disappears(self) -> None:
        self._set_account_access("viewer")

        def remove_existing_account(*args: object, **kwargs: object) -> None:
            self.account.delete()
            return None

        with patch(
            "products.customer_analytics.backend.facade.api._get_external_account_by_external_id",
            side_effect=remove_existing_account,
        ):
            response = self.client.post(self.url, {"external_id": "acme-1"}, format="json", **self._headers())

        self.assertEqual(status.HTTP_403_FORBIDDEN, response.status_code, response.json())
        self.assertFalse(Account.objects.for_team(self.team.id).filter(external_id="acme-1").exists())

    def test_patch_updates_account(self):
        response = self.client.patch(
            self.url,
            {"external_id": "acme-1", "tags": ["vip"]},
            format="json",
            **self._headers(),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["tags"], ["vip"])

    def test_patch_sets_custom_property_values(self):
        definition = create_custom_property_definition(team_id=self.team.id, name="Tier")
        response = self.client.patch(
            f"{self.url}/custom_property_values",
            {"external_id": "acme-1", "properties": {str(definition.id): "gold"}},
            format="json",
            **self._headers(),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        values = CustomPropertyValue.objects.for_team(self.team.id).filter(account=self.account, is_deleted=False)
        self.assertEqual([v.value_str for v in values], ["gold"])

    @parameterized.expand(
        [
            (
                "token_for_another_team",
                lambda self: self._headers({"team_id": self.team.id + 1, "external_id": "acme-1"}),
                status.HTTP_401_UNAUTHORIZED,
            ),
            (
                "legacy_secret_api_token",
                lambda self: {"HTTP_AUTHORIZATION": f"Bearer {self.legacy_secret_token}"},
                status.HTTP_401_UNAUTHORIZED,
            ),
            (
                "expired_token",
                lambda self: self._bearer(
                    CUSTOMER_ANALYTICS_ACCOUNTS_PURPOSE.mint(self._claims(), ttl=timedelta(minutes=-1))
                ),
                status.HTTP_401_UNAUTHORIZED,
            ),
            (
                "token_for_another_purpose",
                lambda self: self._bearer(OTHER_AUDIENCE_PURPOSE.mint(self._claims())),
                status.HTTP_401_UNAUTHORIZED,
            ),
            (
                "missing_external_id_claim",
                lambda self: self._headers({"team_id": self.team.id}),
                status.HTTP_403_FORBIDDEN,
            ),
            (
                "token_for_another_account",
                lambda self: self._headers(self._claims("someone-else")),
                status.HTTP_403_FORBIDDEN,
            ),
            ("no_credentials", lambda self: {}, status.HTTP_401_UNAUTHORIZED),
        ]
    )
    def test_rejected_credentials(self, _name, make_headers, expected_status):
        headers = make_headers(self)
        get_response = self.client.get(self.url, data={"external_id": "acme-1"}, **headers)
        self.assertEqual(get_response.status_code, expected_status)
        patch_response = self.client.patch(
            self.url, {"external_id": "acme-1", "tags": ["vip"]}, format="json", **headers
        )
        self.assertEqual(patch_response.status_code, expected_status)
        self.assertEqual(self.account.tagged_items.count(), 0)

    def test_missing_claim_does_not_match_an_account_named_none(self):
        # A missing claim stringified would read "None"; it must never authorize an account
        # whose external_id is literally that.
        create_account(team_id=self.team.id, name="Edge", external_id="None")
        response = self.client.get(self.url, data={"external_id": "None"}, **self._headers({"team_id": self.team.id}))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_whitespace_padded_claim_matches_like_the_legacy_route(self):
        # The request id is stripped before comparison; the claim must be stripped the same
        # way or a padded id would 403 here while succeeding on the legacy route.
        response = self.client.get(
            self.url,
            data={"external_id": " acme-1 "},
            **self._headers(self._claims(" acme-1 ")),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_unexpected_update_failure_returns_500(self):
        # UPDATE_FAILED only comes from the facade's blanket except (server fault); a 400
        # would stop the CDP fetch layer from retrying a transient database error.
        failed = contracts.ExternalAccountUpdateResult(error=contracts.ExternalAccountUpdateError.UPDATE_FAILED)
        with patch(
            "products.customer_analytics.backend.presentation.views.account_actions.facade.update_external_account",
            return_value=failed,
        ):
            response = self.client.patch(
                self.url, {"external_id": "acme-1", "tags": ["vip"]}, format="json", **self._headers()
            )
        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)

    def test_request_external_id_must_match_the_claim(self):
        # A token pinned to one account must not read or write another, even in the same team.
        response = self.client.get(self.url, data={"external_id": "someone-else"}, **self._headers())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_unprovisioned_secret_rejects_even_a_well_formed_token(self):
        headers = self._headers()
        with override_settings(CUSTOMER_ANALYTICS_ACCOUNTS_JWT_SECRETS=[]):
            response = self.client.get(self.url, data={"external_id": "acme-1"}, **headers)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_customer_analytics_disabled_is_rejected(self):
        self.mock_csp_enabled.return_value = False
        response = self.client.get(self.url, data={"external_id": "acme-1"}, **self._headers())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_authenticated_get_increments_the_scoped_jwt_counter(self):
        labels = {"auth_method": "scoped_jwt", "http_method": "get"}
        before = REGISTRY.get_sample_value("posthog_customer_analytics_account_action_auth_total", labels) or 0
        self.client.get(self.url, data={"external_id": "acme-1"}, **self._headers())
        after = REGISTRY.get_sample_value("posthog_customer_analytics_account_action_auth_total", labels)
        self.assertEqual(after, before + 1)
