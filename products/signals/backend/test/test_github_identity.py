import json
from datetime import timedelta
from uuid import uuid4

from posthog.test.base import APIBaseTest, BaseTest
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase
from django.utils import timezone

from rest_framework import status
from social_django.models import UserSocialAuth

from posthog.ingress.contracts import WebhookDelivery
from posthog.integrations import IntegrationManager
from posthog.models import Organization, OrganizationMembership, User
from posthog.models.integration import GitHubIntegration

from products.access_control.backend.models.role import Role, RoleMembership
from products.access_control.backend.models.role_external_reference import RoleExternalReference
from products.signals.backend.facade.github_identity import (
    IdentityMatchStatus,
    RoleSyncActionMode,
    apply_role_external_reference_sync,
    likely_github_login,
    likely_github_logins,
    likely_member,
    likely_members,
    likely_role,
    likely_roles,
    sync_organization_github_identity,
)
from products.signals.backend.github_identity.evidence import GitHubTeamDossier, GitHubUserDossier, PostHogRoleDossier
from products.signals.backend.github_identity.llm_matcher import (
    _LLMMemberDecision,
    _LLMTeamDecision,
    enforce_member_match_invariants,
    enforce_team_role_invariants,
)
from products.signals.backend.github_identity.triggers import (
    handle_github_identity_webhook,
    maybe_enqueue_member_github_mapping_for_active_user,
)
from products.signals.backend.models import GitHubMemberMapping
from products.signals.backend.webhook_consumers import _handle_github_identity_delivery


