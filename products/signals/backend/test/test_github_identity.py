import json
from collections.abc import Mapping
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import time_machine
from posthog.test.base import APIBaseTest, BaseTest
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.db import transaction
from django.db.models import F
from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework import status
from social_django.models import UserSocialAuth

from posthog.constants import AvailableFeature
from posthog.dbrouter import ReplicaRouter
from posthog.egress.github.transport import GitHubEgressBudgetExhausted, GitHubRateLimitError
from posthog.ingress.contracts import WebhookDelivery
from posthog.integrations import IntegrationManager
from posthog.integrations.testing import fake_integrations_backend
from posthog.models import OAuthApplication, Organization, OrganizationMembership, Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.integration import GitHubIntegration
from posthog.models.oauth import OAuthAccessToken
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.paging import Page, PageRequest
from posthog.service_accounts.operations import create_service_account

from products.access_control.backend.facade import api as access_control
from products.access_control.backend.facade.contracts import ExternalRoleReference, RoleSyncMode
from products.access_control.backend.facade.testing import (
    add_role_member,
    create_access_control,
    create_external_role_reference,
    create_role,
    role_membership_id,
)
from products.signals.backend.facade.github_identity import (
    GitHubRoleSourceBusy,
    IdentityMatchStatus,
    guard_github_role_source_disconnect,
    likely_github_login,
    likely_github_logins,
    likely_member,
    likely_members,
    likely_role,
    likely_roles,
    list_github_member_mappings,
    review_member_mapping,
)
from products.signals.backend.github_identity.contracts import (
    AgentMemberDecision,
    AgentTeamDecision,
    GitHubIdentityAgentOutput,
    GitHubMemberMappingRecord,
)
from products.signals.backend.github_identity.oauth_sync import seed_verified_oauth_member_mappings
from products.signals.backend.github_identity.sandbox_matcher import (
    GitHubTeamSnapshot,
    PostHogRoleContext,
    build_organization_member_contexts,
    enforce_member_match_invariants,
    enforce_team_role_invariants,
)
from products.signals.backend.github_identity.service import (
    is_org_sandbox_on_cooldown,
    mark_org_sandbox_evaluated,
    sync_matched_team_reference,
    sync_organization_github_identity,
)
from products.signals.backend.github_identity.triggers import handle_github_identity_webhook
from products.signals.backend.models import GitHubMemberMapping
from products.signals.backend.quota import SelfDrivingQuotaGate
from products.signals.backend.tasks import repair_disconnected_github_role_sources, sync_all_github_identity_mappings
from products.signals.backend.test.test_github_identity_scheduler import queued_github_syncs
from products.signals.backend.webhook_consumers import _handle_github_identity_delivery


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
            AgentMemberDecision(github_login="invented-login", organization_member_id=member_c, confidence=1.0),
            AgentMemberDecision(
                github_login="verified-oauth",
                organization_member_id=member_b,
                confidence=0.99,
                reason="Excluded OAuth login must be ignored.",
            ),
        ]

        resolutions = enforce_member_match_invariants(
            candidate_logins=["alice-gh", "alice-alt", "bob-gh", "contractor-gh"],
            contributor_logins=frozenset({"repo-committer"}),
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
        assert "invented-login" not in by_login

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

        active_role_id = create_role(name="Error Tracking", organization_id=self.organization.id)
        orphaned_role_id = create_role(name="Legacy Error Tracking", organization_id=self.organization.id)
        create_external_role_reference(
            organization_id=self.organization.id,
            role_id=orphaned_role_id,
            provider="github",
            provider_organization_id="acme-org",
            provider_role_id="100",
            provider_role_slug="team-cymbal",
            provider_role_name="Legacy Cymbal",
            sync_mode=RoleSyncMode.AUTO,
            orphaned_at=datetime(2025, 1, 1, tzinfo=UTC),
        )
        create_external_role_reference(
            organization_id=self.organization.id,
            role_id=active_role_id,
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
        assert proposed_role.id == active_role_id
        assert proposed_role.status == IdentityMatchStatus.PROPOSED
        assert proposed_role.match_reason == "Owns products/error_tracking."

        assert (
            likely_role("@acme-org/team-cymbal", organization_id=self.organization.id, include_proposed=False) is None
        )
        batch_roles = likely_roles(["team-cymbal", "@acme-org/100", "100", "team-cymbal-v2"], team_id=self.team.id)
        assert batch_roles == {"team-cymbal-v2": proposed_role}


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

    def _reload_reference(self, reference: ExternalRoleReference) -> ExternalRoleReference:
        return access_control.get_external_role_reference(
            organization_id=self.organization.pk, reference_id=reference.id
        )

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
        role_id = create_role(name="Core", organization_id=self.organization.id)
        create_external_role_reference(
            organization_id=self.organization.id,
            provider="github",
            provider_organization_id="acme-org",
            provider_role_id="1001",
            provider_role_slug="core",
            provider_role_name="Core",
            role_id=role_id,
            sync_mode=RoleSyncMode.AUTO,
        )
        with (
            patch.object(GitHubIntegration, "list_team_page", return_value=[{"id": 1001, "slug": "core"}]),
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
        assert access_control.valid_role_member_user_ids(role_id=role_id) == [self.oauth_user.id]

    def test_sandbox_sync_seeds_oauth_proposes_matches_and_preserves_existing_roles(self) -> None:
        namesake = User.objects.create_and_join(
            self.organization, "namesake@example.com", None, first_name="JANE", last_name="Cymbal"
        )
        namesake_membership = OrganizationMembership.objects.get(organization=self.organization, user=namesake)
        existing_role_id = create_role(name="Error Tracking", organization_id=self.organization.id)
        stale_role_id = create_role(name="Old Squad", organization_id=self.organization.id)
        stale_ref = create_external_role_reference(
            organization_id=self.organization.id,
            role_id=stale_role_id,
            provider="github",
            provider_organization_id="acme-org",
            provider_role_id="901",
            provider_role_slug="team-retired",
            provider_role_name="Team Retired",
            sync_mode=RoleSyncMode.AUTO,
        )

        with (
            patch("products.signals.backend.github_identity.service._MAX_TEAM_PAGES", 1),
            patch("products.signals.backend.github_identity.service._TEAM_PAGE_SIZE", 1),
            patch.object(GitHubIntegration, "list_team_page", return_value=[{"id": 3002, "slug": "other"}]),
            patch.object(
                GitHubIntegration,
                "list_team_members_by_id",
                return_value={"success": True, "logins": [], "member_ids_by_login": {}},
            ),
        ):
            sync_organization_github_identity(
                organization_id=self.organization.id, github_org_login="acme-org", allow_sandbox=False
            )
        assert self._reload_reference(stale_ref).orphaned_at is None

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
                    matched_role_id=existing_role_id,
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
                "list_team_page",
                return_value=[
                    {"id": 1001, "slug": "team-cymbal", "name": "Team Cymbal", "description": "Error tracking"},
                    {"id": 1002, "slug": "team-workflows", "name": "Workflows", "description": "CDP workflows"},
                ],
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
                "products.signals.backend.github_identity.sandbox_matcher.resolve_repository_ownership_evidence",
                return_value=[
                    {
                        "repository": "acme-org/monorepo",
                        "revision": "a" * 40,
                        "path": "products/errors/api.py",
                        "source": "CODEOWNERS",
                        "owners": ["@acme-org/team-cymbal"],
                    }
                ],
            ),
            patch.object(
                GitHubIntegration,
                "api_request",
                return_value=MagicMock(
                    status_code=200,
                    json=lambda: [
                        {
                            "sha": sha,
                            "author": {"login": "jcymbal", "type": "User"},
                            "commit": {"author": {"name": "Jane", "email": self.unlinked_user.email.upper()}},
                        }
                        for sha in ["b" * 40, "c" * 40, "b" * 40]
                    ],
                ),
            ),
            patch(
                "products.signals.backend.github_identity.sandbox_matcher.open_repository_history",
                return_value=nullcontext(MagicMock(repositories=("acme-org/monorepo",))),
            ),
            patch(
                "products.signals.backend.github_identity.sandbox_matcher.run_history_agent", return_value=agent_output
            ) as run_agent,
        ):
            outcome = sync_organization_github_identity(
                organization_id=self.organization.id, github_org_login="acme-org", force=True
            )

        evidence = run_agent.call_args.kwargs["evidence"]
        assert evidence.commit_logins == {
            ("acme-org/monorepo", "b" * 40): "jcymbal",
            ("acme-org/monorepo", "c" * 40): "jcymbal",
        }
        assert evidence.shared_name_members == {str(self.unlinked_membership.id), str(namesake_membership.id)}
        assert evidence.exact_email_members == {"jcymbal": str(self.unlinked_membership.id)}
        model_input = run_agent.call_args.kwargs["matching_inputs"]
        assert self.unlinked_user.email not in model_input
        payload = json.loads(model_input)
        assert payload["repositories"] == ["acme-org/monorepo"]
        assert payload["commit_attributions"] == [
            {
                "repository": "acme-org/monorepo",
                "login": "jcymbal",
                "sha": sha,
                "name": "Jane",
                "email_matches": [str(self.unlinked_membership.id)],
            }
            for sha in ["b" * 40, "c" * 40]
        ]
        ownership = payload["resolved_ownership"]
        assert [(entry["path"], entry["owners"]) for entry in ownership] == [
            ("products/errors/api.py", ["@acme-org/team-cymbal"])
        ]

        assert outcome.verified_members == 1
        assert likely_member("installation-actor", organization_id=self.organization.id) is None
        assert outcome.proposed_members == 1
        assert outcome.proposed_roles == 1
        assert outcome.orphaned_references == 1

        references = {
            ref.provider_role_id: ref
            for ref in access_control.list_external_role_references(organization_id=self.organization.id)
        }
        assert set(references) == {"901", "1001"}
        cymbal_ref = references["1001"]
        assert cymbal_ref.role_id == existing_role_id
        assert cymbal_ref.sync_mode == RoleSyncMode.PROPOSED
        assert cymbal_ref.match_reason == "Owns products/error_tracking and matches Error Tracking."
        assert access_control.valid_role_member_user_ids(role_id=existing_role_id) == []
        assert references["901"].orphaned_at is not None
        assert {role.id for role in access_control.list_organization_roles(organization_id=self.organization.id)} == {
            existing_role_id,
            stale_role_id,
        }

    def test_role_sync_requires_current_oauth_account_or_admin_approval(self) -> None:
        existing_role_id = create_role(name="Engineers", organization_id=self.organization.id)
        cymbal_ref = create_external_role_reference(
            organization_id=self.organization.id,
            role_id=existing_role_id,
            provider="github",
            provider_organization_id="acme-org",
            provider_role_id="1001",
            provider_role_slug="team-cymbal",
            provider_role_name="Cymbal",
            sync_mode=RoleSyncMode.PROPOSED,
        )
        service_member = create_service_account(self.organization, name="Builds")
        service_grant_id = add_role_member(
            role_id=existing_role_id, user_id=service_member.user_id, organization_member_id=service_member.id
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
            payload["updated_at"] = self._reload_reference(cymbal_ref).updated_at.isoformat()
            response = self.client.post(self._api_url("apply_role_sync/"), payload)
            assert response.status_code == status.HTTP_204_NO_CONTENT
            members = set(access_control.valid_role_member_user_ids(role_id=existing_role_id))
            assert role_membership_id(role_id=existing_role_id, user_id=service_member.user_id) == service_grant_id
            return members - {service_member.user_id}

        roster: dict[str, object] = {
            "success": True,
            "logins": ["oauth-eng", "jcymbal"],
            "member_ids_by_login": {"oauth-eng": 5001, "jcymbal": 5002},
        }
        for error, expected_status in (
            (GitHubRateLimitError("rate limited", retry_after=75), status.HTTP_429_TOO_MANY_REQUESTS),
            (GitHubEgressBudgetExhausted("budget exhausted"), status.HTTP_503_SERVICE_UNAVAILABLE),
        ):
            with patch.object(GitHubIntegration, "list_team_members_by_id", side_effect=error):
                limited = self.client.post(self._api_url("apply_role_sync/"), payload)
            assert limited.status_code == expected_status
            if expected_status == status.HTTP_429_TOO_MANY_REQUESTS:
                assert limited["Retry-After"] == "75"
        cymbal_ref = self._reload_reference(cymbal_ref)
        assert cymbal_ref.sync_mode == RoleSyncMode.PROPOSED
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

    @parameterized.expand([("reject", "once"), ("oauth", "auto")])
    def test_manual_sync_rereads_identity_after_an_approval_is_removed(self, change: str, mode: str) -> None:
        reference = self._auto_linked_team_with_member(901, "support")
        add_role_member(
            role_id=reference.role_id, user_id=self.unlinked_user.pk, organization_member_id=self.unlinked_membership.pk
        )
        mapping = GitHubMemberMapping.objects.create(
            organization=self.organization,
            organization_member=self.unlinked_membership,
            github_login="reviewer",
            github_user_id=900,
            status=GitHubMemberMapping.Status.CONFIRMED,
            role_sync_approved_by=self.user,
        )

        def change_during_roster_read(_team_id: int) -> dict:
            if change == "reject":
                review_member_mapping(
                    organization_id=self.organization.id,
                    mapping_id=mapping.pk,
                    organization_member_id=self.unlinked_membership.pk,
                    actor_user=self.user,
                    confirm=False,
                )
            else:
                UserSocialAuth.objects.create(
                    user=self.user, provider="github", uid="900", extra_data={"login": "reviewer"}
                )
                seed_verified_oauth_member_mappings(self.organization.id)
            assert access_control.valid_role_member_user_ids(role_id=reference.role_id) == [self.user.pk]
            return {"success": True, "logins": ["reviewer"], "member_ids_by_login": {"reviewer": 900}}

        with patch.object(GitHubIntegration, "list_team_members_by_id", side_effect=change_during_roster_read):
            response = self.client.post(
                self._api_url("apply_role_sync/"),
                {
                    "reference_id": str(reference.id),
                    "updated_at": reference.updated_at.isoformat(),
                    "mode": mode,
                },
            )
        assert response.status_code == status.HTTP_204_NO_CONTENT, response.content
        assert access_control.valid_role_member_user_ids(role_id=reference.role_id) == (
            [self.user.pk] if change == "oauth" else []
        )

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

        role_id = self._auto_linked_team_with_member(901, "support").role_id
        add_role_member(
            role_id=role_id, user_id=self.unlinked_user.pk, organization_member_id=self.unlinked_membership.pk
        )

        self.client.force_login(self.unlinked_user)
        for action in ("confirm", "reject"):
            assert (
                self.client.post(self._api_url(f"{mapping.id}/{action}/"), review).status_code
                == status.HTTP_404_NOT_FOUND
            )
        mapping.refresh_from_db()
        assert mapping.role_sync_approved_by_id == self.user.id

        assert set(access_control.valid_role_member_user_ids(role_id=role_id)) == {self.user.pk, self.unlinked_user.pk}

        self.client.force_login(other_admin)
        with patch.object(GitHubIntegration, "get_user_id_by_login", return_value=947):
            moved = self.client.post(
                self._api_url(),
                {"github_login": mapping.github_login, "organization_member_id": str(self.organization_membership.id)},
            )
            assert moved.status_code == status.HTTP_200_OK
        assert access_control.valid_role_member_user_ids(role_id=role_id) == [self.user.pk]
        assert self.client.delete(self._api_url(f"{mapping.id}/")).status_code == status.HTTP_204_NO_CONTENT

        assert not access_control.valid_role_member_user_ids(role_id=role_id)

        def history(member_id: UUID) -> list[Mapping[str, object]]:
            logs = ActivityLog.objects.filter(
                organization_id=self.organization.id,
                scope="OrganizationMembership",
                item_id=str(member_id),
                detail__changes__0__field="github_role_sync_approval",
            ).order_by("created_at", "id")
            return list(
                logs.values("user_id", before=F("detail__changes__0__before"), after=F("detail__changes__0__after"))
            )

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
            {"user_id": self.user.id, "before": None, "after": original},
            {"user_id": other_admin.id, "before": original, "after": None},
        ]
        assert history(self.organization_membership.id) == [
            {"user_id": other_admin.id, "before": None, "after": reassigned},
            {"user_id": other_admin.id, "before": reassigned, "after": None},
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

        GitHubMemberMapping.objects.create(
            organization=self.organization, organization_member=self.unlinked_membership, github_login="hidden-member"
        )
        self.client.force_login(self.oauth_user)
        hidden = self.client.get(self._api_url(), {"search": "hidden-member"}).json()
        assert hidden["count"] == 0
        assert hidden["mappings"] == []

    def test_mapping_pages_preserve_status_order_and_search_the_entire_visible_directory(self) -> None:
        GitHubMemberMapping.objects.bulk_create(
            GitHubMemberMapping(
                organization=self.organization,
                organization_member=self.organization_membership,
                github_login=f"candidate-{i:03d}",
                status=GitHubMemberMapping.Status.PROPOSED,
            )
            for i in range(201)
        )
        GitHubMemberMapping.objects.create(
            organization=self.organization,
            organization_member=self.unlinked_membership,
            github_login="z-verified",
            status=GitHubMemberMapping.Status.VERIFIED,
        )
        GitHubMemberMapping.objects.create(
            organization=self.organization,
            organization_member=self.unlinked_membership,
            github_login="a-confirmed",
            status=GitHubMemberMapping.Status.CONFIRMED,
        )
        self.client.force_login(self.user)
        bounded = self.client.get(self._api_url(), {"limit": 9999}).json()
        assert bounded["count"] == 203
        assert len(bounded["mappings"]) == 200
        assert [row["github_login"] for row in bounded["mappings"][:3]] == [
            "z-verified",
            "a-confirmed",
            "candidate-000",
        ]
        last = self.client.get(self._api_url(), {"limit": 10, "offset": 200}).json()
        assert [row["github_login"] for row in last["mappings"]] == ["candidate-198", "candidate-199", "candidate-200"]
        for search in ("jAnE cymBal", self.unlinked_user.email):
            searched = self.client.get(self._api_url(), {"limit": "1", "offset": "1", "search": search}).json()
            assert searched["count"] == 2
            assert [row["github_login"] for row in searched["mappings"]] == ["a-confirmed"]
        handle = self.client.get(self._api_url(), {"search": "@Candidate-200"}).json()
        assert handle["count"] == 1
        assert handle["mappings"][0]["github_login"] == "candidate-200"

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

    @time_machine.travel("2025-11-05T00:00:00Z", tick=False)
    def test_project_oauth_token_cannot_list_organization_mappings(self) -> None:
        application = OAuthApplication.objects.create(
            name="Mapping reader",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm=OAuthApplication.RS256_ALGORITHM,
        )
        token = OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token="pha_example_mapping_reader",
            scope="inbox:read organization:read",
            scoped_teams=[self.team.pk],
            expires=datetime(2025, 11, 5, 1, tzinfo=UTC),
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")
        assert self.client.get(self._api_url()).status_code == status.HTTP_403_FORBIDDEN
        token.scoped_teams = []
        token.save()
        assert self.client.get(self._api_url()).status_code == status.HTTP_200_OK

    def test_programmatic_org_mappings_require_organization_scopes(self) -> None:
        token = generate_random_token_personal()
        key = PersonalAPIKey.objects.create(
            label="GitHub mappings",
            user=self.user,
            secure_value=hash_key_value(token),
            scopes=["inbox:read", "inbox:write"],
        )
        self.client.logout()
        data = {"github_login": "manual-user", "organization_member_id": str(self.unlinked_membership.id)}
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        assert self.client.get(self._api_url()).status_code == status.HTTP_403_FORBIDDEN
        assert self.client.post(self._api_url(), data).status_code == status.HTTP_403_FORBIDDEN
        assert self.client.post(self._api_url("sync/")).status_code == status.HTTP_403_FORBIDDEN
        key.scopes = ["inbox:read", "organization:read", "inbox:write", "organization:write"]
        key.scoped_teams = [self.team.id]
        key.save()
        assert self.client.get(self._api_url()).status_code == status.HTTP_403_FORBIDDEN
        assert self.client.post(self._api_url(), data).status_code == status.HTTP_403_FORBIDDEN
        key.scoped_teams = []
        key.save()
        assert self.client.get(self._api_url()).status_code == status.HTTP_200_OK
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

        reference = create_external_role_reference(
            organization_id=self.organization.id,
            role_id=create_role(organization_id=self.organization.id, name="Support"),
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
        old_role_id = create_role(name="Growth", organization_id=self.organization.id)
        orphaned_ref = create_external_role_reference(
            organization_id=self.organization.id,
            role_id=old_role_id,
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
                "list_team_page",
                return_value=[{"id": 3001, "slug": "growth", "name": "New Growth", "description": ""}],
            ),
            patch.object(
                GitHubIntegration,
                "list_team_members_by_id",
                return_value={"success": True, "logins": [], "member_ids_by_login": {}},
            ),
            patch.object(GitHubIntegration, "list_all_cached_repositories", return_value=[]),
            patch(
                "products.signals.backend.github_identity.sandbox_matcher.run_history_agent", return_value=agent_output
            ),
        ):
            sync_organization_github_identity(
                organization_id=self.organization.id, github_org_login="acme-org", force=True
            )

        orphaned_ref = self._reload_reference(orphaned_ref)
        assert orphaned_ref.orphaned_at is not None
        assert orphaned_ref.provider_role_id == "1002"
        assert [
            ref.id for ref in access_control.list_external_role_references(organization_id=self.organization.id)
        ] == [orphaned_ref.id]

    def test_matcher_timeout_preserves_existing_roles_and_proposals(self) -> None:
        create_role(name="Error Tracking", organization_id=self.organization.id)
        with (
            patch.object(
                GitHubIntegration,
                "list_team_page",
                return_value=[{"id": 1001, "slug": "team-cymbal", "name": "Team Cymbal", "description": ""}],
            ),
            patch.object(
                GitHubIntegration,
                "list_team_members_by_id",
                return_value={"success": True, "logins": ["jcymbal"], "member_ids_by_login": {"jcymbal": 5002}},
            ),
            patch.object(GitHubIntegration, "list_all_cached_repositories", return_value=[]),
            patch(
                "products.signals.backend.github_identity.sandbox_matcher.run_history_agent", side_effect=TimeoutError
            ),
        ):
            outcome = sync_organization_github_identity(
                organization_id=self.organization.id, github_org_login="acme-org", force=True
            )

        assert is_org_sandbox_on_cooldown(self.organization.id, "acme-org")
        assert outcome.matcher_failed
        assert outcome.verified_members == 1
        assert outcome.proposed_members == 0
        assert outcome.proposed_roles == 0
        assert not access_control.list_external_role_references(organization_id=self.organization.id)
        assert not GitHubMemberMapping.objects.filter(organization=self.organization, github_login="jcymbal").exists()

    def test_on_demand_sync_bypasses_sandbox_cooldown_and_reports_progress(self) -> None:
        mark_org_sandbox_evaluated(self.organization.id, "acme-org")
        self.client.force_login(self.user)
        with queued_github_syncs() as jobs:
            sync_resp = self.client.post(self._api_url("sync/"))
            assert sync_resp.status_code == status.HTTP_200_OK
            assert sync_resp.json() == {"sync_queued": True, "skipped_missing_members_permission": False}
            self.client.post(self._api_url("sync/"))
        (job,) = jobs
        oauth_mapping = GitHubMemberMapping.objects.filter(organization=self.organization, github_login="oauth-eng")
        assert not oauth_mapping.exists()

        def finish_sync_after_reading_rows(
            *, organization_id: UUID, visible_membership_ids: set[str] | None, page: PageRequest, search: str
        ) -> Page[GitHubMemberMappingRecord]:
            rows = list_github_member_mappings(
                organization_id=organization_id, visible_membership_ids=visible_membership_ids, page=page, search=search
            )
            job.apply().get()
            return rows

        with (
            patch.object(GitHubIntegration, "list_team_page", return_value=[]),
            patch.object(GitHubIntegration, "list_all_cached_repositories", return_value=[]),
            patch(
                "products.signals.backend.presentation.github_identity.list_github_member_mappings",
                side_effect=finish_sync_after_reading_rows,
            ),
        ):
            overlapping = self.client.get(self._api_url()).json()
        assert overlapping["sync_status"] == "running"
        assert overlapping["mappings"] == []
        completed = self.client.get(self._api_url()).json()
        assert completed["sync_status"] == "succeeded"
        assert [(row["github_login"], row["status"]) for row in completed["mappings"]] == [("oauth-eng", "verified")]
        throttled = self.client.post(self._api_url("sync/"))
        assert throttled.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert 0 < int(throttled["Retry-After"]) <= 60

    def test_membership_webhooks_share_one_roster_read_and_queue_unknown_team(self) -> None:
        auto_role_id = create_role(name="Core", organization_id=self.organization.id)
        create_external_role_reference(
            organization_id=self.organization.id,
            role_id=auto_role_id,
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
            queued_github_syncs() as jobs,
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
            (job,) = jobs
            job.apply().get()
            read_roster.assert_called_once_with(4444)
            _, discovery = jobs
            assert discovery.kwargs["allow_sandbox"] is True
        assert access_control.valid_role_member_user_ids(role_id=auto_role_id) == [self.oauth_user.id]

    def _auto_linked_team_with_member(self, team_id: int, slug: str) -> ExternalRoleReference:
        role_id = create_role(name=slug, organization_id=self.organization.id)
        add_role_member(role_id=role_id, user_id=self.user.pk, organization_member_id=self.organization_membership.pk)
        return create_external_role_reference(
            organization_id=self.organization.id,
            role_id=role_id,
            provider="github",
            provider_organization_id="acme-org",
            provider_role_id=str(team_id),
            provider_role_slug=slug,
            provider_role_name=slug,
            sync_mode=RoleSyncMode.AUTO,
        )

    def test_nested_team_membership_removal_refreshes_parent_and_child_during_cooldown(self) -> None:
        self._auto_linked_team_with_member(11, "parent")
        self._auto_linked_team_with_member(12, "child")
        mark_org_sandbox_evaluated(self.organization.id, "acme-org")
        with (
            queued_github_syncs() as jobs,
            patch.object(
                GitHubIntegration,
                "list_team_page",
                return_value=[{"id": 11, "slug": "parent"}, {"id": 12, "slug": "child"}],
            ),
            patch.object(
                GitHubIntegration,
                "list_team_members_by_id",
                return_value={"success": True, "logins": [], "member_ids_by_login": {}},
            ),
        ):
            handle_github_identity_webhook(
                installation_id="778899",
                action="removed",
                github_org_login="acme-org",
                github_team_id=12,
                github_team_slug="child",
                github_team_name="child",
                refresh_ancestors=True,
            )
            for job in jobs:
                job.apply().get()
        assert not access_control.list_user_role_ids(organization_id=self.organization.id, user_id=self.user.pk)

    @parameterized.expand([("rename_chain", "gamma"), ("swap", "alpha")])
    def test_live_team_slug_changes_preserve_stable_role_links(self, _case: str, second_new_slug: str) -> None:
        refs = [self._auto_linked_team_with_member(11, "alpha"), self._auto_linked_team_with_member(12, "beta")]
        with (
            patch.object(
                GitHubIntegration,
                "list_team_page",
                return_value=[{"id": 11, "slug": "beta"}, {"id": 12, "slug": second_new_slug}],
            ),
            patch.object(
                GitHubIntegration,
                "list_team_members_by_id",
                side_effect=[
                    {"success": True, "logins": [], "member_ids_by_login": {}},
                    {"success": True, "logins": ["oauth-eng"], "member_ids_by_login": {"oauth-eng": 5001}},
                ],
            ),
        ):
            sync_organization_github_identity(
                organization_id=self.organization.id, github_org_login="acme-org", allow_sandbox=False
            )
        refs = [self._reload_reference(ref) for ref in refs]
        assert [(ref.provider_role_id, ref.provider_role_slug) for ref in refs] == [
            ("11", "beta"),
            ("12", second_new_slug),
        ]
        assert not access_control.valid_role_member_user_ids(role_id=refs[0].role_id)
        assert access_control.valid_role_member_user_ids(role_id=refs[1].role_id) == [self.oauth_user.pk]

    @parameterized.expand([("legacy", "123"), ("prefixed", "@acme-org/123")])
    def test_numeric_slug_requires_discovery_of_stable_id(self, _case: str, placeholder: str) -> None:
        ref = create_external_role_reference(
            organization_id=self.organization.id,
            role_id=create_role(name="Support", organization_id=self.organization.id),
            provider="github",
            provider_organization_id="acme-org",
            provider_role_id=placeholder,
            provider_role_slug="123",
            provider_role_name="123",
        )
        with patch.object(GitHubIntegration, "list_team_members_by_id") as roster:
            response = self.client.post(
                self._api_url("apply_role_sync/"),
                {"reference_id": str(ref.id), "mode": "auto", "updated_at": ref.updated_at.isoformat()},
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        roster.assert_not_called()
        with (
            patch.object(
                GitHubIntegration,
                "list_team_page",
                return_value=[{"id": 123, "slug": "other"}, {"id": 456, "slug": "123"}],
            ),
            patch.object(
                GitHubIntegration,
                "list_team_members_by_id",
                return_value={"success": True, "logins": [], "member_ids_by_login": {}},
            ),
        ):
            sync_organization_github_identity(
                organization_id=self.organization.id, github_org_login="acme-org", allow_sandbox=False
            )
        ref = self._reload_reference(ref)
        assert (ref.provider_role_id, ref.provider_role_slug) == ("456", "123")

    def test_daily_repair_revisits_role_when_remote_delete_outlives_local_rollback(self) -> None:
        reference = self._auto_linked_team_with_member(901, "support")
        with fake_integrations_backend() as remote:
            source = remote.seed(
                team_id=self.team.pk, kind="github", external_id="778899", config=self.integration.config
            )
            with transaction.atomic():
                IntegrationManager.github.oauth.delete(self.team.pk, source.id, ignore_usages=True)
                transaction.set_rollback(True)
            assert access_control.valid_role_member_user_ids(role_id=reference.role_id) == [self.user.pk]

            with (
                self.settings(INTEGRATIONS_STORAGE_BACKEND="service"),
                patch.object(
                    repair_disconnected_github_role_sources, "delay", new=repair_disconnected_github_role_sources.run
                ),
            ):
                sync_all_github_identity_mappings.run()

        assert self._reload_reference(reference).orphaned_at is not None
        assert access_control.valid_role_member_user_ids(role_id=reference.role_id) == []

    def test_daily_fanout_resumes_by_installation_id_and_schedules_each_provider_once(self) -> None:
        for index, name in enumerate(["second", "acme-org", "third"]):
            IntegrationManager.github.oauth.create(
                self.team.pk, external_id=str(index + 1), config={"account": {"name": name, "type": "Organization"}}
            )
        with (
            patch("products.signals.backend.tasks._GITHUB_IDENTITY_FANOUT_BATCH_SIZE", 2),
            queued_github_syncs() as jobs,
            queued_github_syncs(sync_all_github_identity_mappings) as continuations,
        ):
            sync_all_github_identity_mappings.run()
            for index in range(2):
                continuation = continuations[index]
                assert continuation.options["countdown"] == 10
                continuation.apply().get()
        cursors = [continuation.kwargs["after_id"] for continuation in continuations]
        assert len(cursors) == 2 and cursors[0] < cursors[1]
        assert sorted(job.kwargs["github_org"] for job in jobs) == ["acme-org", "second", "third"]
        assert max(job.options["countdown"] for job in jobs) <= 5

    def test_malformed_team_inventory_preserves_missing_roles_and_syncs_identifiable_teams(self) -> None:
        missing = self._auto_linked_team_with_member(11, "missing")
        listed = self._auto_linked_team_with_member(12, "listed")
        page = MagicMock(status_code=200)
        page.json.return_value = [{"slug": "missing"}, {"id": 12, "slug": "listed", "name": None}]
        with (
            patch.object(GitHubIntegration, "_installation_authenticated_get", return_value=page),
            patch.object(
                GitHubIntegration,
                "list_team_members_by_id",
                return_value={"success": True, "logins": [], "member_ids_by_login": {}},
            ),
        ):
            result = sync_organization_github_identity(
                organization_id=self.organization.id, github_org_login="acme-org", allow_sandbox=False
            )

        missing = self._reload_reference(missing)
        listed = self._reload_reference(listed)
        assert result.orphaned_references == 0
        assert missing.orphaned_at is None and access_control.valid_role_member_user_ids(role_id=missing.role_id)
        assert listed.orphaned_at is None and not access_control.valid_role_member_user_ids(role_id=listed.role_id)

    def test_incomplete_roster_preserves_only_its_team(self) -> None:
        refs = []
        for team_id in ("11", "12", "13"):
            role_id = create_role(organization_id=self.organization.id, name=f"Role {team_id}")
            add_role_member(
                role_id=role_id, user_id=self.user.pk, organization_member_id=self.organization_membership.pk
            )
            refs.append(
                create_external_role_reference(
                    organization_id=self.organization.id,
                    role_id=role_id,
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
                "list_team_page",
                return_value=[{"id": 11, "slug": "one"}, {"id": 12, "slug": "two"}],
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
        refs = [self._reload_reference(ref) for ref in refs]
        assert [ref.orphaned_at is not None for ref in refs] == [False, False, True]
        assert [bool(access_control.valid_role_member_user_ids(role_id=ref.role_id)) for ref in refs] == [
            True,
            False,
            False,
        ]

    def test_project_admin_can_disconnect_redundant_installation_but_not_the_last_role_source(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        other_team = Team.objects.create(organization=self.organization, name="Other project")
        IntegrationManager.github.oauth.create(
            other_team.pk, external_id="100000", config={**self.integration.config, "permissions": {"contents": "read"}}
        )
        replica = IntegrationManager.github.oauth.create(
            other_team.pk, external_id="778899", config=self.integration.config
        )
        for team in [self.team, other_team]:
            self._grant_project_admin(team)
        ref = self._auto_linked_team_with_member(901, "support")
        self.client.force_login(self.unlinked_user)
        replica_url = f"/api/projects/{other_team.pk}/integrations/{replica.id}/"
        source_url = f"/api/projects/{self.team.pk}/integrations/{self.integration.id}/"
        with patch.object(
            GitHubIntegration, "uninstall_app_installation_status", return_value="uninstalled"
        ) as uninstall:
            with guard_github_role_source_disconnect(self.organization.pk, self.integration) as removes_source:
                assert not removes_source
                overlapping = self.client.delete(replica_url)
                assert overlapping.status_code == status.HTTP_409_CONFLICT, overlapping.content
            with self.captureOnCommitCallbacks(execute=True):
                redundant = self.client.delete(source_url)
            assert redundant.status_code == status.HTTP_204_NO_CONTENT, redundant.content
            denied = self.client.delete(replica_url)
            assert denied.status_code == status.HTTP_403_FORBIDDEN, denied.content
            assert self.user.pk in access_control.valid_role_member_user_ids(role_id=ref.role_id)
            uninstall.assert_not_called()
            self.client.force_login(self.user)
            with self.captureOnCommitCallbacks(execute=True):
                authorized = self.client.delete(replica_url)
            assert authorized.status_code == status.HTTP_204_NO_CONTENT, authorized.content
        assert not access_control.valid_role_member_user_ids(role_id=ref.role_id)

    @parameterized.expand([("disconnected",), ("project_pending_deletion",)])
    def test_retiring_installation_cannot_reactivate_an_orphaned_role(self, source_state: str) -> None:
        reference = self._auto_linked_team_with_member(901, "support")
        if source_state == "disconnected":
            IntegrationManager.github.oauth.delete(self.team.pk, self.integration.id)
        else:
            access_control.orphan_disconnected_role_source(
                organization_id=self.organization.pk, provider="github", provider_organization_id="acme-org"
            )
            with patch("posthog.temporal.delete_teams.dispatch.start_delete_project_data_workflow"):
                response = self.client.delete(f"/api/projects/{self.team.project_id}/")
            assert response.status_code == status.HTTP_204_NO_CONTENT, response.content
        reference = self._reload_reference(reference)
        assert reference.orphaned_at is not None

        updated = sync_matched_team_reference(
            organization_id=self.organization.id,
            source=self.integration,
            reference=reference,
            team=GitHubTeamSnapshot(
                provider_organization_id="acme-org",
                provider_role_id="901",
                slug="support",
                name="Support",
                member_logins=("oauth-eng",),
                member_ids_by_login={"oauth-eng": 5001},
            ),
            synced_at=reference.orphaned_at + timedelta(seconds=1),
        )

        assert not updated
        assert self._reload_reference(reference).orphaned_at == reference.orphaned_at
        assert access_control.valid_role_member_user_ids(role_id=reference.role_id) == []

    def test_first_auto_approval_rechecks_the_installation_after_fetching_the_roster(self) -> None:
        role_id = create_role(name="Support", organization_id=self.organization.id)
        ref = create_external_role_reference(
            organization_id=self.organization.id,
            role_id=role_id,
            provider="github",
            provider_organization_id="acme-org",
            provider_role_id="901",
            provider_role_slug="support",
            provider_role_name="Support",
        )
        request = {"reference_id": str(ref.id), "mode": "auto", "updated_at": ref.updated_at.isoformat()}
        roster = {"success": True, "logins": ["oauth-eng"], "member_ids_by_login": {"oauth-eng": 5001}}
        with guard_github_role_source_disconnect(self.organization.pk, self.integration) as removes_source:
            assert not removes_source
            with patch.object(GitHubIntegration, "list_team_members_by_id", return_value=roster):
                busy = self.client.post(self._api_url("apply_role_sync/"), request)
            assert busy.status_code == status.HTTP_409_CONFLICT, busy.content

        def disconnect_while_reading(_team_id: int) -> dict:
            IntegrationManager.github.oauth.delete(self.team.pk, self.integration.id)
            return roster

        with patch.object(GitHubIntegration, "list_team_members_by_id", side_effect=disconnect_while_reading):
            removed = self.client.post(self._api_url("apply_role_sync/"), request)
        assert removed.status_code == status.HTTP_400_BAD_REQUEST, removed.content
        ref = self._reload_reference(ref)
        assert ref.sync_mode == RoleSyncMode.MANUAL and not access_control.valid_role_member_user_ids(role_id=role_id)

    def test_last_installation_removal_revokes_auto_grants(self) -> None:
        ref = self._auto_linked_team_with_member(901, "support")
        service_member = create_service_account(self.organization, name="Builds")
        add_role_member(role_id=ref.role_id, user_id=service_member.user_id, organization_member_id=service_member.pk)
        manual_role = create_role(organization_id=self.organization.id, name="Manual")
        add_role_member(
            role_id=manual_role, user_id=self.user.pk, organization_member_id=self.organization_membership.pk
        )
        create_external_role_reference(
            organization_id=self.organization.id,
            role_id=manual_role,
            provider="github",
            provider_organization_id="acme-org",
            provider_role_id="902",
            provider_role_name="Manual",
            sync_mode=RoleSyncMode.MANUAL,
        )
        other = Team.objects.create(organization=self.organization, name="Other project")
        IntegrationManager.github.oauth.create(other.pk, external_id="778899", config=self.integration.config)
        with self.settings(DATABASE_ROUTERS=[ReplicaRouter(["Integration", "Team"])]):
            assert IntegrationManager.github.oauth.delete_by_external_id("778899") == 2

        assert self._reload_reference(ref).orphaned_at is not None
        assert access_control.valid_role_member_user_ids(role_id=ref.role_id) == [service_member.user_id]
        assert access_control.valid_role_member_user_ids(role_id=manual_role) == [self.user.pk]

    def test_redundant_disconnect_rechecks_the_alternative_at_deletion(self) -> None:
        reference = self._auto_linked_team_with_member(901, "support")
        other = Team.objects.create(organization=self.organization, name="Second project")
        alternative = IntegrationManager.github.oauth.create(
            other.pk, external_id="900001", config=self.integration.config
        )
        with (
            self.settings(DATABASE_ROUTERS=[ReplicaRouter(["Integration", "Team"])]),
            guard_github_role_source_disconnect(self.organization.pk, self.integration) as removes_source,
        ):
            assert not removes_source
            IntegrationManager.github.oauth.delete(other.pk, alternative.id)
            with self.assertRaises(GitHubRoleSourceBusy):
                IntegrationManager.github.oauth.delete(self.team.pk, self.integration.id)
        assert IntegrationManager.github.oauth.get(self.team.pk, self.integration.id)
        assert self._reload_reference(reference).orphaned_at is None
        assert access_control.valid_role_member_user_ids(role_id=reference.role_id) == [self.user.pk]

    def _grant_project_admin(self, team: Team) -> None:
        create_access_control(
            team_id=team.pk,
            resource="project",
            resource_id=str(team.pk),
            organization_member_id=self.unlinked_membership.pk,
            access_level="admin",
        )

    @patch("posthog.temporal.delete_teams.dispatch.start_delete_project_data_workflow")
    @patch("products.managed_warehouse.backend.facade.api.get_team_deletion_block_reason", return_value=None)
    def test_deleting_projects_requires_authority_over_roles_losing_their_last_source(self, warehouse, dispatch):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        other = Team.objects.create(organization=self.organization, name="Second project")
        sibling = Team.objects.create(
            organization=self.organization, project=self.team.project, name="Second environment"
        )
        for team in (other, sibling):
            IntegrationManager.github.oauth.create(team.pk, external_id=str(team.pk), config=self.integration.config)
        for team in (other, self.team):
            self._grant_project_admin(team)
        first = self._auto_linked_team_with_member(901, "Support")
        self._auto_linked_team_with_member(902, "Engineering")
        self.client.force_login(self.unlinked_user)

        redundant = self.client.delete(f"/api/projects/{other.project_id}/")
        assert redundant.status_code == status.HTTP_204_NO_CONTENT, redundant.content
        dispatch.assert_called_once()
        warehouse.reset_mock()
        dispatch.reset_mock()

        url = f"/api/projects/{self.team.project_id}/"
        denied = self.client.delete(url)
        assert denied.status_code == status.HTTP_403_FORBIDDEN, denied.content
        assert denied.json()["code"] == "project_deletion_blocked_by_role"
        detail = denied.json()["detail"]
        for text in ("Support", "Engineering", "GitHub", "Organization settings", "Roles"):
            assert text in detail
        warehouse.assert_not_called()
        dispatch.assert_not_called()
        self.team.project.refresh_from_db()
        assert not self.team.project.is_pending_deletion
        assert access_control.valid_role_member_user_ids(role_id=first.role_id) == [self.user.pk]

        self.client.force_login(self.user)
        authorized = self.client.delete(url)
        assert authorized.status_code == status.HTTP_204_NO_CONTENT, authorized.content
        dispatch.assert_called_once()
        assert sorted(dispatch.call_args.kwargs["team_ids"]) == sorted((self.team.pk, sibling.pk))

    @parameterized.expand([("project_scoped", True), ("missing_organization_write", False)])
    @patch("posthog.temporal.delete_teams.dispatch.start_delete_project_data_workflow")
    def test_project_deletion_requires_role_authority_on_the_credential(self, _case, project_scoped, dispatch):
        self._auto_linked_team_with_member(901, "Support")
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            secure_value=hash_key_value(token),
            scopes=["project:write", "organization:write"] if project_scoped else ["project:write"],
            scoped_teams=[self.team.pk] if project_scoped else [],
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        denied = self.client.delete(f"/api/projects/{self.team.project_id}/")
        assert denied.status_code == status.HTTP_403_FORBIDDEN, denied.content
        assert "Support" in denied.json()["detail"]
        dispatch.assert_not_called()

    @patch("posthog.temporal.delete_teams.dispatch.start_delete_project_data_workflow")
    def test_project_scheduled_during_first_auto_approval_cannot_become_a_role_source(self, dispatch):
        ref = create_external_role_reference(
            organization_id=self.organization.pk,
            role_id=create_role(organization_id=self.organization.pk, name="Support"),
            provider="github",
            provider_organization_id="acme-org",
            provider_role_id="901",
            provider_role_name="Support",
        )

        def schedule_during_roster_fetch(_team_id: int) -> dict:
            scheduled = self.client.delete(f"/api/projects/{self.team.project_id}/")
            assert scheduled.status_code == status.HTTP_204_NO_CONTENT, scheduled.content
            return {"success": True, "logins": ["oauth-eng"], "member_ids_by_login": {"oauth-eng": 5001}}

        with patch.object(GitHubIntegration, "list_team_members_by_id", side_effect=schedule_during_roster_fetch):
            response = self.client.post(
                self._api_url("apply_role_sync/"),
                {
                    "reference_id": str(ref.id),
                    "mode": "auto",
                    "updated_at": ref.updated_at.isoformat(),
                },
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert self._reload_reference(ref).sync_mode == RoleSyncMode.MANUAL
        dispatch.assert_called_once()

    @patch("posthog.temporal.delete_teams.dispatch.start_delete_project_data_workflow")
    def test_project_deletion_respects_the_roles_terraform_lock(self, dispatch):
        ref = self._auto_linked_team_with_member(901, "Operations")
        self._auto_linked_team_with_member(902, "Support")
        other = Team.objects.create(organization=self.organization, name="Infrastructure")
        create_access_control(team_id=other.pk, role_id=ref.role_id, resource="insight", access_level="viewer")
        access_control.set_terraform_lock(team_id=other.pk, enabled=True)
        url = f"/api/environments/{self.team.project_id}/"

        denied = self.client.delete(url)
        assert denied.status_code == status.HTTP_403_FORBIDDEN, denied.content
        assert "Operations" in denied.json()["detail"]
        assert "Support" not in denied.json()["detail"]
        assert "Terraform" in denied.json()["detail"]
        dispatch.assert_not_called()

        access_control.set_terraform_lock(team_id=other.pk, enabled=False)
        authorized = self.client.delete(url)
        assert authorized.status_code == status.HTTP_204_NO_CONTENT, authorized.content
        dispatch.assert_called_once()

    def test_project_cascade_revokes_only_its_last_github_role_source(self) -> None:
        ref = self._auto_linked_team_with_member(901, "support")
        other = Team.objects.create(organization=self.organization, name="Second project")
        IntegrationManager.github.oauth.create(other.pk, external_id="900001", config=self.integration.config)
        other.delete()
        assert self._reload_reference(ref).orphaned_at is None
        self.team.delete()
        assert self._reload_reference(ref).orphaned_at is not None
        assert not access_control.valid_role_member_user_ids(role_id=ref.role_id)

    def test_rolling_back_an_installation_delete_also_rolls_back_role_revocation(self) -> None:
        ref = self._auto_linked_team_with_member(901, "support")
        with transaction.atomic():
            IntegrationManager.github.oauth.delete(self.team.pk, self.integration.id)
            assert not access_control.valid_role_member_user_ids(role_id=ref.role_id)
            transaction.set_rollback(True)
        assert IntegrationManager.github.oauth.get(self.team.pk, self.integration.id)
        assert self._reload_reference(ref).orphaned_at is None
        assert access_control.valid_role_member_user_ids(role_id=ref.role_id) == [self.user.pk]

    def test_removal_webhook_applies_newer_roster_after_a_concurrent_reference_refresh(self) -> None:
        reference = self._auto_linked_team_with_member(901, "support")
        with queued_github_syncs() as jobs:
            handle_github_identity_webhook(
                installation_id="778899",
                action="removed",
                github_org_login="acme-org",
                github_team_id=901,
                github_team_slug="support",
                github_team_name="Support",
            )
        (job,) = jobs

        def roster(_team_id: int) -> dict:
            assert access_control.refresh_external_role_reference(
                organization_id=self.organization.id,
                reference=reference,
                provider_role_id=reference.provider_role_id,
                provider_role_slug=reference.provider_role_slug,
                provider_role_name="Refreshed support team",
                desired_user_ids=[self.user.pk],
                synced_at=reference.updated_at - timedelta(minutes=1),
            )
            return {"success": True, "logins": [], "member_ids_by_login": {}}

        with patch.object(GitHubIntegration, "list_team_members_by_id", side_effect=roster):
            job.apply().get()
        assert not access_control.valid_role_member_user_ids(role_id=reference.role_id)
