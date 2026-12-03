from datetime import timedelta
from uuid import uuid4

from posthog.test.base import APIBaseTest, BaseTest
from unittest.mock import AsyncMock, MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase
from django.utils import timezone

from rest_framework import status
from social_django.models import UserSocialAuth

from posthog.ingress.contracts import WebhookDelivery
from posthog.integrations import IntegrationManager
from posthog.models import Organization, OrganizationMembership, User
from posthog.models.integration import GitHubIntegration
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.service_accounts.operations import create_service_account

from products.access_control.backend.facade.contracts import RoleSyncMode
from products.access_control.backend.models.role import Role, RoleMembership
from products.access_control.backend.models.role_external_reference import RoleExternalReference
from products.signals.backend.facade.github_identity import (
    IdentityMatchStatus,
    likely_github_login,
    likely_github_logins,
    likely_member,
    likely_members,
    likely_role,
    likely_roles,
)
from products.signals.backend.github_identity.sandbox_matcher import (
    AgentMemberDecision,
    AgentTeamDecision,
    GitHubIdentityAgentOutput,
    GitHubTeamSnapshot,
    PostHogRoleContext,
    enforce_member_match_invariants,
    enforce_team_role_invariants,
)
from products.signals.backend.github_identity.service import (
    mark_org_sandbox_evaluated,
    sync_organization_github_identity,
)
from products.signals.backend.github_identity.triggers import handle_github_identity_webhook
from products.signals.backend.models import GitHubMemberMapping
from products.signals.backend.tasks import sync_organization_github_identity_task
from products.signals.backend.webhook_consumers import _handle_github_identity_delivery


def _mock_sandbox_session(output: GitHubIdentityAgentOutput) -> tuple[MagicMock, GitHubIdentityAgentOutput]:
    session = MagicMock()
    session.end = AsyncMock()
    return session, output


class TestIdentityMatcherInvariants(SimpleTestCase):
    def test_enforces_bipartite_uniqueness_negative_constraints_and_repo_discovered_logins(self) -> None:
        member_a = uuid4()
        member_b = uuid4()
        member_c = uuid4()
        hallucinated = uuid4()
        decisions = [
            AgentMemberDecision(
                github_login="alice-gh",
                organization_member_id=member_a,
                confidence=0.94,
                reason="Commits in products/growth \u2014 match Alice.",
            ),
            AgentMemberDecision(
                github_login="alice-alt",
                organization_member_id=member_a,
                confidence=0.82,
                reason="Duplicate assignment to member_a.",
            ),
            AgentMemberDecision(
                github_login="bob-gh",
                organization_member_id=member_b,
                confidence=0.91,
                reason="Matches Bob.",
            ),
            AgentMemberDecision(
                github_login="contractor-gh",
                organization_member_id=hallucinated,
                confidence=0.99,
                reason="Hallucinated UUID.",
            ),
            AgentMemberDecision(
                github_login="@repo-committer",
                organization_member_id=member_c,
                confidence=0.92,
                reason="Discovered via git shortlog outside GitHub teams.",
            ),
            AgentMemberDecision(
                github_login="verified-oauth",
                organization_member_id=member_b,
                confidence=0.99,
                reason="Excluded OAuth login must be ignored.",
            ),
        ]

        resolutions = enforce_member_match_invariants(
            candidate_logins=["alice-gh", "alice-alt", "bob-gh", "contractor-gh"],
            decisions=decisions,
            valid_member_ids=frozenset({member_a, member_b, member_c}),
            excluded_logins=frozenset({"verified-oauth"}),
            rejected_by_login={"bob-gh": frozenset({member_b})},
        )
        by_login = {r.github_login: r for r in resolutions}

        assert by_login["alice-gh"].organization_member_id == member_a
        assert "\u2014" not in by_login["alice-gh"].reason
        assert by_login["alice-alt"].organization_member_id is None
        assert by_login["bob-gh"].organization_member_id is None
        assert by_login["contractor-gh"].organization_member_id is None
        assert by_login["repo-committer"].organization_member_id == member_c
        assert "verified-oauth" not in by_login

    def test_enforces_team_role_threshold_valid_ids_and_one_to_one_claiming(self) -> None:
        role_id = uuid4()
        teams = [
            GitHubTeamSnapshot(
                provider_organization_id="acme-org",
                provider_role_id="10",
                slug="team-cymbal",
                name="Team Cymbal",
                member_logins=("alice",),
            ),
            GitHubTeamSnapshot(
                provider_organization_id="acme-org",
                provider_role_id="11",
                slug="team-cymbal-duplicate",
                name="Cymbal Duplicate",
                member_logins=(),
            ),
            GitHubTeamSnapshot(
                provider_organization_id="acme-org",
                provider_role_id="12",
                slug="team-brand-new",
                name="Brand New",
                member_logins=(),
            ),
        ]
        decisions = [
            AgentTeamDecision(
                provider_organization_id="acme-org",
                slug="team-cymbal",
                matched_role_id=role_id,
                confidence=0.95,
                reason="Owns products/error_tracking and matches Error Tracking.",
            ),
            AgentTeamDecision(
                provider_organization_id="acme-org",
                slug="team-cymbal-duplicate",
                matched_role_id=role_id,
                confidence=0.80,
                reason="Lower-confidence duplicate claim on same role.",
            ),
            AgentTeamDecision(
                provider_organization_id="acme-org",
                slug="team-brand-new",
                matched_role_id=uuid4(),
                confidence=0.95,
                reason="Unknown role UUID.",
            ),
        ]
        valid_roles = {
            role_id: PostHogRoleContext(role_id=role_id, name="Error Tracking", member_ids=(), member_names=())
        }

        resolutions = enforce_team_role_invariants(teams=teams, decisions=decisions, valid_roles=valid_roles)
        assert [(res.slug, res.matched_role_id) for res in resolutions] == [("team-cymbal", role_id)]