class TestIdentityMatcherInvariants(SimpleTestCase):
    def test_enforces_bipartite_uniqueness_and_negative_constraints(self) -> None:
        member_a = uuid4()
        member_b = uuid4()
        hallucinated = uuid4()
        users = [
            GitHubUserDossier(
                github_login="alice-gh",
                github_user_id=101,
                display_name="Alice",
                public_email=None,
                bio=None,
                company=None,
                team_slugs=("team-growth",),
                commit_count=12,
                top_areas=("products/growth",),
            ),
            GitHubUserDossier(
                github_login="alice-alt",
                github_user_id=102,
                display_name="Alice",
                public_email=None,
                bio=None,
                company=None,
                team_slugs=(),
                commit_count=2,
                top_areas=(),
            ),
            GitHubUserDossier(
                github_login="bob-gh",
                github_user_id=103,
                display_name="Bob",
                public_email=None,
                bio=None,
                company=None,
                team_slugs=(),
                commit_count=5,
                top_areas=(),
            ),
            GitHubUserDossier(
                github_login="contractor-gh",
                github_user_id=104,
                display_name="Contractor",
                public_email=None,
                bio=None,
                company=None,
                team_slugs=(),
                commit_count=1,
                top_areas=(),
            ),
        ]
        decisions = [
            _LLMMemberDecision(
                github_login="alice-gh",
                organization_member_id=member_a,
                confidence=0.94,
                reason="Commits in products/growth match Alice.",
            ),
            _LLMMemberDecision(
                github_login="alice-alt",
                organization_member_id=member_a,
                confidence=0.82,
                reason="Duplicate assignment to member_a.",
            ),
            _LLMMemberDecision(
                github_login="bob-gh",
                organization_member_id=member_b,
                confidence=0.91,
                reason="Matches Bob.",
            ),
            _LLMMemberDecision(
                github_login="contractor-gh",
                organization_member_id=hallucinated,
                confidence=0.99,
                reason="Hallucinated UUID.",
            ),
        ]

        resolutions = enforce_member_match_invariants(
            github_users=users,
            decisions=decisions,
            valid_member_ids=frozenset({member_a, member_b}),
            rejected_by_login={"bob-gh": frozenset({member_b})},
            evaluated_by_llm=True,
        )
        by_login = {r.github_login: r for r in resolutions}

        assert by_login["alice-gh"].organization_member_id == member_a
        assert "\u2014" not in by_login["alice-gh"].reason
        assert by_login["alice-alt"].organization_member_id is None
        assert by_login["bob-gh"].organization_member_id is None
        assert by_login["contractor-gh"].organization_member_id is None

    def test_enforces_team_role_threshold_and_valid_role_ids(self) -> None:
        role_id = uuid4()
        teams = [
            GitHubTeamDossier(
                provider_organization_id="posthog",
                provider_role_id="10",
                slug="team-cymbal",
                name="Team Cymbal",
                description="",
                owned_paths=("products/error_tracking/**",),
                member_logins=("alice",),
                top_commit_areas=("products/error_tracking",),
                matched_member_ids=(),
            ),
            GitHubTeamDossier(
                provider_organization_id="posthog",
                provider_role_id="11",
                slug="team-brand-new",
                name="Brand New",
                description="",
                owned_paths=(),
                member_logins=(),
                top_commit_areas=(),
                matched_member_ids=(),
            ),
        ]
        decisions = [
            _LLMTeamDecision(
                provider_organization_id="posthog",
                slug="team-cymbal",
                matched_role_id=role_id,
                preferred_new_role_name="Team Cymbal",
                confidence=0.93,
                reason="Owns products/error_tracking/** and matches Error Tracking.",
            ),
            _LLMTeamDecision(
                provider_organization_id="posthog",
                slug="team-brand-new",
                matched_role_id=uuid4(),
                preferred_new_role_name="Brand New",
                confidence=0.95,
                reason="Invalid role id should fall back to creating a new role.",
            ),
        ]
        valid_roles = {
            role_id: PostHogRoleDossier(role_id=role_id, name="Error Tracking", member_ids=(), member_names=())
        }

        resolutions = enforce_team_role_invariants(teams=teams, decisions=decisions, valid_roles=valid_roles)
        assert resolutions[0].matched_role_id == role_id
        assert resolutions[1].matched_role_id is None
        assert resolutions[1].preferred_new_role_name == "Brand New"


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

        advisory_member = likely_member(
            "bob-proposed",
            team_id=self.team.id,
            include_proposed=True,
        )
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
            provider_organization_id="posthog",
            provider_role_id="100",
            provider_role_slug="team-cymbal",
            provider_role_name="Legacy Cymbal",
            sync_mode=RoleExternalReference.SyncMode.AUTO,
            orphaned_at=timezone.now(),
        )
        RoleExternalReference.objects.create(
            organization=self.organization,
            role=active_role,
            provider="github",
            provider_organization_id="posthog",
            provider_role_id="200",
            provider_role_slug="team-cymbal-v2",
            provider_role_name="Team Cymbal",
            sync_mode=RoleExternalReference.SyncMode.PROPOSED,
            match_reason="Owns products/error_tracking.",
        )

        assert (
            likely_role("@posthog/team-cymbal-v2", organization_id=self.organization.id, include_proposed=False) is None
        )
        proposed_role = likely_role(
            "@posthog/team-cymbal-v2", organization_id=self.organization.id, include_proposed=True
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
                "account": {"name": "PostHog", "type": "Organization"},
                "installation_id": 778899,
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

    def test_sync_seeds_oauth_proposes_llm_matches_and_preserves_existing_roles(self) -> None:
        existing_role = Role.objects.create(name="Error Tracking", organization=self.organization)
        stale_role = Role.objects.create(name="Old Squad", organization=self.organization)
        stale_ref = RoleExternalReference.objects.create(
            organization=self.organization,
            role=stale_role,
            provider="github",
            provider_organization_id="posthog",
            provider_role_id="901",
            provider_role_slug="team-retired",
            provider_role_name="Team Retired",
            sync_mode=RoleExternalReference.SyncMode.AUTO,
            role_created_by_sync=True,
        )

        member_llm_json = json.dumps(
            {
                "matches": [
                    {
                        "github_login": "jcymbal",
                        "organization_member_id": str(self.unlinked_membership.id),
                        "confidence": 0.96,
                        "reason": "Commits in products/error_tracking match Jane Cymbal.",
                    }
                ]
            }
        )
        team_llm_json = json.dumps(
            {
                "teams": [
                    {
                        "provider_organization_id": "posthog",
                        "slug": "team-cymbal",
                        "matched_role_id": str(existing_role.id),
                        "preferred_new_role_name": "Team Cymbal",
                        "confidence": 0.94,
                        "reason": "Owns products/error_tracking and matches Error Tracking.",
                    },
                    {
                        "provider_organization_id": "posthog",
                        "slug": "team-workflows",
                        "matched_role_id": None,
                        "preferred_new_role_name": "Workflows",
                        "confidence": 0.0,
                        "reason": "",
                    },
                ]
            }
        )

        def fake_list_team_members(_gh: object, _org: str, slug: str) -> dict[str, object]:
            if slug == "team-cymbal":
                return {"success": True, "logins": ["oauth-eng", "jcymbal"]}
            return {"success": True, "logins": ["oauth-eng", "jcymbal", "dependabot[bot]"]}

        def fake_llm(*, stage: str, **_kwargs: object) -> str:
            return member_llm_json if stage == "github_member_mapping" else team_llm_json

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
            patch.object(GitHubIntegration, "list_team_members", autospec=True, side_effect=fake_list_team_members),
            patch.object(GitHubIntegration, "list_all_cached_repositories", return_value=[]),
            patch(
                "products.signals.backend.github_identity.service.fetch_github_user_profiles",
                return_value={"jcymbal": {"id": 6002, "name": "Jane Cymbal", "email": None}},
            ),
            patch(
                "products.signals.backend.github_identity.llm_matcher._call_structured_anthropic",
                side_effect=fake_llm,
            ),
        ):
            outcome = sync_organization_github_identity(organization_id=self.organization.id, interactive=True)

        assert outcome.verified_members == 1
        assert outcome.proposed_members == 1
        assert outcome.proposed_roles == 1
        assert outcome.created_roles == 1
        assert outcome.orphaned_references == 1

        # Pre-existing Error Tracking role gets a PROPOSED reference and zero silent RoleMembership mutations.
        cymbal_ref = RoleExternalReference.objects.get(organization=self.organization, provider_role_id="1001")
        assert cymbal_ref.role_id == existing_role.id
        assert cymbal_ref.sync_mode == RoleExternalReference.SyncMode.PROPOSED
        assert not cymbal_ref.role_created_by_sync
        assert cymbal_ref.match_reason == "Owns products/error_tracking and matches Error Tracking."
        assert RoleMembership.objects.filter(role=existing_role).count() == 0

        # Newly created Workflows role is AUTO-synced, and includes ONLY verified/confirmed members (not unconfirmed proposed jcymbal).
        workflows_ref = RoleExternalReference.objects.get(organization=self.organization, provider_role_id="1002")
        assert workflows_ref.sync_mode == RoleExternalReference.SyncMode.AUTO
        assert workflows_ref.role_created_by_sync
        assert list(RoleMembership.objects.filter(role_id=workflows_ref.role_id).values_list("user_id", flat=True)) == [
            self.oauth_user.id
        ]

        # Deleted GitHub team marks reference orphaned while preserving the PostHog role.
        stale_ref.refresh_from_db()
        assert stale_ref.orphaned_at is not None
        assert Role.objects.filter(id=stale_role.id).exists()

        # Jane sees her proposed mapping via pending_self, confirms it, and apply_role_sync now includes her!
        self.client.force_login(self.unlinked_user)
        pending_resp = self.client.get(self._api_url("pending_self/"))
        assert pending_resp.status_code == status.HTTP_200_OK
        mapping_id = pending_resp.json()["mapping"]["id"]
        assert pending_resp.json()["mapping"]["github_login"] == "jcymbal"

        confirm_resp = self.client.post(self._api_url(f"{mapping_id}/confirm/"))
        assert confirm_resp.status_code == status.HTTP_200_OK
        assert confirm_resp.json()["status"] == "confirmed"

        # Non-admin cannot trigger org sync or apply role sync.
        forbidden_sync = self.client.post(self._api_url("sync/"))
        assert forbidden_sync.status_code == status.HTTP_403_FORBIDDEN

        # Admin applies "auto" sync on Team Cymbal; both oauth_user and newly confirmed Jane join Error Tracking.
        self.client.force_login(self.user)
        with patch.object(
            GitHubIntegration,
            "list_team_members",
            return_value={"success": True, "logins": ["oauth-eng", "jcymbal"]},
        ):
            applied = apply_role_external_reference_sync(
                organization_id=self.organization.id,
                reference_id=cymbal_ref.id,
                mode=RoleSyncActionMode.AUTO,
            )
        assert applied.sync_mode == "auto"
        assert set(RoleMembership.objects.filter(role=existing_role).values_list("user_id", flat=True)) == {
            self.oauth_user.id,
            self.unlinked_user.id,
        }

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

        # Regular member cannot reject someone else's mapping or another org's mapping.
        coworker = User.objects.create_and_join(self.organization, "coworker@example.com", None)
        self.client.force_login(coworker)
        assert self.client.post(self._api_url(f"{own_mapping.id}/reject/")).status_code == status.HTTP_404_NOT_FOUND
        assert self.client.post(self._api_url(f"{other_mapping.id}/reject/")).status_code == status.HTTP_404_NOT_FOUND

        # Jane rejects her own proposal -> status becomes unmatched and her membership UUID is recorded in rejected_organization_member_ids.
        self.client.force_login(self.unlinked_user)
        reject_resp = self.client.post(self._api_url(f"{own_mapping.id}/reject/"))
        assert reject_resp.status_code == status.HTTP_200_OK
        own_mapping.refresh_from_db()
        assert own_mapping.status == GitHubMemberMapping.Status.UNMATCHED
        assert own_mapping.organization_member_id is None
        assert own_mapping.rejected_organization_member_ids == [self.unlinked_membership.id]

        # Admin can manually link any GitHub login to Jane even without OAuth or commits.
        self.client.force_login(self.user)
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

    def test_slug_reuse_after_team_deletion_does_not_rebind_orphaned_numeric_reference(self) -> None:
        old_role = Role.objects.create(name="Growth", organization=self.organization)
        orphaned_ref = RoleExternalReference.objects.create(
            organization=self.organization,
            role=old_role,
            provider="github",
            provider_organization_id="posthog",
            provider_role_id="1002",
            provider_role_slug="growth",
            provider_role_name="Growth",
            sync_mode=RoleExternalReference.SyncMode.AUTO,
            role_created_by_sync=True,
            orphaned_at=timezone.now() - timedelta(days=1),
        )

        with (
            patch.object(
                GitHubIntegration,
                "list_teams",
                return_value=([{"id": 3001, "slug": "growth", "name": "New Growth", "description": ""}], False),
            ),
            patch.object(GitHubIntegration, "list_team_members", return_value={"success": True, "logins": []}),
            patch.object(GitHubIntegration, "list_all_cached_repositories", return_value=[]),
            patch(
                "products.signals.backend.github_identity.llm_matcher._call_structured_anthropic",
                return_value=json.dumps(
                    {
                        "teams": [
                            {
                                "provider_organization_id": "posthog",
                                "slug": "growth",
                                "matched_role_id": None,
                                "preferred_new_role_name": "New Growth",
                                "confidence": 0.0,
                                "reason": "",
                            }
                        ]
                    }
                ),
            ),
        ):
            sync_organization_github_identity(organization_id=self.organization.id, interactive=True)

        orphaned_ref.refresh_from_db()
        assert orphaned_ref.orphaned_at is not None
        assert orphaned_ref.provider_role_id == "1002"
        new_ref = RoleExternalReference.objects.get(organization=self.organization, provider_role_id="3001")
        assert new_ref.role_id != old_role.id
        assert new_ref.provider_role_slug == "growth"

    def test_llm_failure_does_not_create_duplicate_roles_when_unmapped_roles_exist(self) -> None:
        Role.objects.create(name="Error Tracking", organization=self.organization)
        with (
            patch.object(
                GitHubIntegration,
                "list_teams",
                return_value=([{"id": 1001, "slug": "team-cymbal", "name": "Team Cymbal", "description": ""}], False),
            ),
            patch.object(GitHubIntegration, "list_team_members", return_value={"success": True, "logins": ["jcymbal"]}),
            patch.object(GitHubIntegration, "list_all_cached_repositories", return_value=[]),
            patch(
                "products.signals.backend.github_identity.service.fetch_github_user_profiles",
                return_value={"jcymbal": {"id": 6002, "name": "Jane Cymbal", "email": None}},
            ),
            patch(
                "products.signals.backend.github_identity.llm_matcher._call_structured_anthropic",
                side_effect=RuntimeError("gateway timeout"),
            ),
        ):
            outcome = sync_organization_github_identity(organization_id=self.organization.id, interactive=True)

        assert outcome.verified_members == 1
        assert outcome.proposed_members == 0
        assert outcome.created_roles == 0
        assert outcome.proposed_roles == 0
        assert not RoleExternalReference.objects.filter(organization=self.organization).exists()
        assert not GitHubMemberMapping.objects.filter(organization=self.organization, github_login="jcymbal").exists()

    def test_event_triggers_for_role_creation_active_user_and_team_membership_webhook(self) -> None:
        enqueued_orgs: list[str] = []

        def record_apply_async(*, kwargs: dict[str, str], **_rest: object) -> None:
            enqueued_orgs.append(kwargs["organization_id"])

        with patch(
            "products.signals.backend.tasks.sync_organization_github_identity_task.apply_async",
            side_effect=record_apply_async,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                Role.objects.create(name="Brand New Role", organization=self.organization)

        assert enqueued_orgs == [str(self.organization.id)]
        cache.clear()

        # Active user without GitHub linked triggers debounced evaluation once per cooldown window; OAuth user does not.
        with patch(
            "products.signals.backend.tasks.sync_organization_github_identity_task.apply_async",
            side_effect=record_apply_async,
        ):
            assert not maybe_enqueue_member_github_mapping_for_active_user(
                team_id=self.team.id, user_id=self.oauth_user.id
            )
            assert maybe_enqueue_member_github_mapping_for_active_user(
                team_id=self.team.id, user_id=self.unlinked_user.id
            )
            cache.delete(f"signals:github_identity:sync_debounce:{self.organization.id}")
            assert not maybe_enqueue_member_github_mapping_for_active_user(
                team_id=self.team.id, user_id=self.unlinked_user.id
            )

        # Webhook consumer dispatches membership.added with member_login and resolves the newly added handle.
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
                        "organization": {"login": "PostHog"},
                        "installation": {"id": 778899},
                    },
                    received_at=timezone.now(),
                    context={"installation_id": "778899"},
                )
            )
        assert len(webhook_calls) == 1
        assert webhook_calls[0]["member_login"] == "new-hire-gh"

        with (
            patch.object(
                GitHubIntegration,
                "list_team_members",
                return_value={"success": True, "logins": ["new-hire-gh"]},
            ),
            patch.object(GitHubIntegration, "list_all_cached_repositories", return_value=[]),
            patch(
                "products.signals.backend.github_identity.service.fetch_github_user_profiles",
                return_value={"new-hire-gh": {"id": 8888, "name": "Jane Cymbal", "email": "jane@example.com"}},
            ),
            patch(
                "products.signals.backend.github_identity.llm_matcher._call_structured_anthropic",
                side_effect=[
                    json.dumps(
                        {
                            "matches": [
                                {
                                    "github_login": "new-hire-gh",
                                    "organization_member_id": str(self.unlinked_membership.id),
                                    "confidence": 0.97,
                                    "reason": "Public email matches Jane Cymbal.",
                                }
                            ]
                        }
                    ),
                    json.dumps(
                        {
                            "teams": [
                                {
                                    "provider_organization_id": "posthog",
                                    "slug": "team-core",
                                    "matched_role_id": None,
                                    "preferred_new_role_name": "Core",
                                    "confidence": 0.0,
                                    "reason": "",
                                }
                            ]
                        }
                    ),
                ],
            ),
        ):
            handle_github_identity_webhook(
                installation_id="778899",
                action="added",
                github_org_login="PostHog",
                github_team_id=4444,
                github_team_slug="team-core",
                github_team_name="Core",
                member_login="new-hire-gh",
            )

        proposed = GitHubMemberMapping.objects.get(organization=self.organization, github_login="new-hire-gh")
        assert proposed.status == GitHubMemberMapping.Status.PROPOSED
        assert proposed.organization_member_id == self.unlinked_membership.id
