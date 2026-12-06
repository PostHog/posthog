import logging
from datetime import timedelta

import pytest
from posthog.test.base import BaseTest
from unittest.mock import AsyncMock, MagicMock, patch

from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized
from slack_sdk.errors import SlackApiError
from temporalio import activity
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from posthog.integrations import IntegrationManager
from posthog.models import OrganizationMembership, User
from posthog.models.integration import Integration
from posthog.models.user_integration import UserIntegration

from products.slack_app.backend.facade.api import (
    WeakSlackMemberCounts,
    project_weak_slack_members_changed,
    resolve_weak_slack_member_id,
    weak_slack_member_counts,
    weak_slack_member_link_status,
)
from products.slack_app.backend.models import SlackWeakMemberLink
from products.slack_app.backend.services.weak_member_resolution import (
    WeakSlackMemberPick,
    WeakSlackMemberSyncBatchResult,
    pick_weak_slack_member,
    sync_weak_slack_member_links,
)
from products.slack_app.backend.temporal.sync_weak_member_links import (
    RecordWeakSlackMemberSyncFinishedInputs,
    SyncWeakSlackMemberBatchInputs,
    SyncWeakSlackMemberLinksInputs,
    SyncWeakSlackMemberLinksWorkflow,
    a_start_weak_slack_member_sync,
)


def _rate_limit_error(retry_after: str = "42") -> SlackApiError:
    response = MagicMock()
    response.status_code = 429
    response.headers = {"Retry-After": retry_after}
    response.get.side_effect = lambda key, default=None: "ratelimited" if key == "error" else default
    return SlackApiError("rate limited", response)


class TestPickWeakSlackMember(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "linked wins over email",
                "U_LINKED",
                "U_EMAIL",
                WeakSlackMemberPick(slack_member_id="U_LINKED", source=SlackWeakMemberLink.Source.LINKED),
            ),
            (
                "linked only",
                "U_LINKED",
                None,
                WeakSlackMemberPick(slack_member_id="U_LINKED", source=SlackWeakMemberLink.Source.LINKED),
            ),
            (
                "email match when no linked account",
                None,
                "U_EMAIL",
                WeakSlackMemberPick(slack_member_id="U_EMAIL", source=SlackWeakMemberLink.Source.EMAIL),
            ),
            (
                "blank linked falls back to email",
                "   ",
                "U_EMAIL",
                WeakSlackMemberPick(slack_member_id="U_EMAIL", source=SlackWeakMemberLink.Source.EMAIL),
            ),
            (
                "neither found stores empty string",
                None,
                None,
                WeakSlackMemberPick(slack_member_id="", source=SlackWeakMemberLink.Source.EMAIL),
            ),
            (
                "trims whitespace",
                " U_LINKED ",
                None,
                WeakSlackMemberPick(slack_member_id="U_LINKED", source=SlackWeakMemberLink.Source.LINKED),
            ),
        ]
    )
    def test_pick_weak_slack_member(
        self,
        _name: str,
        linked_member_id: str | None,
        email_member_id: str | None,
        expected: WeakSlackMemberPick,
    ) -> None:
        assert pick_weak_slack_member(linked_member_id=linked_member_id, email_member_id=email_member_id) == expected


