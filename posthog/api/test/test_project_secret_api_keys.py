import time

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.conf import settings
from django.core.signing import TimestampSigner

from loginas import settings as loginas_settings
from parameterized import parameterized

from posthog.api.project_secret_api_key import (
    ID_JAG_CANNOT_ISSUE_KEYS,
    IMPERSONATION_CANNOT_ISSUE_KEYS,
    MAX_PROJECT_SECRET_API_KEYS_PER_TEAM,
    STALE_SESSION_CANNOT_ISSUE_KEYS,
    TOKEN_CANNOT_ISSUE_GATEWAY_KEYS,
)
from posthog.constants import AvailableFeature
from posthog.models import Organization, OrganizationMembership, Team, User
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.project_secret_api_key import ProjectSecretAPIKey
from posthog.models.utils import (
    ai_credential_value,
    generate_random_token_personal,
    generate_random_token_secret,
    hash_key_value,
)
from posthog.test.api_keys import reauth_for_key_issue
from posthog.test.id_jag import id_jag_access_token

from products.access_control.backend.models.access_control import AccessControl


class TestProjectSecretAPIKeysAPIMember(APIBaseTest):
    def setUp(self):
        super().setUp()
        reauth_for_key_issue(self.client)

    def test_create_forbidden(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "nope", "scopes": ["endpoint:read"]},
        )
        assert response.status_code == 403

    def test_update_forbidden(self):
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        create_response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "admin-created", "scopes": ["endpoint:read"]},
        )
        key_id = create_response.json()["id"]

        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/project_secret_api_keys/{key_id}",
            {"label": "updated"},
        )
        assert response.status_code == 403

    def test_delete_forbidden(self):
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        create_response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "admin-created", "scopes": ["endpoint:read"]},
        )
        key_id = create_response.json()["id"]

        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        response = self.client.delete(f"/api/projects/{self.team.id}/project_secret_api_keys/{key_id}")
        assert response.status_code == 403

    def test_list_allowed(self):
        response = self.client.get(f"/api/projects/{self.team.id}/project_secret_api_keys")
        assert response.status_code == 200

    def _become_project_admin(self, access: str | None, resource: str = "business_knowledge") -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        AccessControl.objects.create(
            team=self.team,
            resource="project",
            resource_id=str(self.team.id),
            access_level="admin",
            organization_member=self.organization_membership,
        )
        if access is not None:
            AccessControl.objects.create(
                team=self.team,
                resource=resource,
                access_level=access,
                organization_member=self.organization_membership,
            )

    @parameterized.expand([("default_access", None, 201), ("viewer", "viewer", 201), ("no_access", "none", 403)])
    def test_create_business_knowledge_read_scope_needs_business_knowledge_access(
        self, _name, business_knowledge_access, expected_status
    ):
        self._become_project_admin(business_knowledge_access)

        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "agent key", "scopes": ["business_knowledge:read"]},
        )

        assert response.status_code == expected_status, response.json()

    def test_roll_business_knowledge_read_key_needs_business_knowledge_access(self):
        self._become_project_admin("none")
        key = ProjectSecretAPIKey.objects.create(
            team=self.team, label="agent key", secure_value="sha256$agent", scopes=["business_knowledge:read"]
        )

        response = self.client.post(f"/api/projects/{self.team.id}/project_secret_api_keys/{key.id}/roll")

        assert response.status_code == 403, response.json()
        key.refresh_from_db()
        assert key.secure_value == "sha256$agent"

    @parameterized.expand(
        [
            ("dataset:read", "llm_analytics", "none", False),
            ("dataset:write", "llm_analytics", "viewer", False),
            ("llm_analytics:write", "llm_analytics", "viewer", False),
            ("evaluation:read", "evaluation", "none", False),
            ("evaluation:write", "evaluation", "viewer", False),
            ("llm_analytics:read", "llm_analytics", "viewer", True),
            ("evaluation:write", "evaluation", "editor", True),
        ]
    )
    def test_observability_grants_and_rotation_require_resource_access(self, scope, resource, access, allowed):
        self._become_project_admin(access, resource)
        url = f"/api/projects/{self.team.id}/project_secret_api_keys/"
        create = self.client.post(url, {"label": "New key", "scopes": [scope]})
        assert create.status_code == (201 if allowed else 403), create.data

        key = ProjectSecretAPIKey.objects.create(
            team=self.team, label="Existing key", scopes=["endpoint:read"], secure_value="original"
        )
        key_url = f"{url}{key.id}/"
        reauth_for_key_issue(self.client)
        update = self.client.patch(key_url, {"scopes": [scope]})
        assert update.status_code == (200 if allowed else 403), update.data
        key.refresh_from_db()
        if not allowed:
            assert key.scopes == ["endpoint:read"]
            key.scopes = [scope]
            key.save(update_fields=["scopes"])
        reauth_for_key_issue(self.client)
        roll = self.client.post(f"{key_url}roll/")
        assert roll.status_code == (200 if allowed else 403), roll.data
        key.refresh_from_db()
        assert (key.secure_value != "original") == allowed


class TestProjectSecretAPIKeysAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        reauth_for_key_issue(self.client)
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

    def _restrict_session(self, caller: str) -> None:
        session = self.client.session
        if caller == "impersonation":
            staff = User.objects.create(email="staff@example.com", is_staff=True)
            session[loginas_settings.USER_SESSION_FLAG] = TimestampSigner().sign(str(staff.pk))
        else:
            signed_in_at = time.time() - 30 * 60
            session[settings.SESSION_COOKIE_CREATED_AT_KEY] = signed_in_at
            session[settings.SESSION_LAST_REAUTH_AT_KEY] = signed_in_at
        session.save()

    @parameterized.expand(
        [
            ("id_jag", ID_JAG_CANNOT_ISSUE_KEYS, "permission_denied"),
            ("impersonation", IMPERSONATION_CANNOT_ISSUE_KEYS, "permission_denied"),
            ("stale_reauth", STALE_SESSION_CANNOT_ISSUE_KEYS, "sensitive_action_required_reauth"),
        ]
    )
    def test_caller_can_list_keys_but_not_create_or_roll_one(self, caller: str, refusal: str, code: str):
        key = ProjectSecretAPIKey.objects.create(
            team=self.team, label="existing", secure_value="sha256$existing", scopes=["endpoint:read"]
        )
        if caller == "id_jag":
            token = id_jag_access_token(self.user, self.organization, "project:read project:write endpoint:read")
            self.client.logout()
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        else:
            self._restrict_session(caller)

        listed = self.client.get(f"/api/projects/{self.team.id}/project_secret_api_keys")
        created = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "from id-jag", "scopes": ["endpoint:read"]},
        )
        rolled = self.client.post(f"/api/projects/{self.team.id}/project_secret_api_keys/{key.id}/roll")

        assert listed.status_code == 200, listed.content
        assert [row["id"] for row in listed.json()["results"]] == [key.id]
        for refused in (created, rolled):
            assert refused.status_code == 403, refused.content
            assert refused.json()["detail"] == refusal
            assert refused.json()["code"] == code
        assert list(ProjectSecretAPIKey.objects.filter(team=self.team).values_list("secure_value", flat=True)) == [
            "sha256$existing"
        ]

    def test_fresh_login_still_needs_a_reauth_to_issue_a_key(self):
        session = self.client.session
        del session[settings.SESSION_KEY_ISSUE_REAUTH_REQUESTED_AT_KEY]
        session.save()
        url = f"/api/projects/{self.team.id}/project_secret_api_keys/"

        refused = self.client.post(url, {"label": "first try", "scopes": ["endpoint:read"]})
        session = self.client.session
        session[settings.SESSION_LAST_REAUTH_AT_KEY] = session[settings.SESSION_KEY_ISSUE_REAUTH_REQUESTED_AT_KEY] + 1
        session.save()
        retried = self.client.post(url, {"label": "first try", "scopes": ["endpoint:read"]})

        assert refused.status_code == 403, refused.content
        assert refused.json()["code"] == "sensitive_action_required_reauth"
        assert retried.status_code == 201, retried.content

    @parameterized.expand(
        [
            ("create", "post", "", {"label": "first", "scopes": ["endpoint:read"]}, 0, 201, 403),
            ("roll", "post", "{key_id}/roll", {}, 0, 200, 403),
            ("widen", "patch", "{key_id}", {"scopes": ["endpoint:read", "person:write"]}, 0, 200, 403),
            (
                "rejected_create",
                "post",
                "",
                {"label": "first", "scopes": ["endpoint:read"]},
                MAX_PROJECT_SECRET_API_KEYS_PER_TEAM - 1,
                400,
                200,
            ),
        ]
    )
    def test_older_session_issues_one_key_per_reauth(
        self,
        _name: str,
        method: str,
        path: str,
        payload: dict,
        other_key_count: int,
        first_status: int,
        second_status: int,
    ):
        key = ProjectSecretAPIKey.objects.create(
            team=self.team, label="existing", secure_value="sha256$existing", scopes=["endpoint:read"]
        )
        ProjectSecretAPIKey.objects.bulk_create(
            ProjectSecretAPIKey(team=self.team, label=f"other {i}", secure_value=f"sha256$other{i}")
            for i in range(other_key_count)
        )
        session = self.client.session
        session[settings.SESSION_COOKIE_CREATED_AT_KEY] = time.time() - 30 * 60
        session[settings.SESSION_LAST_REAUTH_AT_KEY] = time.time()
        session.save()
        url = f"/api/projects/{self.team.id}/project_secret_api_keys/"

        first = getattr(self.client, method)(url + path.format(key_id=key.id), payload)
        second = self.client.post(f"{url}{key.id}/roll")

        assert first.status_code == first_status, first.content
        assert second.status_code == second_status, second.content
        if second_status == 403:
            assert second.json()["code"] == "sensitive_action_required_reauth"

    @parameterized.expand(
        [
            (f"{caller}_{name}", caller, payload, expected_status)
            for caller in ("impersonation", "stale_reauth")
            for name, payload, expected_status in (
                ("rename", {"label": "renamed", "scopes": ["endpoint:read", "person:write"]}, 200),
                ("narrow", {"scopes": ["endpoint:read"]}, 200),
                ("widen", {"scopes": ["endpoint:read", "person:write", "feature_flag:read"]}, 403),
            )
        ]
    )
    def test_restricted_session_can_edit_a_key_without_widening_it(
        self, _name: str, caller: str, payload: dict, expected_status: int
    ):
        key = ProjectSecretAPIKey.objects.create(
            team=self.team, label="existing", secure_value="sha256$existing", scopes=["endpoint:read", "person:write"]
        )
        self._restrict_session(caller)

        response = self.client.patch(f"/api/projects/{self.team.id}/project_secret_api_keys/{key.id}", payload)

        assert response.status_code == expected_status, response.content
        key.refresh_from_db()
        assert key.scopes == (payload["scopes"] if expected_status == 200 else ["endpoint:read", "person:write"])

    @parameterized.expand([("endpoint:read",), ("person:write",)])
    def test_create_project_secret_api_key(self, scope: str):
        label = "the key to rule them all"
        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys", {"label": label, "scopes": [scope]}
        )
        assert response.status_code == 201
        data = response.json()

        key = ProjectSecretAPIKey.objects.get(id=data["id"])
        assert data["id"] == key.id
        assert data["label"] == label
        assert data["scopes"] == [scope]
        assert data["last_rolled_at"] is None
        assert data["last_used_at"] is None
        assert data["value"].startswith("phs_")

    @parameterized.expand(
        [
            ("feature_flag_local_evaluation", "feature_flag:read"),
            # A service that polls a transactional email's status must not need a key that can also send.
            ("transactional_email_status", "hog_flow:read"),
        ]
    )
    def test_create_read_only_scope(self, _name, scope):
        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "read only key", "scopes": [scope]},
        )
        assert response.status_code == 201, response.json()
        assert response.json()["scopes"] == [scope]

    def test_create_too_many_api_keys(self):
        for i in range(0, MAX_PROJECT_SECRET_API_KEYS_PER_TEAM):
            self.client.post(
                f"/api/projects/{self.team.id}/project_secret_api_keys",
                {"label": i, "scopes": ["endpoint:read"]},
            )
            reauth_for_key_issue(self.client)
        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "not the one", "scopes": ["endpoint:read"]},
        )
        assert response.status_code == 400
        self.assertIn("You can only have", response.json()["detail"])

    def test_label_required(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "", "scopes": ["endpoint:read"]},
        )
        assert response.status_code == 400

    def test_scopes_required(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "my key"},
        )
        assert response.status_code == 400

    def test_wildcard_scope_not_allowed(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "my key", "scopes": ["*"]},
        )
        assert response.status_code == 400
        assert "Wildcard" in response.json()["detail"]

    def test_only_allowed_scopes_accepted(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "my key", "scopes": ["insight:read"]},
        )
        assert response.status_code == 400
        assert "can not be assigned" in response.json()["detail"]

    def test_invalid_scope_format_rejected(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "my key", "scopes": ["notavalidscope"]},
        )
        assert response.status_code == 400
        assert "Invalid scope" in response.json()["detail"]

    def _make_staff(self) -> None:
        self.user.is_staff = True
        self.user.save()

    def _key(self, scopes: list[str] | None) -> ProjectSecretAPIKey:
        return ProjectSecretAPIKey.objects.create(
            team=self.team,
            label="existing",
            secure_value=hash_key_value(generate_random_token_secret()),
            scopes=scopes,
            created_by=self.user,
        )

    def test_staff_create_llm_gateway_scope(self):
        self._make_staff()
        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "my key", "scopes": ["llm_gateway:read"]},
        )
        assert response.status_code == 201, response.json()
        assert response.json()["scopes"] == ["llm_gateway:read"]

    @parameterized.expand(
        [
            ("granted_with_full_billing_access", False, True, 201),
            ("refused_without_full_billing_access", True, True, 403),
            ("refused_without_enterprise_billing", False, False, 403),
        ]
    )
    @patch("ee.billing.grants._owner_only_billing_enabled")
    def test_create_billing_read_scope_needs_full_billing_access(
        self, _name, owner_only_billing, ee_available, expected_status, mock_owner_only
    ):
        # An admin has full billing access unless owner-only billing is on.
        mock_owner_only.return_value = owner_only_billing

        with patch("posthog.api.project_secret_api_key.EE_AVAILABLE", ee_available):
            response = self.client.post(
                f"/api/projects/{self.team.id}/project_secret_api_keys",
                {"label": "billing key", "scopes": ["billing:read"]},
            )

        assert response.status_code == expected_status, response.json()

    @parameterized.expand(
        [
            ("rolled_with_full_billing_access", False, 200),
            ("refused_without_full_billing_access", True, 403),
        ]
    )
    @patch("ee.billing.grants._owner_only_billing_enabled")
    def test_roll_billing_read_key_needs_full_billing_access(
        self, _name, owner_only_billing, expected_status, mock_owner_only
    ):
        key = ProjectSecretAPIKey.objects.create(
            team=self.team, label="owner's billing key", secure_value="sha256$owner", scopes=["billing:read"]
        )
        # An admin has full billing access unless owner-only billing is on.
        mock_owner_only.return_value = owner_only_billing

        response = self.client.post(f"/api/projects/{self.team.id}/project_secret_api_keys/{key.id}/roll")

        assert response.status_code == expected_status, response.json()
        key.refresh_from_db()
        assert (key.secure_value != "sha256$owner") == (expected_status == 200)

    @parameterized.expand([("other_scope", ["endpoint:read"]), ("null_scopes", None)])
    def test_staff_update_adding_llm_gateway_scope(self, _name, existing_scopes):
        self._make_staff()
        key = self._key(existing_scopes)
        response = self.client.patch(
            f"/api/projects/{self.team.id}/project_secret_api_keys/{key.id}",
            {"scopes": [*(existing_scopes or []), "llm_gateway:read"]},
        )
        assert response.status_code == 200, response.json()
        assert response.json()["scopes"] == [*(existing_scopes or []), "llm_gateway:read"]

    def test_non_staff_cannot_grant_llm_gateway_scope(self):
        create = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "my key", "scopes": ["llm_gateway:read"]},
        )
        key = self._key(["endpoint:read"])
        update = self.client.patch(
            f"/api/projects/{self.team.id}/project_secret_api_keys/{key.id}",
            {"scopes": ["endpoint:read", "llm_gateway:read"]},
        )
        for response in (create, update):
            assert response.status_code == 400, response.json()
            assert "Scope 'llm_gateway:read' can not be assigned" in response.json()["detail"]

    def test_non_staff_keeps_existing_llm_gateway_scope(self):
        key = self._key(["llm_gateway:read"])
        response = self.client.patch(
            f"/api/projects/{self.team.id}/project_secret_api_keys/{key.id}",
            {"label": "renamed", "scopes": ["llm_gateway:read"]},
        )
        assert response.status_code == 200, response.json()
        assert response.json()["scopes"] == ["llm_gateway:read"]

    def test_non_staff_cannot_upgrade_gateway_write_only_key(self):
        key = self._key(["llm_gateway:write"])
        response = self.client.patch(
            f"/api/projects/{self.team.id}/project_secret_api_keys/{key.id}",
            {"scopes": ["llm_gateway:read"]},
        )
        assert response.status_code == 400, response.json()

    def test_banned_staff_cannot_grant_llm_gateway_scope(self):
        self._make_staff()
        with patch("posthog.api.project_secret_api_key.security_access_refused", return_value=True):
            create = self.client.post(
                f"/api/projects/{self.team.id}/project_secret_api_keys",
                {"label": "my key", "scopes": ["llm_gateway:read"]},
            )
            key = self._key(["endpoint:read"])
            update = self.client.patch(
                f"/api/projects/{self.team.id}/project_secret_api_keys/{key.id}",
                {"scopes": ["endpoint:read", "llm_gateway:read"]},
            )
        assert create.status_code == 403, create.json()
        assert "blocked from the PostHog AI gateway" in create.json()["detail"]
        assert update.status_code == 403, update.json()
        assert not ProjectSecretAPIKey.objects.filter(team=self.team, label="my key").exists()

    @patch("posthog.api.project_secret_api_key.security_access_refused", return_value=True)
    def test_ban_checks_skip_kept_and_other_scopes(self, mock_refused):
        self._make_staff()
        key = self._key(["llm_gateway:read"])
        kept = self.client.patch(
            f"/api/projects/{self.team.id}/project_secret_api_keys/{key.id}",
            {"label": "renamed", "scopes": ["llm_gateway:read", "endpoint:read"]},
        )
        reauth_for_key_issue(self.client)
        other = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "my key", "scopes": ["endpoint:read"]},
        )
        assert kept.status_code == 200, kept.json()
        assert other.status_code == 201, other.json()
        mock_refused.assert_not_called()

    def test_llm_gateway_write_scope_rejected(self):
        self._make_staff()
        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "my key", "scopes": ["llm_gateway:write"]},
        )
        assert response.status_code == 400
        assert "Scope 'llm_gateway:write' can not be assigned" in response.json()["detail"]

    def test_update_label(self):
        create_response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "original", "scopes": ["endpoint:read"]},
        )
        key_id = create_response.json()["id"]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/project_secret_api_keys/{key_id}",
            {"label": "updated"},
        )
        assert response.status_code == 200
        assert response.json()["label"] == "updated"

    def test_update_scopes_to_empty_rejected(self):
        create_response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "my key", "scopes": ["endpoint:read"]},
        )
        key_id = create_response.json()["id"]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/project_secret_api_keys/{key_id}",
            {"scopes": []},
        )
        assert response.status_code == 400

    def test_delete(self):
        create_response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "deleteme", "scopes": ["endpoint:read"]},
        )
        key_id = create_response.json()["id"]

        response = self.client.delete(f"/api/projects/{self.team.id}/project_secret_api_keys/{key_id}")
        assert response.status_code == 204
        assert not ProjectSecretAPIKey.objects.filter(id=key_id).exists()

    def test_roll(self):
        create_response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "rollme", "scopes": ["endpoint:read"]},
        )
        data = create_response.json()
        key_id = data["id"]
        original_mask = data["mask_value"]
        original_secure_value = ProjectSecretAPIKey.objects.get(id=key_id).secure_value
        assert original_secure_value is not None
        assert data["ai_credential"] == ai_credential_value(original_secure_value)
        reauth_for_key_issue(self.client)

        response = self.client.post(f"/api/projects/{self.team.id}/project_secret_api_keys/{key_id}/roll")
        assert response.status_code == 200
        rolled = response.json()

        assert rolled["label"] == "rollme"
        assert rolled["scopes"] == ["endpoint:read"]
        assert rolled["mask_value"] != original_mask
        assert rolled["last_rolled_at"] is not None
        assert rolled["value"] is not None
        assert rolled["value"].startswith("phs_")

        rolled_secure_value = ProjectSecretAPIKey.objects.get(id=key_id).secure_value
        assert rolled_secure_value is not None
        assert rolled_secure_value != original_secure_value
        # The gateway attribution follows the secret, so a rolled key reports a new value.
        assert rolled["ai_credential"] == ai_credential_value(rolled_secure_value)
        assert rolled["ai_credential"] != data["ai_credential"]

    def test_list_only_current_team_keys(self):
        self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "team1 key", "scopes": ["endpoint:read"]},
        )

        other_team = Team.objects.create(organization=self.organization, name="other team")
        ProjectSecretAPIKey.objects.create(
            team=other_team,
            label="team2 key",
            secure_value="sha256$abc123",
            mask_value="phs_...1234",
            scopes=["endpoint:read"],
        )

        response = self.client.get(f"/api/projects/{self.team.id}/project_secret_api_keys")
        assert response.status_code == 200
        results = response.json()["results"]
        assert len(results) == 1
        assert results[0]["label"] == "team1 key"

    def test_cannot_access_other_teams_keys(self):
        other_org = Organization.objects.create(name="other org")
        other_team = Team.objects.create(organization=other_org, name="other team")
        ProjectSecretAPIKey.objects.create(
            team=other_team,
            label="secret",
            secure_value="sha256$other",
            mask_value="phs_...5678",
            scopes=["endpoint:read"],
        )

        response = self.client.get(f"/api/projects/{other_team.id}/project_secret_api_keys")
        assert response.status_code == 403

    def test_duplicate_label_rejected(self):
        self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "unique-name", "scopes": ["endpoint:read"]},
        )
        reauth_for_key_issue(self.client)
        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "unique-name", "scopes": ["endpoint:read"]},
        )
        assert response.status_code == 400
        assert "already exists" in response.json()["detail"]

    def test_value_only_returned_on_create(self):
        create_response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "my key", "scopes": ["endpoint:read"]},
        )
        assert create_response.json()["value"] is not None

        key_id = create_response.json()["id"]
        get_response = self.client.get(f"/api/projects/{self.team.id}/project_secret_api_keys/{key_id}")
        assert get_response.json()["value"] is None

    def test_activity_log_on_create(self):
        from posthog.models.activity_logging.activity_log import ActivityLog

        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "logged key", "scopes": ["endpoint:read"]},
        )
        key_id = response.json()["id"]

        logs = ActivityLog.objects.filter(scope="ProjectSecretAPIKey", item_id=str(key_id), activity="created")
        assert len(logs) == 1

        log = logs[0]
        assert log.team_id == self.team.id
        assert log.organization_id == self.organization.id
        assert log.user == self.user
        assert log.detail is not None
        assert log.detail["name"] == "logged key"

        context = log.detail["context"]
        assert context["organization_name"] == self.organization.name
        assert context["project_name"] == self.team.name
        assert context["scopes"] == ["endpoint:read"]
        assert context["created_by_email"] == self.user.email
        assert context["ai_credential"] == response.json()["ai_credential"]
        assert context["previous_ai_credential"] is None

    def test_activity_log_on_update(self):
        from posthog.models.activity_logging.activity_log import ActivityLog

        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "label_before", "scopes": ["endpoint:read"]},
        )
        key_id = response.json()["id"]

        self.client.patch(
            f"/api/projects/{self.team.id}/project_secret_api_keys/{key_id}",
            {"label": "label_after"},
        )

        logs = ActivityLog.objects.filter(scope="ProjectSecretAPIKey", item_id=str(key_id), activity="updated")
        assert len(logs) == 1
        assert logs[0].detail is not None

        changes = logs[0].detail["changes"]
        label_change = next(c for c in changes if c["field"] == "label")
        assert label_change["before"] == "label_before"
        assert label_change["after"] == "label_after"

    def test_activity_log_on_roll(self):
        from posthog.models.activity_logging.activity_log import ActivityLog

        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "roll me", "scopes": ["endpoint:read"]},
        )
        key_id = response.json()["id"]
        credential_before_roll = response.json()["ai_credential"]
        reauth_for_key_issue(self.client)

        roll_response = self.client.post(f"/api/projects/{self.team.id}/project_secret_api_keys/{key_id}/roll")

        logs = ActivityLog.objects.filter(scope="ProjectSecretAPIKey", item_id=str(key_id), activity="updated")
        assert len(logs) == 1
        assert logs[0].detail is not None
        assert logs[0].detail["name"] == "roll me"
        changes = {c["field"]: c for c in logs[0].detail["changes"]}
        assert "secure_value" not in changes
        assert "mask_value" in changes
        assert "last_rolled_at" in changes

        assert changes["mask_value"]["before"] != changes["mask_value"]["after"]
        assert changes["mask_value"]["after"].startswith("phs_...")
        assert changes["last_rolled_at"]["before"] is None
        assert changes["last_rolled_at"]["after"] is not None

        context = logs[0].detail["context"]
        assert context["previous_ai_credential"] == credential_before_roll
        assert context["ai_credential"] == roll_response.json()["ai_credential"]
        assert context["ai_credential"] != credential_before_roll

    def test_activity_log_on_delete(self):
        from posthog.models.activity_logging.activity_log import ActivityLog

        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys",
            {"label": "delete me", "scopes": ["endpoint:read"]},
        )
        key_id = response.json()["id"]

        self.client.delete(f"/api/projects/{self.team.id}/project_secret_api_keys/{key_id}")

        logs = ActivityLog.objects.filter(scope="ProjectSecretAPIKey", item_id=str(key_id), activity="deleted")
        assert len(logs) == 1
        assert logs[0].detail is not None
        assert logs[0].detail["name"] == "delete me"
        assert logs[0].team_id == self.team.id
        assert logs[0].detail["context"]["ai_credential"] == response.json()["ai_credential"]


