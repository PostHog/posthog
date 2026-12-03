from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from posthog.test.base import APIBaseTest, BaseTest
from unittest.mock import AsyncMock, MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status
from social_django.models import UserSocialAuth

from posthog.constants import AvailableFeature
from posthog.ingress.contracts import WebhookDelivery
from posthog.integrations import IntegrationManager
from posthog.models import Organization, OrganizationMembership, Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.integration import GitHubIntegration
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.service_accounts.operations import create_service_account

from products.access_control.backend.facade.contracts import RoleSyncMode
from products.access_control.backend.facade.testing import create_access_control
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
    build_organization_member_contexts,
    enforce_member_match_invariants,
    enforce_team_role_invariants,
)
from products.signals.backend.github_identity.service import (
    mark_org_sandbox_evaluated,
    sync_organization_github_identity,
)
from products.signals.backend.github_identity.triggers import handle_github_identity_webhook
from products.signals.backend.models import GitHubMemberMapping
from products.signals.backend.quota import SelfDrivingQuotaGate
from products.signals.backend.tasks import (
    revoke_disconnected_github_role_memberships,
    sync_organization_github_identity_task,
)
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
        valid_roles = {role_id: PostHogRoleContext(role_id=role_id, name="Error Tracking", member_ids=())}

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
            orphaned_at=datetime(2025, 1, 1, tzinfo=UTC),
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

    @parameterized.expand(
        [
            ("consent_unset", None, False),
            ("consent_declined", False, False),
            ("quota_enforced", True, True),
        ]
    )
    def test_blocked_matcher_still_syncs_oauth_and_an_existing_role(
        self, _case: str, consent: bool | None, quota_enforced: bool
    ) -> None:
        self.organization.is_ai_data_processing_approved = consent
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        role = Role.objects.create(name="Core", organization=self.organization)
        RoleExternalReference.objects.create(
            organization=self.organization,
            provider="github",
            provider_organization_id="acme-org",
            provider_role_id="1001",
            provider_role_slug="core",
            provider_role_name="Core",
            role=role,
            sync_mode=RoleSyncMode.AUTO,
        )
        with (
            patch.object(GitHubIntegration, "list_teams", return_value=([{"id": 1001, "slug": "core"}], False)),
            patch.object(
                GitHubIntegration,
                "list_team_members_by_id",
                return_value={
                    "success": True,
                    "logins": ["oauth-eng", "unlinked"],
                    "member_ids_by_login": {"oauth-eng": 5001, "unlinked": 5002},
                },
            ),
            patch(
                "products.signals.backend.github_identity.service.self_driving_quota_gate",
                return_value=SelfDrivingQuotaGate(limited=quota_enforced, enforced=quota_enforced),
            ),
            patch(
                "products.signals.backend.github_identity.service.build_organization_member_contexts",
                side_effect=AssertionError("A blocked matcher must not collect the organization directory"),
            ),
        ):
            outcome = sync_organization_github_identity(
                organization_id=self.organization.id, github_org_login="acme-org", force=True
            )
        assert outcome.verified_members == 1
        assert outcome.updated_roles == 1
        assert not outcome.matcher_failed
        assert set(RoleMembership.objects.filter(role=role).values_list("user_id", flat=True)) == {self.oauth_user.id}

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
            sync_organization_github_identity(
                organization_id=self.organization.id, github_org_login="acme-org", allow_sandbox=False
            )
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
                "products.signals.backend.github_identity.sandbox_matcher.MultiTurnSession.start",
                new_callable=AsyncMock,
                return_value=_mock_sandbox_session(agent_output),
            ) as mock_start,
        ):
            outcome = sync_organization_github_identity(
                organization_id=self.organization.id, github_org_login="acme-org", force=True
            )

        assert mock_start.await_args is not None
        sandbox_ctx = mock_start.await_args.kwargs["context"]
        assert sandbox_ctx.repositories == ("acme-org/monorepo",)
        assert sandbox_ctx.github_read_access is True
        assert mock_start.await_args.kwargs["profile"].api_visible is False
        assert mock_start.await_args.kwargs["profile"].mcp_store_servers is False
        assert self.unlinked_user.email not in mock_start.await_args.kwargs["prompt"]
        assert self.unlinked_user.email in mock_start.await_args.kwargs["files"][0].content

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
        rosters_by_team_id = {1001: roster}
        with patch.object(
            GitHubIntegration, "list_team_members_by_id", side_effect=rosters_by_team_id.__getitem__
        ) as fetch_roster:
            assert synced_members() == {self.oauth_user.id}
            assert self.client.post(self._api_url("apply_role_sync/"), payload).status_code == status.HTTP_409_CONFLICT

            with patch.object(GitHubIntegration, "get_user_id_by_login", return_value=None):
                failed = self.client.post(self._api_url(f"{mapping_id}/confirm/"), review)
                assert failed.status_code == status.HTTP_400_BAD_REQUEST
                assert not GitHubMemberMapping.objects.filter(
                    pk=mapping_id, role_sync_approved_by__isnull=False
                ).exists()
            with patch.object(GitHubIntegration, "get_user_id_by_login", return_value=5002):
                approved = self.client.post(self._api_url(f"{mapping_id}/confirm/"), review)
            assert approved.status_code == status.HTTP_200_OK
            assert approved.json()["role_sync_approved"] is True
            assert synced_members() == {self.oauth_user.id, self.unlinked_user.id}

            rosters_by_team_id[1001] = {
                **roster,
                "member_ids_by_login": {
                    "renamed-oauth": 5001,
                    "oauth-eng": 9999,
                    "renamed-approved": 5002,
                    "jcymbal": 9998,
                },
            }
            assert synced_members() == {self.oauth_user.id, self.unlinked_user.id}
            rosters_by_team_id[1001] = {**roster, "member_ids_by_login": {"oauth-eng": 9999, "jcymbal": 9998}}
            assert synced_members() == set()
            with patch.object(GitHubIntegration, "get_user_id_by_login", return_value=9998):
                rebound = self.client.post(self._api_url(f"{mapping_id}/confirm/"), review)
            assert rebound.status_code == status.HTTP_400_BAD_REQUEST
            assert GitHubMemberMapping.objects.get(pk=mapping_id).github_user_id == 5002

            def disconnect_before_roster_arrives(_team_id: int) -> dict[str, object]:
                UserSocialAuth.objects.filter(user=self.oauth_user, provider="github").delete()
                return roster

            fetch_roster.side_effect = disconnect_before_roster_arrives
            assert synced_members() == {self.unlinked_user.id}

    def test_approval_rechecks_org_admin_after_github_lookup(self) -> None:
        mapping = GitHubMemberMapping.objects.create(
            organization=self.organization,
            organization_member=self.unlinked_membership,
            github_login="candidate",
            status=GitHubMemberMapping.Status.PROPOSED,
        )

        def demote_approver_during_lookup(_login: str) -> int:
            self.organization_membership.level = OrganizationMembership.Level.MEMBER
            self.organization_membership.save(update_fields=["level"])
            return 5002

        self.client.force_login(self.user)
        with patch.object(GitHubIntegration, "get_user_id_by_login", side_effect=demote_approver_during_lookup):
            response = self.client.post(
                self._api_url(f"{mapping.id}/confirm/"), {"organization_member_id": str(self.unlinked_membership.id)}
            )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        mapping.refresh_from_db()
        assert mapping.status == GitHubMemberMapping.Status.PROPOSED
        assert mapping.github_user_id is None
        assert mapping.role_sync_approved_by_id is None

    def test_only_admins_can_revoke_approved_mappings_and_member_activity_retains_the_history(self) -> None:
        mapping = GitHubMemberMapping.objects.create(
            organization=self.organization,
            organization_member=self.unlinked_membership,
            github_login="approved-account",
            status=GitHubMemberMapping.Status.PROPOSED,
        )
        other_admin = User.objects.create_and_join(self.organization, "admin@example.com", None)
        other_admin_membership = other_admin.organization_memberships.get(organization=self.organization)
        other_admin_membership.level = OrganizationMembership.Level.ADMIN
        other_admin_membership.save(update_fields=["level"])

        review = {"organization_member_id": str(self.unlinked_membership.id)}
        self.client.force_login(self.user)
        with patch.object(GitHubIntegration, "get_user_id_by_login", return_value=947):
            assert self.client.post(self._api_url(f"{mapping.id}/confirm/"), review).status_code == status.HTTP_200_OK

        self.client.force_login(self.unlinked_user)
        for action in ("confirm", "reject"):
            assert (
                self.client.post(self._api_url(f"{mapping.id}/{action}/"), review).status_code
                == status.HTTP_404_NOT_FOUND
            )
        mapping.refresh_from_db()
        assert mapping.role_sync_approved_by_id == self.user.id

        self.client.force_login(other_admin)
        with patch.object(GitHubIntegration, "get_user_id_by_login", return_value=947):
            moved = self.client.post(
                self._api_url(),
                {"github_login": mapping.github_login, "organization_member_id": str(self.organization_membership.id)},
            )
            assert moved.status_code == status.HTTP_200_OK
        assert self.client.delete(self._api_url(f"{mapping.id}/")).status_code == status.HTTP_204_NO_CONTENT

        def history(member_id: UUID) -> list[tuple[int | None, object, object]]:
            logs = ActivityLog.objects.filter(
                organization_id=self.organization.id,
                scope="OrganizationMembership",
                item_id=str(member_id),
                detail__changes__0__field="github_role_sync_approval",
            ).order_by("created_at", "id")
            return list(logs.values_list("user_id", "detail__changes__0__before", "detail__changes__0__after"))

        original = {
            "mapping_id": str(mapping.id),
            "organization_member_id": str(self.unlinked_membership.id),
            "github_login": "approved-account",
            "github_user_id": 947,
            "approved_by_id": self.user.id,
        }
        reassigned = {
            **original,
            "organization_member_id": str(self.organization_membership.id),
            "approved_by_id": other_admin.id,
        }
        assert history(self.unlinked_membership.id) == [
            (self.user.id, None, original),
            (other_admin.id, original, None),
        ]
        assert history(self.organization_membership.id) == [
            (other_admin.id, None, reassigned),
            (other_admin.id, reassigned, None),
        ]

    def test_review_preserves_oauth_verified_mappings(self) -> None:
        membership = self.oauth_user.organization_memberships.get(organization=self.organization)
        mapping = GitHubMemberMapping.objects.create(
            organization=self.organization,
            organization_member=membership,
            github_login="oauth-eng",
            status=GitHubMemberMapping.Status.VERIFIED,
        )
        original_updated_at = mapping.updated_at
        self.client.force_login(self.oauth_user)
        data = {"organization_member_id": str(membership.id)}
        confirm = self.client.post(self._api_url(f"{mapping.id}/confirm/"), data)
        assert confirm.status_code == status.HTTP_200_OK
        assert confirm.json()["status"] == "verified"
        reject = self.client.post(self._api_url(f"{mapping.id}/reject/"), data)
        assert reject.status_code == status.HTTP_400_BAD_REQUEST
        assert (
            reject.json()["detail"]
            == "A GitHub OAuth mapping cannot be rejected without disconnecting GitHub on the user account."
        )
        mapping.refresh_from_db()
        assert mapping.status == GitHubMemberMapping.Status.VERIFIED
        assert mapping.updated_at == original_updated_at

    def test_restricted_directory_limits_the_members_sent_to_the_matcher(self) -> None:
        self.organization.members_can_see_org_members = False
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        create_access_control(
            team_id=self.team.pk,
            resource="project",
            resource_id=str(self.team.id),
            organization_member_id=self.unlinked_membership.pk,
            access_level="none",
        )
        members = build_organization_member_contexts(
            organization=self.organization, user_id=self.oauth_user.pk, roles=[]
        )
        assert self.oauth_user.email in {member.email for member in members}
        assert self.unlinked_user.email not in {member.email for member in members}

    def test_only_admins_can_read_repository_evidence_for_a_proposal(self) -> None:
        mapping = GitHubMemberMapping.objects.create(
            organization=self.organization,
            organization_member=self.unlinked_membership,
            github_login="jane",
            status=GitHubMemberMapping.Status.PROPOSED,
            reason="Commit authorship matches.",
        )
        self.client.force_login(self.user)
        assert self.client.get(self._api_url()).json()["mappings"][0]["reason"] == mapping.reason

        self.client.force_login(self.unlinked_user)
        assert self.client.get(self._api_url()).json()["mappings"][0]["reason"] == ""
        response = self.client.post(
            self._api_url(f"{mapping.id}/confirm/"), {"organization_member_id": str(self.unlinked_membership.id)}
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["reason"] == ""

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
        with patch.object(GitHubIntegration, "get_user_id_by_login", return_value=5271):
            manual_resp = self.client.post(
                self._api_url(),
                {
                    "github_login": "@jane-real-handle",
                    "organization_member_id": str(self.unlinked_membership.id),
                },
            )
        assert manual_resp.status_code == status.HTTP_200_OK
        assert manual_resp.json()["github_login"] == "jane-real-handle"
        assert manual_resp.json()["github_user_id"] == 5271
        assert manual_resp.json()["status"] == "confirmed"
        assert manual_resp.json()["role_sync_approved"] is True

    def test_programmatic_org_mapping_writes_require_organization_scope(self) -> None:
        token = generate_random_token_personal()
        key = PersonalAPIKey.objects.create(
            label="GitHub mappings", user=self.user, secure_value=hash_key_value(token), scopes=["inbox:write"]
        )
        self.client.logout()
        data = {"github_login": "manual-user", "organization_member_id": str(self.unlinked_membership.id)}
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        assert self.client.post(self._api_url(), data).status_code == status.HTTP_403_FORBIDDEN
        assert self.client.post(self._api_url("sync/")).status_code == status.HTTP_403_FORBIDDEN
        key.scopes = ["inbox:write", "organization:write"]
        key.scoped_teams = [self.team.id]
        key.save()
        assert self.client.post(self._api_url(), data).status_code == status.HTTP_403_FORBIDDEN
        key.scoped_teams = []
        key.save()
        with patch.object(GitHubIntegration, "get_user_id_by_login", return_value=7399):
            response = self.client.post(self._api_url(), data)
            assert response.status_code == status.HTTP_200_OK
            assert response.json()["role_sync_approved"] is True
            mapping_id = response.json()["id"]
            review = {"organization_member_id": str(self.unlinked_membership.id)}
            confirm = self.client.post(self._api_url(f"{mapping_id}/confirm/"), review)
            reject = self.client.post(self._api_url(f"{mapping_id}/reject/"), review)
            assert confirm.status_code == status.HTTP_200_OK
            assert reject.status_code == status.HTTP_200_OK

        reference = RoleExternalReference.objects.create(
            organization=self.organization,
            role=Role.objects.create(organization=self.organization, name="Support"),
            provider="github",
            provider_organization_id="example",
            provider_role_id="981",
            provider_role_name="Support",
            sync_mode=RoleSyncMode.PROPOSED,
        )
        paused = self.client.post(
            self._api_url("apply_role_sync/"),
            {
                "reference_id": str(reference.id),
                "updated_at": reference.updated_at.isoformat(),
                "mode": "manual",
            },
        )
        assert paused.status_code == status.HTTP_204_NO_CONTENT
        IntegrationManager.github.oauth.delete(self.team.id, self.integration.id)
        assert self.client.post(self._api_url("sync/")).status_code == status.HTTP_200_OK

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
            orphaned_at=datetime(2025, 1, 1, tzinfo=UTC),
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
            sync_organization_github_identity(
                organization_id=self.organization.id, github_org_login="acme-org", force=True
            )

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
            outcome = sync_organization_github_identity(
                organization_id=self.organization.id, github_org_login="acme-org", force=True
            )

        assert outcome.matcher_failed
        assert outcome.verified_members == 1
        assert outcome.proposed_members == 0
        assert outcome.proposed_roles == 0
        assert not RoleExternalReference.objects.filter(organization=self.organization).exists()
        assert not GitHubMemberMapping.objects.filter(organization=self.organization, github_login="jcymbal").exists()

    def test_on_demand_sync_bypasses_sandbox_cooldown_and_reports_progress(self) -> None:
        mark_org_sandbox_evaluated(self.organization.id, "acme-org")
        self.client.force_login(self.user)
        with patch.object(sync_organization_github_identity_task, "apply_async") as publish:
            sync_resp = self.client.post(self._api_url("sync/"))
            assert sync_resp.status_code == status.HTTP_200_OK
            assert sync_resp.json() == {"sync_queued": True, "skipped_missing_members_permission": False}
            self.client.post(self._api_url("sync/"))
        publish.assert_called_once()
        job = publish.call_args.kwargs
        assert job["kwargs"]["job"]
        assert job["kwargs"]["github_org"] == "acme-org"
        assert self.client.get(self._api_url()).json()["sync_status"] == "running"
        with (
            patch.object(GitHubIntegration, "list_teams", return_value=([], False)),
            patch.object(GitHubIntegration, "list_all_cached_repositories", return_value=[]),
        ):
            sync_organization_github_identity_task.apply(kwargs=job["kwargs"], task_id=job["task_id"]).get()
        assert self.client.get(self._api_url()).json()["sync_status"] == "succeeded"
        throttled = self.client.post(self._api_url("sync/"))
        assert throttled.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert 0 < int(throttled["Retry-After"]) <= 60

    def test_membership_webhooks_share_one_roster_read_and_queue_unknown_team(self) -> None:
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
                    received_at=datetime(2025, 1, 1, tzinfo=UTC),
                    context={"installation_id": "778899"},
                )
            )
        assert len(webhook_calls) == 1
        assert webhook_calls[0]["github_team_id"] == 4444

        with (
            patch.object(
                GitHubIntegration,
                "list_team_members_by_id",
                return_value={
                    "success": True,
                    "logins": ["oauth-eng", "new-hire-gh"],
                    "member_ids_by_login": {"oauth-eng": 5001, "new-hire-gh": 8888},
                },
            ) as read_roster,
            patch.object(sync_organization_github_identity_task, "apply_async") as publish,
        ):
            for _ in range(2):
                handle_github_identity_webhook(
                    installation_id="778899",
                    action="added",
                    github_org_login="acme-org",
                    github_team_id=4444,
                    github_team_slug="team-core",
                    github_team_name="Core",
                )
            publish.assert_called_once()
            job = publish.call_args.kwargs
            sync_organization_github_identity_task.apply(kwargs=job["kwargs"], task_id=job["task_id"]).get()
            read_roster.assert_called_once_with(4444)
            assert publish.call_count == 2
            assert publish.call_args.kwargs["kwargs"]["allow_sandbox"] is True
        assert list(RoleMembership.objects.filter(role=auto_role).values_list("user_id", flat=True)) == [
            self.oauth_user.id
        ]

    def test_incomplete_roster_preserves_only_its_team(self) -> None:
        roles = []
        refs = []
        for team_id in ("11", "12", "13"):
            role = Role.objects.create(organization=self.organization, name=f"Role {team_id}")
            RoleMembership.objects.create(role=role, user=self.user, organization_member=self.organization_membership)
            roles.append(role)
            refs.append(
                RoleExternalReference.objects.create(
                    organization=self.organization,
                    role=role,
                    provider="github",
                    provider_organization_id="acme-org",
                    provider_role_id=team_id,
                    provider_role_name=team_id,
                    sync_mode=RoleSyncMode.AUTO,
                )
            )
        with (
            patch.object(
                GitHubIntegration,
                "list_teams",
                return_value=([{"id": 11, "slug": "one"}, {"id": 12, "slug": "two"}], False),
            ),
            patch.object(
                GitHubIntegration,
                "list_team_members_by_id",
                side_effect=[
                    {"success": False, "status_code": 403},
                    {"success": True, "member_ids_by_login": {}, "logins": []},
                ],
            ),
        ):
            result = sync_organization_github_identity(
                organization_id=self.organization.id, github_org_login="acme-org", allow_sandbox=False
            )
        assert result.skipped_missing_members_permission
        for ref in refs:
            ref.refresh_from_db()
        assert [ref.orphaned_at is not None for ref in refs] == [False, False, True]
        assert [role.members.exists() for role in roles] == [True, False, False]

    def test_last_installation_removal_revokes_auto_grants(self) -> None:
        role = Role.objects.create(organization=self.organization, name="Support")
        RoleMembership.objects.create(role=role, user=self.user, organization_member=self.organization_membership)
        ref = RoleExternalReference.objects.create(
            organization=self.organization,
            role=role,
            provider="github",
            provider_organization_id="acme-org",
            provider_role_id="901",
            provider_role_name="Support",
            sync_mode=RoleSyncMode.AUTO,
        )
        other = Team.objects.create(organization=self.organization, name="Other project")
        IntegrationManager.github.oauth.create(other.pk, external_id="778899", config=self.integration.config)
        with patch.object(
            revoke_disconnected_github_role_memberships,
            "delay",
            side_effect=revoke_disconnected_github_role_memberships.run,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                IntegrationManager.github.oauth.delete(self.team.id, self.integration.id)
            assert role.members.filter(pk=self.user.pk).exists()
            with self.captureOnCommitCallbacks(execute=True):
                IntegrationManager.github.oauth.delete_by_external_id("778899")
        ref.refresh_from_db()
        assert ref.orphaned_at is not None
        assert not role.members.exists()

    def test_removal_webhook_applies_newer_roster_after_a_concurrent_reference_refresh(self) -> None:
        role = Role.objects.create(organization=self.organization, name="Support")
        RoleMembership.objects.create(role=role, user=self.user, organization_member=self.organization_membership)
        reference = RoleExternalReference.objects.create(
            organization=self.organization,
            role=role,
            provider="github",
            provider_organization_id="acme-org",
            provider_role_id="901",
            provider_role_slug="support",
            provider_role_name="Support",
            sync_mode=RoleSyncMode.AUTO,
        )
        with patch.object(sync_organization_github_identity_task, "apply_async") as publish:
            handle_github_identity_webhook(
                installation_id="778899",
                action="removed",
                github_org_login="acme-org",
                github_team_id=901,
                github_team_slug="support",
                github_team_name="Support",
            )
        job = publish.call_args.kwargs

        def roster(_team_id: int) -> dict:
            if read_roster.call_count == 1:
                reference.last_synced_at = timezone.now() - timedelta(minutes=1)
                reference.save(update_fields=["updated_at", "last_synced_at"])
            return {"success": True, "logins": [], "member_ids_by_login": {}}

        with patch.object(GitHubIntegration, "list_team_members_by_id", side_effect=roster) as read_roster:
            sync_organization_github_identity_task.apply(kwargs=job["kwargs"], task_id=job["task_id"]).get()
        read_roster.assert_called_once_with(901)
        assert not role.members.exists()
