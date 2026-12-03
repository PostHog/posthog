from datetime import UTC, datetime, timedelta

from parameterized import parameterized
from rest_framework import status

from posthog.models.organization import Organization, OrganizationMembership
from posthog.service_accounts.operations import create_service_account

from products.access_control.backend.facade import api as access_control_api
from products.access_control.backend.facade.contracts import RoleSyncMode
from products.access_control.backend.models.role import Role
from products.access_control.backend.models.role_external_reference import RoleExternalReference

from ee.api.test.base import APILicensedTest


class TestRoleExternalReferenceAPI(APILicensedTest):
    CLASS_DATA_LEVEL_SETUP = False

    def setUp(self) -> None:
        super().setUp()
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        self.role = Role.objects.create(name="Frontend", organization=self.organization)

    def _base_url(self, org_id: str | None = None) -> str:
        selected_org_id = org_id or str(self.organization.id)
        return f"/api/organizations/{selected_org_id}/role_external_references"

    def _create_reference(self, **overrides: str):
        payload = {
            "provider": "github",
            "provider_organization_id": "posthog",
            "provider_role_id": "12345",
            "provider_role_slug": "frontend-team",
            "provider_role_name": "Frontend Team",
            "role": str(self.role.id),
            **overrides,
        }
        return self.client.post(f"{self._base_url()}/", payload)

    def test_create_list_delete(self) -> None:
        create_response = self._create_reference()
        self.assertEqual(create_response.status_code, status.HTTP_201_CREATED)

        list_response = self.client.get(f"{self._base_url()}/")
        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(list_response.json()["results"]), 1)

        reference_id = create_response.json()["id"]
        other_role = Role.objects.create(name="Backend", organization=self.organization)
        patch_response = self.client.patch(
            f"{self._base_url()}/{reference_id}/",
            {"role": str(other_role.id)},
        )
        self.assertEqual(patch_response.status_code, status.HTTP_200_OK)
        self.assertEqual(patch_response.json()["role"], str(other_role.id))

        delete_response = self.client.delete(f"{self._base_url()}/{reference_id}/")
        self.assertEqual(delete_response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(RoleExternalReference.objects.filter(id=reference_id).exists())

    @parameterized.expand(
        [
            ("provider_role_slug=frontend-team", "provider_role_slug", "frontend-team"),
            ("provider_role_id=12345", "provider_role_id", "12345"),
        ]
    )
    def test_lookup(self, query_string: str, expected_key: str, expected_value: str) -> None:
        self._create_reference()
        response = self.client.get(
            f"{self._base_url()}/lookup/?provider=github&provider_organization_id=posthog&{query_string}"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNotNone(response.json()["reference"])
        self.assertEqual(response.json()["reference"][expected_key], expected_value)

    def test_only_admins_can_read_role_matching_evidence(self) -> None:
        ref_id = self._create_reference().json()["id"]
        RoleExternalReference.objects.filter(organization=self.organization, id=ref_id).update(
            match_reason="Repository ownership matches."
        )
        url = f"{self._base_url()}/"
        assert self.client.get(url).json()["results"][0]["match_reason"] == "Repository ownership matches."

        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        assert self.client.get(url).json()["results"][0]["match_reason"] is None

    def test_lookup_requires_identifier(self) -> None:
        response = self.client.get(f"{self._base_url()}/lookup/?provider=github&provider_organization_id=posthog")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @parameterized.expand([(RoleSyncMode.PROPOSED, False), (RoleSyncMode.MANUAL, True)])
    def test_lookup_ignores_proposed_and_orphaned_references(self, sync_mode: RoleSyncMode, orphaned: bool) -> None:
        reference_id = self._create_reference().json()["id"]
        RoleExternalReference.objects.filter(organization=self.organization, id=reference_id).update(
            sync_mode=sync_mode, orphaned_at=datetime(2025, 1, 1, tzinfo=UTC) if orphaned else None
        )
        response = self.client.get(
            f"{self._base_url()}/lookup/",
            {"provider": "github", "provider_organization_id": "posthog", "provider_role_slug": "frontend-team"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.json()["reference"])

    @parameterized.expand(
        [
            ({"provider_role_id": "67890"},),
            ({"provider_role_slug": "Frontend-Team", "provider_organization_id": "PostHog"},),
        ]
    )
    def test_unique_constraint_on_role_slug(self, overrides: dict[str, str]) -> None:
        self._create_reference()
        response = self._create_reference(**overrides)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_unique_constraint_on_role_id(self) -> None:
        self._create_reference()
        response = self._create_reference(provider_role_slug="other-team")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class TestRoleExternalReferencePermissions(APILicensedTest):
    CLASS_DATA_LEVEL_SETUP = False

    def setUp(self) -> None:
        super().setUp()
        self.role = Role.objects.create(name="Frontend", organization=self.organization)

    def _base_url(self) -> str:
        return f"/api/organizations/{self.organization.id}/role_external_references"

    def test_member_can_list(self) -> None:
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

        response = self.client.get(f"{self._base_url()}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_member_cannot_create(self) -> None:
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

        response = self.client.post(
            f"{self._base_url()}/",
            {
                "provider": "github",
                "provider_organization_id": "posthog",
                "provider_role_id": "12345",
                "provider_role_slug": "frontend-team",
                "provider_role_name": "Frontend Team",
                "role": str(self.role.id),
            },
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_member_cannot_update(self) -> None:
        ref = RoleExternalReference.objects.create(
            organization=self.organization,
            role=self.role,
            provider="github",
            provider_organization_id="posthog",
            provider_role_id="frontend-team",
            provider_role_slug="frontend-team",
            provider_role_name="@posthog/frontend-team",
            created_by=self.user,
        )
        other_role = Role.objects.create(name="Backend", organization=self.organization)
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

        response = self.client.patch(f"{self._base_url()}/{ref.id}/", {"role": str(other_role.id)})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class TestRoleExternalReferenceCrossOrgIsolation(APILicensedTest):
    CLASS_DATA_LEVEL_SETUP = False

    def setUp(self) -> None:
        super().setUp()
        self.org_a = self.organization
        self.role_a = Role.objects.create(name="Role A", organization=self.org_a)

        self.org_b = Organization.objects.create(name="Org B")
        self.org_b.update_available_product_features()
        self.org_b.save()
        self.role_b = Role.objects.create(name="Role B", organization=self.org_b)

        self.ref_a = RoleExternalReference.objects.create(
            organization=self.org_a,
            role=self.role_a,
            provider="github",
            provider_organization_id="posthog",
            provider_role_id="111",
            provider_role_slug="team-a",
            provider_role_name="Team A",
            created_by=self.user,
        )
        self.ref_b = RoleExternalReference.objects.create(
            organization=self.org_b,
            role=self.role_b,
            provider="github",
            provider_organization_id="posthog",
            provider_role_id="222",
            provider_role_slug="team-b",
            provider_role_name="Team B",
            created_by=self.user,
        )

        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

    def test_list_only_returns_current_org_references(self) -> None:
        response = self.client.get(f"/api/organizations/{self.org_a.id}/role_external_references/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), 1)
        self.assertEqual(response.json()["results"][0]["id"], str(self.ref_a.id))

    def test_cannot_delete_reference_from_other_org(self) -> None:
        response = self.client.delete(f"/api/organizations/{self.org_a.id}/role_external_references/{self.ref_b.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_roster_refresh_preserves_mapping_revision_and_fences_old_rosters(self) -> None:
        reference = access_control_api.get_external_role_reference(
            organization_id=self.org_a.id, reference_id=self.ref_a.pk
        )
        read_at = reference.updated_at + timedelta(seconds=1)
        assert access_control_api.refresh_external_role_reference(
            organization_id=self.org_a.id,
            reference=reference,
            provider_role_id=reference.provider_role_id,
            provider_role_slug=reference.provider_role_slug,
            provider_role_name=reference.provider_role_name,
            desired_user_ids=[],
            synced_at=read_at,
        )
        self.ref_a.refresh_from_db()
        assert self.ref_a.updated_at == reference.updated_at
        assert self.ref_a.last_synced_at == read_at
        with self.assertRaises(access_control_api.ExternalRoleSyncConflictError):
            access_control_api.set_external_role_sync(
                organization_id=self.org_a.id,
                reference=reference,
                sync_mode=RoleSyncMode.AUTO,
                desired_user_ids=[self.user.pk],
                synced_at=read_at,
            )

    @parameterized.expand([(RoleSyncMode.AUTO,), (RoleSyncMode.MANUAL,), (RoleSyncMode.PROPOSED,)])
    def test_deleting_a_reference_revokes_only_its_managed_human_grants(self, mode: RoleSyncMode) -> None:
        self.ref_a.sync_mode = mode
        self.ref_a.save(update_fields=["sync_mode"])
        self.role_a.members.add(self.user, through_defaults={"organization_member": self.organization_membership})
        service = create_service_account(self.org_a, name="Maintenance")
        self.role_a.members.add(service.user, through_defaults={"organization_member": service})
        response = self.client.delete(f"/api/organizations/{self.org_a.id}/role_external_references/{self.ref_a.pk}/")
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert self.role_a.members.filter(pk=self.user.pk).exists() == (mode != RoleSyncMode.AUTO)
        assert self.role_a.members.filter(pk=service.user_id).exists()

    def test_repointing_role_resets_sync_state_and_clears_match_reason(self) -> None:
        self.role_a.members.add(self.user, through_defaults={"organization_member": self.organization_membership})
        other_role = Role.objects.create(name="Role A2", organization=self.org_a)
        self.ref_a.sync_mode = RoleSyncMode.AUTO
        self.ref_a.match_reason = "Matched from CODEOWNERS."
        self.ref_a.save()
        old_reference = access_control_api.get_external_role_reference(
            organization_id=self.org_a.id, reference_id=self.ref_a.id
        )

        patch_resp = self.client.patch(
            f"/api/organizations/{self.org_a.id}/role_external_references/{self.ref_a.id}/",
            {"role": str(other_role.id)},
        )
        self.assertEqual(patch_resp.status_code, status.HTTP_200_OK)
        body = patch_resp.json()
        self.assertEqual(body["role"], str(other_role.id))
        self.assertEqual(body["sync_mode"], "manual")
        self.assertIsNone(body["match_reason"])
        self.assertFalse(
            access_control_api.refresh_external_role_reference(
                organization_id=self.org_a.id,
                reference=old_reference,
                provider_role_id=old_reference.provider_role_id,
                provider_role_slug=old_reference.provider_role_slug,
                provider_role_name=old_reference.provider_role_name,
                desired_user_ids=[self.user.pk],
                synced_at=old_reference.updated_at,
            )
        )
        self.ref_a.refresh_from_db()
        self.assertEqual(self.ref_a.role_id, other_role.id)
        self.assertFalse(other_role.members.exists())
        self.assertFalse(self.role_a.members.exists())
