import json
import dataclasses
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import call, patch

from django.core import signing
from django.db import transaction
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.egress.github.transport import GitHubEgressBudgetExhausted
from posthog.egress.limiter.policies import Priority
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.organization import OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey, hash_key_value
from posthog.models.team import Team
from posthog.models.user import User
from posthog.models.utils import generate_random_token_personal, uuid7

from products.access_control.backend.models.access_control import AccessControl
from products.stamphog.backend.facade import contracts
from products.stamphog.backend.facade.enums import (
    BroadcastRequestSource,
    BroadcastRequestStatus,
    ChannelResolutionSource,
    DigestRunStatus,
    ReviewMode,
    ReviewRunStatus,
    ReviewVerdict,
    RoutingMode,
)
from products.stamphog.backend.facade.github import StamphogGitHubError
from products.stamphog.backend.logic.github_client import StamphogGitHubClient
from products.stamphog.backend.models import (
    BroadcastRequest,
    DigestRun,
    PullRequest,
    ReviewRun,
    RoutingRun,
    RoutingRunOwner,
    StamphogInstallation,
    StamphogProjectSettings,
    StamphogRepoConfig,
)
from products.stamphog.backend.presentation.serializers import (
    CodeReviewApprovalRepositoryWriteSerializer,
    ReviewRequestSerializer,
)
from products.stamphog.backend.presentation.views import _INSTALL_STATE_SALT
from products.stamphog.backend.tasks.tasks import process_pull_request_event
from products.stamphog.backend.tests import fakes
from products.stamphog.backend.tests.conftest import PRODUCT_DATABASES, StamphogTeamScopedTestMixin

_VIEWS = "products.stamphog.backend.presentation.views"
# The repo enumeration moved behind the facade with the sync logic; the rest is still looked up in views.
_GITHUB_FACADE = "products.stamphog.backend.facade.github"
_CLIENT = "products.stamphog.backend.logic.github_client.StamphogGitHubClient"
_SWITCH_ON = {"review_on_clean_external_review": True}
_BROADCAST_REQUESTS_ON = {"broadcast_enabled": True, "broadcast_slack_channel_id": "C0123456789"}


def _install_state(team_id: int, user_id: int) -> str:
    """A signed install-flow state token, as install_info mints it, for use in sync_installation posts."""
    return signing.dumps({"team_id": team_id, "user_id": user_id}, salt=_INSTALL_STATE_SALT)


