from datetime import timedelta

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone

from parameterized import parameterized
from rest_framework.response import Response
from rest_framework.test import APIClient

from posthog.constants import AvailableFeature
from posthog.models import Organization, OrganizationMembership, PersonalAPIKey, Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.file_system.file_system_shortcut import FileSystemShortcut
from posthog.models.oauth import OAuthAccessToken, OAuthApplication, OAuthGrant, OAuthRefreshToken
from posthog.models.organization_ip_restrictions import OrganizationIPRestrictions
from posthog.models.user import UserType
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.service_accounts.emails import generated_service_account_email

from products.access_control.backend.models.access_control import AccessControl
from products.access_control.backend.models.role import Role, RoleMembership
from products.annotations.backend.facade.testing import create_annotation

NEW_KEY: dict[str, object] = {"label": "Terraform", "scopes": ["insight:read"]}
# name -> (HTTP method, path below the service accounts list, body)
ACCOUNT_REQUESTS: dict[str, tuple[str, str, dict[str, object]]] = {
    "list": ("get", "", {}),
    "create": ("post", "", {"name": "Changed"}),
    "retrieve": ("get", "{account}/", {}),
    "rename": ("patch", "{account}/", {"name": "Changed"}),
    "list_keys": ("get", "{account}/api_keys/", {}),
    "create_key": ("post", "{account}/api_keys/", NEW_KEY),
}
KEY_REQUESTS: dict[str, tuple[str, str, dict[str, object]]] = {
    "create": ("post", "{account}/api_keys/", NEW_KEY),
    "edit": ("patch", "{account}/api_keys/{key}/", {"label": "Changed"}),
    "delete": ("delete", "{account}/api_keys/{key}/", {}),
    "roll": ("post", "{account}/api_keys/{key}/roll/", {}),
}


class TestServiceAccountAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization.memberships.filter(user=self.user).update(level=OrganizationMembership.Level.ADMIN)
        self.url = f"/api/organizations/{self.organization.id}/service_accounts/"
        self.account = User.objects.create_and_join(
            self.organization, "service@example.com", None, first_name="Deploy", type=UserType.SERVICE_ACCOUNT
        )
        self.flag = self.enterContext(
            patch("posthog.api.service_account.posthoganalytics.feature_enabled", return_value=True)
        )

    def send(
        self,
        spec: tuple[str, str, dict[str, object]],
        account: User | None = None,
        key: PersonalAPIKey | None = None,
        **extra,
    ):
        method, path, body = spec
        url = self.url + path.format(account=(account or self.account).uuid, key=key.id if key else "")
        return getattr(self.client, method)(url, body, format="json", **extra)

    def test_create_generates_identity_and_member_access(self) -> None:
        role = Role.objects.create(organization=self.organization, name="Default role")
        self.organization.default_role_id = role.id
        self.organization.save(update_fields=["default_role_id"])
        response = self.client.post(self.url, {"name": "Deploy bot"})
        assert response.status_code == 201, response.json()
        account = User.objects.get(uuid=response.json()["id"])
        assert account.type == UserType.SERVICE_ACCOUNT
        assert account.email == generated_service_account_email(account.uuid)
        assert account.first_name == "Deploy bot"
        assert not account.has_usable_password()
        assert not account.is_staff
        assert not account.allow_impersonation
        assert account.is_active
        assert not RoleMembership.objects.filter(user=account).exists()
        assert not FileSystemShortcut.objects.filter(user=account).exists()
        assert account.current_organization_id == self.organization.id
        assert list(account.organization_memberships.values_list("organization_id", "level")) == [
            (self.organization.id, OrganizationMembership.Level.MEMBER)
        ]
        created = ActivityLog.objects.get(
            scope="OrganizationMembership", activity="created", detail__context__user_id=str(account.id)
        )
        assert created.user == self.user
        assert created.detail is not None
        assert created.detail["context"]["user_type"] == "service_account"
        second = self.client.post(self.url, {"name": "Deploy bot"})
        assert second.status_code == 201
        assert second.json()["user"]["email"] != account.email

    @parameterized.expand([False, None])
    def test_creation_flag_fails_closed(self, enabled: bool | None) -> None:
        self.flag.return_value = enabled
        count = User.objects.count()
        response = self.client.post(self.url, {"name": "Deploy bot"})
        assert response.status_code == 403
        assert User.objects.count() == count
        key_count = PersonalAPIKey.objects.count()
        assert (
            self.client.post(
                f"{self.url}{self.account.uuid}/api_keys/",
                {
                    "label": "Terraform",
                    "scopes": ["insight:read"],
                },
                format="json",
            ).status_code
            == 403
        )
        assert PersonalAPIKey.objects.count() == key_count
        assert self.client.get(self.url).status_code == 200
        assert self.client.patch(f"{self.url}{self.account.uuid}/", {"name": "Renamed"}).status_code == 200

    @parameterized.expand([OrganizationMembership.Level.ADMIN, OrganizationMembership.Level.OWNER])
    def test_admins_and_owners_can_manage_accounts(self, level) -> None:
        self.organization.memberships.filter(user=self.user).update(level=level)
        assert self.client.get(self.url).status_code == 200
        assert self.client.get(f"{self.url}{self.account.uuid}/").status_code == 200
        assert self.client.patch(f"{self.url}{self.account.uuid}/", {"name": "Renamed"}).status_code == 200
        assert self.client.post(self.url, {"name": "New bot"}).status_code == 201

    @parameterized.expand(ACCOUNT_REQUESTS.items())
    def test_members_cannot_manage_accounts(self, _name: str, spec: tuple[str, str, dict[str, object]]) -> None:
        self.organization.memberships.filter(user=self.user).update(level=OrganizationMembership.Level.MEMBER)
        response = self.send(spec)
        assert response.status_code == 403
        self.account.refresh_from_db()
        assert self.account.first_name == "Deploy"

    def test_list_is_scoped_to_organization_and_account_type(self) -> None:
        other_org = Organization.objects.create(name="Other organization")
        User.objects.create_and_join(other_org, "other@example.com", None, type=UserType.SERVICE_ACCOUNT)
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert [account["id"] for account in response.json()["results"]] == [str(self.account.uuid)]

    @parameterized.expand(
        [
            (target, name)
            for target in ("human", "other_org")
            for name in ("retrieve", "rename", "list_keys", "create_key")
        ]
    )
    def test_rejects_targets_outside_service_accounts_in_this_organization(self, target: str, name: str) -> None:
        if target == "human":
            user = self.user
        else:
            other_org = Organization.objects.create(name="Other organization")
            user = User.objects.create_and_join(other_org, "other@example.com", None, type=UserType.SERVICE_ACCOUNT)
        response = self.send(ACCOUNT_REQUESTS[name], account=user)
        assert response.status_code == 404
        user.refresh_from_db()
        assert user.first_name != "Changed"

    def test_rejects_identity_and_permission_fields(self) -> None:
        forbidden_fields = {
            "email": "changed@example.com",
            "type": "human",
            "level": OrganizationMembership.Level.OWNER,
            "is_active": False,
            "is_staff": True,
            "password": "not-a-real-password",
            "organization_id": "00000000-0000-0000-0000-000000000000",
        }
        payload = {"name": "Changed", **forbidden_fields}
        user_count = User.objects.count()
        for method, url in [("post", self.url), ("patch", f"{self.url}{self.account.uuid}/")]:
            response = getattr(self.client, method)(url, payload)
            assert response.status_code == 400
            assert response.json()["detail"] == "This field cannot be set."
        assert User.objects.count() == user_count
        self.account.refresh_from_db()
        assert self.account.first_name == "Deploy"

    def test_rename_preserves_identity_and_membership(self) -> None:
        original_email = self.account.email
        original_membership = self.account.organization_memberships.get()
        response = self.client.patch(f"{self.url}{self.account.uuid}/", {"name": "Renamed"})
        assert response.status_code == 200, response.json()
        self.account.refresh_from_db()
        assert self.account.first_name == "Renamed"
        assert self.account.email == original_email
        assert self.account.organization_memberships.get().id == original_membership.id
        assert response.json()["id"] == str(self.account.uuid)

    @parameterized.expand(["", " " * 3, "x" * 151])
    def test_rejects_invalid_names(self, name) -> None:
        assert self.client.post(self.url, {"name": name}).status_code == 400
        assert self.client.patch(f"{self.url}{self.account.uuid}/", {"name": name}).status_code == 400

    @parameterized.expand(
        [
            ("get", "organization_member:read", 200),
            ("patch", "organization_member:read", 403),
            ("patch", "organization_member:write", 200),
            ("post", "organization_member:write", 201),
            ("get", "insight:read", 403),
            ("api_keys", "organization_member:read", 200),
            ("api_keys", "insight:read", 403),
            ("create_api_key", "organization_member:write", 403),
            ("create_api_key", "*", 403),
        ]
    )
    def test_personal_api_key_scopes(self, method: str, scope: str, expected_status: int) -> None:
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user, label="Management", secure_value=hash_key_value(token), scopes=[scope]
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        url = f"{self.url}{self.account.uuid}/" if method == "patch" else self.url
        if method in ("api_keys", "create_api_key"):
            url = f"{self.url}{self.account.uuid}/api_keys/"
        response = getattr(
            self.client, "get" if method == "api_keys" else "post" if method == "create_api_key" else method
        )(url, {"label": "Test", "scopes": ["insight:read"]} if method == "create_api_key" else {"name": "Renamed"})
        assert response.status_code == expected_status, response.json()

    def test_token_cannot_manage_an_organization_outside_its_scope(self) -> None:
        other_org = Organization.objects.create(name="Other organization")
        self.user.join(organization=other_org, level=OrganizationMembership.Level.OWNER)
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="Other organization",
            secure_value=hash_key_value(token),
            scopes=["organization_member:read", "organization_member:write"],
            scoped_organizations=[str(other_org.id)],
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        assert self.client.get(self.url).status_code == 403
        assert self.client.get(f"{self.url}{self.account.uuid}/api_keys/").status_code == 403
        assert self.client.post(self.url, {"name": "Forbidden"}).status_code == 403

    @parameterized.expand([False, True])
    def test_api_keys_returns_only_selected_account_metadata(self, unrestricted_projects: bool) -> None:
        self.flag.return_value = False
        other = User.objects.create_and_join(
            self.organization, "another-bot@example.com", None, type=UserType.SERVICE_ACCOUNT
        )
        token = generate_random_token_personal()
        key = PersonalAPIKey.objects.create(
            user=self.account,
            label="Report reader",
            secure_value=hash_key_value(token),
            mask_value="phx_...demo",
            scopes=["insight:read"],
            scoped_teams=None if unrestricted_projects else [self.team.id],
            scoped_organizations=[str(self.organization.id)],
        )
        for user in (self.user, other):
            PersonalAPIKey.objects.create(
                user=user,
                scoped_organizations=[str(self.organization.id)],
                label="Other key",
                secure_value=hash_key_value(generate_random_token_personal()),
            )
        response = self.client.get(f"{self.url}{self.account.uuid}/api_keys/")
        assert response.status_code == 200
        keys = response.json()
        assert [item["id"] for item in keys] == [str(key.id)]
        assert keys[0]["label"] == "Report reader"
        assert keys[0]["scoped_teams"] == (None if unrestricted_projects else [self.team.id])
        assert keys[0]["scoped_organizations"] == [str(self.organization.id)]
        assert keys[0]["scopes"] == ["insight:read"]
        assert set(keys[0]) == {
            "id",
            "label",
            "mask_value",
            "description",
            "last_rolled_at",
            "scopes",
            "scoped_teams",
            "scoped_organizations",
            "created_at",
            "last_used_at",
            "expires_at",
        }
        assert token not in response.content.decode()
        assert key.secure_value not in response.content.decode()

    @parameterized.expand(
        [
            (action, scope)
            for action in ("list", "edit", "delete", "roll")
            for scope in ("other_org", "multiple_orgs", "unrestricted", "empty", "projects_only")
        ]
    )
    def test_api_keys_exclude_keys_not_confined_to_url_organization(self, action: str, scope: str) -> None:
        other_org = Organization.objects.create(name="Other")
        self.account.join(organization=other_org)
        organization_ids = {
            "other_org": [str(other_org.id)],
            "multiple_orgs": [str(self.organization.id), str(other_org.id)],
            "unrestricted": None,
            "empty": [],
            "projects_only": None,
        }[scope]
        key = PersonalAPIKey.objects.create(
            user=self.account,
            label="Original",
            scopes=["insight:read"],
            scoped_organizations=organization_ids,
            scoped_teams=[self.team.id] if scope == "projects_only" else None,
            secure_value=hash_key_value(generate_random_token_personal()),
        )
        secret_hash = key.secure_value
        if action == "list":
            response = self.send(ACCOUNT_REQUESTS["list_keys"])
            assert response.status_code == 200
            assert response.json() == []
        else:
            response = self.send(KEY_REQUESTS[action], key=key)
            assert response.status_code == 404, response.content
        key.refresh_from_db()
        assert key.label == "Original"
        assert key.scoped_organizations == organization_ids
        assert key.secure_value == secret_hash
        assert key.last_rolled_at is None

    @parameterized.expand([False, True])
    def test_create_api_key_belongs_to_account_and_reveals_secret_once(self, restricted: bool) -> None:
        url = f"{self.url}{self.account.uuid}/api_keys/"
        expires_at = (timezone.now() + timedelta(days=30)).isoformat()
        response = self.client.post(
            url,
            {
                "label": "Terraform",
                "scopes": ["feature_flag:read"],
                "scoped_teams": [self.team.id] if restricted else [],
                "expires_at": expires_at,
            },
            format="json",
        )
        assert response.status_code == 201, response.json()
        data = response.json()
        key = PersonalAPIKey.objects.get(id=data["id"])
        assert key.user_id == self.account.id
        assert key.secure_value == hash_key_value(data["value"])
        assert key.scoped_organizations == [str(self.organization.id)]
        assert key.scoped_teams == ([self.team.id] if restricted else [])
        assert key.expires_at is not None
        created = ActivityLog.objects.get(scope="PersonalAPIKey", activity="created", item_id=str(key.id))
        assert created.user == self.user
        assert created.detail is not None
        assert created.detail["context"]["user_type"] == "service_account"
        assert created.detail["context"]["user_name"] == "Deploy"
        listed = self.client.get(url).json()
        assert listed == [{k: v for k, v in data.items() if k != "value"}]
        assert data["value"] not in str(listed)
        assert key.secure_value not in str(data)
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {data['value']}")
        identity = self.client.get("/api/personal_api_keys/@current/")
        assert identity.status_code == 200, identity.json()
        assert identity.json()["user_id"] == self.account.id
        assert self.client.get(f"/api/projects/{self.team.id}/feature_flags/").status_code == 200
        assert self.client.post(f"/api/projects/{self.team.id}/feature_flags/", {"key": "denied"}).status_code == 403

    @parameterized.expand(
        [
            ("empty_scopes", {"scopes": []}),
            ("invalid_scope", {"scopes": ["made_up:write"]}),
            ("owner_override", {"user_id": 123}),
            ("organization_override", {"scoped_organizations": []}),
            ("expired", {"expires_at": "2000-01-01T00:00:00Z"}),
        ]
    )
    def test_create_api_key_rejects_invalid_grants(self, _name: str, invalid: dict[str, object]) -> None:
        count = PersonalAPIKey.objects.count()
        response = self.client.post(
            f"{self.url}{self.account.uuid}/api_keys/",
            {
                "label": "Terraform",
                "scopes": ["insight:read"],
                **invalid,
            },
            format="json",
        )
        assert response.status_code == 400, response.json()
        assert PersonalAPIKey.objects.count() == count

    @parameterized.expand(["other_organization", "private_project", "missing_project"])
    def test_create_api_key_rejects_projects_the_account_cannot_access(self, target: str) -> None:
        if target == "other_organization":
            other, _, team = Organization.objects.bootstrap(self.user, name="Other organization")
            self.account.join(organization=other)
            team_id = team.id
        elif target == "private_project":
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save(update_fields=["available_product_features"])
            team = Team.objects.create(organization=self.organization, name="Private")
            AccessControl.objects.create(team=team, resource="project", resource_id=str(team.id), access_level="none")
            team_id = team.id
        else:
            team_id = 2147483647
        count = PersonalAPIKey.objects.count()
        response = self.client.post(
            f"{self.url}{self.account.uuid}/api_keys/",
            {
                "label": "Terraform",
                "scopes": ["insight:read"],
                "scoped_teams": [team_id],
            },
            format="json",
        )
        assert response.status_code == 400, response.json()
        assert PersonalAPIKey.objects.count() == count

    @parameterized.expand(["inactive", "limit"])
    def test_create_api_key_rejects_inactive_or_full_account(self, condition: str) -> None:
        if condition == "inactive":
            self.account.is_active = False
            self.account.save(update_fields=["is_active"])
        else:
            for i in range(10):
                PersonalAPIKey.objects.create(user=self.account, label=f"Key {i}")
        count = PersonalAPIKey.objects.count()
        response = self.client.post(
            f"{self.url}{self.account.uuid}/api_keys/",
            {
                "label": "Terraform",
                "scopes": ["insight:read"],
            },
            format="json",
        )
        assert response.status_code == 400, response.json()
        assert PersonalAPIKey.objects.count() == count

    @parameterized.expand(
        [(policy, action) for policy in ("ip", "two_factor", "impersonation") for action in KEY_REQUESTS]
    )
    @override_settings(IS_BEHIND_PROXY=False, TRUST_ALL_PROXIES=False)
    def test_api_key_writes_enforce_admin_session_policies(self, policy: str, action: str) -> None:
        other, _, team = Organization.objects.bootstrap(self.user, name="Current organization")
        self.user.current_organization = other
        self.user.current_team = team
        self.user.save(update_fields=["current_organization", "current_team"])
        if policy == "ip":
            OrganizationIPRestrictions.objects.create(
                organization=self.organization, enabled=True, ip_restrictions=["203.0.113.0/24"]
            )
        elif policy == "two_factor":
            self.organization.enforce_2fa = True
            self.organization.save(update_fields=["enforce_2fa"])
        else:
            session = self.client.session
            session["loginas_from_user"] = str(self.user.id)
            session.save()
        key = PersonalAPIKey.objects.create(
            user=self.account,
            scoped_organizations=[str(self.organization.id)],
            label="Original",
            scopes=["insight:read"],
        )
        count = PersonalAPIKey.objects.count()
        response = self.send(KEY_REQUESTS[action], key=key, REMOTE_ADDR="198.51.100.7")
        assert response.status_code == 403, response.json()
        assert PersonalAPIKey.objects.count() == count

    def test_edit_roll_and_delete_api_key(self) -> None:
        url = f"{self.url}{self.account.uuid}/api_keys/"
        created = self.client.post(
            url,
            {"label": "Terraform", "scopes": ["insight:read"], "description": "Production deployment"},
            format="json",
        ).json()
        key_url = f"{url}{created['id']}/"
        edited = self.client.patch(
            key_url,
            {"label": "Production", "description": "", "scopes": ["feature_flag:read"], "scoped_teams": [self.team.id]},
            format="json",
        )
        assert edited.status_code == 200, edited.json()
        assert edited.json()["label"] == "Production"
        assert edited.json()["description"] is None
        assert edited.json()["scopes"] == ["feature_flag:read"]
        assert edited.json()["scoped_teams"] == [self.team.id]
        assert "value" not in edited.json()
        key = PersonalAPIKey.objects.get(pk=created["id"])
        assert key.secure_value == hash_key_value(created["value"])
        expiry = timezone.now() + timedelta(days=30)
        rolled = self.client.post(key_url + "roll/", {"expires_at": expiry.isoformat()}, format="json")
        assert rolled.status_code == 200, rolled.json()
        key.refresh_from_db()
        assert key.secure_value == hash_key_value(rolled.json()["value"])
        assert key.secure_value != hash_key_value(created["value"])
        assert key.last_rolled_at is not None
        assert key.expires_at == expiry
        assert key.user_id == self.account.id
        assert key.scoped_organizations == [str(self.organization.id)]
        assert self.client.get(url).json() == [{k: v for k, v in rolled.json().items() if k != "value"}]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {created['value']}")
        assert self.client.get("/api/personal_api_keys/@current/").status_code == 401
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {rolled.json()['value']}")
        assert self.client.get(f"/api/projects/{self.team.id}/feature_flags/").status_code == 200
        self.client.credentials()
        assert self.client.delete(key_url).status_code == 204
        assert not PersonalAPIKey.objects.filter(pk=created["id"]).exists()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {rolled.json()['value']}")
        assert self.client.get("/api/personal_api_keys/@current/").status_code == 401

    @parameterized.expand(
        [
            (method, actor)
            for method in ("edit", "delete", "roll")
            for actor in ("member", "token", "impersonation", "other_account", "other_org", "human")
        ]
    )
    def test_key_writes_are_scoped_to_admin_session_and_selected_account(self, method: str, actor: str) -> None:
        key = PersonalAPIKey.objects.create(
            user=self.account,
            scoped_organizations=[str(self.organization.id)],
            label="Original",
            scopes=["insight:read"],
            secure_value=hash_key_value(generate_random_token_personal()),
        )
        target = self.account
        expected = 403
        if actor == "member":
            self.organization.memberships.filter(user=self.user).update(level=OrganizationMembership.Level.MEMBER)
        elif actor == "token":
            token = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                user=self.user, label="Admin", scopes=["*"], secure_value=hash_key_value(token)
            )
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        elif actor == "impersonation":
            session = self.client.session
            session["loginas_from_user"] = str(self.user.id)
            session.save()
        elif actor == "human":
            target = self.user
            expected = 404
        else:
            organization = self.organization if actor == "other_account" else Organization.objects.create(name="Other")
            target = User.objects.create_and_join(
                organization, "other-service@example.com", None, type=UserType.SERVICE_ACCOUNT
            )
            expected = 404
        response = self.send(KEY_REQUESTS[method], account=target, key=key)
        assert response.status_code == expected, response.content
        key.refresh_from_db()
        assert key.label == "Original"
        assert key.last_rolled_at is None

    @parameterized.expand([("edit", 200), ("delete", 204), ("roll", 400)])
    def test_disabled_accounts_allow_key_cleanup_but_not_rotation(self, method: str, expected: int) -> None:
        self.account.is_active = False
        self.account.save(update_fields=["is_active"])
        key = PersonalAPIKey.objects.create(
            user=self.account,
            scoped_organizations=[str(self.organization.id)],
            label="Original",
            scopes=["insight:read"],
        )
        response = self.send(KEY_REQUESTS[method], key=key)
        assert response.status_code == expected, response.content

    def test_key_edits_keep_a_passed_expiry_and_drop_retired_scopes(self) -> None:
        expired = timezone.now() - timedelta(days=1)
        key = PersonalAPIKey.objects.create(
            user=self.account,
            scoped_organizations=[str(self.organization.id)],
            label="Original",
            scopes=["insight:read", "invented:write"],
            expires_at=expired,
        )
        response = self.client.patch(
            f"{self.url}{self.account.uuid}/api_keys/{key.id}/",
            {"label": "Renamed", "scopes": key.scopes, "expires_at": expired.isoformat()},
            format="json",
        )
        assert response.status_code == 200, response.content
        key.refresh_from_db()
        assert key.label == "Renamed"
        assert key.scopes == ["insight:read"]
        assert key.expires_at == expired

    @parameterized.expand(
        [
            ("empty_scopes", {"scopes": []}),
            ("invalid_scopes", {"scopes": ["invented:write"]}),
            ("owner", {"user_id": 0}),
            ("organization", {"scoped_organizations": []}),
            ("expired", {"expires_at": "2000-01-01T00:00:00Z"}),
            ("description", {"description": "a" * 1001}),
        ]
    )
    def test_key_edits_reject_invalid_fields(self, _name: str, data: dict[str, object]) -> None:
        key = PersonalAPIKey.objects.create(
            user=self.account,
            scoped_organizations=[str(self.organization.id)],
            label="Original",
            scopes=["insight:read"],
        )
        response = self.client.patch(f"{self.url}{self.account.uuid}/api_keys/{key.id}/", data, format="json")
        assert response.status_code == 400, response.content
        key.refresh_from_db()
        assert key.scopes == ["insight:read"]
        assert key.expires_at is None
        assert key.user_id == self.account.id

    @parameterized.expand(["other_org", "private", "missing"])
    def test_key_edits_reject_inaccessible_projects(self, target: str) -> None:
        key = PersonalAPIKey.objects.create(
            user=self.account,
            scoped_organizations=[str(self.organization.id)],
            label="Original",
            scopes=["insight:read"],
        )
        if target == "other_org":
            _, _, team = Organization.objects.bootstrap(self.user, name="Other")
            team_id = team.id
        elif target == "private":
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save(update_fields=["available_product_features"])
            team = Team.objects.create(organization=self.organization, name="Private")
            AccessControl.objects.create(team=team, resource="project", resource_id=str(team.id), access_level="none")
            team_id = team.id
        else:
            team_id = 999999
        response = self.client.patch(
            f"{self.url}{self.account.uuid}/api_keys/{key.id}/", {"scoped_teams": [team_id]}, format="json"
        )
        assert response.status_code == 400, response.content
        key.refresh_from_db()
        assert not key.scoped_teams

    def test_roll_preserves_expiry_by_default_and_can_remove_it(self) -> None:
        expiry = timezone.now() + timedelta(days=7)
        key = PersonalAPIKey.objects.create(
            user=self.account,
            scoped_organizations=[str(self.organization.id)],
            label="Original",
            scopes=["insight:read"],
            expires_at=expiry,
        )
        url = f"{self.url}{self.account.uuid}/api_keys/{key.id}/roll/"
        assert self.client.post(url, {}, format="json").status_code == 200
        key.refresh_from_db()
        assert key.expires_at == expiry
        assert self.client.post(url, {"expires_at": None}, format="json").status_code == 200
        key.refresh_from_db()
        assert key.expires_at is None

    @parameterized.expand([True, False])
    def test_delete_and_restore_preserve_history_but_not_credentials(self, initially_active: bool) -> None:
        self.account.is_active = initially_active
        self.account.save(update_fields=["is_active"])
        membership = self.account.organization_memberships.get()
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.account, label="Deploy", secure_value=hash_key_value(token), scopes=["user:read"]
        )
        annotation = create_annotation(
            team_id=self.team.pk,
            organization_id=self.organization.pk,
            content="Deployment",
            created_by_id=self.account.pk,
        )
        url = f"{self.url}{self.account.uuid}/"
        assert self.client.delete(url).status_code == 204
        self.account.refresh_from_db()
        assert not self.account.is_active
        assert self.account.organization_memberships.get().pk == membership.pk
        assert not PersonalAPIKey.objects.filter(user=self.account).exists()
        deleted_at = self.client.get(url).json()["deleted_at"]
        assert deleted_at
        assert self.client.delete(url).status_code == 204
        assert self.client.get(url).json()["deleted_at"] == deleted_at
        deletions = ActivityLog.objects.filter(
            scope="OrganizationMembership", activity="deleted", item_id=str(membership.id)
        )
        assert [(log.user, log.detail["context"]["user_type"]) for log in deletions] == [(self.user, "service_account")]
        assert self.client.get(self.url).json()["results"] == []
        assert [item["id"] for item in self.client.get(self.url, {"include_deleted": True}).json()["results"]] == [
            str(self.account.uuid)
        ]
        assert self.client.patch(url, {"name": "Changed"}).status_code == 404
        assert self.send(ACCOUNT_REQUESTS["list_keys"]).status_code == 404
        history_url = f"/api/projects/{self.team.pk}/annotations/{annotation}/"
        assert self.client.get(history_url).json()["created_by"]["uuid"] == str(self.account.uuid)

        self.flag.return_value = False
        response = self.client.post(f"{url}restore/", {})
        assert response.status_code == 200, response.json()
        assert response.json()["deleted_at"] is None
        assert response.json()["is_active"] is True
        assert ActivityLog.objects.filter(
            scope="OrganizationMembership", activity="restored", item_id=str(membership.id), user=self.user
        ).exists()
        assert response.json()["user"]["email"] == self.account.email
        assert self.account.organization_memberships.get().pk == membership.pk
        assert self.client.get(history_url).json()["created_by"]["uuid"] == str(self.account.uuid)
        account_client = APIClient()
        account_client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        assert account_client.get("/api/users/@me/").status_code == 401
        new_token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.account, label="Replacement", secure_value=hash_key_value(new_token), scopes=["user:read"]
        )
        account_client.credentials(HTTP_AUTHORIZATION=f"Bearer {new_token}")
        assert account_client.get("/api/users/@me/").status_code == 200

    def test_restore_does_not_enable_an_account_that_was_only_disabled(self) -> None:
        self.account.is_active = False
        self.account.save(update_fields=["is_active"])
        response = self.client.post(f"{self.url}{self.account.uuid}/restore/", {})
        assert response.status_code == 200
        assert response.json()["is_active"] is False

    def test_delete_revokes_oauth_tokens_and_unredeemed_grants(self) -> None:
        application = OAuthApplication.objects.create(
            name="Example integration",
            client_type="public",
            authorization_grant_type="authorization-code",
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
        )
        access = OAuthAccessToken.objects.create(
            user=self.account,
            application=application,
            token="test-deleted-access",
            expires=timezone.now() + timedelta(hours=1),
            scope="user:read",
        )
        refresh = OAuthRefreshToken.objects.create(
            user=self.account, application=application, token="test-deleted-refresh", access_token=access
        )
        OAuthGrant.objects.create(
            user=self.account,
            application=application,
            code="test-unredeemed-code",
            code_challenge="test-challenge",
            code_challenge_method="S256",
            expires=timezone.now() + timedelta(minutes=5),
            redirect_uri="https://example.com/callback",
            scope="user:read",
        )
        url = f"{self.url}{self.account.uuid}/"
        assert self.client.delete(url).status_code == 204
        assert not OAuthAccessToken.objects.filter(user=self.account).exists()
        assert not OAuthRefreshToken.objects.filter(user=self.account).exists()
        assert not OAuthGrant.objects.filter(user=self.account).exists()
        assert self.client.post(f"{url}restore/", {}).status_code == 200
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access.token}")
        assert client.get("/api/users/@me/").status_code == 401
        response = APIClient().post(
            "/oauth/token/",
            {"grant_type": "refresh_token", "refresh_token": refresh.token, "client_id": application.client_id},
        )
        assert response.status_code == 400, response.content
        assert response.json()["error"] == "invalid_grant"

    @parameterized.expand(["delete", "restore"])
    def test_deletion_actions_reject_members_and_out_of_scope_targets(self, action: str) -> None:
        other_org = Organization.objects.create(name="Other organization")
        other = User.objects.create_and_join(other_org, "other@example.com", None, type=UserType.SERVICE_ACCOUNT)

        def perform(target: User) -> Response:
            url = f"{self.url}{target.uuid}/"
            return self.client.delete(url) if action == "delete" else self.client.post(f"{url}restore/", {})

        for target in [self.user, other]:
            assert perform(target).status_code == 404
        self.organization.memberships.filter(user=self.user).update(level=OrganizationMembership.Level.MEMBER)
        assert perform(self.account).status_code == 403

    @parameterized.expand(["delete", "restore"])
    def test_deletion_actions_require_write_scope(self, action: str) -> None:
        token = generate_random_token_personal()
        key = PersonalAPIKey.objects.create(
            user=self.user, label="Management", secure_value=hash_key_value(token), scopes=["organization_member:read"]
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        url = f"{self.url}{self.account.uuid}/"

        def perform() -> Response:
            return self.client.delete(url) if action == "delete" else self.client.post(f"{url}restore/", {})

        assert perform().status_code == 403
        key.scopes = ["organization_member:write"]
        key.save(update_fields=["scopes"])
        assert perform().status_code == (204 if action == "delete" else 200)

    def test_credential_revocation_failure_rolls_back_deletion(self) -> None:
        PersonalAPIKey.objects.create(
            user=self.account, label="Deploy", secure_value=hash_key_value(generate_random_token_personal())
        )
        with patch(
            "posthog.models.personal_api_key.PersonalAPIKey.delete", side_effect=RuntimeError("revocation failed")
        ):
            assert self.client.delete(f"{self.url}{self.account.uuid}/").status_code == 500
        self.account.refresh_from_db()
        assert self.account.is_active
        assert self.client.get(f"{self.url}{self.account.uuid}/").json()["deleted_at"] is None
        assert PersonalAPIKey.objects.filter(user=self.account).exists()