class TestProjectSecretAPIKeysViaPersonalAPIKey(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        self.client.logout()
        self.token = self.create_personal_api_key_with_scopes(["project:write", "project:read", "endpoint:read"])

    def _auth(self):
        return {"HTTP_AUTHORIZATION": f"Bearer {self.token}"}

    def _create_key(self) -> str:
        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys/",
            data={"label": "rollable", "scopes": ["endpoint:read"]},
            content_type="application/json",
            **self._auth(),
        )
        assert response.status_code == 201, response.content
        return response.json()["id"]

    def test_roll_works_via_pat_with_project_write(self):
        key_id = self._create_key()
        original = ProjectSecretAPIKey.objects.get(id=key_id)
        original_secure_value = original.secure_value

        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys/{key_id}/roll/",
            **self._auth(),
        )

        assert response.status_code == 200, response.content
        rolled = response.json()
        assert rolled["value"] is not None
        assert rolled["value"].startswith("phs_")

        original.refresh_from_db()
        assert original.secure_value != original_secure_value
        assert original.secure_value == hash_key_value(rolled["value"])

    def test_roll_rejected_for_pat_without_project_write(self):
        key_id = self._create_key()

        readonly_token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="pat-readonly",
            user=self.user,
            scopes=["project:read"],
            secure_value=hash_key_value(readonly_token),
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys/{key_id}/roll/",
            HTTP_AUTHORIZATION=f"Bearer {readonly_token}",
        )
        assert response.status_code == 403, response.content

    def test_destroy_works_via_pat(self):
        key_id = self._create_key()

        response = self.client.delete(
            f"/api/projects/{self.team.id}/project_secret_api_keys/{key_id}/",
            **self._auth(),
        )
        assert response.status_code == 204, response.content
        assert not ProjectSecretAPIKey.objects.filter(id=key_id).exists()

    def test_update_label_via_pat_with_project_write(self):
        key_id = self._create_key()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/project_secret_api_keys/{key_id}/",
            data={"label": "renamed"},
            content_type="application/json",
            **self._auth(),
        )
        assert response.status_code == 200, response.content
        assert ProjectSecretAPIKey.objects.get(id=key_id).label == "renamed"

    def test_update_via_pat_rejected_without_project_write(self):
        key_id = self._create_key()

        readonly_token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="pat-readonly-update",
            user=self.user,
            scopes=["project:read"],
            secure_value=hash_key_value(readonly_token),
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/project_secret_api_keys/{key_id}/",
            data={"label": "should-fail"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {readonly_token}",
        )
        assert response.status_code == 403, response.content
        assert ProjectSecretAPIKey.objects.get(id=key_id).label == "rollable"

    def test_full_update_via_pat_with_project_write(self):
        key_id = self._create_key()

        response = self.client.put(
            f"/api/projects/{self.team.id}/project_secret_api_keys/{key_id}/",
            data={"label": "via-put", "scopes": ["endpoint:read"]},
            content_type="application/json",
            **self._auth(),
        )
        assert response.status_code == 200, response.content
        assert ProjectSecretAPIKey.objects.get(id=key_id).label == "via-put"

    @parameterized.expand(
        [
            ("lacks_scope", ["project:write"], ["endpoint:read"], ["endpoint:read"]),
            (
                "lacks_one_of_several",
                ["project:write", "endpoint:read"],
                ["endpoint:read", "account:read"],
                ["account:read"],
            ),
            ("read_does_not_cover_write", ["project:write", "loop:read"], ["loop:write"], ["loop:write"]),
            (
                "lacks_several_listed_sorted",
                ["project:write"],
                ["loop:write", "account:read"],
                ["account:read", "loop:write"],
            ),
            ("holds_scope", ["project:write", "endpoint:read"], ["endpoint:read"], []),
            ("grants_ai_observability", ["project:write", "llm_analytics:write"], ["llm_analytics:read"], []),
            ("lacks_ai_observability", ["project:write"], ["llm_analytics:write"], ["llm_analytics:write"]),
            ("write_covers_read", ["project:write", "feature_flag:write"], ["feature_flag:read"], []),
            ("wildcard", ["*"], ["account:read", "loop:write"], []),
        ]
    )
    def test_create_requires_caller_to_hold_requested_scopes(
        self, _name: str, caller_scopes: list[str], requested_scopes: list[str], missing_scopes: list[str]
    ) -> None:
        token = self.create_personal_api_key_with_scopes(caller_scopes)

        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys/",
            data={"label": "minted", "scopes": requested_scopes},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        if missing_scopes:
            assert response.status_code == 403, response.content
            assert response.json()["detail"].endswith(f": {', '.join(missing_scopes)}."), response.content
        else:
            assert response.status_code == 201, response.content
        assert ProjectSecretAPIKey.objects.filter(team=self.team, label="minted").exists() == (not missing_scopes)

    @parameterized.expand(
        [
            (
                "adds_unheld_scope",
                ["endpoint:read"],
                ["project:write", "endpoint:read"],
                ["endpoint:read", "account:read"],
                403,
            ),
            (
                "adds_held_scope_and_keeps_unheld_scope",
                ["account:read"],
                ["project:write", "endpoint:read"],
                ["account:read", "endpoint:read"],
                200,
            ),
            (
                "keeps_and_removes_unheld_scopes",
                ["endpoint:read", "account:read"],
                ["project:write"],
                ["account:read"],
                200,
            ),
        ]
    )
    def test_update_requires_caller_to_hold_added_scopes(
        self, _name: str, key_scopes: list[str], caller_scopes: list[str], new_scopes: list[str], expected_status: int
    ) -> None:
        key = ProjectSecretAPIKey.objects.create(
            team=self.team,
            label="existing",
            secure_value=hash_key_value(generate_random_token_secret()),
            scopes=key_scopes,
            created_by=self.user,
        )
        token = self.create_personal_api_key_with_scopes(caller_scopes)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/project_secret_api_keys/{key.id}/",
            data={"scopes": new_scopes},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == expected_status, response.content
        key.refresh_from_db()
        assert key.scopes == (new_scopes if expected_status == 200 else key_scopes)

    def test_token_cannot_create_roll_or_widen_a_gateway_key(self) -> None:
        self.user.is_staff = True
        self.user.save()
        gateway_key = ProjectSecretAPIKey.objects.create(
            team=self.team, label="gateway", secure_value="sha256$gateway", scopes=["llm_gateway:read"]
        )
        other_key = ProjectSecretAPIKey.objects.create(
            team=self.team, label="other", secure_value="sha256$other", scopes=["endpoint:read"]
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.create_personal_api_key_with_scopes(['*'])}")

        created = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys/",
            data={"label": "minted", "scopes": ["llm_gateway:read"]},
            content_type="application/json",
        )
        rolled = self.client.post(f"/api/projects/{self.team.id}/project_secret_api_keys/{gateway_key.id}/roll/")
        widened = self.client.patch(
            f"/api/projects/{self.team.id}/project_secret_api_keys/{other_key.id}/",
            data={"scopes": ["endpoint:read", "llm_gateway:read"]},
            content_type="application/json",
        )

        for refused in (created, rolled, widened):
            assert refused.status_code == 403, refused.content
            assert refused.json()["detail"] == TOKEN_CANNOT_ISSUE_GATEWAY_KEYS
        assert list(
            ProjectSecretAPIKey.objects.filter(team=self.team).order_by("label").values_list("secure_value", "scopes")
        ) == [("sha256$gateway", ["llm_gateway:read"]), ("sha256$other", ["endpoint:read"])]

    def test_roll_rejected_when_caller_lacks_key_scopes(self) -> None:
        secure_value = hash_key_value(generate_random_token_secret())
        key = ProjectSecretAPIKey.objects.create(
            team=self.team,
            label="existing",
            secure_value=secure_value,
            scopes=["endpoint:read", "account:read"],
            created_by=self.user,
        )
        token = self.create_personal_api_key_with_scopes(["project:write", "endpoint:read"])

        response = self.client.post(
            f"/api/projects/{self.team.id}/project_secret_api_keys/{key.id}/roll/",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == 403, response.content
        key.refresh_from_db()
        assert key.secure_value == secure_value