class TestStamphogRepoConfigAPI(StamphogTeamScopedTestMixin, APIBaseTest):
    databases = PRODUCT_DATABASES

    def setUp(self) -> None:
        super().setUp()
        self.url = f"/api/projects/{self.team.id}/code_review/approvals/repositories/"
        # Flipping the review-gating fields takes the manager level, which org admins hold
        # everywhere. The plain-member cases below cover the other side.
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

    def _create_config(self) -> str:
        created = self.client.post(self.url, {"repository": "PostHog/posthog", "enabled": True}, format="json").json()
        return created["id"]

    def _login_as_member(self, *, stamphog_level: str | None = None, grant_team: Team | None = None) -> User:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        member = User.objects.create_and_join(self.organization, "member@posthog.com", "testtest")
        if stamphog_level is not None:
            AccessControl.objects.create(
                team=grant_team or self.team,
                resource="code_review_approval",
                resource_id=None,
                access_level=stamphog_level,
                organization_member=OrganizationMembership.objects.get(user=member, organization=self.organization),
            )
        self.client.force_login(member)
        return member

    @parameterized.expand(
        [
            ("enabled", {"enabled": False}),
            ("review_mode", {"review_mode": ReviewMode.ALL}),
            ("trigger_label", {"trigger_label": "review-me"}),
            ("routing_mode", {"routing_mode": RoutingMode.FALLBACK}),
            ("routing_fork_labels", {"routing_fork_labels": {"team-alpha": "area: alpha"}}),
            ("review_on_clean_external_review", {"review_on_clean_external_review": True}),
            ("broadcast_request_channel", _BROADCAST_REQUESTS_ON),
        ]
    )
    def test_member_cannot_change_a_review_gating_field(self, _name: str, payload: dict) -> None:
        # These three decide whether a pull request is reviewed at all, so a project member who is
        # only an editor must not be able to switch reviews off or point them at a label nobody uses.
        config_id = self._create_config()
        self._login_as_member()

        response = self.client.patch(f"{self.url}{config_id}/", payload, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert "manager" in response.json()["detail"]
        assert StamphogRepoConfig.objects.unscoped().get(id=config_id).enabled is True

    @parameterized.expand(
        [
            # The digest only decides who reads about merges, so it was never a review decision.
            ("digest_toggle", True, {"digest_enabled": True}),
            # Turning reviews on is the self-serve direction. Only turning them off takes manager.
            ("turn_reviews_on", False, {"enabled": True}),
        ]
    )
    def test_member_can_make_a_non_manager_write(self, _name: str, enabled: bool, payload: dict) -> None:
        config_id = self._create_config()
        StamphogRepoConfig.objects.unscoped().filter(id=config_id).update(enabled=enabled)
        self._login_as_member()

        response = self.client.patch(f"{self.url}{config_id}/", payload, format="json")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert {field: response.json()[field] for field in payload} == payload

    @parameterized.expand(
        [
            ("names_the_review_mode", None, {"review_mode": ReviewMode.ALL}, status.HTTP_403_FORBIDDEN),
            ("turns_reviews_off", None, {"enabled": False}, status.HTTP_403_FORBIDDEN),
            ("turns_reviews_on", None, {"enabled": True}, status.HTTP_201_CREATED),
            ("leaves_the_defaults", None, {}, status.HTTP_201_CREATED),
            ("names_the_routing_mode", None, {"routing_mode": RoutingMode.FALLBACK}, status.HTTP_403_FORBIDDEN),
            (
                "manager_names_the_routing_mode",
                "manager",
                {"routing_mode": RoutingMode.FALLBACK},
                status.HTTP_201_CREATED,
            ),
        ]
    )
    def test_member_create_is_gated_only_when_it_names_a_review_field(
        self, _name: str, stamphog_level: str | None, extra: dict, expected_status: int
    ) -> None:
        # Spelling out a review policy is the same decision whichever verb carries it, so create
        # gates on the field being present, like update does. Turning reviews on, or leaving the
        # fields out, stays an editor's job: the row binds disabled at sync and routes no digest.
        self._login_as_member(stamphog_level=stamphog_level)

        response = self.client.post(self.url, {"repository": "PostHog/new", **extra}, format="json")

        assert response.status_code == expected_status, response.content
        assert StamphogRepoConfig.objects.unscoped().filter(repository="PostHog/new").exists() is (
            expected_status == status.HTTP_201_CREATED
        )

    def test_member_cannot_soft_delete_a_config(self) -> None:
        # The soft delete flips `enabled` behind a different verb, so gating only PATCH would leave
        # the same switch reachable through DELETE.
        config_id = self._create_config()
        self._login_as_member()

        response = self.client.delete(f"{self.url}{config_id}/")

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert StamphogRepoConfig.objects.unscoped().get(id=config_id).enabled is True

    @parameterized.expand(
        [
            ("turns_reviews_off", {"enabled": False}),
            ("turns_reviewer_requests_on", {"routing_mode": RoutingMode.FALLBACK}),
            ("sets_fork_labels", {"routing_fork_labels": {"team-alpha": "area: alpha"}}),
            ("turns_clean_review_trigger_on", {"review_on_clean_external_review": True}),
            ("turns_broadcast_requests_on", _BROADCAST_REQUESTS_ON),
        ]
    )
    def test_member_granted_manager_can_change_a_review_gating_field(self, _name: str, payload: dict) -> None:
        # An admin must be able to hand the review switch to somebody through the normal access
        # control settings, or the manager gate would be an admin-only hardcode.
        config_id = self._create_config()
        self._login_as_member(stamphog_level="manager")

        response = self.client.patch(f"{self.url}{config_id}/", payload, format="json")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert {field: response.json()[field] for field in payload} == payload

    @parameterized.expand(
        [
            ("granted_on_the_child", False, status.HTTP_403_FORBIDDEN),
            ("granted_on_the_parent", True, status.HTTP_200_OK),
        ]
    )
    def test_editor_grant_is_read_on_the_team_that_owns_the_rows(
        self, _name: str, grant_on_parent: bool, expected_status: int
    ) -> None:
        # Same canonicalization as the manager case, one level down: the digest toggle needs editor,
        # and the level that counts is the one on the team the rows live under, not the URL team.
        config_id = self._create_config()
        env = Team.objects.create(organization=self.organization, parent_team=self.team, name="env")
        grant_team = self.team if grant_on_parent else env
        member = self._login_as_member(stamphog_level="editor", grant_team=grant_team)
        # "none" on the other team, so the request can only pass on the grant under test.
        AccessControl.objects.create(
            team=env if grant_on_parent else self.team,
            resource="code_review_approval",
            resource_id=None,
            access_level="none",
            organization_member=OrganizationMembership.objects.get(user=member, organization=self.organization),
        )

        response = self.client.patch(
            f"/api/projects/{env.id}/code_review/approvals/repositories/{config_id}/",
            {"digest_enabled": True},
            format="json",
        )

        assert response.status_code == expected_status, response.content

    def test_child_project_denial_still_blocks_the_request(self) -> None:
        # The viewset anchors user_access_control to the parent, so AccessControlPermission can no
        # longer see the child's own project rules. Somebody the child environment denies must still
        # be refused, or canonicalizing the resource check would have opened the environment up.
        config_id = self._create_config()
        env = Team.objects.create(organization=self.organization, parent_team=self.team, name="env")
        member = self._login_as_member(stamphog_level="manager")
        AccessControl.objects.create(
            team=env,
            resource="project",
            resource_id=str(env.id),
            access_level="none",
            organization_member=OrganizationMembership.objects.get(user=member, organization=self.organization),
        )

        response = self.client.patch(
            f"/api/projects/{env.id}/code_review/approvals/repositories/{config_id}/", {"enabled": False}, format="json"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert StamphogRepoConfig.objects.unscoped().get(id=config_id).enabled is True

    @parameterized.expand(
        [
            ("granted_on_the_child", False, status.HTTP_403_FORBIDDEN),
            ("granted_on_the_parent", True, status.HTTP_200_OK),
        ]
    )
    def test_manager_grant_is_read_on_the_team_that_owns_the_rows(
        self, _name: str, grant_on_parent: bool, expected_status: int
    ) -> None:
        # stamphog rows canonicalize to the parent team, so the manager check must read the parent
        # too. Reading the URL team would let a grant on a child environment alone rewrite the
        # parent's review settings through the child's URL.
        config_id = self._create_config()
        env = Team.objects.create(organization=self.organization, parent_team=self.team, name="env")
        self._login_as_member(stamphog_level="manager", grant_team=self.team if grant_on_parent else env)

        response = self.client.patch(
            f"/api/projects/{env.id}/code_review/approvals/repositories/{config_id}/", {"enabled": False}, format="json"
        )

        assert response.status_code == expected_status, response.content
        assert StamphogRepoConfig.objects.unscoped().get(id=config_id).enabled == (not grant_on_parent)

    @parameterized.expand([("admin", True, "manager"), ("member", False, "editor")])
    def test_user_access_level_rides_on_the_repo_config(self, _name: str, as_admin: bool, expected: str) -> None:
        # The scene disables the review controls off this field. Reading it from the app context
        # instead would answer for the URL environment while the backend checks the parent, so the
        # controls and the API would disagree through a child environment's URL.
        config_id = self._create_config()
        if not as_admin:
            self._login_as_member()

        response = self.client.get(f"{self.url}{config_id}/")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["user_access_level"] == expected

    @parameterized.expand(
        [
            # An answer is cached, so the second open costs no GitHub call.
            ("found", "inst-1", "version: 1\n", None, "found", 1),
            ("missing", "inst-1", None, None, "missing", 1),
            # A failed check hides the setting rather than offering it for a repository it cannot route, and asks again.
            ("github_error", "inst-1", None, StamphogGitHubError("boom", status_code=502), "unavailable", 2),
            ("no_installation", "", None, None, "unavailable", 0),
        ]
    )
    def test_owners_file_reports_whether_the_default_branch_has_one(
        self,
        _name: str,
        installation_id: str,
        text: str | None,
        error: Exception | None,
        expected: str,
        expected_reads: int,
    ) -> None:
        config_id = self._create_config()
        StamphogRepoConfig.objects.unscoped().filter(id=config_id).update(installation_id=installation_id)

        with patch(f"{_CLIENT}.get_default_branch_file", return_value=text, side_effect=error) as read_file:
            responses = [self.client.get(f"{self.url}{config_id}/owners_file/") for _ in range(2)]

        assert [response.status_code for response in responses] == [status.HTTP_200_OK] * 2
        assert [response.json() for response in responses] == [{"owners_file": expected}] * 2
        read = call("PostHog/posthog", "owners.yaml", priority=Priority.NORMAL)
        assert read_file.call_args_list == [read] * expected_reads

    def test_create_ignores_client_supplied_installation_id(self) -> None:
        # installation_id is read-only: a manual create must not let a caller claim an installation
        # they haven't proven ownership of. Only the verified sync_installation flow may set it.
        response = self.client.post(
            self.url,
            {"repository": "PostHog/posthog", "installation_id": "42"},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.content
        body = response.json()
        assert body["repository"] == "PostHog/posthog"
        assert body["enabled"] is True
        assert body["provider"] == "github"
        assert body["installation_id"] == ""
        config = StamphogRepoConfig.objects.unscoped().get(id=body["id"])
        assert config.team_id == self.team.id
        assert config.installation_id == ""

    def test_update_cannot_change_identity_fields(self) -> None:
        # provider + repository anchor webhook resolution and every PR/ReviewRun FK. A PATCH that
        # changed them would reroute the config's history and orphan the original repo's webhooks, so
        # they're create-only: the values are ignored on update while enabled still toggles.
        created = self.client.post(self.url, {"repository": "PostHog/posthog", "enabled": True}, format="json").json()
        response = self.client.patch(
            f"{self.url}{created['id']}/",
            {"repository": "PostHog/evil", "provider": "gitlab", "enabled": False},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["repository"] == "PostHog/posthog"
        assert body["provider"] == "github"
        assert body["enabled"] is False

    def test_toggling_enabled_writes_an_activity_log_row(self) -> None:
        created = self.client.post(self.url, {"repository": "PostHog/posthog", "enabled": True}, format="json").json()
        # Review history hangs off the config as a reverse relation; the diff must leave it out.
        PullRequest.objects.create(team_id=self.team.id, repo_config_id=created["id"], pr_number=1)
        self.client.patch(f"{self.url}{created['id']}/", {"enabled": False}, format="json")

        log = ActivityLog.objects.get(scope="StamphogRepoConfig", item_id=created["id"], activity="updated")
        assert log.team_id == self.team.id
        assert log.user == self.user
        assert log.detail is not None
        assert log.detail["name"] == "PostHog/posthog"
        assert log.detail["changes"] == [
            {"type": "StamphogRepoConfig", "action": "changed", "field": "enabled", "before": True, "after": False}
        ]

    def test_rolled_back_config_write_leaves_no_activity_row(self) -> None:
        # Repo configs live on the stamphog database while the audit row lives on the main one, so
        # the audit write has to ride that connection's commit rather than landing immediately.
        created = self.client.post(self.url, {"repository": "PostHog/posthog", "enabled": True}, format="json").json()
        config = StamphogRepoConfig.objects.for_team(self.team.id).get(id=created["id"])
        updates = ActivityLog.objects.filter(scope="StamphogRepoConfig", item_id=created["id"], activity="updated")

        with override_settings(ACTIVITY_LOG_TRANSACTION_MANAGEMENT=True):
            with self.captureOnCommitCallbacks(using="stamphog_db_writer", execute=True):
                with pytest.raises(RuntimeError):
                    with transaction.atomic(using="stamphog_db_writer"):
                        config.enabled = False
                        config.save()
                        raise RuntimeError("the write this audits failed")
            assert not updates.exists()

            with self.captureOnCommitCallbacks(using="stamphog_db_writer", execute=True):
                with transaction.atomic(using="stamphog_db_writer"):
                    config.enabled = False
                    config.save()
            assert updates.exists()

    def test_blank_installation_does_not_reserve_repo_across_teams(self) -> None:
        # A manual placeholder carries a blank installation and proves no ownership, so it must not
        # globally reserve a repo. Two teams can each hold their own unsynced placeholder for the same
        # repository; only a real synced installation is exclusive (partial unique constraint).
        self.client.post(self.url, {"repository": "PostHog/posthog"}, format="json")
        other_team = Team.objects.create_with_data(organization=self.organization, initiating_user=self.user)
        StamphogRepoConfig.objects.unscoped().create(
            team_id=other_team.id, repository="PostHog/posthog", installation_id=""
        )
        both = StamphogRepoConfig.objects.unscoped().filter(repository="PostHog/posthog", installation_id="")
        assert both.count() == 2

    def test_list_excludes_other_teams_configs(self) -> None:
        other_team = Team.objects.create_with_data(organization=self.organization, initiating_user=self.user)
        self.client.post(self.url, {"repository": "PostHog/posthog", "installation_id": "1"}, format="json")
        StamphogRepoConfig.objects.unscoped().create(
            team_id=other_team.id, repository="PostHog/other", installation_id="2"
        )

        response = self.client.get(self.url)
        assert response.status_code == status.HTTP_200_OK
        repos = [row["repository"] for row in response.json()["results"]]
        assert repos == ["PostHog/posthog"]

    def test_environment_url_reads_canonical_parent_rows(self) -> None:
        # With a child environment id in the URL, reads must resolve to the canonical (parent) team.
        # ProductTeamModel.save() writes rows at the parent id, so scoping the list by the raw child id
        # would miss them. The viewset canonicalizes self.team_id, so the parent's config still lists.
        env = Team.objects.create(organization=self.organization, parent_team=self.team, name="env")
        StamphogRepoConfig.objects.unscoped().create(
            team_id=self.team.id, repository="PostHog/posthog", installation_id="7"
        )

        response = self.client.get(f"/api/projects/{env.id}/code_review/approvals/repositories/")

        assert response.status_code == status.HTTP_200_OK, response.content
        repos = [row["repository"] for row in response.json()["results"]]
        assert repos == ["PostHog/posthog"]

    def test_child_scoped_api_key_cannot_reach_parent_rows(self) -> None:
        # stamphog rows canonicalize to the parent team, so a request through the child environment
        # reads the PARENT's data. A token scoped only to the child passes the default scope check
        # (URL team == child) but must not reach the parent's rows through it.
        env = Team.objects.create(organization=self.organization, parent_team=self.team, name="env")
        StamphogRepoConfig.objects.unscoped().create(
            team_id=self.team.id, repository="PostHog/posthog", installation_id="8"
        )
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="child-scoped",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["code_review_approval:read"],
            scoped_teams=[env.id],
        )
        self.client.logout()

        response = self.client.get(
            f"/api/projects/{env.id}/code_review/approvals/repositories/", HTTP_AUTHORIZATION=f"Bearer {key_value}"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content

    def test_cannot_retrieve_other_teams_config(self) -> None:
        other_team = Team.objects.create_with_data(organization=self.organization, initiating_user=self.user)
        theirs = StamphogRepoConfig.objects.unscoped().create(
            team_id=other_team.id, repository="PostHog/other", installation_id="2"
        )
        response = self.client.get(f"{self.url}{theirs.id}/")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    @parameterized.expand([("repositories",), ("runs",), ("pull_requests",), ("digests",), ("reviewer_routing",)])
    def test_malformed_id_is_a_404(self, resource: str) -> None:
        # An id that is not a UUID has to read as a miss, or a bad URL becomes a 500.
        response = self.client.get(f"/api/projects/{self.team.id}/code_review/approvals/{resource}/not-a-uuid/")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_cannot_delete_other_teams_config(self) -> None:
        other_team = Team.objects.create_with_data(organization=self.organization, initiating_user=self.user)
        theirs = StamphogRepoConfig.objects.unscoped().create(
            team_id=other_team.id, repository="PostHog/other", installation_id="2"
        )
        response = self.client.delete(f"{self.url}{theirs.id}/")
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert StamphogRepoConfig.objects.unscoped().filter(id=theirs.id).exists()

    @parameterized.expand(
        [
            ("delete", "delete", None, status.HTTP_204_NO_CONTENT),
            ("patch", "patch", {"enabled": False}, status.HTTP_200_OK),
        ]
    )
    def test_disabling_a_repo_tombstones_supersedes_and_records_it(
        self, _name: str, method: str, body: dict[str, Any] | None, expected_status: int
    ) -> None:
        # A hard delete would cascade away the PRs and review runs (including posted_review_id), so a
        # push to a previously approved PR could no longer resolve the config or dismiss the stale
        # approval — deleting a repo must not launder a standing approval. In-flight runs are
        # superseded too: their workflows never re-check enabled and could still post an approval.
        # Both routes disable through the same facade transaction, so both must land the supersede
        # and the audit row.
        mine = StamphogRepoConfig.objects.unscoped().create(
            team_id=self.team.id, repository="PostHog/mine", installation_id="3", enabled=True, digest_enabled=True
        )
        pull_request = PullRequest.objects.unscoped().create(
            team_id=self.team.id, repo_config=mine, pr_number=9, author_login="dev"
        )
        in_flight = ReviewRun.objects.unscoped().create(
            team_id=self.team.id, pull_request=pull_request, head_sha="sha-live", status=ReviewRunStatus.REVIEWING
        )
        response = getattr(self.client, method)(f"{self.url}{mine.id}/", body, format="json")
        assert response.status_code == expected_status, response.content
        mine.refresh_from_db()
        in_flight.refresh_from_db()
        assert mine.enabled is False
        assert mine.digest_enabled is False
        assert in_flight.status == ReviewRunStatus.SUPERSEDED

        log = ActivityLog.objects.get(scope="StamphogRepoConfig", item_id=str(mine.id), activity="updated")
        assert log.user == self.user
        assert log.detail is not None
        enabled_change = next(change for change in log.detail["changes"] if change["field"] == "enabled")
        assert (enabled_change["before"], enabled_change["after"]) == (True, False)

    def _record_installation(self, repositories: list[str], *, installation_id: str = "42") -> None:
        StamphogInstallation.objects.unscoped().create(
            team_id=self.team.id,
            installation_id=installation_id,
            repositories=repositories,
            connected_by_user_id=self.user.id,
        )

    @parameterized.expand(
        [
            ("everything_addable", True, {}, ["acme/alpha", "acme/Beta"], 2),
            ("search_ignores_case", True, {"search": "BET"}, ["acme/Beta"], 1),
            ("limit_keeps_the_total", True, {"limit": 1}, ["acme/alpha"], 2),
            ("nothing_connected", False, {}, [], 0),
        ]
    )
    def test_available_repositories_offers_only_what_the_team_can_add(
        self, _name: str, connected: bool, query: dict, expected: list[str], expected_total: int
    ) -> None:
        # A repository the team already added, or one another team holds under the same installation,
        # must not be offered: adding the first is a no-op, and the second fails the unique constraint.
        if connected:
            self._record_installation(["acme/Beta", "acme/added", "acme/alpha", "acme/theirs"])
        StamphogRepoConfig.objects.unscoped().create(
            team_id=self.team.id, repository="acme/added", installation_id="42"
        )
        other_team = Team.objects.create_with_data(organization=self.organization, initiating_user=self.user)
        StamphogRepoConfig.objects.unscoped().create(
            team_id=other_team.id, repository="acme/theirs", installation_id="42"
        )

        response = self.client.get(f"{self.url}available_repositories/", query)

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json() == {
            "repositories": expected,
            "total_count": expected_total,
            "has_installation": connected,
        }

    @parameterized.expand(
        [
            ("new_row", None, status.HTTP_201_CREATED),
            ("paused_row", "42", status.HTTP_200_OK),
            # A placeholder's all mode was set without proving GitHub access, so it resets on binding.
            ("placeholder_row", "", status.HTTP_200_OK),
        ]
    )
    def test_member_adds_a_repository_from_the_snapshot(
        self, _name: str, existing_installation: str | None, expected_status: int
    ) -> None:
        # The row must bind the snapshot's installation and connector, which a member proved on GitHub.
        # A row without them never resolves webhooks, and a review without a connector fails to mint.
        self._record_installation(["acme/alpha"])
        if existing_installation is not None:
            StamphogRepoConfig.objects.unscoped().create(
                team_id=self.team.id,
                repository="acme/alpha",
                installation_id=existing_installation,
                enabled=False,
                review_mode=ReviewMode.ALL,
                broadcast_enabled=False,
            )
        self._login_as_member()

        with patch(f"{_VIEWS}.create_trigger_label.delay") as queue_label:
            response = self.client.post(f"{self.url}add_repository/", {"repository": "acme/alpha"}, format="json")

        assert response.status_code == expected_status, response.content
        config = StamphogRepoConfig.objects.unscoped().get(team_id=self.team.id, repository="acme/alpha")
        assert (config.enabled, config.installation_id, config.connected_by_user_id) == (True, "42", self.user.id)
        expected_mode = ReviewMode.LABEL if existing_installation in (None, "") else ReviewMode.ALL
        assert config.review_mode == expected_mode
        # Binding never widens Broadcast: an opt-out stays, also on a placeholder.
        assert config.broadcast_enabled is (None if existing_installation is None else False)
        assert queue_label.call_args_list == [call(team_id=self.team.id, config_id=str(config.id))]

    @parameterized.expand(
        [
            # The API never trusts a client-supplied repository: only the snapshot proves access.
            ("outside_the_snapshot", "acme/unknown"),
            ("held_by_another_team", "acme/theirs"),
            # A backfilled record can lack a connector, and a row bound from it never mints review credentials.
            ("no_connecting_user", "acme/unsynced"),
        ]
    )
    def test_add_repository_refuses_what_the_team_cannot_bind(self, _name: str, repository: str) -> None:
        self._record_installation(["acme/theirs"])
        StamphogInstallation.objects.unscoped().create(
            team_id=self.team.id, installation_id="43", repositories=["acme/unsynced"], connected_by_user_id=None
        )
        other_team = Team.objects.create_with_data(organization=self.organization, initiating_user=self.user)
        StamphogRepoConfig.objects.unscoped().create(
            team_id=other_team.id, repository="acme/theirs", installation_id="42"
        )

        response = self.client.post(f"{self.url}add_repository/", {"repository": repository}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert not StamphogRepoConfig.objects.unscoped().filter(team_id=self.team.id).exists()

    def test_cannot_enable_digest_without_reviews(self) -> None:
        # Wiring guard for the serializer matrix below: the viewset must actually reject the
        # combination. A digest-on/review-off repo captures no merges at all, so it would look
        # configured and silently never post.
        response = self.client.post(self.url, {"repository": "PostHog/quiet", "enabled": False, "digest_enabled": True})
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert not StamphogRepoConfig.objects.unscoped().filter(repository="PostHog/quiet").exists()


def _repo_config_dto(*, enabled: bool, digest_enabled: bool) -> contracts.RepoConfigDTO:
    return contracts.RepoConfigDTO(
        id=uuid7(),
        team_id=1,
        provider="github",
        repository="PostHog/posthog",
        enabled=enabled,
        installation_id="1",
        digest_enabled=digest_enabled,
    )


class TestProjectSettingsAPI(StamphogTeamScopedTestMixin, APIBaseTest):
    databases = PRODUCT_DATABASES

    def setUp(self) -> None:
        super().setUp()
        self.url = f"/api/projects/{self.team.id}/code_review/approvals/project_settings/"

    def _login_as_member(self, *, stamphog_level: str | None = None) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        member = User.objects.create_and_join(self.organization, "member@posthog.com", "testtest")
        if stamphog_level is not None:
            AccessControl.objects.create(
                team=self.team,
                resource="code_review_approval",
                resource_id=None,
                access_level=stamphog_level,
                organization_member=OrganizationMembership.objects.get(user=member, organization=self.organization),
            )
        self.client.force_login(member)

    @parameterized.expand(
        [
            ("editor", None, _BROADCAST_REQUESTS_ON, status.HTTP_403_FORBIDDEN),
            ("manager", "manager", _BROADCAST_REQUESTS_ON, status.HTTP_200_OK),
            ("manager_without_a_channel", "manager", {"broadcast_enabled": True}, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_project_broadcast_takes_a_manager_and_a_channel(
        self, _name: str, stamphog_level: str | None, payload: dict, expected_status: int
    ) -> None:
        # The project channel reaches every repository of the project, so it is a manager's decision.
        self._login_as_member(stamphog_level=stamphog_level)
        assert self.client.get(self.url).json()["broadcast_enabled"] is False

        response = self.client.patch(self.url, payload, format="json")

        assert response.status_code == expected_status, response.content
        saved = self.client.get(self.url).json()
        assert saved["broadcast_enabled"] is (expected_status == status.HTTP_200_OK)
        assert ActivityLog.objects.filter(scope="StamphogProjectSettings", team_id=self.team.id).exists() is (
            expected_status == status.HTTP_200_OK
        )

    def test_a_save_that_leaves_broadcast_without_a_channel_is_refused_on_the_stored_row(self) -> None:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        StamphogProjectSettings.objects.for_team(self.team.id).create(
            team_id=self.team.id, broadcast_enabled=True, broadcast_slack_channel_id="C0123456789"
        )
        # A lagging replica, or a concurrent save, hands the serializer a snapshot where Broadcast is off.
        stale = contracts.ProjectSettingsDTO(team_id=self.team.id, broadcast_slack_channel_id="C0123456789")
        with patch(f"{_VIEWS}.facade_api.get_project_settings", return_value=stale):
            response = self.client.patch(self.url, {"broadcast_slack_channel_id": ""}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert self.client.get(self.url).json()["broadcast_slack_channel_id"] == "C0123456789"


class TestReviewRequestSerializerValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("note_without_broadcast", {"note": "Touches billing."}, "note"),
            ("note_too_long", {"allow_broadcast": True, "note": "x" * 201}, "note"),
            ("broadcast_without_note", {"allow_broadcast": True}, None),
            ("neither", {}, None),
        ]
    )
    def test_note_rules(self, _name: str, extra: dict[str, Any], error_field: str | None) -> None:
        serializer = ReviewRequestSerializer(data={"repository": "PostHog/posthog", "pr_number": 5, **extra})

        assert serializer.is_valid() is (error_field is None), serializer.errors
        if error_field is not None:
            assert list(serializer.errors) == [error_field]


class TestStamphogRepoConfigSerializerValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("create", None, {"repository": "PostHog/posthog", "enabled": False, "digest_enabled": True}),
            (
                "enable_digest_on_review_off_repo",
                _repo_config_dto(enabled=False, digest_enabled=False),
                {"digest_enabled": True},
            ),
        ]
    )
    def test_asking_for_digest_without_reviews_is_rejected(
        self, _name: str, current: contracts.RepoConfigDTO | None, data: dict
    ) -> None:
        serializer = CodeReviewApprovalRepositoryWriteSerializer(
            data=data, partial=current is not None, partial_update=current is not None, current=current
        )
        assert not serializer.is_valid()
        assert "digest_enabled" in serializer.errors

    def test_disabling_reviews_clears_the_digest(self) -> None:
        # The Enabled toggle PATCHes only `enabled`, so rejecting the write would leave an admin
        # unable to turn reviews off on any digest-enabled repo, with a generic failure toast.
        serializer = CodeReviewApprovalRepositoryWriteSerializer(
            data={"enabled": False},
            partial=True,
            partial_update=True,
            current=_repo_config_dto(enabled=True, digest_enabled=True),
        )
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["digest_enabled"] is False

    @parameterized.expand(
        [
            ("create_without_channel", None, {"repository": "PostHog/posthog", "broadcast_enabled": True}, False),
            ("create_with_channel", None, {"repository": "PostHog/posthog", **_BROADCAST_REQUESTS_ON}, True),
            (
                "follow_the_project",
                (True, "C0123456789"),
                {"broadcast_enabled": None, "broadcast_slack_channel_id": ""},
                True,
            ),
            ("switch_on_without_stored_channel", (False, ""), {"broadcast_enabled": True}, False),
            ("switch_on_with_stored_channel", (False, "C0123456789"), {"broadcast_enabled": True}, True),
            ("clear_channel_while_on", (True, "C0123456789"), {"broadcast_slack_channel_id": " "}, False),
            (
                "clear_channel_and_switch_off",
                (True, "C0123456789"),
                {"broadcast_enabled": False, "broadcast_slack_channel_id": ""},
                True,
            ),
        ]
    )
    def test_broadcast_requests_need_a_channel(
        self, _name: str, stored: tuple[bool | None, str] | None, data: dict, expected_valid: bool
    ) -> None:
        # A request with no channel would be accepted and then never reach anybody.
        current = None
        if stored is not None:
            current = dataclasses.replace(
                _repo_config_dto(enabled=True, digest_enabled=False),
                broadcast_enabled=stored[0],
                broadcast_slack_channel_id=stored[1],
            )
        serializer = CodeReviewApprovalRepositoryWriteSerializer(
            data=data, partial=current is not None, partial_update=current is not None, current=current
        )

        assert serializer.is_valid() is expected_valid, serializer.errors
        if not expected_valid:
            assert "broadcast_slack_channel_id" in serializer.errors

    @parameterized.expand(
        [
            ("slack_channel_name", "#eng-reviews_2", True),
            # The name goes into Slack and GitHub replies, where these would render as a mention or a link.
            ("team_mention", "@org/team", False),
            ("markdown_link", "[reviews](https://example.com)", False),
        ]
    )
    def test_broadcast_channel_name_cannot_carry_markup(self, _name: str, name: str, expected_valid: bool) -> None:
        serializer = CodeReviewApprovalRepositoryWriteSerializer(
            data={"repository": "PostHog/posthog", "broadcast_slack_channel_name": name}
        )

        assert serializer.is_valid() is expected_valid, serializer.errors

    @parameterized.expand(
        [
            ("create_in_all_mode", None, {"repository": "PostHog/posthog", "review_mode": "all", **_SWITCH_ON}, None),
            ("switch_on_in_stored_all_mode", ReviewMode.ALL, _SWITCH_ON, None),
            ("all_mode_and_switch_in_one_save", ReviewMode.LABEL, {"review_mode": "all", **_SWITCH_ON}, None),
            # The mode dropdown sends only review_mode, so the save must take the switch with it.
            ("all_mode_turns_the_switch_off", ReviewMode.LABEL, {"review_mode": "all"}, False),
            ("switch_on_in_label_mode", ReviewMode.LABEL, _SWITCH_ON, True),
        ]
    )
    def test_the_clean_review_switch_needs_label_mode(
        self, _name: str, stored_mode: ReviewMode | None, data: dict, expected_switch: bool | None
    ) -> None:
        # In all mode the switch only makes fallback routing wait for a silent review that never starts.
        current = None
        if stored_mode is not None:
            current = dataclasses.replace(
                _repo_config_dto(enabled=True, digest_enabled=False),
                review_mode=stored_mode,
                review_on_clean_external_review=True,
            )
        serializer = CodeReviewApprovalRepositoryWriteSerializer(
            data=data, partial=current is not None, partial_update=current is not None, current=current
        )

        if expected_switch is None:
            assert not serializer.is_valid()
            assert "review_on_clean_external_review" in serializer.errors
        else:
            assert serializer.is_valid(), serializer.errors
            assert serializer.validated_data["review_on_clean_external_review"] is expected_switch

    @parameterized.expand(
        [
            ("person_key", {"@alice": "area: alice"}, False),
            ("blank_label", {"team-alpha": "  "}, False),
            ("label_too_long_for_github", {"team-alpha": "x" * 51}, False),
            ("too_many_teams", {f"team-{index}": "area" for index in range(101)}, False),
            ("clears_every_label", {}, True),
        ]
    )
    def test_fork_labels_take_only_team_slugs_and_github_label_names(
        self, _name: str, labels: dict[str, str], valid: bool
    ) -> None:
        serializer = CodeReviewApprovalRepositoryWriteSerializer(
            data={"routing_fork_labels": labels},
            partial=True,
            partial_update=True,
            current=_repo_config_dto(enabled=True, digest_enabled=False),
        )

        assert serializer.is_valid() is valid, serializer.errors


class TestReviewRunAPI(StamphogTeamScopedTestMixin, APIBaseTest):
    databases = PRODUCT_DATABASES

    def setUp(self) -> None:
        super().setUp()
        self.url = f"/api/projects/{self.team.id}/code_review/approvals/runs/"
        self.repo_config = StamphogRepoConfig.objects.unscoped().create(
            team_id=self.team.id, repository="PostHog/posthog", installation_id="1"
        )

    def _make_run(
        self,
        *,
        team=None,
        repo_config=None,
        pr_number: int = 1,
        status_value: str = "queued",
        output: dict | None = None,
    ) -> ReviewRun:
        team = team or self.team
        repo_config = repo_config or self.repo_config
        pull_request, _ = PullRequest.objects.unscoped().update_or_create(
            team_id=team.id,
            repo_config=repo_config,
            pr_number=pr_number,
            defaults={"pr_url": f"https://github.com/{repo_config.repository}/pull/{pr_number}"},
        )
        return ReviewRun.objects.unscoped().create(
            team_id=team.id,
            pull_request=pull_request,
            head_sha="abc123",
            status=status_value,
            output=output or {},
        )

    def test_list_only_returns_own_team_runs(self) -> None:
        other_team = Team.objects.create_with_data(organization=self.organization, initiating_user=self.user)
        other_repo_config = StamphogRepoConfig.objects.unscoped().create(
            team_id=other_team.id, repository="PostHog/other", installation_id="2"
        )
        mine = self._make_run()
        self._make_run(team=other_team, repo_config=other_repo_config)

        response = self.client.get(self.url)
        assert response.status_code == status.HTTP_200_OK
        ids = [row["id"] for row in response.json()["results"]]
        assert ids == [str(mine.id)]

    def test_filter_by_pr_number(self) -> None:
        self._make_run(pr_number=1)
        run_two = self._make_run(pr_number=2)

        response = self.client.get(self.url, {"pr_number": 2})
        assert response.status_code == status.HTTP_200_OK
        ids = [row["id"] for row in response.json()["results"]]
        assert ids == [str(run_two.id)]

    def test_non_integer_pr_number_returns_empty_not_500(self) -> None:
        # pr_number flows into an integer ORM filter; a non-integer value used to raise and 500.
        # It's exposed via the API/MCP, so a bad value must degrade to an empty 200, not crash.
        self._make_run(pr_number=1)
        response = self.client.get(self.url, {"pr_number": "abc"})
        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["results"] == []

    def test_filter_by_status(self) -> None:
        self._make_run(pr_number=1, status_value="completed")
        queued_run = self._make_run(pr_number=2, status_value="queued")

        response = self.client.get(self.url, {"status": "queued"})
        assert response.status_code == status.HTTP_200_OK
        ids = [row["id"] for row in response.json()["results"]]
        assert ids == [str(queued_run.id)]

    @parameterized.expand(
        [
            # Inbox provenance outranks the repo mode: a self-driving run is dispatched from the inbox
            # whether or not the repo also reviews every PR event.
            ("self_driving_beats_all_mode", ReviewMode.ALL, {"inbox_review": {"trigger": "inbox"}}, "self_driving"),
            ("self_driving_beats_label_mode", ReviewMode.LABEL, {"inbox_review": {"trigger": "inbox"}}, "self_driving"),
            ("manual_beats_label_mode", ReviewMode.LABEL, {"manual_review": {"acting_user_id": 1}}, "manual"),
            (
                "bot_admission_beats_label_mode",
                ReviewMode.LABEL,
                {"bot_admission": {"login": "renovate[bot]"}},
                "bot_admission",
            ),
            (
                "manual_beats_silent",
                ReviewMode.LABEL,
                {"manual_review": {"acting_user_id": 1}, "review_trigger": "reviewhog_clean"},
                "manual",
            ),
            (
                "silent_beats_label_mode",
                ReviewMode.LABEL,
                {"review_trigger": "reviewhog_clean"},
                "reviewhog_clean",
            ),
            (
                "silent_beats_all_mode",
                ReviewMode.ALL,
                {"review_trigger": "reviewhog_clean"},
                "reviewhog_clean",
            ),
            ("label_mode", ReviewMode.LABEL, {}, "label"),
            ("all_mode", ReviewMode.ALL, {}, "all"),
            # A trigger label still starts a run in ALL mode, and a mode change must not relabel older runs.
            ("stamped_label_beats_all_mode", ReviewMode.ALL, {"review_trigger": "label"}, "label"),
            ("stamped_all_beats_label_mode", ReviewMode.LABEL, {"review_trigger": "all"}, "all"),
        ]
    )
    def test_trigger_is_derived_and_filterable(
        self, _name: str, review_mode: ReviewMode, output: dict, expected: str
    ) -> None:
        # The facade derives `trigger` in Python and filters on it in SQL through two separate code
        # paths. They must agree: a run that reads as self-driving in the list has to be reachable by
        # the self-driving filter, or the filter quietly hides rows the table just showed.
        self.repo_config.review_mode = review_mode
        self.repo_config.save(update_fields=["review_mode"])
        run = self._make_run(output=output)

        listed = self.client.get(self.url)
        assert listed.status_code == status.HTTP_200_OK, listed.content
        assert [row["trigger"] for row in listed.json()["results"]] == [expected]

        filtered = self.client.get(self.url, {"trigger": expected})
        assert filtered.status_code == status.HTTP_200_OK, filtered.content
        assert [row["id"] for row in filtered.json()["results"]] == [str(run.id)]

    def test_unknown_trigger_returns_empty_not_everything(self) -> None:
        # The filter is exposed via API/MCP. An unrecognized value must narrow to nothing rather than
        # fall through and hand back the unfiltered list as if the filter had applied.
        self._make_run()
        response = self.client.get(self.url, {"trigger": "not-a-trigger"})
        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["results"] == []

    @parameterized.expand([("retrieve",), ("list",)])
    def test_output_excludes_raw_repo_content(self, endpoint: str) -> None:
        # run.output holds the full PR payload, changed-file patches, default-branch policy files, and
        # raw reviewer stdout. A project member without repo access can read this endpoint, so the API
        # must expose only the allowlisted, content-free summary — never the raw repo content.
        run = self._make_run()
        run.output = {
            "reviewer_raw": "SECRET reviewer stdout with patches",
            "pr": {"title": "secret PR", "body": "internal"},
            "files": [{"filename": "app.py", "patch": "@@ secret diff @@"}],
            "policy_files": {".stamphog/policy.yml": "secret policy"},
            "stamphog_version": "test-1.0.0",
            "reviewer_exit_code": 0,
        }
        run.save(update_fields=["output"])

        if endpoint == "retrieve":
            response = self.client.get(f"{self.url}{run.id}/")
            assert response.status_code == status.HTTP_200_OK
            output = response.json()["output"]
        else:
            response = self.client.get(self.url)
            assert response.status_code == status.HTTP_200_OK
            output = response.json()["results"][0]["output"]
        assert output == {"engine_version": "test-1.0.0", "reviewer_exit_code": 0}
        for leaked in ("reviewer_raw", "pr", "files", "policy_files"):
            assert leaked not in output


class TestReviewRequestAPI(StamphogTeamScopedTestMixin, APIBaseTest):
    databases = PRODUCT_DATABASES

    def setUp(self) -> None:
        super().setUp()
        self.url = f"/api/projects/{self.team.id}/code_review/approvals/runs/"
        self.repo_config = StamphogRepoConfig.objects.unscoped().create(
            team_id=self.team.id,
            repository="PostHog/posthog",
            installation_id="77",
            enabled=True,
            connected_by_user_id=self.user.id,
            # Label mode with no label on the PR: the request is what stands in for the label.
            review_mode=ReviewMode.LABEL,
        )
        self.github = fakes.GitHubRecorder()
        self.github.register_pr("PostHog/posthog", 5, self._pr())
        for target, replacement in (
            ("products.stamphog.backend.logic.github_client.github_request", self.github.github_request),
            (
                "products.stamphog.backend.logic.github_client.remember_observed_core_limit",
                fakes.noop_remember_observed_core_limit,
            ),
            (
                "products.stamphog.backend.logic.github_client.raise_if_github_rate_limited",
                fakes.noop_raise_if_github_rate_limited,
            ),
            (f"{_CLIENT}._get_installation_token", lambda *_args, **_kwargs: "ghs_test"),
            ("products.stamphog.backend.tasks.tasks.transaction.on_commit", lambda fn, using=None: fn()),
        ):
            patcher = patch(target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        workflow_patcher = patch("products.stamphog.backend.tasks.tasks.execute_stamphog_review_workflow")
        self.start_workflow = workflow_patcher.start()
        self.addCleanup(workflow_patcher.stop)

    def _pr(self, **overrides: Any) -> dict[str, Any]:
        pr = fakes.build_pull_request_event(
            action="opened",
            installation_id="77",
            repo="PostHog/posthog",
            number=5,
            title="feat: a change",
            body="",
            author_login="bob",
            head_sha="head1",
            head_ref="feat/change",
            base_sha="base1",
        )["pull_request"]
        return {**pr, **overrides}

    def _request(self, **extra: Any) -> Any:
        return self.client.post(self.url, {"repository": "posthog/posthog", "pr_number": 5, **extra}, format="json")

    def _turn_on_broadcast_requests(self) -> None:
        StamphogRepoConfig.objects.unscoped().filter(id=self.repo_config.id).update(
            broadcast_enabled=True, broadcast_slack_channel_id="C0123456789"
        )

    def test_request_queues_a_manual_run_past_label_mode(self) -> None:
        response = self._request()

        assert response.status_code == status.HTTP_201_CREATED, response.content
        body = response.json()
        assert body["created"] is True
        assert body["run"]["status"] == "queued"
        assert body["run"]["trigger"] == "manual"
        run = ReviewRun.objects.unscoped().get(id=body["run"]["id"])
        assert run.head_sha == "head1"
        assert run.output == {"manual_review": {"acting_user_id": self.user.id}, "review_trigger": "manual"}
        self.start_workflow.assert_called_once_with(review_run_id=str(run.id), team_id=self.team.id)

    @parameterized.expand(
        [
            # A QUEUED run lost its workflow start, so a repeat request restarts it.
            ("queued_restarts", ReviewRunStatus.QUEUED, None, False, True),
            ("reviewing_is_returned", ReviewRunStatus.REVIEWING, None, False, False),
            ("completed_is_returned", ReviewRunStatus.COMPLETED, None, False, False),
            ("failed_is_replaced", ReviewRunStatus.FAILED, "master", True, True),
            ("same_base_is_returned", ReviewRunStatus.COMPLETED, "master", False, False),
            # A base retarget changes the diff without moving the head.
            ("other_base_is_replaced", ReviewRunStatus.COMPLETED, "feat/parent", True, True),
            ("silent_in_flight_is_superseded", ReviewRunStatus.REVIEWING, None, True, True, True),
        ]
    )
    def test_repeat_request_dedupes_on_the_current_head(
        self,
        _name: str,
        existing_status: ReviewRunStatus,
        reviewed_base_ref: str | None,
        expect_created: bool,
        expect_start: bool,
        existing_silent: bool = False,
    ) -> None:
        first = self._request().json()["run"]["id"]
        output: dict[str, Any] = {"pr": {"base": {"ref": reviewed_base_ref}}} if reviewed_base_ref else {}
        if existing_silent:
            output["review_trigger"] = "reviewhog_clean"
        ReviewRun.objects.unscoped().filter(id=first).update(status=existing_status, output=output)
        self.start_workflow.reset_mock()

        response = self._request()

        assert response.status_code == (201 if expect_created else 200), response.content
        body = response.json()
        assert body["created"] is expect_created
        assert (body["run"]["id"] == first) is not expect_created
        assert self.start_workflow.called is expect_start
        if existing_silent:
            assert ReviewRun.objects.unscoped().get(id=first).status == ReviewRunStatus.SUPERSEDED

    def _deny_at_gate(self, run_id: str, deny_categories: list[str], run_status: ReviewRunStatus) -> None:
        # A gate denial is stored as a GATED WAIT, with the engine's refusal in the gate result.
        ReviewRun.objects.unscoped().filter(id=run_id).update(
            status=run_status,
            verdict=ReviewVerdict.WAIT,
            gate_result={
                "gate_blocked": True,
                "final_verdict": "REFUSED",
                "gates": [{"gate": "deny-list", "passed": False}],
                "classification": {"deny_categories": deny_categories},
            },
        )

    @parameterized.expand(
        [
            # A re-run of the Migration risk check can lift this denial, and the review says to ask again.
            ("migrations_only_is_revisited", ["migrations"], 0, ReviewRunStatus.GATED, True),
            ("other_category_is_returned", ["migrations", "infra_cicd"], 0, ReviewRunStatus.GATED, False),
            ("revisits_stop_at_the_cap", ["migrations"], 3, ReviewRunStatus.GATED, False),
            ("failed_revisits_do_not_count", ["migrations"], 3, ReviewRunStatus.FAILED, True),
        ]
    )
    def test_request_revisits_a_gate_denial_on_migrations_alone(
        self,
        _name: str,
        deny_categories: list[str],
        revisits_before: int,
        revisit_status: ReviewRunStatus,
        expect_created: bool,
    ) -> None:
        denied = self._request().json()["run"]["id"]
        self._deny_at_gate(denied, deny_categories, ReviewRunStatus.GATED)
        for _ in range(revisits_before):
            revisit = self._request().json()["run"]["id"]
            self._deny_at_gate(revisit, deny_categories, revisit_status)
            if revisit_status == ReviewRunStatus.GATED:
                denied = revisit
        self.start_workflow.reset_mock()

        body = self._request().json()

        assert body["created"] is expect_created
        assert self.start_workflow.called is expect_created
        if expect_created:
            run = ReviewRun.objects.unscoped().get(id=body["run"]["id"])
            assert run.output["migration_gate_revisit_of"] == denied
        else:
            assert body["run"]["id"] == denied

    def _finish_as(self, run_id: str, verdict: ReviewVerdict) -> None:
        # Store the context the way the workflow's fetch does, so the run records what its review saw.
        client = StamphogGitHubClient("77")
        output = {
            **ReviewRun.objects.unscoped().get(id=run_id).output,
            "pr": client.get_pr("PostHog/posthog", 5),
            "reviews": client.get_pr_reviews("PostHog/posthog", 5),
            "discussion": client.get_pr_discussion("PostHog/posthog", 5),
            "review_threads": client.get_pr_review_threads("PostHog/posthog", 5),
        }
        ReviewRun.objects.unscoped().filter(id=run_id).update(
            status=ReviewRunStatus.COMPLETED, verdict=verdict, output=output
        )

    def _comment(self, body: str, login: str = "bob", association: str = "MEMBER", bot: bool = False) -> None:
        user = {"login": login, "type": "Bot" if bot else "User"}
        self.github.issue_comments.setdefault(("PostHog/posthog", 5), []).append(
            {"user": user, "author_association": association, "body": body}
        )

    def _answer_but_fail_the_thread_read(self, error: Exception) -> None:
        self._comment("The flag is checked upstream.")
        patcher = patch(f"{_CLIENT}.get_pr_review_threads", side_effect=error)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _add_trigger_label(self) -> dict[str, Any]:
        runs = ReviewRun.objects.unscoped().filter(team_id=self.team.id).order_by("-created_at")
        newest_before = runs.first()
        payload = {
            "action": "labeled",
            "installation": {"id": "77"},
            "repository": {"full_name": "PostHog/posthog"},
            "pull_request": self.github.prs[("PostHog/posthog", 5)],
            "label": {"name": "stamphog"},
        }
        process_pull_request_event(payload, f"delivery-{uuid7()}")
        newest = runs.first()
        assert newest is not None
        return {"created": newest != newest_before, "run": {"id": str(newest.id)}}

    def _ask(self, via: str) -> dict[str, Any]:
        return self._request().json() if via == "api" else self._add_trigger_label()

    def _label_notices(self) -> list[str]:
        return [
            w["body"]["body"] for w in self.github.github_writes if w["kind"] in ("issue_comment", "issue_comment_edit")
        ]

    def _label_removals(self) -> list[str]:
        return [w["label"] for w in self.github.github_writes if w["kind"] == "remove_label"]

    @parameterized.expand(
        [
            (f"{name}_via_{via}", verdict, change, expect_created, notice, via)
            for name, verdict, change, expect_created, notice in [
                ("nothing_changed", ReviewVerdict.REFUSED, lambda t: None, False, "There are no new comments"),
                (
                    "stamphog_commented",
                    ReviewVerdict.REFUSED,
                    lambda t: t._comment("Not approved.", "stamphog[bot]", bot=True),
                    False,
                    "There are no new comments",
                ),
                (
                    "author_answered",
                    ReviewVerdict.REFUSED,
                    lambda t: t._comment("The flag is checked upstream."),
                    True,
                    None,
                ),
                ("escalation_answered", ReviewVerdict.ESCALATE, lambda t: t._comment("Owner signed off."), True, None),
                (
                    "evidence_unreadable",
                    ReviewVerdict.REFUSED,
                    lambda t: t._answer_but_fail_the_thread_read(
                        StamphogGitHubError("GraphQL errors", status_code=502)
                    ),
                    False,
                    "comments and reviews on this pull request could not be read",
                ),
                (
                    "evidence_read_shed",
                    ReviewVerdict.REFUSED,
                    lambda t: t._answer_but_fail_the_thread_read(GitHubEgressBudgetExhausted("budget spent")),
                    False,
                    "comments and reviews on this pull request could not be read",
                ),
                (
                    "approval_stands",
                    ReviewVerdict.APPROVED,
                    lambda t: t._comment("Thanks."),
                    False,
                    "This commit is already auto-approved",
                ),
                ("wait_stands", ReviewVerdict.WAIT, lambda t: t._comment("Thanks."), False, "does not repeat"),
                (
                    "review_in_flight",
                    ReviewVerdict.REFUSED,
                    lambda t: (
                        ReviewRun.objects.unscoped().filter(team_id=t.team.id).update(status=ReviewRunStatus.REVIEWING)
                    ),
                    False,
                    "This commit is already being reviewed",
                ),
            ]
            for via in ("api", "label")
        ]
    )
    def test_request_reviews_a_refused_head_again_only_for_new_evidence(
        self,
        _name: str,
        verdict: ReviewVerdict,
        change: Callable[[Any], None],
        expect_created: bool,
        notice: str | None,
        via: str,
    ) -> None:
        if via == "label":
            StamphogRepoConfig.objects.unscoped().filter(id=self.repo_config.id).update(review_mode=ReviewMode.ALL)
        first = self._ask(via)["run"]["id"]
        self._finish_as(first, verdict)
        change(self)
        self.start_workflow.reset_mock()

        body = self._ask(via)

        assert body["created"] is expect_created
        assert self.start_workflow.called is expect_created
        if expect_created:
            run = ReviewRun.objects.unscoped().get(id=body["run"]["id"])
            assert run.output["evidence_rerun_of"] == first
            assert run.output["review_trigger"] == ("manual" if via == "api" else "label")
        else:
            assert body["run"]["id"] == first
        if via == "api":
            return
        if notice is None:
            assert (self._label_removals(), self._label_notices()) == ([], [])
        else:
            assert self._label_removals() == ["stamphog"]
            assert len(self._label_notices()) == 1
            assert notice in self._label_notices()[0]

    @parameterized.expand([("api",), ("label",)])
    def test_evidence_re_runs_never_repeat_reviewed_evidence_and_stop_at_the_cap(self, via: str) -> None:
        if via == "label":
            StamphogRepoConfig.objects.unscoped().filter(id=self.repo_config.id).update(review_mode=ReviewMode.ALL)
        run_id = self._ask(via)["run"]["id"]
        self._finish_as(run_id, ReviewVerdict.REFUSED)

        def answer(text: str, *, fails: bool = False) -> dict:
            self._comment(text)
            body = self._ask(via)
            if body["created"] and fails:
                ReviewRun.objects.unscoped().filter(id=body["run"]["id"]).update(status=ReviewRunStatus.FAILED)
            elif body["created"]:
                self._finish_as(body["run"]["id"], ReviewVerdict.REFUSED)
            return body

        assert answer("First answer.")["created"] is True
        after_first = list(self.github.issue_comments[("PostHog/posthog", 5)])
        second = answer("Second answer.")
        assert second["created"] is True

        self.github.issue_comments[("PostHog/posthog", 5)] = after_first
        body = self._ask(via)
        assert (body["created"], body["run"]["id"]) == (False, second["run"]["id"])

        # A re-run that failed reviewed nothing, so it leaves the third slot free.
        assert answer("Third answer.", fails=True)["created"] is True
        third = answer("Fourth answer.")
        assert third["created"] is True
        body = answer("Fifth answer.")
        assert (body["created"], body["run"]["id"]) == (False, third["run"]["id"])
        if via == "label":
            assert "reached that limit" in self._label_notices()[-1]

    @parameterized.expand(
        [
            ("draft", {"draft": True}, "read"),
            ("bot_author", {"user": {"login": "renovate[bot]", "type": "Bot"}}, "write"),
            ("fork_author", {"author_association": "NONE"}, "write"),
            ("closed", {"state": "closed"}, "write"),
            ("author_below_write", {}, "read"),
        ]
    )
    def test_refused_requests_create_no_run(self, _name: str, pr_overrides: dict, author_permission: str) -> None:
        self.github.register_pr("PostHog/posthog", 5, self._pr(**pr_overrides))
        self.github.collaborator_permissions[("PostHog/posthog", "bob")] = author_permission

        response = self._request()

        assert response.status_code == status.HTTP_409_CONFLICT, response.content
        assert response.json()["code"] == "not_reviewable"
        assert not ReviewRun.objects.unscoped().filter(team_id=self.team.id).exists()
        assert self.github.github_writes == []

    @parameterized.expand(
        [
            ("nothing_turned_on", True, None),
            ("repository_out_of_the_project_channel", True, False),
            ("project_turned_off", False, None),
        ]
    )
    def test_broadcast_request_is_refused_while_the_repository_has_it_off(
        self, name: str, project_on: bool, repo_broadcast: bool | None
    ) -> None:
        if name != "nothing_turned_on":
            StamphogProjectSettings.objects.for_team(self.team.id).create(
                team_id=self.team.id, broadcast_enabled=project_on, broadcast_slack_channel_id="C0123456789"
            )
        StamphogRepoConfig.objects.unscoped().filter(id=self.repo_config.id).update(broadcast_enabled=repo_broadcast)

        response = self._request(allow_broadcast=True)

        assert response.status_code == status.HTTP_409_CONFLICT, response.content
        assert response.json()["code"] == "broadcast_off"
        assert not ReviewRun.objects.unscoped().filter(team_id=self.team.id).exists()
        assert not BroadcastRequest.objects.unscoped().filter(team_id=self.team.id).exists()
        assert self.github.request_priorities == []

    def test_broadcast_request_is_made_once_and_shown_on_the_run_and_pull_request(self) -> None:
        self._turn_on_broadcast_requests()
        with (
            patch("products.stamphog.backend.tasks.broadcast_requests.refresh_broadcast_request.delay") as refresh,
            patch("products.stamphog.backend.logic.broadcast_requests.ph_scoped_capture") as scoped_capture,
        ):
            first = self._request(allow_broadcast=True, note="Touches billing.")
            second = self._request(allow_broadcast=True, note="A second note.")

        assert first.status_code == status.HTTP_201_CREATED, first.content
        assert second.status_code == status.HTTP_200_OK, second.content
        request = BroadcastRequest.objects.unscoped().get(team_id=self.team.id)
        assert (request.status, request.head_sha, request.note) == (
            BroadcastRequestStatus.PENDING,
            "head1",
            "Touches billing.",
        )
        assert (request.requested_by_user_id, request.requested_via) == (self.user.id, BroadcastRequestSource.API)
        assert first.json()["broadcast_request"]["id"] == second.json()["broadcast_request"]["id"] == str(request.id)
        assert second.json()["run"]["broadcast_request"]["note"] == "Touches billing."
        assert (
            refresh.call_args_list
            == [call(team_id=self.team.id, broadcast_request_id=str(request.id), decided_head_sha="")] * 2
        )
        captured = scoped_capture.return_value.__enter__.return_value.call_args_list
        assert [
            (c.kwargs["event"], c.kwargs["properties"]["stamphog_broadcast_request_has_note"]) for c in captured
        ] == [("stamphog_broadcast_request_created", True)]
        # The note stays off the reviewer's context.
        assert "Touches billing." not in json.dumps(ReviewRun.objects.unscoped().get(team_id=self.team.id).output)

        runs = self.client.get(self.url).json()["results"]
        pull_requests = self.client.get(f"/api/projects/{self.team.id}/code_review/approvals/pull_requests/").json()
        assert (
            runs[0]["broadcast_request"]["status"]
            == pull_requests["results"][0]["broadcast_request"]["status"]
            == "pending"
        )

    @parameterized.expand(
        [
            ("in_flight", ReviewRunStatus.REVIEWING, ReviewVerdict.NONE, False, BroadcastRequestStatus.PENDING),
            ("gate_denial", ReviewRunStatus.GATED, ReviewVerdict.WAIT, True, BroadcastRequestStatus.OPEN),
            ("engine_error", ReviewRunStatus.COMPLETED, ReviewVerdict.ERROR, True, BroadcastRequestStatus.OPEN),
            (
                "approved",
                ReviewRunStatus.COMPLETED,
                ReviewVerdict.APPROVED,
                True,
                BroadcastRequestStatus.STAMPHOG_APPROVED,
            ),
            # Nothing may wake a delivered WAIT, so the ask reviews the head again, and nobody is asked yet.
            ("wait", ReviewRunStatus.COMPLETED, ReviewVerdict.WAIT, True, BroadcastRequestStatus.PENDING, True),
        ]
    )
    def test_broadcast_request_starts_from_the_published_verdict_at_the_head(
        self,
        _name: str,
        run_status: ReviewRunStatus,
        verdict: ReviewVerdict,
        posted: bool,
        expected: BroadcastRequestStatus,
        new_run: bool = False,
    ) -> None:
        run_id = self._request().json()["run"]["id"]
        ReviewRun.objects.unscoped().filter(id=run_id).update(
            status=run_status, verdict=verdict, verdict_posted_at=datetime(2026, 1, 5, tzinfo=UTC) if posted else None
        )
        self._turn_on_broadcast_requests()

        response = self._request(allow_broadcast=True)
        repeated = self._request(allow_broadcast=True)

        assert response.status_code == (status.HTTP_201_CREATED if new_run else status.HTTP_200_OK), response.content
        assert (response.json()["run"]["id"] != run_id) is new_run
        assert response.json()["broadcast_request"]["status"] == expected
        assert repeated.json()["broadcast_request"]["id"] == response.json()["broadcast_request"]["id"]
        assert BroadcastRequest.objects.unscoped().filter(team_id=self.team.id).count() == 1

    def test_request_needs_the_write_scope(self) -> None:
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="read-only",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["code_review_approval:read"],
        )
        self.client.logout()

        response = self.client.post(
            self.url,
            {"repository": "PostHog/posthog", "pr_number": 5},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert not ReviewRun.objects.unscoped().filter(team_id=self.team.id).exists()

    @parameterized.expand([("reviewed", "ok"), ("not_reviewed_yet", None), ("malformed_output", "malformed")])
    def test_retrieve_returns_the_reviewer_reasoning(self, _name: str, stored: str | None) -> None:
        pull_request = PullRequest.objects.unscoped().create(
            team_id=self.team.id, repo_config=self.repo_config, pr_number=5, pr_url="https://github.com/x/y/pull/5"
        )
        engine_output: dict[str, Any] = {
            "final_verdict": "REFUSED",
            "reviewer": {
                "reasoning": "Touches auth. ![x](https://evil.example.com/leak.png)",
                "issues": ["Missing test"],
                "change_summary": "Adds a login check.",
            },
            "review_body": "Refused: touches auth.",
            "gates": [],
        }
        if stored == "malformed":
            engine_output = {"final_verdict": "ERROR", "reviewer": "bad", "gates": 1}
        output = {"reviewer_raw": f"uv noise\n{json.dumps(engine_output)}"} if stored else {}
        run = ReviewRun.objects.unscoped().create(
            team_id=self.team.id, pull_request=pull_request, head_sha="head1", output=output
        )

        body = self.client.get(f"{self.url}{run.id}/").json()

        reasoning = body["reasoning"]
        if stored == "ok":
            # The image is removed before the text leaves the API, because an MCP client can render it.
            assert reasoning == {
                "reasoning": "Touches auth. [image removed]",
                "showstoppers": ["Missing test"],
                "review_body": "Refused: touches auth.",
                "change_summary": "Adds a login check.",
            }
        else:
            assert reasoning == dict.fromkeys(["reasoning", "showstoppers", "review_body", "change_summary"])
        assert "reviewer_raw" not in body["output"]
        assert self.client.get(self.url).json()["results"][0]["reasoning"] is None


class TestSyncInstallationAPI(StamphogTeamScopedTestMixin, APIBaseTest):
    databases = PRODUCT_DATABASES

    def setUp(self) -> None:
        super().setUp()
        self.url = f"/api/projects/{self.team.id}/code_review/approvals/repositories/sync_installation/"
        self.state = _install_state(self.team.id, self.user.id)

    @patch(f"{_GITHUB_FACADE}.list_user_accessible_repositories")
    @patch(f"{_VIEWS}.user_can_access_installation", return_value=True)
    @patch(f"{_VIEWS}.exchange_oauth_code_for_user_token", return_value="user-token")
    def test_syncs_merge_into_the_snapshot_without_rows(self, mock_exchange, mock_verify, mock_list) -> None:
        # An install can surface hundreds of repos, so a sync only records what the member can reach.
        # A second member who sees fewer repos must not hide the ones the first member listed.
        payload = {"installation_id": "42", "code": "oauth-code", "state": self.state}
        mock_list.return_value = ["PostHog/posthog", "PostHog/other"]
        assert self.client.post(self.url, payload, format="json").status_code == status.HTTP_200_OK
        mock_list.return_value = ["PostHog/posthog", "PostHog/third"]

        response = self.client.post(self.url, payload, format="json")

        assert response.status_code == status.HTTP_200_OK, response.content
        mock_verify.assert_called_with("42", "user-token")
        body = response.json()
        # The explicit-id path never discovers, so app_not_installed is always false there.
        assert (body["synced"], body["skipped"], body["available_count"], body["app_not_installed"]) == (
            [],
            [],
            3,
            False,
        )
        installation = StamphogInstallation.objects.unscoped().get(team_id=self.team.id, installation_id="42")
        assert installation.repositories == ["PostHog/other", "PostHog/posthog", "PostHog/third"]
        # The caller becomes the connector, the identity an added repo's review credentials are minted under.
        assert installation.connected_by_user_id == self.user.id
        assert not StamphogRepoConfig.objects.unscoped().filter(team_id=self.team.id).exists()

    @patch(
        f"{_GITHUB_FACADE}.list_user_accessible_repositories",
        return_value=["PostHog/mine", "PostHog/theirs"],
    )
    @patch(f"{_VIEWS}.user_can_access_installation", return_value=True)
    @patch(f"{_VIEWS}.exchange_oauth_code_for_user_token", return_value="user-token")
    def test_sync_skips_a_repo_another_team_already_owns(self, mock_exchange, mock_verify, mock_list) -> None:
        # A repo another team holds under this installation must answer as skipped and never be
        # offered for adding, or its webhooks would resolve to the wrong team.
        other_team = Team.objects.create_with_data(organization=self.organization, initiating_user=self.user)
        theirs = StamphogRepoConfig.objects.unscoped().create(
            team_id=other_team.id, repository="PostHog/theirs", installation_id="42"
        )

        response = self.client.post(
            self.url, {"installation_id": "42", "code": "oauth-code", "state": self.state}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert (body["synced"], body["skipped"], body["available_count"]) == ([], ["PostHog/theirs"], 1)
        theirs.refresh_from_db()
        assert theirs.team_id == other_team.id
        assert not (
            StamphogRepoConfig.objects.unscoped().filter(team_id=self.team.id, repository="PostHog/theirs").exists()
        )

    @patch(f"{_GITHUB_FACADE}.list_user_accessible_repositories", return_value=["PostHog/posthog"])
    @patch(f"{_VIEWS}.user_can_access_installation", return_value=True)
    @patch(f"{_VIEWS}.exchange_oauth_code_for_user_token", return_value="user-token")
    def test_sync_adopts_preexisting_manual_config(self, mock_exchange, mock_verify, mock_list) -> None:
        # A repo onboarded through the plain create path carries a blank installation_id. When the same
        # team later syncs the verified installation, that row must be adopted (its installation stamped)
        # rather than reported skipped and left unbound forever — but adopted DISABLED: the placeholder's
        # flags were set by someone who never proved GitHub access, so a member could otherwise pre-arm
        # enabled=True for a private repo and have reviews start the moment a teammate installs. The
        # review policy resets for the same reason: label mode pointed at a label nobody uses would
        # go live, reviewing nothing, the moment a manager turns the row on. Routing does not wait for
        # the row to turn on, so a preset routing mode would request reviewers as soon as it binds.
        manual = StamphogRepoConfig.objects.unscoped().create(
            team_id=self.team.id,
            repository="PostHog/posthog",
            installation_id="",
            enabled=True,
            digest_enabled=True,
            review_mode=ReviewMode.ALL,
            trigger_label="nobody-uses-this",
            routing_mode=RoutingMode.ALWAYS,
            routing_fork_labels={"team-alpha": "area: alpha"},
            review_on_clean_external_review=True,
            broadcast_enabled=True,
            broadcast_slack_channel_id="C0123456789",
            broadcast_slack_channel_name="reviews",
        )
        response = self.client.post(
            self.url, {"installation_id": "42", "code": "oauth-code", "state": self.state}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [row["repository"] for row in response.json()["synced"]] == ["PostHog/posthog"]
        assert response.json()["skipped"] == []
        manual.refresh_from_db()
        assert manual.installation_id == "42"
        assert manual.connected_by_user_id == self.user.id
        assert manual.enabled is False
        assert manual.digest_enabled is False
        assert manual.review_mode == ReviewMode.LABEL
        assert manual.trigger_label == StamphogRepoConfig._meta.get_field("trigger_label").get_default()
        assert manual.routing_mode == RoutingMode.OFF
        assert manual.routing_fork_labels == {}
        assert manual.review_on_clean_external_review is False
        assert (
            manual.broadcast_enabled,
            manual.broadcast_slack_channel_id,
            manual.broadcast_slack_channel_name,
        ) == (None, "", "")

    @patch(f"{_GITHUB_FACADE}.list_user_accessible_repositories", return_value=["PostHog/posthog"])
    @patch(f"{_VIEWS}.user_can_access_installation", return_value=True)
    @patch(f"{_VIEWS}.exchange_oauth_code_for_user_token", return_value="user-token")
    def test_sync_rebinds_repo_after_reinstall(self, mock_exchange, mock_verify, mock_list) -> None:
        # An uninstall/reinstall cycle mints a new installation id; the old binding is dead (the app
        # can only be installed once per repo). Re-syncing the verified new installation must rebind
        # the team's existing row instead of skipping it and leaving the repo dead forever.
        previous_connector_id = 4242
        stale = StamphogRepoConfig.objects.unscoped().create(
            team_id=self.team.id,
            repository="PostHog/posthog",
            installation_id="41",
            enabled=True,
            review_mode=ReviewMode.ALL,
            connected_by_user_id=previous_connector_id,
        )
        response = self.client.post(
            self.url, {"installation_id": "42", "code": "oauth-code", "state": self.state}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [row["repository"] for row in response.json()["synced"]] == ["PostHog/posthog"]
        stale.refresh_from_db()
        assert stale.installation_id == "42"
        assert stale.enabled is True  # settings survive the rebind
        assert stale.review_mode == ReviewMode.ALL  # including the review policy
        assert stale.connected_by_user_id == self.user.id
        # The restamp reads its before-value from the locked row, so the log names who held the
        # connection before this sync took it over.
        updates = ActivityLog.objects.filter(scope="StamphogRepoConfig", item_id=str(stale.id), activity="updated")
        connector_changes = []
        for log in updates:
            assert log.detail is not None
            connector_changes += [c for c in log.detail["changes"] if c["field"] == "connected_by_user_id"]
        assert len(connector_changes) == 1
        assert (connector_changes[0]["before"], connector_changes[0]["after"]) == (
            previous_connector_id,
            self.user.id,
        )

    @patch(f"{_GITHUB_FACADE}.list_user_accessible_repositories")
    @patch(f"{_VIEWS}.user_can_access_installation", return_value=False)
    @patch(f"{_VIEWS}.exchange_oauth_code_for_user_token", return_value="user-token")
    def test_installation_not_owned_by_caller_is_rejected(self, mock_exchange, mock_verify, mock_list) -> None:
        # Regression: without ownership verification, a caller who learns another org's installation_id
        # could bind its repos under their own team and hijack its webhooks. A verified-but-unowned
        # installation must be refused and bind nothing.
        response = self.client.post(
            self.url, {"installation_id": "999", "code": "oauth-code", "state": self.state}, format="json"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        mock_list.assert_not_called()
        assert not StamphogRepoConfig.objects.unscoped().filter(installation_id="999").exists()

    @patch(f"{_GITHUB_FACADE}.list_user_accessible_repositories")
    @patch(f"{_VIEWS}.user_can_access_installation")
    @patch(f"{_VIEWS}.exchange_oauth_code_for_user_token", return_value=None)
    def test_unexchangeable_code_fails_closed(self, mock_exchange, mock_verify, mock_list) -> None:
        # A bad/expired code or unset OAuth creds yields no user token — fail closed with a 400 and bind
        # nothing, never fall through to the ownership check or the repo listing.
        response = self.client.post(
            self.url, {"installation_id": "42", "code": "bad-code", "state": self.state}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        mock_verify.assert_not_called()
        mock_list.assert_not_called()
        assert not StamphogRepoConfig.objects.unscoped().filter(installation_id="42").exists()

    @parameterized.expand(["team", "user"])
    @patch(f"{_GITHUB_FACADE}.list_user_accessible_repositories")
    @patch(f"{_VIEWS}.exchange_oauth_code_for_user_token")
    def test_state_for_another_team_or_user_is_rejected(self, mismatch, mock_exchange, mock_list) -> None:
        # CSRF guard: the callback binds an installation to the team AND the member named in the signed
        # state, not whoever's session posts it. A state minted for another team lets an attacker replay
        # their own installation into a victim's project; a state minted for another member lets one
        # project member complete another member's install under the second member's session. Both must
        # be refused before any OAuth exchange.
        if mismatch == "team":
            other_team = Team.objects.create_with_data(organization=self.organization, initiating_user=self.user)
            foreign_state = _install_state(other_team.id, self.user.id)
        else:
            foreign_state = _install_state(self.team.id, self.user.pk + 1)
        response = self.client.post(
            self.url, {"installation_id": "42", "code": "oauth-code", "state": foreign_state}, format="json"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        mock_exchange.assert_not_called()
        mock_list.assert_not_called()

    def test_invalid_state_is_rejected(self) -> None:
        # A tampered/garbage state token fails signature verification with a 400.
        response = self.client.post(
            self.url, {"installation_id": "42", "code": "oauth-code", "state": "not-a-real-token"}, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content

    def test_missing_code_is_rejected(self) -> None:
        # code is the ownership proof — the endpoint must require it.
        response = self.client.post(self.url, {"installation_id": "42", "state": self.state}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content

    @patch(f"{_GITHUB_FACADE}.list_user_accessible_repositories", return_value=["PostHog/posthog"])
    @patch(f"{_VIEWS}.list_user_installations", return_value=[{"id": "42", "account_login": "PostHog"}])
    @patch(f"{_VIEWS}.exchange_oauth_code_for_user_token", return_value="user-token")
    def test_discovery_without_installation_id_syncs_discovered_installation(
        self, mock_exchange, mock_discover, mock_list
    ) -> None:
        # An authorize callback carries no installation_id. The backend discovers the caller's
        # installations from the OAuth code (GitHub returns only installations of this App the user can
        # reach) and syncs them, so the client never has to supply a forgeable id.
        response = self.client.post(self.url, {"code": "oauth-code", "state": self.state}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.content
        mock_discover.assert_called_once_with("user-token")
        body = response.json()
        assert body["app_not_installed"] is False
        assert body["installations"] == []
        installation = StamphogInstallation.objects.unscoped().get(team_id=self.team.id)
        assert (installation.installation_id, installation.repositories) == ("42", ["PostHog/posthog"])

    @patch(f"{_GITHUB_FACADE}.list_user_accessible_repositories")
    @patch(
        f"{_VIEWS}.list_user_installations",
        return_value=[{"id": "100", "account_login": "AlphaOrg"}, {"id": "200", "account_login": "SharedOrg"}],
    )
    @patch(f"{_VIEWS}.exchange_oauth_code_for_user_token", return_value="user-token")
    def test_discovery_with_several_installations_binds_nothing_and_returns_choices(
        self, mock_exchange, mock_discover, mock_list
    ) -> None:
        # Reachability is not intent: a user in several orgs that all carry the App must pick which
        # installation this team binds. Binding them all would attach foreign orgs' repos here and, via
        # the oldest-wins webhook resolution, could blackhole another team's future connect.
        response = self.client.post(self.url, {"code": "oauth-code", "state": self.state}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["synced"] == []
        assert body["skipped"] == []
        assert body["app_not_installed"] is False
        assert body["installations"] == [
            {"id": "100", "account_login": "AlphaOrg"},
            {"id": "200", "account_login": "SharedOrg"},
        ]
        mock_list.assert_not_called()
        assert not StamphogInstallation.objects.unscoped().filter(team_id=self.team.id).exists()

    @patch(f"{_GITHUB_FACADE}.list_user_accessible_repositories")
    @patch(f"{_VIEWS}.list_user_installations", return_value=[])
    @patch(f"{_VIEWS}.exchange_oauth_code_for_user_token", return_value="user-token")
    def test_discovery_with_no_installations_reports_app_not_installed(
        self, mock_exchange, mock_discover, mock_list
    ) -> None:
        # Discovery reached no installation the user can see: the App isn't installed anywhere for them.
        # Not an error — return app_not_installed so the frontend routes them to the install page, binding
        # nothing and never touching the repo-enumeration path.
        response = self.client.post(self.url, {"code": "oauth-code", "state": self.state}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["app_not_installed"] is True
        assert body["synced"] == []
        assert body["skipped"] == []
        mock_list.assert_not_called()
        assert not StamphogRepoConfig.objects.unscoped().filter(team_id=self.team.id).exists()


class TestRoutingRunAPI(StamphogTeamScopedTestMixin, APIBaseTest):
    databases = PRODUCT_DATABASES

    _PIN = {"reason": "new_path", "path": "products/alpha/new/"}
    _FILE = {
        "path": "products/alpha/new/b.py",
        "previous_path": None,
        "status": "added",
        "additions": 20,
        "deletions": 0,
        "owners_source": "products/alpha/owners.yaml",
    }
    # Runs recorded before `owners_source` existed have no such key.
    _OLD_FILE = {
        "path": "products/beta/c.py",
        "previous_path": None,
        "status": "modified",
        "additions": 1,
        "deletions": 1,
    }

    def setUp(self) -> None:
        super().setUp()
        self.url = f"/api/projects/{self.team.id}/code_review/approvals/reviewer_routing/"
        repo_config = StamphogRepoConfig.objects.unscoped().create(
            team_id=self.team.id, repository="PostHog/posthog", installation_id="1"
        )
        self.run_one = self._make_run(
            self.team.id,
            repo_config,
            1,
            [
                {
                    "owner": "team-alpha",
                    "kind": "team",
                    "outcome": "requested",
                    "reason": "new_path",
                    "pins": [self._PIN],
                    "files": [self._FILE],
                },
                {
                    "owner": "team-beta",
                    "kind": "team",
                    "outcome": "cut",
                    "reason": "model_cut",
                    "model_reason": "Only renames an import.",
                    "files": [self._OLD_FILE],
                },
            ],
        )
        self._make_run(
            self.team.id,
            repo_config,
            2,
            [{"owner": "team-gamma", "kind": "team", "outcome": "requested", "reason": "model_kept"}],
        )
        # Another team's run about the same owner must never show up.
        other_team = Team.objects.create_with_data(organization=self.organization, initiating_user=self.user)
        other_config = StamphogRepoConfig.objects.unscoped().create(
            team_id=other_team.id, repository="PostHog/other", installation_id="2"
        )
        self.other_teams_run = self._make_run(
            other_team.id,
            other_config,
            3,
            [{"owner": "team-beta", "kind": "team", "outcome": "requested", "reason": "model_kept"}],
        )

    def _make_run(
        self, team_id: int, repo_config: StamphogRepoConfig, pr_number: int, owners: list[dict]
    ) -> RoutingRun:
        pull_request = PullRequest.objects.unscoped().create(
            team_id=team_id, repo_config=repo_config, pr_number=pr_number
        )
        return self._log_run(pull_request, owners)

    def _log_run(self, pull_request: PullRequest, owners: list[dict]) -> RoutingRun:
        team_id = pull_request.team_id
        run = RoutingRun.objects.unscoped().create(
            team_id=team_id,
            pull_request=pull_request,
            head_sha=f"head-{pull_request.pr_number}",
            mode=RoutingMode.ALWAYS,
            trigger="opened",
            scope="full",
            model="claude-haiku-5-5",
            owners_sha="owners-1",
        )
        for owner in owners:
            RoutingRunOwner.objects.unscoped().create(team_id=team_id, run=run, **owner)
        return run

    @parameterized.expand(
        [
            ("everything_in_the_team", {}, [2, 1]),
            ("by_owner", {"owner": "team-beta"}, [1]),
            ("by_pull_request", {"pr_number": 2}, [2]),
            ("by_head_sha", {"head_sha": "head-2"}, [2]),
            ("by_outcome", {"outcome": "cut"}, [1]),
            ("by_any_of_several_outcomes", {"outcome": "cut,requested"}, [2, 1]),
            ("by_outcomes_as_a_json_array", {"outcome": '["cut","requested"]'}, [2, 1]),
            ("by_one_outcome_as_a_json_array", {"outcome": '["cut"]'}, [1]),
            ("by_reason", {"reason": "model_kept"}, [2]),
            ("by_owner_and_outcome_on_one_owner", {"owner": "team-alpha", "outcome": "cut"}, []),
        ]
    )
    def test_list_filters_the_teams_runs(self, _name: str, query: dict, expected_pr_numbers: list[int]) -> None:
        response = self.client.get(self.url, query)

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [run["pr_number"] for run in response.json()["results"]] == expected_pr_numbers

    @parameterized.expand([("created_after", [2]), ("created_before", [1])])
    def test_list_keeps_the_runs_inside_the_time_window(self, param: str, expected_pr_numbers: list[int]) -> None:
        now = timezone.now()
        runs = RoutingRun.objects.unscoped().filter(team_id=self.team.id)
        runs.filter(pull_request__pr_number=1).update(created_at=now - timedelta(days=3))
        runs.filter(pull_request__pr_number=2).update(created_at=now - timedelta(days=1))

        response = self.client.get(self.url, {param: (now - timedelta(days=2)).isoformat()})

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [run["pr_number"] for run in response.json()["results"]] == expected_pr_numbers

    @parameterized.expand(
        [
            (
                "newest_run_decides_the_owner_outcome",
                {"owner": "team-delta", "outcome": "not_requested", "latest_per_pr": "true"},
                [11],
            ),
            ("every_run_without_latest_per_pr", {"owner": "team-delta", "outcome": "not_requested"}, [11, 10]),
            (
                "window_never_falls_back_to_an_older_run",
                {"owner": "team-delta", "latest_per_pr": "true", "created_before": timedelta(days=-3, hours=-12)},
                [11],
            ),
            ("merged_after_is_inclusive", {"merged_after": timedelta(days=-1)}, [11]),
            ("merged_before_is_exclusive", {"merged_before": timedelta(days=-1), "latest_per_pr": "true"}, [10]),
            ("not_merged", {"merged": "false", "latest_per_pr": "true"}, [2, 1]),
            ("newest_merge_first", {"merged": "true", "latest_per_pr": "true", "ordering": "-merged_at"}, [11, 10]),
        ]
    )
    def test_list_shows_what_landed_in_an_owners_area(
        self, _name: str, query: dict[str, Any], expected_pr_numbers: list[int]
    ) -> None:
        now = timezone.now()
        repo_config = StamphogRepoConfig.objects.unscoped().get(team_id=self.team.id)
        # #10 merged before #11, but its newest run is the newer one, and it asked team-delta.
        landed = [
            (10, now - timedelta(days=2), [(-5, "not_requested"), (-3, "requested")]),
            (11, now - timedelta(days=1), [(-4, "not_requested")]),
        ]
        for pr_number, merged_at, runs in landed:
            pull_request = PullRequest.objects.unscoped().create(
                team_id=self.team.id, repo_config=repo_config, pr_number=pr_number, merged_at=merged_at
            )
            for days, outcome in runs:
                run = self._log_run(
                    pull_request, [{"owner": "team-delta", "kind": "team", "outcome": outcome, "reason": "model_kept"}]
                )
                RoutingRun.objects.unscoped().filter(id=run.id).update(created_at=now + timedelta(days=days))

        params = {
            key: (now + value).isoformat() if isinstance(value, timedelta) else value for key, value in query.items()
        }
        response = self.client.get(self.url, params)

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert [run["pr_number"] for run in body["results"]] == expected_pr_numbers
        # With latest_per_pr, #10's two runs count as one pull request.
        assert body["count"] == len(expected_pr_numbers)

    def test_a_run_says_why_each_owner_was_or_was_not_asked(self) -> None:
        merged_at = timezone.now().replace(microsecond=0)
        PullRequest.objects.unscoped().filter(team_id=self.team.id, pr_number=1).update(
            title="Cache flag definitions per request",
            author_login="octocat",
            pr_url="https://github.com/PostHog/posthog/pull/1",
            merged_at=merged_at,
            additions=40,
            deletions=12,
            changed_files=3,
        )

        response = self.client.get(self.url, {"pr_number": 1})

        assert response.status_code == status.HTTP_200_OK, response.content
        pull_request = response.json()["results"][0]["pull_request"]
        assert {**pull_request, "merged_at": datetime.fromisoformat(pull_request["merged_at"])} == {
            "title": "Cache flag definitions per request",
            "author": "octocat",
            "url": "https://github.com/PostHog/posthog/pull/1",
            "merged_at": merged_at,
            "additions": 40,
            "deletions": 12,
            "changed_files": 3,
            "summary": None,
            "auto_approved": False,
        }
        # The stored size is 0 until the merge, which the API reports as unknown.
        PullRequest.objects.unscoped().filter(team_id=self.team.id, pr_number=1).update(merged_at=None)
        unmerged = self.client.get(self.url, {"pr_number": 1}).json()["results"][0]["pull_request"]
        assert (unmerged["additions"], unmerged["deletions"], unmerged["changed_files"]) == (None, None, None)
        owners = {owner["owner"]: owner for owner in response.json()["results"][0]["owners"]}
        assert owners["team-alpha"]["pins"] == [self._PIN]
        # The list stays small on a large pull request. One run carries the files.
        assert "files" not in owners["team-alpha"]
        beta = owners["team-beta"]
        assert (beta["outcome"], beta["reason"], beta["model_reason"]) == (
            "cut",
            "model_cut",
            "Only renames an import.",
        )

    @parameterized.expand(
        [
            ("no_review", [], None, None, False),
            (
                "one_team_summary_has_no_clause",
                [{"change_summary": "Caches flag definitions per request."}],
                "Caches flag definitions per request.",
                None,
                False,
            ),
            (
                "clause_per_team",
                [{"change_summary": "Splits the config. @PostHog/team-alpha: moves the loader."}],
                "Splits the config.",
                "moves the loader.",
                False,
            ),
            (
                "markdown_images_are_neutralized_in_the_summary_and_every_clause",
                [
                    {
                        "change_summary": (
                            "Adds a chart ![a](https://example.com/a.png). "
                            "@PostHog/team-alpha: moves ![b](https://example.com/b.png) the loader."
                        )
                    }
                ],
                "Adds a chart [image removed].",
                "moves [image removed] the loader.",
                False,
            ),
            (
                "newest_completed_summary_wins",
                [
                    {"change_summary": "Older summary.", "created_at": -2},
                    {"change_summary": "Newer summary.", "created_at": -1},
                    {"change_summary": "", "created_at": 0},
                    {"change_summary": "Failed run.", "status": ReviewRunStatus.FAILED, "created_at": 0},
                ],
                "Newer summary.",
                None,
                False,
            ),
            ("approved_at_the_routed_head", [{"verdict": "approved"}], None, None, True),
            ("approved_at_another_head", [{"verdict": "approved", "head_sha": "head-older"}], None, None, False),
            (
                "dismissed_approval",
                [{"verdict": "approved", "approval_dismissed_at": 0}],
                None,
                None,
                False,
            ),
            (
                "approval_retained_at_the_routed_head",
                [{"verdict": "approved", "head_sha": "head-older", "output": {"retained_head_shas": ["head-1"]}}],
                None,
                None,
                True,
            ),
        ]
    )
    def test_a_run_carries_the_review_summary_and_approval(
        self,
        _name: str,
        review_runs: list[dict[str, Any]],
        expected_summary: str | None,
        expected_alpha_clause: str | None,
        expected_approved: bool,
    ) -> None:
        now = timezone.now()
        pull_request = self.run_one.pull_request
        for fields in review_runs:
            times: dict[str, datetime] = {
                key: now + timedelta(days=fields[key])
                for key in ("created_at", "approval_dismissed_at")
                if key in fields
            }
            values: dict[str, Any] = {"head_sha": "head-1", "status": ReviewRunStatus.COMPLETED, **fields, **times}
            run = ReviewRun.objects.unscoped().create(team_id=self.team.id, pull_request=pull_request, **values)
            # created_at is auto_now_add, so the create ignores it.
            if "created_at" in times:
                ReviewRun.objects.unscoped().filter(id=run.id).update(created_at=times["created_at"])

        response = self.client.get(self.url, {"pr_number": 1})

        assert response.status_code == status.HTTP_200_OK, response.content
        run = response.json()["results"][0]
        assert run["pull_request"]["summary"] == expected_summary
        assert run["pull_request"]["auto_approved"] is expected_approved
        owners = {owner["owner"]: owner["summary"] for owner in run["owners"]}
        assert owners == {"team-alpha": expected_alpha_clause, "team-beta": None}

    def test_only_the_single_run_read_returns_each_owners_files(self) -> None:
        files = [{**self._FILE, "path": f"products/alpha/{lines}.py", "additions": lines} for lines in (5, 40, 1, 12)]
        RoutingRunOwner.objects.unscoped().filter(run=self.run_one, owner="team-alpha").update(files=files)

        listed = self.client.get(self.url, {"pr_number": 1}).json()["results"][0]
        one = self.client.get(f"{self.url}{self.run_one.id}/").json()

        alpha = next(owner for owner in listed["owners"] if owner["owner"] == "team-alpha")
        assert "files" not in alpha
        # The single-run read keeps every file.
        assert len(next(owner for owner in one["owners"] if owner["owner"] == "team-alpha")["files"]) == 4

    @parameterized.expand(
        [
            ("default_window", {}, [("team-alpha", 2), ("team-beta", 1), ("team-gamma", 1)]),
            ("custom_window", {"created_after": timedelta(days=-1)}, [("team-alpha", 1), ("team-gamma", 1)]),
        ]
    )
    def test_owners_count_distinct_pull_requests(
        self, _name: str, query: dict[str, Any], expected: list[tuple[str, int]]
    ) -> None:
        now = timezone.now()
        # A second run of #1 asks team-alpha again, which must not count #1 twice.
        self._log_run(
            self.run_one.pull_request,
            [{"owner": "team-alpha", "kind": "team", "outcome": "requested", "reason": "model_kept"}],
        )
        repo_config = self.run_one.pull_request.repo_config
        old = self._make_run(
            self.team.id,
            repo_config,
            4,
            [{"owner": "team-alpha", "kind": "team", "outcome": "cut", "reason": "model_cut"}],
        )
        self._make_run(
            self.team.id,
            repo_config,
            5,
            [{"owner": "team-alpha", "kind": "team", "outcome": "cut", "reason": "model_cut"}],
        )
        runs = RoutingRun.objects.unscoped()
        runs.filter(id=old.id).update(created_at=now - timedelta(days=120))
        runs.filter(team_id=self.team.id, pull_request__pr_number=1).update(created_at=now - timedelta(days=2))

        params = {key: (now + value).isoformat() for key, value in query.items()}
        response = self.client.get(f"{self.url}owners/", params)

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [(row["owner"], row["pr_count"]) for row in response.json()] == expected
        assert {row["kind"] for row in response.json()} == {"team"}

    def test_owners_accepts_a_key_with_the_read_scope(self) -> None:
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="read-only",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["code_review_approval:read"],
        )
        self.client.logout()

        response = self.client.get(f"{self.url}owners/", HTTP_AUTHORIZATION=f"Bearer {key_value}")

        assert response.status_code == status.HTTP_200_OK, response.content

    def test_runs_created_at_the_same_time_page_without_gaps(self) -> None:
        RoutingRun.objects.unscoped().filter(team_id=self.team.id).update(created_at=timezone.now())

        pages = [self.client.get(self.url, {"limit": 1, "offset": offset}).json()["results"] for offset in (0, 1)]

        assert [run["pr_number"] for page in pages for run in page] == [2, 1]

    def test_one_run_lists_the_files_each_owner_owns(self) -> None:
        response = self.client.get(f"{self.url}{self.run_one.id}/")

        assert response.status_code == status.HTTP_200_OK, response.content
        run = response.json()
        assert run["owners_sha"] == "owners-1"
        assert {owner["owner"]: owner["files"] for owner in run["owners"]} == {
            "team-alpha": [self._FILE],
            "team-beta": [{**self._OLD_FILE, "owners_source": None}],
        }

    @parameterized.expand(
        [
            ("no_record", None, None),
            (
                "waiting",
                {"status": "waiting", "mode": "fallback", "trigger": "opened", "waiting_since": -5},
                {"status": "waiting", "mode": "fallback", "trigger": "opened", "waiting_since": -5},
            ),
            (
                "fresh_claim",
                {"status": "routing", "mode": "always", "trigger": "opened", "scope": "full", "claimed_at": -5},
                {"status": "routing", "mode": "always", "trigger": "opened", "scope": "full", "claimed_at": -5},
            ),
            (
                "expired_requested_claim",
                {
                    "status": "requested",
                    "mode": "fallback",
                    "trigger": "verdict:approved",
                    "scope": "pinned",
                    "claimed_at": -180,
                    "routed_at": -179,
                    "pinned_routed_head": "head-1",
                },
                {
                    "status": "requested",
                    "mode": "fallback",
                    "trigger": "verdict:approved",
                    "scope": "pinned",
                    "claim_expired": True,
                    "claimed_at": -180,
                    "routed_at": -179,
                    "pinned_routed_head": "head-1",
                },
            ),
        ]
    )
    def test_a_pull_request_shows_its_latest_routing_record(
        self, _name: str, record: dict[str, Any] | None, expected: dict[str, Any] | None
    ) -> None:
        now = timezone.now().replace(microsecond=0)
        times = ("waiting_since", "claimed_at", "routed_at")

        def at(values: dict[str, Any]) -> dict[str, Any]:
            return {key: (now + timedelta(minutes=value) if key in times else value) for key, value in values.items()}

        stored = None
        if record is not None:
            # The plan, the comment and the claim's previous record must never leave the API.
            stored = {
                **{key: (value.isoformat() if key in times else value) for key, value in at(record).items()},
                "head_sha": "head-1",
                "claimed_by": "task-1",
                "candidates": [{"owner": "team-alpha", "model_reason": "author text"}],
                "pending_comment": "author text",
                "previous": {"status": "done"},
            }
        PullRequest.objects.unscoped().filter(team_id=self.team.id, pr_number=1).update(routing=stored)
        StamphogRepoConfig.objects.unscoped().filter(team_id=self.team.id).update(routing_mode=RoutingMode.FALLBACK)

        response = self.client.get(
            f"/api/projects/{self.team.id}/code_review/approvals/pull_requests/", {"pr_number": 1}
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        pull_request = response.json()["results"][0]
        assert pull_request["routing_mode"] == "fallback"
        routing = pull_request["routing"]
        if expected is None:
            assert routing is None
            return
        for key in times:
            routing[key] = datetime.fromisoformat(routing[key]) if routing[key] else None
        assert routing == {
            "head_sha": "head-1",
            "scope": None,
            "claim_expired": False,
            **dict.fromkeys(times),
            "full_routed_head": "",
            "pinned_routed_head": "",
            **at(expected),
        }

    def test_another_teams_run_is_not_found(self) -> None:
        response = self.client.get(f"{self.url}{self.other_teams_run.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestDigestRunAPI(StamphogTeamScopedTestMixin, APIBaseTest):
    databases = PRODUCT_DATABASES

    def test_a_run_reports_where_its_digest_went(self) -> None:
        # The run is the only record of a digest's destination now that routing is derived per run
        # rather than stored on a channel row. Losing these fields leaves "why did my digest go
        # there" unanswerable from anywhere but a worker log.
        # team-x's summary predates the repository key, and team-y posted nothing. Both are stored
        # shapes the page has to render. team-z's summary predates the `judged` key, so it was written
        # from PR bodies and must stay out of the API.
        old_shape_summary = {
            "headline": "Retries are on for exports.",
            "prs": [{"pr_number": 7, "title": "Retry exports", "url": "https://example.com/7", "author_login": "ada"}],
            "judged": True,
        }
        body_derived_summary = {
            "headline": "Text from a private pull request body.",
            "prs": [{"pr_number": 8, "title": "Private change", "url": "https://example.com/8", "author_login": "bo"}],
        }
        for channel_id, audience, summary in (
            ("C1", "team-x", old_shape_summary),
            ("C2", "team-y", {}),
            ("C3", "team-z", body_derived_summary),
        ):
            DigestRun.objects.unscoped().create(
                team_id=self.team.id,
                audience_key=audience,
                slack_channel_id=channel_id,
                # Stored bare, the way _match records it. The "#" belongs to display only.
                slack_channel_name=audience,
                resolution_source=ChannelResolutionSource.OWNERS_CONTACT,
                status=DigestRunStatus.COMPLETED,
                summary=summary,
            )

        url = f"/api/projects/{self.team.id}/code_review/approvals/digests/"
        body = self.client.get(url).json()
        assert {r["slack_channel_id"] for r in body["results"]} == {"C1", "C2", "C3"}
        assert {r["audience_key"] for r in body["results"]} == {"team-x", "team-y", "team-z"}
        assert {r["resolution_source"] for r in body["results"]} == {"owners_contact"}
        summaries = {r["audience_key"]: r["summary"] for r in body["results"]}
        assert summaries == {
            "team-x": {
                "headline": "Retries are on for exports.",
                "prs": [
                    {
                        "pr_number": 7,
                        "title": "Retry exports",
                        "url": "https://example.com/7",
                        "author_login": "ada",
                        "summary": "",
                        "repository": "",
                    }
                ],
            },
            "team-y": {"headline": "", "prs": []},
            "team-z": {"headline": "", "prs": []},
        }

        filtered = self.client.get(f"{url}?slack_channel_id=C1").json()
        assert [r["audience_key"] for r in filtered["results"]] == ["team-x"]
