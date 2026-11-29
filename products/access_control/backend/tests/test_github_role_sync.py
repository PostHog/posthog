from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized
from social_django.models import UserSocialAuth

from posthog.dataclasses import frozen
from posthog.integrations import IntegrationManager
from posthog.models import OrganizationMembership, User
from posthog.models.integration import GitHubIntegration

from products.access_control.backend.facade.api import (
    ExternalRoleSyncUnavailableError,
    apply_role_external_reference_sync,
    likely_role,
    sync_organization_github_roles,
    sync_single_github_team_webhook,
)
from products.access_control.backend.facade.contracts import RoleMatchSource, RoleSyncActionMode, RoleSyncMode
from products.access_control.backend.github_role_sync import (
    ExistingReferenceRecord,
    ExistingRoleRecord,
    GitHubTeamSnapshot,
    plan_github_org_role_sync,
)
from products.access_control.backend.models.role import Role, RoleMembership
from products.access_control.backend.models.role_external_reference import RoleExternalReference


@frozen
class _RecordedPeriodicTask:
    schedule: Any
    name: str
    expires: float


class _RecordingBeatScheduler:
    def __init__(self) -> None:
        self.entries: list[_RecordedPeriodicTask] = []

    def add_periodic_task(self, schedule: Any, _signature: Any, *, name: str, expires: float, **_kwargs: Any) -> None:
        self.entries.append(_RecordedPeriodicTask(schedule=schedule, name=name, expires=expires))


class TestGitHubRoleSyncPure(SimpleTestCase):
    def test_plans_role_creation_proposal_auto_update_and_orphan_slug_release(self) -> None:
        security_role_id = uuid4()
        synced_role_id = uuid4()
        orphan_role_id = uuid4()
        synced_ref_id = uuid4()
        orphan_ref_id = uuid4()
        now = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)

        existing_roles = [
            ExistingRoleRecord(id=security_role_id, name="Security", member_user_ids=frozenset({1})),
            ExistingRoleRecord(id=synced_role_id, name="Old Cymbal", member_user_ids=frozenset({2})),
            ExistingRoleRecord(id=orphan_role_id, name="Legacy Platform", member_user_ids=frozenset({3})),
        ]
        existing_references = [
            ExistingReferenceRecord(
                id=synced_ref_id,
                provider_organization_id="posthog",
                provider_role_id="1001",
                provider_role_slug="team-cymbal",
                provider_role_name="Old Cymbal",
                role_id=synced_role_id,
                role_name="Old Cymbal",
                sync_mode=RoleSyncMode.AUTO,
                role_created_by_sync=True,
                orphaned_at=None,
                last_synced_at=now,
            ),
            ExistingReferenceRecord(
                id=orphan_ref_id,
                provider_organization_id="posthog",
                provider_role_id="1002",
                provider_role_slug="team-platform",
                provider_role_name="Legacy Platform",
                role_id=orphan_role_id,
                role_name="Legacy Platform",
                sync_mode=RoleSyncMode.AUTO,
                role_created_by_sync=True,
                orphaned_at=None,
                last_synced_at=now,
            ),
        ]
        github_teams = [
            GitHubTeamSnapshot(
                provider_role_id="1001",
                slug="team-error-tracking",
                name="Error Tracking",
                member_logins=("alice", "bob"),
            ),
            GitHubTeamSnapshot(
                provider_role_id="2001",
                slug="team-security",
                name="Team Security",
                member_logins=("alice", "carol"),
            ),
            GitHubTeamSnapshot(
                provider_role_id="3001",
                slug="team-platform",
                name="Platform",
                member_logins=("carol",),
            ),
        ]

        plan = plan_github_org_role_sync(
            github_organization="PostHog",
            github_teams=github_teams,
            existing_roles=existing_roles,
            existing_references=existing_references,
            login_to_user_id={"alice": 1, "bob": 2, "carol": 3},
            complete_org_team_list=True,
        )

        assert len(plan.update_references) == 1
        update_op = plan.update_references[0]
        assert update_op.reference_id == synced_ref_id
        assert update_op.provider_role_slug == "team-error-tracking"
        assert update_op.next_sync_mode == RoleSyncMode.AUTO
        assert update_op.rename_role_to == "Error Tracking"
        assert update_op.reconcile_members is True
        assert update_op.desired_user_ids == frozenset({1, 2})

        assert len(plan.create_proposals) == 1
        proposal = plan.create_proposals[0]
        assert proposal.role_id == security_role_id
        assert proposal.provider_role_slug == "team-security"

        assert len(plan.create_roles) == 1
        creation = plan.create_roles[0]
        assert creation.role_name == "Platform"
        assert creation.provider_role_id == "3001"
        assert creation.provider_role_slug == "team-platform"
        assert creation.member_user_ids == frozenset({3})

        assert len(plan.orphan_references) == 1
        orphan_op = plan.orphan_references[0]
        assert orphan_op.reference_id == orphan_ref_id
        assert orphan_op.mark_orphaned is True
        assert orphan_op.clear_slug is True

    @parameterized.expand(
        [
            ("manual_in_sync_stays_manual", RoleSyncMode.MANUAL, ("alice", "external"), RoleSyncMode.MANUAL),
            ("manual_drifted_becomes_proposed", RoleSyncMode.MANUAL, ("alice", "bob"), RoleSyncMode.PROPOSED),
            ("proposed_stays_proposed_until_confirmed", RoleSyncMode.PROPOSED, ("alice",), RoleSyncMode.PROPOSED),
        ]
    )
    def test_existing_non_auto_reference_sync_mode_transitions(
        self,
        _name: str,
        initial_mode: RoleSyncMode,
        github_logins: tuple[str, ...],
        expected_mode: RoleSyncMode,
    ) -> None:
        role_id = uuid4()
        ref_id = uuid4()
        plan = plan_github_org_role_sync(
            github_organization="PostHog",
            github_teams=[
                GitHubTeamSnapshot(
                    provider_role_id="501",
                    slug="team-security",
                    name="Security",
                    member_logins=github_logins,
                )
            ],
            existing_roles=[ExistingRoleRecord(id=role_id, name="Security", member_user_ids=frozenset({1}))],
            existing_references=[
                ExistingReferenceRecord(
                    id=ref_id,
                    provider_organization_id="posthog",
                    provider_role_id="501",
                    provider_role_slug="team-security",
                    provider_role_name="Security",
                    role_id=role_id,
                    role_name="Security",
                    sync_mode=initial_mode,
                    role_created_by_sync=False,
                    orphaned_at=None,
                    last_synced_at=datetime(2026, 11, 27, 12, 0, tzinfo=UTC),
                )
            ],
            login_to_user_id={"alice": 1, "bob": 2},
            complete_org_team_list=False,
        )
        assert len(plan.update_references) == 1
        assert plan.update_references[0].reconcile_members is False
        assert plan.update_references[0].next_sync_mode == expected_mode


