from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
import time_machine
from unittest.mock import Mock, patch

from django.test import override_settings

from celery import Task
from celery.canvas import Signature
from celery.exceptions import Retry

from posthog.egress.github.transport import GitHubRateLimitError
from posthog.models.integration import GitHubIntegration

from products.signals.backend.github_identity import service, triggers
from products.signals.backend.github_identity.contracts import GitHubIdentitySyncOutcome
from products.signals.backend.tasks import sync_organization_github_identity_task as sync_task


@contextmanager
def queued_github_syncs(task: Task = sync_task) -> Iterator[list[Signature]]:
    jobs: list[Signature] = []

    def enqueue(**options: Any) -> None:
        jobs.append(task.signature(**options))

    with patch.object(task, "apply_async", new=enqueue):
        yield jobs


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
        queued_github_syncs() as jobs,
        patch.object(service, "sync_organization_github_identity", side_effect=change_during_the_run),
    ):
        assert queue()
        assert not queue()
        (first,) = jobs
        first.apply().get()
        assert len(jobs) == 2


def test_manual_sync_tracks_all_providers_and_survives_an_overlapping_job() -> None:
    org_id = uuid4()
    with queued_github_syncs() as jobs:
        with (
            patch.object(triggers, "org_github_integrations", return_value={"first": Mock(), "second": Mock()}),
            patch.object(triggers, "integration_lacks_members_permission", return_value=False),
        ):
            triggers.request_on_demand_organization_github_identity_sync(organization_id=org_id)
        triggers.request_on_demand_organization_github_identity_sync(organization_id=org_id)
    first, second = jobs
    assert (first.kwargs["github_org"], second.kwargs["github_org"]) == ("first", "second")
    with triggers.org_sync_lock(str(org_id)), pytest.raises(Retry) as busy:
        first.apply(throw=True)
    assert busy.value.when == 30
    with patch.object(
        service, "sync_organization_github_identity", return_value=GitHubIdentitySyncOutcome(verified_members=0)
    ):
        first.apply().get()
    assert triggers.get_org_sync_status(org_id) == "running"
    with (
        patch.object(service, "sync_organization_github_identity", side_effect=RuntimeError("worker failed")),
        pytest.raises(RuntimeError, match="worker failed"),
    ):
        second.apply(throw=True)
    assert triggers.get_org_sync_status(org_id) == "failed"
    with pytest.raises(triggers.GitHubIdentitySyncThrottled):
        triggers.request_on_demand_organization_github_identity_sync(organization_id=org_id)


def test_rate_limit_resumes_with_the_denied_roster() -> None:
    github = Mock(spec=GitHubIntegration)
    github.list_team_page.return_value = [{"id": 11, "slug": "one"}, {"id": 12, "slug": "two"}]
    first_roster = {"success": True, "logins": ["alice"], "member_ids_by_login": {"alice": 101}}
    github.list_team_members_by_id.side_effect = [first_roster, GitHubRateLimitError("limited", retry_after=90)]
    key = f"signals:github_identity:test_progress:{uuid4()}"
    partial = service._fetch_github_org_team_snapshots(github, "example", key)
    assert isinstance(partial.retry_error, GitHubRateLimitError)
    assert [team.provider_role_id for team in partial.snapshots] == ["11"]
    assert [team.provider_role_id for team in partial.listed_teams] == ["11", "12"]
    github.list_team_page.return_value = []
    available_rosters = {12: {"success": True, "logins": ["bob"], "member_ids_by_login": {"bob": 102}}}
    github.list_team_members_by_id.side_effect = available_rosters.__getitem__
    result = service._fetch_github_org_team_snapshots(github, "example", key)
    assert [(team.provider_role_id, team.member_logins) for team in result.snapshots] == [
        ("11", ("alice",)),
        ("12", ("bob",)),
    ]
    assert github._wait_for_budget.call_count == 4


def test_webhook_retries_after_github_budget_resets() -> None:
    with (
        patch.object(triggers, "reconcile_webhook_team", side_effect=GitHubRateLimitError("limited", retry_after=120)),
        pytest.raises(Retry) as retry,
    ):
        sync_task.apply(kwargs={"organization_id": str(uuid4()), "github_org": "example", "team_id": "10"}, throw=True)
    assert retry.value.when == 120


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
def test_daily_discovery_cooldown_expires_before_the_next_schedule() -> None:
    org_id = uuid4()
    with time_machine.travel("2026-01-01T03:24:00Z", tick=False) as clock:
        service.mark_org_sandbox_evaluated(org_id, "example")
        assert service.is_org_sandbox_on_cooldown(org_id, "example")
        clock.shift(timedelta(hours=23, minutes=59))
        assert not service.is_org_sandbox_on_cooldown(org_id, "example")