class TestGitHubIdentityLookupFacade(BaseTest):
    def test_likely_role_and_likely_member_respect_proposed_flag_and_priority(self) -> None:
        alice = User.objects.create_and_join(self.organization, "alice@example.com", None, first_name="Alice")
        bob = User.objects.create_and_join(self.organization, "bob@example.com", None, first_name="Bob")
        carol = User.objects.create_and_join(self.organization, "carol@example.com", None, first_name="Carol")
        alice_mem = OrganizationMembership.objects.get(organization=self.organization, user=alice)
        bob_mem = OrganizationMembership.objects.get(organization=self.organization, user=bob)
        UserSocialAuth.objects.create(
            user=carol,
            provider="github",
            uid="9999",
            extra_data={"login": "carol-oauth", "id": 9999},
        )

        GitHubMemberMapping.objects.create(
            organization=self.organization,
            organization_member=alice_mem,
            github_login="alice-confirmed",
            status=GitHubMemberMapping.Status.CONFIRMED,
            confidence=1.0,
            reason="Confirmed by admin.",
        )
        GitHubMemberMapping.objects.create(
            organization=self.organization,
            organization_member=bob_mem,
            github_login="bob-proposed",
            status=GitHubMemberMapping.Status.PROPOSED,
            confidence=0.91,
            reason="Matched from git history.",
        )

        strict_members = likely_members(
            ["@Alice-Confirmed", "bob-proposed", "carol-oauth"],
            organization_id=self.organization.id,
            include_proposed=False,
        )
        assert set(strict_members) == {"alice-confirmed", "carol-oauth"}
        assert strict_members["alice-confirmed"].status == IdentityMatchStatus.CONFIRMED
        assert strict_members["carol-oauth"].status == IdentityMatchStatus.VERIFIED

        advisory_member = likely_member("bob-proposed", team_id=self.team.id, include_proposed=True)
        assert advisory_member is not None
        assert advisory_member.user_id == bob.id
        assert advisory_member.status == IdentityMatchStatus.PROPOSED

        reverse_strict = likely_github_logins(
            [alice.id, bob.id, carol.id],
            organization_id=self.organization.id,
            include_proposed=False,
        )
        assert set(reverse_strict) == {alice.id, carol.id}
        assert likely_github_login(bob.id, organization_id=self.organization.id, include_proposed=True) is not None

        active_role = Role.objects.create(name="Error Tracking", organization=self.organization)
        orphaned_role = Role.objects.create(name="Legacy Error Tracking", organization=self.organization)
        RoleExternalReference.objects.create(
            organization=self.organization,
            role=orphaned_role,
            provider="github",
            provider_organization_id="acme-org",
            provider_role_id="100",
            provider_role_slug="team-cymbal",
            provider_role_name="Legacy Cymbal",
            sync_mode=RoleSyncMode.AUTO,
            orphaned_at=timezone.now(),
        )
        RoleExternalReference.objects.create(
            organization=self.organization,
            role=active_role,
            provider="github",
            provider_organization_id="acme-org",
            provider_role_id="200",
            provider_role_slug="team-cymbal-v2",
            provider_role_name="Team Cymbal",
            sync_mode=RoleSyncMode.PROPOSED,
            match_reason="Owns products/error_tracking.",
        )

        assert (
            likely_role("@acme-org/team-cymbal-v2", organization_id=self.organization.id, include_proposed=False)
            is None
        )
        proposed_role = likely_role(
            "@acme-org/team-cymbal-v2", organization_id=self.organization.id, include_proposed=True
        )
        assert proposed_role is not None
        assert proposed_role.id == active_role.id
        assert proposed_role.status == IdentityMatchStatus.PROPOSED
        assert proposed_role.match_reason == "Owns products/error_tracking."

        batch_roles = likely_roles(["team-cymbal-v2"], team_id=self.team.id)
        assert batch_roles["team-cymbal-v2"].id == active_role.id


class TestGitHubIdentitySyncAndAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        self.integration = IntegrationManager.github.oauth.create(
            self.team.id,
            external_id="778899",
            config={
                "account": {"name": "acme-org", "type": "Organization"},
                "installation_id": 778899,
                "connecting_user_github_login": "installation-actor",
                "connecting_user_github_id": 7999,
                "permissions": {"members": "read"},
            },
            created_by_id=self.user.id,
        )
        self.oauth_user = User.objects.create_and_join(
            self.organization, "oauth@example.com", None, first_name="OAuth", last_name="Engineer"
        )
        UserSocialAuth.objects.create(
            user=self.oauth_user,
            provider="github",
            uid="5001",
            extra_data={"login": "oauth-eng", "id": 5001},
        )
        self.unlinked_user = User.objects.create_and_join(
            self.organization, "jane@example.com", None, first_name="Jane", last_name="Cymbal"
        )
        self.unlinked_membership = OrganizationMembership.objects.get(
            organization=self.organization, user=self.unlinked_user
        )

    def _api_url(self, suffix: str = "") -> str:
        return f"/api/projects/{self.team.id}/signals/github_identity/{suffix}"

    def test_sandbox_sync_seeds_oauth_proposes_matches_and_preserves_existing_roles(self) -> None:
        existing_role = Role.objects.create(name="Error Tracking", organization=self.organization)
        stale_role = Role.objects.create(name="Old Squad", organization=self.organization)
        stale_ref = RoleExternalReference.objects.create(
            organization=self.organization,
            role=stale_role,
            provider="github",
            provider_organization_id="acme-org",
            provider_role_id="901",
            provider_role_slug="team-retired",
            provider_role_name="Team Retired",
            sync_mode=RoleSyncMode.AUTO,
        )

        with (
            patch("products.signals.backend.github_identity.service._MAX_TEAM_PAGES", 1),
            patch.object(GitHubIntegration, "list_teams", return_value=([{"id": 3002, "slug": "other"}], True)),
            patch.object(
                GitHubIntegration,
                "list_team_members_by_id",
                return_value={"success": True, "logins": [], "member_ids_by_login": {}},
            ),
        ):
            sync_organization_github_identity(organization_id=self.organization.id, allow_sandbox=False)
        assert RoleExternalReference.objects.filter(id=stale_ref.id, orphaned_at__isnull=True).exists()

        agent_output = GitHubIdentityAgentOutput(
            matches=[
                AgentMemberDecision(
                    github_login="jcymbal",
                    organization_member_id=self.unlinked_membership.id,
                    confidence=0.96,
                    reason="Commits in products/error_tracking match Jane Cymbal.",
                )
            ],
            teams=[
                AgentTeamDecision(
                    provider_organization_id="acme-org",
                    slug="team-cymbal",
                    matched_role_id=existing_role.id,
                    confidence=0.94,
                    reason="Owns products/error_tracking and matches Error Tracking.",
                ),
                AgentTeamDecision(
                    provider_organization_id="acme-org",
                    slug="team-workflows",
                    matched_role_id=None,
                    confidence=0.0,
                    reason="",
                ),
            ],
        )

        def fake_list_team_members(_gh: object, team_id: int) -> dict[str, object]:
            if team_id == 1001:
                return {
                    "success": True,
                    "logins": ["oauth-eng", "jcymbal"],
                    "member_ids_by_login": {"oauth-eng": 5001, "jcymbal": 5002},
                }
            return {
                "success": True,
                "logins": ["oauth-eng", "jcymbal", "dependabot[bot]"],
                "member_ids_by_login": {"oauth-eng": 5001, "jcymbal": 5002},
            }

        with (
            patch.object(
                GitHubIntegration,
                "list_teams",
                return_value=(
                    [
                        {"id": 1001, "slug": "team-cymbal", "name": "Team Cymbal", "description": "Error tracking"},
                        {"id": 1002, "slug": "team-workflows", "name": "Workflows", "description": "CDP workflows"},
                    ],
                    False,
                ),
            ),
            patch.object(
                GitHubIntegration, "list_team_members_by_id", autospec=True, side_effect=fake_list_team_members
            ),
            patch.object(
                GitHubIntegration,
                "list_all_cached_repositories",
                return_value=[
                    {"full_name": "acme-org/monorepo", "archived": False, "pushed_at": "2026-11-29T00:00:00Z"}
                ],
            ),
            patch(
                "products.signals.backend.github_identity.sandbox_matcher.get_or_create_signals_sandbox_env",
                return_value="sandbox-env-1",
            ),
            patch(
                "products.signals.backend.github_identity.sandbox_matcher.MultiTurnSession.start",
                new_callable=AsyncMock,
                return_value=_mock_sandbox_session(agent_output),
            ) as mock_start,
        ):
            outcome = sync_organization_github_identity(organization_id=self.organization.id, force=True)

        assert mock_start.await_count == 1
        assert mock_start.await_args is not None
        sandbox_ctx = mock_start.await_args.kwargs["context"]
        assert sandbox_ctx.repositories == ("acme-org/monorepo",)
        assert sandbox_ctx.github_read_access is True

        assert outcome.verified_members == 1
        assert likely_member("installation-actor", organization_id=self.organization.id) is None
        assert outcome.proposed_members == 1
        assert outcome.proposed_roles == 1
        assert outcome.orphaned_references == 1

        cymbal_ref = RoleExternalReference.objects.get(organization=self.organization, provider_role_id="1001")
        assert cymbal_ref.role_id == existing_role.id
        assert cymbal_ref.sync_mode == RoleSyncMode.PROPOSED
        assert cymbal_ref.match_reason == "Owns products/error_tracking and matches Error Tracking."
        assert RoleMembership.objects.filter(role=existing_role).count() == 0

        assert not RoleExternalReference.objects.filter(
            organization=self.organization, provider_role_id="1002"
        ).exists()
        assert not Role.objects.filter(organization=self.organization, name="Workflows").exists()

        stale_ref.refresh_from_db()
        assert stale_ref.orphaned_at is not None
        assert Role.objects.filter(id=stale_role.id).exists()

    def test_role_sync_requires_current_oauth_account_or_admin_approval(self) -> None:
        existing_role = Role.objects.create(name="Engineers", organization=self.organization)
        cymbal_ref = RoleExternalReference.objects.create(
            organization=self.organization,
            role=existing_role,
            provider="github",
            provider_organization_id="acme-org",
            provider_role_id="1001",
            provider_role_slug="team-cymbal",
            provider_role_name="Cymbal",
            sync_mode=RoleSyncMode.PROPOSED,
        )
        service_member = create_service_account(self.organization, name="Builds")
        service_role_membership = RoleMembership.objects.create(
            role=existing_role, user=service_member.user, organization_member=service_member
        )
        GitHubMemberMapping.objects.create(
            organization=self.organization,
            organization_member=self.unlinked_membership,
            github_login="jcymbal",
            status=GitHubMemberMapping.Status.PROPOSED,
        )
        self.client.force_login(self.unlinked_user)
        list_resp = self.client.get(self._api_url())
        assert list_resp.status_code == status.HTTP_200_OK
        self_rows = [row for row in list_resp.json()["mappings"] if row["user_uuid"] == str(self.unlinked_user.uuid)]
        assert len(self_rows) == 1
        mapping_id = self_rows[0]["id"]
        assert self_rows[0]["github_login"] == "jcymbal"

        review = {"organization_member_id": self_rows[0]["organization_member_id"]}
        confirm_resp = self.client.post(self._api_url(f"{mapping_id}/confirm/"), review)
        assert confirm_resp.status_code == status.HTTP_200_OK
        assert confirm_resp.json()["status"] == "confirmed"

        assert confirm_resp.json()["role_sync_approved"] is False
        member = likely_member("jcymbal", organization_id=self.organization.id)
        assert member and member.user_id == self.unlinked_user.id

        payload = {"reference_id": str(cymbal_ref.id), "updated_at": cymbal_ref.updated_at.isoformat(), "mode": "auto"}
        assert self.client.post(self._api_url("sync/")).status_code == status.HTTP_403_FORBIDDEN
        assert self.client.post(self._api_url("apply_role_sync/"), payload).status_code == status.HTTP_403_FORBIDDEN

        self.unlinked_membership.level = OrganizationMembership.Level.ADMIN
        self.unlinked_membership.save()
        self.client.force_login(self.user)

        def synced_members() -> set[int]:
            cymbal_ref.refresh_from_db()
            payload["updated_at"] = cymbal_ref.updated_at.isoformat()
            response = self.client.post(self._api_url("apply_role_sync/"), payload)
            assert response.status_code == status.HTTP_204_NO_CONTENT
            assert RoleMembership.objects.filter(pk=service_role_membership.pk).exists()
            return set(
                RoleMembership.objects.filter(role=existing_role)
                .exclude(pk=service_role_membership.pk)
                .values_list("user_id", flat=True)
            )

        roster: dict[str, object] = {
            "success": True,
            "logins": ["oauth-eng", "jcymbal"],
            "member_ids_by_login": {"oauth-eng": 5001, "jcymbal": 5002},
        }
        with patch.object(GitHubIntegration, "list_team_members_by_id", return_value=roster) as fetch_roster:
            assert synced_members() == {self.oauth_user.id}
            assert self.client.post(self._api_url("apply_role_sync/"), payload).status_code == status.HTTP_409_CONFLICT
            fetch_roster.assert_called_once_with(1001)

            approved = self.client.post(self._api_url(f"{mapping_id}/confirm/"), review)
            assert approved.status_code == status.HTTP_200_OK
            assert approved.json()["role_sync_approved"] is True
            assert synced_members() == {self.oauth_user.id, self.unlinked_user.id}

            fetch_roster.return_value = {**roster, "member_ids_by_login": {"oauth-eng": 9999, "jcymbal": 5002}}
            assert synced_members() == {self.unlinked_user.id}

            def disconnect_before_roster_arrives(_team_id: int) -> dict[str, object]:
                UserSocialAuth.objects.filter(user=self.oauth_user, provider="github").delete()
                return roster

            fetch_roster.side_effect = disconnect_before_roster_arrives
            assert synced_members() == {self.unlinked_user.id}

    def test_self_serve_reject_records_negative_constraint_and_blocks_cross_user_idor(self) -> None:
        other_org = Organization.objects.create(name="Other Org")
        other_user = User.objects.create_and_join(other_org, "other@example.com", None)
        other_mem = OrganizationMembership.objects.get(organization=other_org, user=other_user)
        other_mapping = GitHubMemberMapping.objects.create(
            organization=other_org,
            organization_member=other_mem,
            github_login="other-gh",
            status=GitHubMemberMapping.Status.PROPOSED,
            confidence=0.90,
        )

        own_mapping = GitHubMemberMapping.objects.create(
            organization=self.organization,
            organization_member=self.unlinked_membership,
            github_login="wrong-handle",
            status=GitHubMemberMapping.Status.PROPOSED,
            confidence=0.85,
            reason="Proposed match.",
        )

        review = {"organization_member_id": str(self.unlinked_membership.id)}
        coworker = User.objects.create_and_join(self.organization, "coworker@example.com", None)
        self.client.force_login(coworker)
        assert (
            self.client.post(self._api_url(f"{own_mapping.id}/confirm/"), review).status_code
            == status.HTTP_404_NOT_FOUND
        )
        assert (
            self.client.post(self._api_url(f"{own_mapping.id}/reject/"), review).status_code
            == status.HTTP_404_NOT_FOUND
        )
        assert (
            self.client.post(
                self._api_url(f"{other_mapping.id}/reject/"), {"organization_member_id": str(other_mem.id)}
            ).status_code
            == status.HTTP_404_NOT_FOUND
        )

        self.client.force_login(self.unlinked_user)
        reject_resp = self.client.post(self._api_url(f"{own_mapping.id}/reject/"), review)
        assert reject_resp.status_code == status.HTTP_200_OK
        own_mapping.refresh_from_db()
        assert own_mapping.status == GitHubMemberMapping.Status.UNMATCHED
        assert own_mapping.organization_member_id is None
        assert own_mapping.rejected_organization_member_ids == [self.unlinked_membership.id]

        self.client.force_login(self.user)
        own_mapping.organization_member = self.organization_membership
        own_mapping.status = GitHubMemberMapping.Status.PROPOSED
        own_mapping.save()
        assert (
            self.client.post(self._api_url(f"{own_mapping.id}/confirm/"), review).status_code
            == status.HTTP_404_NOT_FOUND
        )
        manual_resp = self.client.post(
            self._api_url(),
            {
                "github_login": "@jane-real-handle",
                "organization_member_id": str(self.unlinked_membership.id),
            },
        )
        assert manual_resp.status_code == status.HTTP_200_OK
        assert manual_resp.json()["github_login"] == "jane-real-handle"
        assert manual_resp.json()["status"] == "confirmed"
        assert manual_resp.json()["role_sync_approved"] is True

    def test_programmatic_org_mapping_writes_require_organization_scope(self) -> None:
        token = generate_random_token_personal()
        key = PersonalAPIKey.objects.create(
            label="GitHub mappings", user=self.user, secure_value=hash_key_value(token), scopes=["inbox:write"]
        )
        self.client.logout()
        data = {"github_login": "manual-user", "organization_member_id": str(self.unlinked_membership.id)}
        assert (
            self.client.post(self._api_url(), data, HTTP_AUTHORIZATION=f"Bearer {token}").status_code
            == status.HTTP_403_FORBIDDEN
        )
        key.scopes = ["inbox:write", "organization:write"]
        key.save()
        response = self.client.post(self._api_url(), data, HTTP_AUTHORIZATION=f"Bearer {token}")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["role_sync_approved"] is True

    def test_slug_reuse_after_team_deletion_does_not_rebind_orphaned_numeric_reference(self) -> None:
        old_role = Role.objects.create(name="Growth", organization=self.organization)
        orphaned_ref = RoleExternalReference.objects.create(
            organization=self.organization,
            role=old_role,
            provider="github",
            provider_organization_id="acme-org",
            provider_role_id="1002",
            provider_role_slug="growth",
            provider_role_name="Growth",
            sync_mode=RoleSyncMode.AUTO,
            orphaned_at=timezone.now() - timedelta(days=1),
        )
        agent_output = GitHubIdentityAgentOutput(
            teams=[
                AgentTeamDecision(
                    provider_organization_id="acme-org",
                    slug="growth",
                    matched_role_id=None,
                )
            ]
        )

        with (
            patch.object(
                GitHubIntegration,
                "list_teams",
                return_value=([{"id": 3001, "slug": "growth", "name": "New Growth", "description": ""}], False),
            ),
            patch.object(
                GitHubIntegration,
                "list_team_members_by_id",
                return_value={"success": True, "logins": [], "member_ids_by_login": {}},
            ),
            patch.object(GitHubIntegration, "list_all_cached_repositories", return_value=[]),
            patch(
                "products.signals.backend.github_identity.sandbox_matcher.get_or_create_signals_sandbox_env",
                return_value="sandbox-env-1",
            ),
            patch(
                "products.signals.backend.github_identity.sandbox_matcher.MultiTurnSession.start",
                new_callable=AsyncMock,
                return_value=_mock_sandbox_session(agent_output),
            ),
        ):
            sync_organization_github_identity(organization_id=self.organization.id, force=True)

        orphaned_ref.refresh_from_db()
        assert orphaned_ref.orphaned_at is not None
        assert orphaned_ref.provider_role_id == "1002"
        assert not RoleExternalReference.objects.filter(
            organization=self.organization, provider_role_id="3001"
        ).exists()

    def test_sandbox_failure_preserves_existing_roles_and_proposals(self) -> None:
        Role.objects.create(name="Error Tracking", organization=self.organization)
        with (
            patch.object(
                GitHubIntegration,
                "list_teams",
                return_value=([{"id": 1001, "slug": "team-cymbal", "name": "Team Cymbal", "description": ""}], False),
            ),
            patch.object(
                GitHubIntegration,
                "list_team_members_by_id",
                return_value={"success": True, "logins": ["jcymbal"], "member_ids_by_login": {"jcymbal": 5002}},
            ),
            patch.object(GitHubIntegration, "list_all_cached_repositories", return_value=[]),
            patch(
                "products.signals.backend.github_identity.sandbox_matcher.get_or_create_signals_sandbox_env",
                return_value="sandbox-env-1",
            ),
            patch(
                "products.signals.backend.github_identity.sandbox_matcher.MultiTurnSession.start",
                new_callable=AsyncMock,
                side_effect=RuntimeError("sandbox startup failed"),
            ),
        ):
            outcome = sync_organization_github_identity(organization_id=self.organization.id, force=True)

        assert outcome.verified_members == 1
        assert outcome.proposed_members == 0
        assert outcome.proposed_roles == 0
        assert not RoleExternalReference.objects.filter(organization=self.organization).exists()
        assert not GitHubMemberMapping.objects.filter(organization=self.organization, github_login="jcymbal").exists()

    def test_on_demand_sync_bypasses_sandbox_cooldown_and_reports_progress(self) -> None:
        mark_org_sandbox_evaluated(self.organization.id)
        on_demand_calls: list[dict[str, object]] = []
        self.client.force_login(self.user)
        with patch(
            "products.signals.backend.tasks.sync_organization_github_identity_task.delay",
            side_effect=lambda **kw: on_demand_calls.append(kw),
        ):
            sync_resp = self.client.post(self._api_url("sync/"))

        assert sync_resp.status_code == status.HTTP_200_OK
        assert sync_resp.json()["sync_queued"] is True
        assert sync_resp.json()["verified_members"] == 1
        assert on_demand_calls == [{"organization_id": str(self.organization.id), "force": True, "allow_sandbox": True}]

        list_during_sync = self.client.get(self._api_url())
        assert list_during_sync.json()["sync_in_progress"] is True

        with (
            patch.object(GitHubIntegration, "list_teams", return_value=([], False)),
            patch.object(GitHubIntegration, "list_all_cached_repositories", return_value=[]),
        ):
            sync_organization_github_identity_task(organization_id=str(self.organization.id), allow_sandbox=False)
            assert self.client.get(self._api_url()).json()["sync_in_progress"] is True
            sync_organization_github_identity_task(
                organization_id=str(self.organization.id),
                force=True,
                allow_sandbox=True,
            )
        assert self.client.get(self._api_url()).json()["sync_in_progress"] is False

    def test_webhook_reconciles_auto_role_immediately_and_batches_unknown_team(self) -> None:
        auto_role = Role.objects.create(name="Core", organization=self.organization)
        RoleExternalReference.objects.create(
            organization=self.organization,
            role=auto_role,
            provider="github",
            provider_organization_id="acme-org",
            provider_role_id="4444",
            provider_role_slug="team-core",
            provider_role_name="Core",
            sync_mode=RoleSyncMode.AUTO,
        )

        webhook_calls: list[dict[str, object]] = []
        with patch(
            "products.signals.backend.tasks.process_github_identity_webhook_task.delay",
            side_effect=lambda **kw: webhook_calls.append(kw),
        ):
            _handle_github_identity_delivery(
                WebhookDelivery(
                    provider="github",
                    app="posthog",
                    delivery_id="deliv-1",
                    event_type="membership",
                    payload={
                        "action": "added",
                        "scope": "team",
                        "member": {"login": "new-hire-gh", "id": 8888},
                        "team": {"id": 4444, "slug": "team-core", "name": "Core"},
                        "organization": {"login": "acme-org"},
                        "installation": {"id": 778899},
                    },
                    received_at=timezone.now(),
                    context={"installation_id": "778899"},
                )
            )
        assert len(webhook_calls) == 1
        assert webhook_calls[0]["member_login"] == "new-hire-gh"

        enqueued_syncs: list[dict[str, object]] = []
        with (
            patch.object(
                GitHubIntegration,
                "list_team_members_by_id",
                return_value={
                    "success": True,
                    "logins": ["oauth-eng", "new-hire-gh"],
                    "member_ids_by_login": {"oauth-eng": 5001, "new-hire-gh": 8888},
                },
            ),
            patch(
                "products.signals.backend.tasks.sync_organization_github_identity_task.apply_async",
                side_effect=lambda *, kwargs, **_rest: enqueued_syncs.append(kwargs),
            ),
        ):
            handle_github_identity_webhook(
                installation_id="778899",
                action="added",
                github_org_login="acme-org",
                github_team_id=4444,
                github_team_slug="team-core",
                github_team_name="Core",
                member_login="new-hire-gh",
            )

        assert list(RoleMembership.objects.filter(role=auto_role).values_list("user_id", flat=True)) == [
            self.oauth_user.id
        ]
        assert enqueued_syncs == [{"organization_id": str(self.organization.id), "force": False, "allow_sandbox": True}]