class TestWeakSlackMemberResolution(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T_WORKSPACE",
            config={"team": {"id": "T_WORKSPACE"}},
            sensitive_config={"access_token": "xoxb-test"},
            created_by=self.user,
        )
        self.integration_record = IntegrationManager.slack.any.get(self.team.id, self.integration.id)

    def _add_member(self, email: str, *, is_active: bool = True) -> User:
        user = User.objects.create_user(email=email, password="password", first_name="Test")
        user.is_active = is_active
        user.save(update_fields=["is_active"])
        OrganizationMembership.objects.create(user=user, organization=self.organization)
        return user

    def test_sync_maps_linked_email_and_not_found_members_and_reports_counts(self) -> None:
        assert weak_slack_member_counts(self.team, self.integration.id) is None
        assert (
            weak_slack_member_link_status(
                team_id=self.team.id, integration_id=self.integration.id, user_id=self.user.id
            )
            is None
        )

        linked_user = self._add_member("linked@example.com")
        missing_user = self._add_member("missing@example.com")
        inactive_user = self._add_member("inactive@example.com", is_active=False)
        UserIntegration.objects.create(
            user=linked_user,
            kind=UserIntegration.IntegrationKind.SLACK,
            integration_id="U_LINKED",
            config={"slack_team_id": "T_WORKSPACE"},
        )

        looked_up_emails: list[str] = []

        def fake_lookup(email: str) -> dict | None:
            looked_up_emails.append(email)
            if email == self.user.email:
                return {"id": "U_PRIMARY"}
            return None

        with patch("products.slack_app.backend.services.weak_member_resolution.SlackIntegration") as slack_cls:
            slack_cls.return_value.get_member_by_email.side_effect = fake_lookup
            result = sync_weak_slack_member_links(
                team_id=self.team.id,
                integration_id=self.integration.id,
                trigger="connect",
                pace_seconds=0,
            )

        assert result.status == "completed"
        assert result.candidates == 3
        assert result.matched == 2
        assert result.is_first_sync is True
        assert sorted(looked_up_emails) == sorted([self.user.email, missing_user.email])

        links = {
            row.user_id: (row.slack_member_id, row.source)
            for row in SlackWeakMemberLink.objects.for_team(self.team.id).filter(integration_id=self.integration.id)
        }
        assert links == {
            self.user.id: ("U_PRIMARY", SlackWeakMemberLink.Source.EMAIL),
            linked_user.id: ("U_LINKED", SlackWeakMemberLink.Source.LINKED),
            missing_user.id: ("", SlackWeakMemberLink.Source.EMAIL),
        }
        assert inactive_user.id not in links
        assert weak_slack_member_counts(self.team, self.integration.id) == WeakSlackMemberCounts(
            matched=2, candidates=3
        )
        assert (
            weak_slack_member_link_status(
                team_id=self.team.id, integration_id=self.integration.id, user_id=self.user.id
            )
            is True
        )
        assert (
            weak_slack_member_link_status(
                team_id=self.team.id, integration_id=self.integration.id, user_id=missing_user.id
            )
            is False
        )
        assert project_weak_slack_members_changed(self.team, self.integration.id) is False

    def test_sync_stops_on_429_and_returns_cursor_and_retry_after(self) -> None:
        second_user = self._add_member("second@example.com")
        calls: list[str] = []

        def fake_lookup(email: str) -> dict | None:
            calls.append(email)
            if len(calls) == 2:
                raise _rate_limit_error("37")
            return {"id": f"U_{len(calls)}"}

        with patch("products.slack_app.backend.services.weak_member_resolution.SlackIntegration") as slack_cls:
            slack_cls.return_value.get_member_by_email.side_effect = fake_lookup
            result = sync_weak_slack_member_links(
                team_id=self.team.id,
                integration_id=self.integration.id,
                trigger="connect",
                pace_seconds=0,
            )

        ordered_ids = sorted([self.user.id, second_user.id])
        assert (
            SlackWeakMemberLink.objects.for_team(self.team.id)
            .filter(integration_id=self.integration.id, user_id=ordered_ids[0])
            .exists()
        )
        assert (
            not SlackWeakMemberLink.objects.for_team(self.team.id)
            .filter(integration_id=self.integration.id, user_id=ordered_ids[1])
            .exists()
        )
        assert result.status == "rate_limited"
        assert result.retry_after_seconds == 37
        assert result.next_after_user_id == ordered_ids[0]

    def test_weekly_sync_does_nothing_when_member_list_unchanged(self) -> None:
        SlackWeakMemberLink.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            integration_id=self.integration.id,
            user_id=self.user.id,
            slack_member_id="",
            source=SlackWeakMemberLink.Source.EMAIL,
            checked_at=timezone.now(),
        )

        with patch("products.slack_app.backend.services.weak_member_resolution.SlackIntegration") as slack_cls:
            result = sync_weak_slack_member_links(
                team_id=self.team.id,
                integration_id=self.integration.id,
                trigger="weekly",
                pace_seconds=0,
            )

        assert result.status == "unchanged"
        assert slack_cls.return_value.get_member_by_email.call_count == 0

    def test_weekly_sync_drops_departed_looks_up_new_and_retries_unmatched(self) -> None:
        unmatched_user = self._add_member("retry@example.com")
        departed_user = self._add_member("departed@example.com")
        now = timezone.now()
        SlackWeakMemberLink.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            integration_id=self.integration.id,
            user_id=self.user.id,
            slack_member_id="U_EXISTING",
            source=SlackWeakMemberLink.Source.EMAIL,
            checked_at=now,
        )
        SlackWeakMemberLink.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            integration_id=self.integration.id,
            user_id=unmatched_user.id,
            slack_member_id="",
            source=SlackWeakMemberLink.Source.EMAIL,
            checked_at=now,
        )
        SlackWeakMemberLink.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            integration_id=self.integration.id,
            user_id=departed_user.id,
            slack_member_id="U_GONE",
            source=SlackWeakMemberLink.Source.EMAIL,
            checked_at=now,
        )
        OrganizationMembership.objects.filter(user=departed_user, organization=self.organization).delete()
        new_user = self._add_member("new@example.com")
        assert project_weak_slack_members_changed(self.team, self.integration.id) is True

        looked_up: list[str] = []

        def fake_lookup(email: str) -> dict | None:
            looked_up.append(email)
            return {"id": "U_RETRY" if email == unmatched_user.email else "U_NEW"}

        with patch("products.slack_app.backend.services.weak_member_resolution.SlackIntegration") as slack_cls:
            slack_cls.return_value.get_member_by_email.side_effect = fake_lookup
            result = sync_weak_slack_member_links(
                team_id=self.team.id,
                integration_id=self.integration.id,
                trigger="weekly",
                pace_seconds=0,
            )

        assert result.status == "completed"
        assert result.candidates == 3
        assert result.matched == 3
        assert sorted(looked_up) == sorted([unmatched_user.email, new_user.email])

        links = {
            row.user_id: row.slack_member_id
            for row in SlackWeakMemberLink.objects.for_team(self.team.id).filter(integration_id=self.integration.id)
        }
        assert links == {
            self.user.id: "U_EXISTING",
            unmatched_user.id: "U_RETRY",
            new_user.id: "U_NEW",
        }

    def test_resolve_weak_slack_member_id_caches_lookup_and_skips_save_on_error(self) -> None:
        with patch("products.slack_app.backend.services.weak_member_resolution.SlackIntegration") as slack_cls:
            slack_cls.return_value.get_member_by_email.side_effect = _rate_limit_error("10")
            assert resolve_weak_slack_member_id(self.integration_record, self.user) is None
        assert not SlackWeakMemberLink.objects.for_team(self.team.id).exists()

        with patch("products.slack_app.backend.services.weak_member_resolution.SlackIntegration") as slack_cls:
            slack_cls.return_value.get_member_by_email.return_value = {"id": "U_FOUND"}
            assert resolve_weak_slack_member_id(self.integration_record, self.user) == "U_FOUND"
            assert resolve_weak_slack_member_id(self.integration_record, self.user) == "U_FOUND"
            slack_cls.return_value.get_member_by_email.assert_called_once_with(self.user.email)

    def test_weekly_sync_resumed_after_prune_and_first_429_retries_unmatched_member(self) -> None:
        departed_user = self._add_member("departed-429@example.com")
        now = timezone.now()
        SlackWeakMemberLink.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            integration_id=self.integration.id,
            user_id=self.user.id,
            slack_member_id="",
            source=SlackWeakMemberLink.Source.EMAIL,
            checked_at=now,
        )
        SlackWeakMemberLink.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            integration_id=self.integration.id,
            user_id=departed_user.id,
            slack_member_id="U_DEPARTED",
            source=SlackWeakMemberLink.Source.EMAIL,
            checked_at=now,
        )
        OrganizationMembership.objects.filter(user=departed_user, organization=self.organization).delete()

        with patch("products.slack_app.backend.services.weak_member_resolution.SlackIntegration") as slack_cls:
            slack_cls.return_value.get_member_by_email.side_effect = _rate_limit_error("15")
            first_batch = sync_weak_slack_member_links(
                team_id=self.team.id,
                integration_id=self.integration.id,
                trigger="weekly",
                pace_seconds=0,
            )

        assert first_batch.status == "rate_limited"
        assert first_batch.next_after_user_id is None

        with patch("products.slack_app.backend.services.weak_member_resolution.SlackIntegration") as slack_cls:
            slack_cls.return_value.get_member_by_email.return_value = {"id": "U_RECOVERED"}
            resumed_batch = sync_weak_slack_member_links(
                team_id=self.team.id,
                integration_id=self.integration.id,
                trigger="weekly",
                after_user_id=first_batch.next_after_user_id,
                resumed=True,
                pace_seconds=0,
            )

        assert resumed_batch.status == "completed"
        assert resumed_batch.matched == 1
        assert (
            SlackWeakMemberLink.objects.for_team(self.team.id)
            .get(integration_id=self.integration.id, user_id=self.user.id)
            .slack_member_id
            == "U_RECOVERED"
        )

    def test_resolve_prefers_live_oidc_link_invalidates_on_unlink_and_expires_negative_cache(self) -> None:
        # 1. Fresh negative cache stays cached; expired negative cache re-checks Slack.
        SlackWeakMemberLink.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            integration_id=self.integration.id,
            user_id=self.user.id,
            slack_member_id="",
            source=SlackWeakMemberLink.Source.EMAIL,
            checked_at=timezone.now(),
        )
        with patch("products.slack_app.backend.services.weak_member_resolution.SlackIntegration") as slack_cls:
            assert resolve_weak_slack_member_id(self.integration_record, self.user) is None
            slack_cls.return_value.get_member_by_email.assert_not_called()

        SlackWeakMemberLink.objects.for_team(self.team.id).filter(
            integration_id=self.integration.id, user_id=self.user.id
        ).update(checked_at=timezone.now() - timedelta(days=8))
        with patch("products.slack_app.backend.services.weak_member_resolution.SlackIntegration") as slack_cls:
            slack_cls.return_value.get_member_by_email.return_value = {"id": "U_FROM_EMAIL"}
            assert resolve_weak_slack_member_id(self.integration_record, self.user) == "U_FROM_EMAIL"

        # 2. Explicitly linking Slack via OIDC overrides cached email mapping immediately.
        user_link = UserIntegration.objects.create(
            user=self.user,
            kind=UserIntegration.IntegrationKind.SLACK,
            integration_id="U_OIDC",
            config={"slack_team_id": "T_WORKSPACE"},
        )
        with patch("products.slack_app.backend.services.weak_member_resolution.SlackIntegration") as slack_cls:
            assert resolve_weak_slack_member_id(self.integration_record, self.user) == "U_OIDC"
            slack_cls.return_value.get_member_by_email.assert_not_called()

        # 3. Unlinking deletes the linked cache row; even a lingering stale linked row is ignored.
        user_link.delete()
        assert (
            not SlackWeakMemberLink.objects.for_team(self.team.id)
            .filter(integration_id=self.integration.id, user_id=self.user.id)
            .exists()
        )
        SlackWeakMemberLink.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            integration_id=self.integration.id,
            user_id=self.user.id,
            slack_member_id="U_STALE_OIDC",
            source=SlackWeakMemberLink.Source.LINKED,
            checked_at=timezone.now(),
        )
        with patch("products.slack_app.backend.services.weak_member_resolution.SlackIntegration") as slack_cls:
            slack_cls.return_value.get_member_by_email.return_value = None
            assert resolve_weak_slack_member_id(self.integration_record, self.user) is None
        row = SlackWeakMemberLink.objects.for_team(self.team.id).get(
            integration_id=self.integration.id, user_id=self.user.id
        )
        assert row.slack_member_id == ""
        assert row.source == SlackWeakMemberLink.Source.EMAIL