class TestGitHubRoleSyncService(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.alice = self.user
        UserSocialAuth.objects.create(
            user=self.alice,
            provider="github",
            uid="gh-1",
            extra_data={"login": "AliceGH"},
        )
        self.bob = User.objects.create(email="bob@example.com", first_name="Bob")
        self.bob_membership = OrganizationMembership.objects.create(
            organization=self.organization,
            user=self.bob,
        )
        UserSocialAuth.objects.create(
            user=self.bob,
            provider="github",
            uid="gh-2",
            extra_data={"login": "bobgh"},
        )

        self.integration = IntegrationManager.github.oauth.create(
            self.team.id,
            external_id="998877",
            config={
                "account": {"name": "PostHog", "type": "Organization"},
                "installation_id": 998877,
                "permissions": {"members": "read", "contents": "write"},
            },
            created_by_id=self.alice.id,
        )

    def test_ingests_new_roles_proposes_manual_roles_handles_renames_and_orphans(self) -> None:
        manual_security = Role.objects.create(name="Security", organization=self.organization)
        RoleMembership.objects.create(
            role=manual_security,
            user=self.alice,
            organization_member=self.organization_membership,
        )

        def fake_members(_org: str, slug: str) -> dict:
            if slug == "team-security":
                return {"success": True, "logins": ["alicegh", "bobgh"]}
            if slug == "team-new-growth":
                return {"success": True, "logins": ["bobgh"]}
            return {"success": True, "logins": []}

        with (
            patch.object(
                GitHubIntegration,
                "list_teams",
                return_value=(
                    [
                        {"id": 501, "slug": "team-security", "name": "Team Security"},
                        {"id": 502, "slug": "team-new-growth", "name": "New Growth"},
                    ],
                    False,
                ),
            ),
            patch.object(GitHubIntegration, "list_team_members", side_effect=fake_members),
        ):
            outcome = sync_organization_github_roles(organization_id=self.organization.id, interactive=True)

        assert outcome.created_roles == 1
        assert outcome.proposed_roles == 1
        assert outcome.skipped_missing_members_permission is False

        matched_growth = likely_role("@posthog/team-new-growth", team_id=self.team.id)
        assert matched_growth is not None
        assert matched_growth.name == "New Growth"
        assert matched_growth.source == RoleMatchSource.EXTERNAL_REFERENCE
        growth_member_ids = set(
            RoleMembership.objects.filter(role_id=matched_growth.id).values_list("user_id", flat=True)
        )
        assert growth_member_ids == {self.bob.id}

        security_ref = RoleExternalReference.objects.get(role=manual_security)
        assert security_ref.sync_mode == RoleExternalReference.SyncMode.PROPOSED
        assert security_ref.role_created_by_sync is False
        assert set(RoleMembership.objects.filter(role=manual_security).values_list("user_id", flat=True)) == {
            self.alice.id
        }

        with patch.object(GitHubIntegration, "list_team_members", side_effect=fake_members):
            apply_role_external_reference_sync(
                organization_id=self.organization.id,
                reference_id=security_ref.id,
                mode=RoleSyncActionMode.ONCE,
            )
        security_ref.refresh_from_db()
        assert security_ref.sync_mode == RoleExternalReference.SyncMode.MANUAL
        assert set(RoleMembership.objects.filter(role=manual_security).values_list("user_id", flat=True)) == {
            self.alice.id,
            self.bob.id,
        }

        # Subsequent GitHub drift on a MANUAL reference surfaces PROPOSED again without mutating members
        with patch.object(
            GitHubIntegration,
            "list_team_members",
            return_value={"success": True, "logins": ["alicegh"]},
        ):
            sync_single_github_team_webhook(
                installation_id="998877",
                action="removed",
                github_org_login="PostHog",
                github_team_id=501,
                github_team_slug="team-security",
                github_team_name="Team Security",
            )
        security_ref.refresh_from_db()
        assert security_ref.sync_mode == RoleExternalReference.SyncMode.PROPOSED
        assert set(RoleMembership.objects.filter(role=manual_security).values_list("user_id", flat=True)) == {
            self.alice.id,
            self.bob.id,
        }

        with patch.object(
            GitHubIntegration,
            "list_team_members",
            return_value={"success": True, "logins": ["alicegh", "bobgh"]},
        ):
            sync_single_github_team_webhook(
                installation_id="998877",
                action="edited",
                github_org_login="PostHog",
                github_team_id=502,
                github_team_slug="team-growth-eng",
                github_team_name="Growth Engineering",
            )
            sync_single_github_team_webhook(
                installation_id="998877",
                action="deleted",
                github_org_login="PostHog",
                github_team_id=501,
                github_team_slug="team-security",
                github_team_name="Team Security",
            )

        renamed = likely_role("@posthog/team-growth-eng", team_id=self.team.id)
        assert renamed is not None
        assert renamed.id == matched_growth.id
        assert renamed.name == "Growth Engineering"
        assert set(RoleMembership.objects.filter(role_id=renamed.id).values_list("user_id", flat=True)) == {
            self.alice.id,
            self.bob.id,
        }

        security_ref.refresh_from_db()
        assert security_ref.orphaned_at is not None
        assert Role.objects.filter(id=manual_security.id).exists()
        assert set(RoleMembership.objects.filter(role=manual_security).values_list("user_id", flat=True)) == {
            self.alice.id,
            self.bob.id,
        }

        with self.assertRaises(ExternalRoleSyncUnavailableError):
            apply_role_external_reference_sync(
                organization_id=self.organization.id,
                reference_id=security_ref.id,
                mode=RoleSyncActionMode.ONCE,
            )

    def test_reports_missing_members_permission_when_not_granted(self) -> None:
        IntegrationManager.github.oauth.delete(self.team.id, self.integration.id, ignore_usages=True)
        IntegrationManager.github.oauth.create(
            self.team.id,
            external_id="112233",
            config={
                "account": {"name": "PostHog", "type": "Organization"},
                "installation_id": 112233,
                "permissions": {"contents": "write", "pull_requests": "write"},
            },
            created_by_id=self.alice.id,
        )

        outcome = sync_organization_github_roles(organization_id=self.organization.id, interactive=True)
        assert outcome.skipped_missing_members_permission is True
        assert outcome.created_roles == 0

    def test_app_config_registers_daily_github_role_sync_with_expiry(self) -> None:
        from products.access_control.backend.apps import _register_periodic_tasks
        from products.access_control.backend.tasks.schedules import GITHUB_ROLE_SYNC_CRONTAB

        scheduler = _RecordingBeatScheduler()
        _register_periodic_tasks(scheduler)  # type: ignore[arg-type]
        assert len(scheduler.entries) == 1
        entry = scheduler.entries[0]
        assert entry.schedule == GITHUB_ROLE_SYNC_CRONTAB
        assert entry.schedule.hour == {3}
        assert entry.schedule.minute == {23}
        assert entry.name == "sync github organization team roles"
        assert entry.expires > 0
