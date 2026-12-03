from uuid import uuid4

import pytest
from unittest.mock import Mock, call, patch

from celery.exceptions import Retry

from posthog.egress.github.transport import GitHubRateLimitError
from posthog.models.integration import GitHubIntegration

from products.signals.backend.github_identity import service, triggers
from products.signals.backend.github_identity.contracts import GitHubIdentitySyncOutcome
from products.signals.backend.tasks import sync_organization_github_identity_task as sync_task


def test_mapping_changes_coalesce_until_read_and_queue_again_during_the_read() -> None:
    org_id = uuid4()

    def queue() -> bool:
        return triggers.enqueue_github_identity_sync(org_id, allow_sandbox=False, reason="member_mapping_changed")

    def change_during_the_run(**kwargs: object) -> GitHubIdentitySyncOutcome:
        assert queue()
        assert not queue()
        return GitHubIdentitySyncOutcome(verified_members=0)

    with (
        patch.object(triggers, "org_github_integrations", return_value={"example": Mock()}),
        patch.object(triggers, "integration_lacks_members_permission", return_value=False),
        patch.object(sync_task, "apply_async") as publish,
        patch.object(service, "sync_organization_github_identity", side_effect=change_during_the_run),
    ):
        assert queue()
        assert not queue()
        first = publish.call_args.kwargs
        sync_task.apply(kwargs=first["kwargs"], task_id=first["task_id"]).get()
        assert publish.call_count == 2


def test_manual_sync_tracks_all_providers_and_survives_an_overlapping_job() -> None:
    org_id = uuid4()
    with (
        patch.object(triggers, "seed_verified_oauth_member_mappings") as seed,
        patch.object(
            triggers, "org_github_integrations", return_value={"first": Mock(), "second": Mock()}
        ) as enumerate_integrations,
        patch.object(triggers, "integration_lacks_members_permission", return_value=False),
        patch.object(sync_task, "apply_async") as publish,
    ):
        triggers.request_on_demand_organization_github_identity_sync(organization_id=org_id)
        triggers.request_on_demand_organization_github_identity_sync(organization_id=org_id)
    seed.assert_not_called()
    enumerate_integrations.assert_called_once()
    first, second = [job.kwargs["kwargs"] for job in publish.call_args_list]
    assert (first["github_org"], second["github_org"]) == ("first", "second")
    with (
        triggers.org_sync_lock(str(org_id)),
        patch.object(sync_task, "retry", side_effect=Retry()) as retry,
        patch.object(service, "sync_organization_github_identity") as run,
        pytest.raises(Retry),
    ):
        sync_task.run(**first)
    retry.assert_called_once()
    run.assert_not_called()
    with patch.object(
        service, "sync_organization_github_identity", return_value=GitHubIdentitySyncOutcome(verified_members=0)
    ):
        sync_task.run(**first)
    assert triggers.get_org_sync_status(org_id) == "running"
    with (
        patch.object(service, "sync_organization_github_identity", side_effect=RuntimeError("worker failed")),
        pytest.raises(RuntimeError, match="worker failed"),
    ):
        sync_task.run(**second)
    assert triggers.get_org_sync_status(org_id) == "failed"
    with pytest.raises(triggers.GitHubIdentitySyncThrottled):
        triggers.request_on_demand_organization_github_identity_sync(organization_id=org_id)


def test_rate_limit_resumes_with_the_denied_roster() -> None:
    github = Mock(spec=GitHubIntegration)
    github.list_teams.return_value = ([{"id": 11, "slug": "one"}, {"id": 12, "slug": "two"}], False)
    roster = {"success": True, "logins": [], "member_ids_by_login": {}}
    github.list_team_members_by_id.side_effect = [roster, GitHubRateLimitError("limited", retry_after=90), roster]
    key = f"signals:github_identity:test_progress:{uuid4()}"
    partial = service._fetch_github_org_team_snapshots(github, "example", key)
    assert isinstance(partial.retry_error, GitHubRateLimitError)
    assert [team.provider_role_id for team in partial.snapshots] == ["11"]
    assert [team.provider_role_id for team in partial.listed_teams] == ["11", "12"]
    result = service._fetch_github_org_team_snapshots(github, "example", key)
    assert result.snapshots is not None
    assert [team.provider_role_id for team in result.snapshots] == ["11", "12"]
    assert github.list_team_members_by_id.call_args_list == [call(11), call(12), call(12)]
    assert github.list_teams.call_count == 1
    assert github._wait_for_budget.call_count == 4


def test_webhook_retries_after_github_budget_resets() -> None:
    with (
        patch.object(triggers, "reconcile_webhook_team", side_effect=GitHubRateLimitError("limited", retry_after=120)),
        patch.object(sync_task, "retry", side_effect=Retry()) as retry,
        pytest.raises(Retry),
    ):
        sync_task.run(organization_id=str(uuid4()), github_org="example", team_id="10")
    assert retry.call_args.kwargs["countdown"] == 120