@pytest.mark.asyncio
async def test_a_start_weak_slack_member_sync_ignores_already_running() -> None:
    client = MagicMock()
    client.start_workflow = AsyncMock(
        side_effect=WorkflowAlreadyStartedError(
            "slack-app-sync-weak-member-links:1:2", "slack-app-sync-weak-member-links"
        )
    )
    started = await a_start_weak_slack_member_sync(client, team_id=1, integration_id=2, trigger="connect")
    assert started is False


@pytest.mark.asyncio
async def test_sync_weak_member_links_workflow_paginates_sleeps_on_429_and_records_finish(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="temporalio.workflow")
    caplog.set_level(logging.INFO, logger="temporalio.activity")

    batch_calls: list[SyncWeakSlackMemberBatchInputs] = []
    finished_calls: list[RecordWeakSlackMemberSyncFinishedInputs] = []

    @activity.defn(name="sync_weak_slack_member_links_batch_activity")
    async def fake_batch(inputs: SyncWeakSlackMemberBatchInputs) -> WeakSlackMemberSyncBatchResult:
        batch_calls.append(inputs)
        if len(batch_calls) == 1:
            return WeakSlackMemberSyncBatchResult(
                status="more",
                candidates=0,
                matched=0,
                processed=50,
                next_after_user_id=100,
                is_first_sync=True,
            )
        if len(batch_calls) == 2:
            return WeakSlackMemberSyncBatchResult(
                status="rate_limited",
                candidates=60,
                matched=45,
                processed=5,
                next_after_user_id=105,
                retry_after_seconds=37,
                is_first_sync=True,
            )
        return WeakSlackMemberSyncBatchResult(
            status="completed",
            candidates=60,
            matched=55,
            processed=5,
            is_first_sync=True,
        )

    @activity.defn(name="record_weak_slack_member_sync_finished_activity")
    async def fake_record(inputs: RecordWeakSlackMemberSyncFinishedInputs) -> None:
        finished_calls.append(inputs)

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test-slack-weak-member-sync",
            workflows=[SyncWeakSlackMemberLinksWorkflow],
            activities=[fake_batch, fake_record],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await env.client.execute_workflow(
                SyncWeakSlackMemberLinksWorkflow.run,
                SyncWeakSlackMemberLinksInputs(team_id=7, integration_id=11, trigger="connect"),
                id=SyncWeakSlackMemberLinksWorkflow.workflow_id_for(7, 11),
                task_queue="test-slack-weak-member-sync",
                execution_timeout=timedelta(minutes=5),
            )

    assert [c.after_user_id for c in batch_calls] == [None, 100, 105]
    assert [c.is_first_sync for c in batch_calls] == [None, True, True]
    assert [c.resumed for c in batch_calls] == [False, False, True]
    assert result.status == "completed"
    assert result.candidates == 60
    assert result.matched == 55
    assert result.processed == 60
    assert result.is_first_sync is True
    assert finished_calls == [
        RecordWeakSlackMemberSyncFinishedInputs(
            team_id=7,
            integration_id=11,
            trigger="connect",
            status="completed",
            candidates=60,
            matched=55,
        )
    ]
