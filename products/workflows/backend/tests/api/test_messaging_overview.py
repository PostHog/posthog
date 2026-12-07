from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin
from unittest.mock import patch

from django.core.cache import cache
from django.db import DatabaseError, connection
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext

from parameterized import parameterized
from rest_framework import status

from posthog.api.tagged_item import set_tags_on_object
from posthog.clickhouse.client.limit import DEFAULT_APP_ORG_CONCURRENT_QUERIES, app_org_concurrency_slot
from posthog.constants import AvailableFeature
from posthog.models.instance_setting import override_instance_config
from posthog.models.organization import OrganizationMembership
from posthog.models.user import User
from posthog.settings import CLICKHOUSE_PER_TEAM_QUERY_SETTINGS
from posthog.test.fixtures import create_app_metric2

from products.access_control.backend.models.access_control import AccessControl
from products.messaging.backend.facade.testing import create_code_email_for_test
from products.workflows.backend.facade.enums import HogFlowBatchJobState, MessageChannel, MessagingOverviewKind
from products.workflows.backend.facade.testing import create_batch_job_for_test
from products.workflows.backend.models import HogFlow, HogFlowBatchJob, HogFlowSchedule, TeamWorkflowsConfig
from products.workflows.backend.services.messaging_overview import (
    MessageFilterError,
    MessageRow,
    MessagingOverviewCreator,
    MetricCounts,
    matches_filters,
    parse_message_filters,
)

NOW = datetime(2026, 11, 20, 12, 30, tzinfo=UTC)

TRIGGER = {"id": "trigger_node", "name": "trigger", "type": "trigger", "config": {"type": "event"}}
EMAIL_STEP = {"id": "email", "name": "email", "type": "function_email", "config": {}}
PUSH_STEP = {"id": "push", "name": "push", "type": "function_push", "config": {}}
SMS_STEP = {"id": "sms", "name": "sms", "type": "function_sms", "config": {}}


@time_machine.travel(NOW, tick=False)
class TestMessagingOverview(ClickhouseTestMixin, APIBaseTest):
    def _flow(
        self,
        name: str,
        *,
        steps: list[dict[str, Any]] | None = None,
        status: str = HogFlow.State.ACTIVE,
        origin_product: str | None = None,
        **fields: Any,
    ) -> HogFlow:
        return HogFlow.objects.create(
            team=self.team,
            name=name,
            status=status,
            origin_product=origin_product,
            actions=[TRIGGER, *(steps if steps is not None else [EMAIL_STEP])],
            edges=[],
            **fields,
        )

    def _metric(self, source_id: object, metric_name: str, count: int, at: datetime = NOW) -> None:
        create_app_metric2(
            team_id=self.team.pk,
            app_source="hog_flow",
            app_source_id=str(source_id),
            metric_kind="email",
            metric_name=metric_name,
            count=count,
            timestamp=at,
        )

    def _get(self, **params: str | list[str]) -> dict[str, Any]:
        response = self.client.get(f"/api/projects/{self.team.pk}/hog_flows/messaging_overview/", params)
        assert response.status_code == status.HTTP_200_OK, response.json()
        return response.json()

    def _rows(self, body: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return {row["name"]: row for row in body["messages"]}

    def _restrict(self, member: User, *, visible: HogFlow) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        AccessControl.objects.create(team=self.team, resource="hog_flow", resource_id=None, access_level="none")
        AccessControl.objects.create(
            team=self.team,
            resource="hog_flow",
            resource_id=str(visible.id),
            access_level="viewer",
            organization_member=OrganizationMembership.objects.get(user=member, organization=self.organization),
        )

    def _deny(self, member: User, flow: HogFlow) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        AccessControl.objects.create(
            team=self.team,
            resource="hog_flow",
            resource_id=str(flow.id),
            access_level="none",
            organization_member=OrganizationMembership.objects.get(user=member, organization=self.organization),
        )

    def test_folds_batch_sends_into_their_workflow_and_counts_every_kind_of_message(self) -> None:
        broadcast = self._flow("Launch", origin_product=HogFlow.OriginProduct.BROADCASTS)
        batch_job_id = create_batch_job_for_test(team_id=self.team.pk, workflow_id=str(broadcast.id))
        code_send = self._flow("password-reset", origin_product=HogFlow.OriginProduct.TRANSACTIONAL_EMAIL_KEYS)
        code_email_id = create_code_email_for_test(team_id=self.team.pk, key="password-reset", workflow_id=code_send.id)
        self._flow("unlinked-key", origin_product=HogFlow.OriginProduct.TRANSACTIONAL_EMAIL_KEYS)
        self._flow(
            "Receipt",
            origin_product=HogFlow.OriginProduct.TRANSACTIONAL_EMAILS,
            steps=[{**EMAIL_STEP, "config": {"template_uuid": "0193a1b2-0000-7000-8000-00000000abcd"}}],
        )
        mixed = self._flow("Onboarding", steps=[EMAIL_STEP, PUSH_STEP, SMS_STEP])
        switched = self._flow("Reminder", steps=[SMS_STEP])
        automation = self._flow("Tag users", steps=[])
        self._metric(batch_job_id, "email_sent", 100)
        self._metric(broadcast.id, "email_sent", 5)
        self._metric(code_send.id, "email_sent", 7)
        self._metric(mixed.id, "email_sent", 3)
        self._metric(mixed.id, "push_sent", 2)
        self._metric(automation.id, "email_sent", 50)
        self._metric(switched.id, "email_sent", 4)

        body = self._get()

        rows = self._rows(body)
        assert {name: (row["kind"], row["counts"]["email_sent"], row["channels"]) for name, row in rows.items()} == {
            "Launch": ("broadcast", 105, ["email"]),
            "password-reset": ("transactional", 7, ["email"]),
            "Receipt": ("transactional", 0, ["email"]),
            "Onboarding": ("workflow", 3, ["email", "push"]),
            "Reminder": ("workflow", 4, []),
            "unlinked-key": ("transactional", 0, ["email"]),
        }
        assert rows["password-reset"]["is_code_send"] is True
        assert rows["password-reset"]["code_email_id"] == str(code_email_id)
        assert (rows["unlinked-key"]["is_code_send"], rows["unlinked-key"]["code_email_id"]) == (True, None)
        assert rows["Receipt"]["template_id"] == "0193a1b2-0000-7000-8000-00000000abcd"
        assert body["totals"]["email_sent"] == 119
        assert body["totals"]["push_sent"] == 2
        assert sum(body["series"]["sent"]) == 121
        assert body["highlights"]["top_volume"]["name"] == "Launch"
        assert len(body["filter_options"]) == 6

    @override_settings(CLICKHOUSE_EVENTS_ONLINE_HOST="events-cluster.invalid")
    def test_reads_metrics_from_the_main_cluster_when_the_project_reads_the_native_events_table(self) -> None:
        flow = self._flow("Onboarding")
        self._metric(flow.id, "email_sent", 3)

        with override_instance_config("CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA_TEAMS", str(self.team.pk)):
            body = self._get()

        assert body["totals"]["email_sent"] == 3
        assert sum(self._rows(body)["Onboarding"]["sent_series"]) == 3

    def test_applies_the_projects_clickhouse_query_limits(self) -> None:
        self._metric(self._flow("Onboarding").id, "email_sent", 3)

        with patch.dict(CLICKHOUSE_PER_TEAM_QUERY_SETTINGS, {str(self.team.pk): {"max_query_size": 1}}):
            response = self.client.get(f"/api/projects/{self.team.pk}/hog_flows/messaging_overview/")

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR

    def test_a_full_query_slot_answers_429(self) -> None:
        with patch("posthog.clickhouse.client.limit.TEST", False), ExitStack() as slots:
            for _ in range(DEFAULT_APP_ORG_CONCURRENT_QUERIES):
                slots.enter_context(app_org_concurrency_slot(self.team))
            response = self.client.get(f"/api/projects/{self.team.pk}/hog_flows/messaging_overview/")

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS, response.json()
        assert int(response.headers["Retry-After"]) > 0

    def test_a_workflow_the_member_cannot_view_counts_nowhere(self) -> None:
        visible = self._flow("Visible")
        hidden = self._flow("Hidden")
        self._metric(visible.id, "email_sent", 10)
        self._metric(hidden.id, "email_sent", 1000)
        self._metric(hidden.id, "email_bounced_hard", 900)
        member = User.objects.create_and_join(self.organization, "member@example.com", "testtest")
        self._restrict(member, visible=visible)
        self.client.force_login(member)

        body = self._get()
        selected_hidden = self._get(workflow_ids=str(hidden.id))

        assert [row["name"] for row in body["messages"]] == ["Visible"]
        assert [option["name"] for option in body["filter_options"]] == ["Visible"]
        assert body["totals"]["email_sent"] == 10
        assert body["health"]["hard_bounce_rate"] is None or body["health"]["hard_bounce_rate"] == 0
        assert body["health"]["sending_allowance"] is None
        assert body["health"]["email_sending_paused"] is None
        assert selected_hidden["messages"] == []
        assert selected_hidden["totals"]["email_sent"] == 0

    @parameterized.expand(
        [
            ("only one workflow allowed", False, HogFlow.State.ACTIVE),
            ("one workflow denied", True, HogFlow.State.ACTIVE),
            ("one archived workflow denied", True, HogFlow.State.ARCHIVED),
            ("one deleted workflow denied", True, "deleted"),
            ("an admin denied one deleted workflow", True, "deleted", OrganizationMembership.Level.ADMIN),
            (
                "a creator denied their own workflow",
                True,
                HogFlow.State.ACTIVE,
                OrganizationMembership.Level.MEMBER,
                True,
            ),
        ]
    )
    def test_withholds_project_sending_state_without_leaking_it_into_the_status(
        self,
        _name: str,
        deny_one: bool,
        denied_status: str,
        member_level: OrganizationMembership.Level = OrganizationMembership.Level.MEMBER,
        denied_is_their_own: bool = False,
    ) -> None:
        visible = self._flow("Visible")
        denied = self._flow("Denied", status=HogFlow.State.ARCHIVED if denied_status == "deleted" else denied_status)
        TeamWorkflowsConfig.objects.update_or_create(team=self.team, defaults={"email_sending_suspended_at": NOW})
        member = User.objects.create_and_join(self.organization, "member@example.com", "testtest", level=member_level)
        if denied_is_their_own:
            HogFlow.objects.filter(pk=denied.pk).update(created_by=member)
        if deny_one:
            self._deny(member, denied)
            if denied_status == "deleted":
                denied.delete()
        else:
            self._restrict(member, visible=visible)
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

        admin_view = self._get()
        self.client.force_login(member)
        member_view = self._get()

        assert admin_view["health"]["email_sending_paused"] is True
        assert "email_sending_paused" in admin_view["health"]["status_reasons"]
        assert admin_view["health"]["sending_allowance"] is not None
        if denied_is_their_own:
            assert member_view["health"]["email_sending_paused"] is True
            assert member_view["health"]["sending_allowance"] is not None
        else:
            assert member_view["health"]["email_sending_paused"] is None
            assert member_view["health"]["sending_allowance"] is None
            assert "email_sending_paused" not in member_view["health"]["status_reasons"]

    @parameterized.expand(
        [
            ("enforced", "enforce", False, 100),
            ("shadow", "shadow", False, None),
            ("off", "off", False, None),
            ("enforced_after_a_failed_tier_lookup", "enforce", True, None),
        ]
    )
    def test_shows_the_daily_cap_only_while_the_allowance_is_enforced(
        self, _name: str, mode: str, lookup_fails: bool, emails_per_day: int | None
    ) -> None:
        self._flow("Onboarding")
        cache.clear()

        failing_lookup = (
            patch(
                "products.workflows.backend.utils.email_sending_tiers._resolve_team_email_sending_tier",
                side_effect=DatabaseError,
            )
            if lookup_fails
            else nullcontext()
        )
        with (
            override_settings(WORKFLOWS_EMAIL_TIER_MODE=mode, WORKFLOWS_EMAIL_TIER_DAILY_CAPS=[100, 1000]),
            failing_lookup,
        ):
            allowance = self._get()["health"]["sending_allowance"]

        assert allowance["emails_per_day"] == emails_per_day

    def test_rates_clicks_against_tracked_sends_only(self) -> None:
        mostly_untracked = self._flow("Mostly untracked")
        few_tracked = self._flow("Few tracked")
        tracked = self._flow("Tracked")
        for flow, sent, untracked, clicked in (
            (mostly_untracked, 1000, 900, 20),
            (few_tracked, 30, 15, 10),
            (tracked, 100, 0, 15),
        ):
            self._metric(flow.id, "email_sent", sent)
            self._metric(flow.id, "email_untracked", untracked)
            self._metric(flow.id, "email_link_clicked", clicked)

        body = self._get()

        assert body["highlights"]["top_click_rate"] == {
            "workflow_id": str(mostly_untracked.id),
            "name": "Mostly untracked",
            "kind": "workflow",
            "value": 0.2,
        }
        assert body["totals"]["email_untracked"] == 915
        assert self._rows(body)["Mostly untracked"]["counts"]["email_untracked"] == 900

    def test_lists_creators_and_tags_and_filters_only_the_table(self) -> None:
        owner = User.objects.create_and_join(
            self.organization, "owner@example.com", "testtest", first_name="Ada", last_name="Byron"
        )
        owner.hedgehog_config = {"use_as_profile": True, "color": "blue", "accessories": ["beret"]}
        owner.save()
        self.user.first_name = "Zoe"
        self.user.save()
        welcome = self._flow("Welcome", created_by=owner)
        launch = self._flow("Launch", origin_product=HogFlow.OriginProduct.BROADCASTS, created_by=self.user)
        bouncing = self._flow("Bouncing", steps=[EMAIL_STEP, PUSH_STEP])
        set_tags_on_object(["onboarding", "growth"], welcome)
        set_tags_on_object(["growth"], launch)
        self._metric(welcome.id, "email_sent", 30)
        self._metric(launch.id, "email_sent", 20)
        self._metric(bouncing.id, "email_sent", 100)
        self._metric(bouncing.id, "email_bounced_hard", 10)

        unfiltered = self._get()
        growth_not_broadcast = self._get(filter=["tag:GROWTH", "-type:broadcast"])
        either_owner = self._get(filter=["owner:ADA BYRON", f"owner:{self.user.email}"])

        rows = self._rows(unfiltered)
        assert rows["Welcome"]["created_by"] == {
            "uuid": str(owner.uuid),
            "first_name": "Ada",
            "last_name": "Byron",
            "email": "owner@example.com",
            "hedgehog_config": {"use_as_profile": True, "color": "blue", "accessories": ["beret"], "skin": None},
        }
        assert (rows["Welcome"]["tags"], rows["Launch"]["tags"], rows["Bouncing"]["tags"]) == (
            ["growth", "onboarding"],
            ["growth"],
            [],
        )
        assert rows["Bouncing"]["created_by"] is None
        assert unfiltered["available_tags"] == ["growth", "onboarding"]
        assert [owner["email"] for owner in unfiltered["available_owners"]] == ["owner@example.com", self.user.email]
        assert [row["name"] for row in growth_not_broadcast["messages"]] == ["Welcome"]
        assert growth_not_broadcast["count"] == 1
        assert growth_not_broadcast["totals"] == unfiltered["totals"]
        assert growth_not_broadcast["tab_counts"] == unfiltered["tab_counts"]
        assert [
            (row["name"], row["attention_reasons"], row["broadcast_state"]) for row in growth_not_broadcast["attention"]
        ] == [("Bouncing", ["bounce_rate_high"], None), ("Launch", ["broadcast_failed"], "failed")]
        assert growth_not_broadcast["attention"][0]["email_sent"] == 100
        assert [row["name"] for row in either_owner["messages"]] == ["Welcome", "Launch"]

    @parameterized.expand([("list", ["bad"]), ("string", "bad"), ("number", 123), ("boolean", True)])
    def test_omits_a_creators_hedgehog_when_its_look_is_malformed(self, _name: str, actor_options: Any) -> None:
        owner = User.objects.create_and_join(self.organization, "owner@example.com", "testtest")
        owner.hedgehog_config = {"version": 2, "use_as_profile": True, "actor_options": actor_options}
        owner.save()
        self._flow("Welcome", created_by=owner)

        body = self._get()

        assert self._rows(body)["Welcome"]["created_by"]["hedgehog_config"] is None

    @parameterized.expand([("negated_tag", "-tag:", 0), ("longest_key", "-channel:", 1)])
    def test_accepts_a_filter_value_of_the_longest_tag(self, _name: str, prefix: str, count: int) -> None:
        longest_tag = "t" * 255
        set_tags_on_object([longest_tag], self._flow("Welcome"))

        body = self._get(filter=f"{prefix}{longest_tag}")

        assert body["count"] == count

    def test_loads_creators_and_tags_without_a_query_per_message(self) -> None:
        def count_queries() -> int:
            with CaptureQueriesContext(connection) as queries:
                self._get()
            return len(queries)

        set_tags_on_object(["growth"], self._flow("First", created_by=self.user))
        self._get()
        one_message = count_queries()
        for index in range(4):
            member = User.objects.create_and_join(self.organization, f"member{index}@example.com", "testtest")
            set_tags_on_object([f"tag-{index}", "growth"], self._flow(f"Flow {index}", created_by=member))

        assert count_queries() == one_message

    def test_warns_about_failures_even_when_no_email_was_sent(self) -> None:
        flow = self._flow("Broken")
        self._metric(flow.id, "email_failed", 100)

        health = self._get()["health"]

        assert (health["status"], health["status_reasons"]) == ("warning", ["failure_rate_high"])

    @parameterized.expand(
        [
            ("7d", {"date_from": "7d"}, 75.0, {"email_sent": 4}),
            ("90d", {"date_from": "90d"}, None, None),
            (
                "comparison_on_expired_day",
                {"date_from": "2026-08-23T13:00:00Z", "date_to": "2026-08-24T13:00:00Z"},
                None,
                None,
            ),
        ]
    )
    def test_compares_with_the_range_before_only_while_metrics_reach_back(
        self, _name: str, params: dict[str, str], delta: float | None, previous: dict[str, int] | None
    ) -> None:
        flow = self._flow("Weekly")
        self._metric(flow.id, "email_sent", 7)
        self._metric(flow.id, "email_sent", 4, at=NOW - timedelta(days=10))

        body = self._get(**params)

        assert body["sent_delta_pct"] == delta
        assert self._rows(body)["Weekly"]["sent_delta_pct"] == delta
        if previous is None:
            assert body["previous_totals"] is None
        else:
            assert {key: body["previous_totals"][key] for key in previous} == previous

    def test_a_zero_previous_range_has_no_delta(self) -> None:
        flow = self._flow("New")
        self._metric(flow.id, "email_sent", 3)

        body = self._get(date_from="7d")

        assert body["previous_totals"]["email_sent"] == 0
        assert body["sent_delta_pct"] is None

    @parameterized.expand(
        [
            ("preset", {"date_from": "24h"}),
            ("future_end", {"date_from": "2026-11-19T13:00:00Z", "date_to": "9999-12-31T23:59:59Z"}),
        ]
    )
    def test_zero_fills_hourly_buckets_for_the_last_day(self, _name: str, params: dict[str, str]) -> None:
        flow = self._flow("Hourly")
        self._metric(flow.id, "email_sent", 2, at=NOW - timedelta(hours=3))
        self._metric(flow.id, "email_sent", 1, at=NOW - timedelta(days=2))

        body = self._get(**params)

        assert body["interval"] == "hour"
        assert len(body["series"]["labels"]) == 24
        assert body["series"]["labels"][-1] == "2026-11-20T12:00:00Z"
        assert body["series"]["sent"][-4] == 2
        assert sum(body["series"]["sent"]) == 2

    def test_sorts_tabs_and_pages_with_sparklines_for_the_page_only(self) -> None:
        busy = self._flow("Busy")
        bouncing = self._flow("Bouncing")
        self._flow("Draft", status=HogFlow.State.DRAFT)
        self._flow("Stopped", status=HogFlow.State.DRAFT, disabled_from_active=True)
        self._flow("Auto paused", email_sending_paused_at=NOW)
        self._metric(busy.id, "email_sent", 500)
        self._metric(bouncing.id, "email_sent", 100)
        self._metric(bouncing.id, "email_bounced", 10)
        self._metric(bouncing.id, "email_bounced_hard", 10)

        page = self._get(limit="1")
        attention = self._get(tab="needs_attention")

        assert page["tab_counts"] == {
            "all": 5,
            "needs_attention": 2,
            "live": 2,
            "scheduled": 0,
            "paused": 2,
            "drafts": 1,
        }
        assert page["count"] == 5
        assert [row["name"] for row in page["messages"]] == ["Busy"]
        assert len(page["messages"][0]["sent_series"]) == len(page["series"]["labels"])
        assert sum(page["messages"][0]["sent_series"]) == 500
        assert {row["name"]: row["attention_reasons"] for row in attention["messages"]} == {
            "Bouncing": ["bounce_rate_high"],
            "Auto paused": ["email_sending_paused"],
        }
        assert page["highlights"]["watch_out"]["name"] == "Bouncing"

    @parameterized.expand(
        [
            ("sending", HogFlowBatchJobState.QUEUED, False, "sending", ["all", "live"], []),
            ("sent", HogFlowBatchJobState.COMPLETED, False, "sent", ["all"], []),
            ("failed", HogFlowBatchJobState.FAILED, False, "failed", ["all", "needs_attention"], ["broadcast_failed"]),
            (
                "partially_sent",
                HogFlowBatchJobState.PARTIALLY_FAILED,
                False,
                "partially_sent",
                ["all", "needs_attention"],
                ["broadcast_failed"],
            ),
            ("scheduled", None, True, "scheduled", ["all", "scheduled"], []),
        ]
    )
    def test_places_broadcasts_in_tabs_by_their_latest_send(
        self,
        _name: str,
        run: HogFlowBatchJobState | None,
        schedule: bool,
        state: str,
        tabs: list[str],
        reasons: list[str],
    ) -> None:
        broadcast = self._flow("Launch", origin_product=HogFlow.OriginProduct.BROADCASTS)
        if run is not None:
            job_id = create_batch_job_for_test(team_id=self.team.pk, workflow_id=str(broadcast.id))
            HogFlowBatchJob.objects.filter(pk=job_id).update(status=run)
        if schedule:
            HogFlowSchedule.objects.create(
                team=self.team, hog_flow=broadcast, rrule="FREQ=WEEKLY;BYDAY=MO", starts_at=NOW + timedelta(days=3)
            )

        body = self._get()

        (row,) = body["messages"]
        assert (row["broadcast_state"], row["attention_reasons"]) == (state, reasons)
        assert [tab for tab, count in body["tab_counts"].items() if count] == tabs

    @parameterized.expand(
        [
            ("unknown_preset", {"date_from": "12d"}, "date_from"),
            ("past_retention", {"date_from": "2026-07-01T00:00:00Z"}, "date_from"),
            ("expired_day", {"date_from": "2026-08-22T13:00:00Z"}, "date_from"),
            (
                "reversed_within_an_hour",
                {"date_from": "2026-11-20T10:40:00Z", "date_to": "2026-11-20T10:20:00Z"},
                "date_from",
            ),
            ("bad_workflow_id", {"workflow_ids": "not-a-uuid"}, "workflow_ids"),
            ("unknown_filter_key", {"filter": "color:red"}, "filter"),
            ("filter_without_value", {"filter": "tag: "}, "filter"),
            ("filter_value_too_long", {"filter": "tag:" + "t" * 256}, "filter"),
            ("too_many_filters", {"filter": [f"tag:t{index}" for index in range(21)]}, "filter"),
            ("date_to_with_preset", {"date_from": "7d", "date_to": "2026-11-01T00:00:00Z"}, "date_to"),
            ("page_too_large", {"limit": "500"}, "limit"),
        ]
    )
    def test_rejects_invalid_parameters(self, _name: str, params: dict[str, Any], field: str) -> None:
        response = self.client.get(f"/api/projects/{self.team.pk}/hog_flows/messaging_overview/", params)

        assert (response.status_code, response.json()["attr"]) == (status.HTTP_400_BAD_REQUEST, field)


def _row(
    *,
    kind: MessagingOverviewKind = MessagingOverviewKind.WORKFLOW,
    channels: tuple[MessageChannel, ...] = (MessageChannel.EMAIL,),
    status: str = HogFlow.State.ACTIVE,
    broadcast_state: str | None = None,
    paused: bool = False,
    tags: tuple[str, ...] = (),
    created_by: MessagingOverviewCreator | None = None,
) -> MessageRow:
    return MessageRow(
        workflow_id="0193a1b2-0000-7000-8000-000000000001",
        name="Welcome",
        kind=kind,
        channels=channels,
        status=status,
        broadcast_state=broadcast_state,
        is_code_send=False,
        code_email_id=None,
        template_id=None,
        email_sending_paused=False,
        paused=paused,
        updated_at=NOW,
        needs_attention=False,
        attention_reasons=(),
        counts=MetricCounts(),
        sent_delta_pct=None,
        created_by=created_by,
        tags=tags,
    )


ADA = MessagingOverviewCreator(
    uuid=UUID("0193a1b2-0000-7000-8000-0000000000ad"),
    first_name="Ada",
    last_name="Byron",
    email="ada@example.com",
    hedgehog_config=None,
)


class TestMessageFilters(SimpleTestCase):
    @parameterized.expand(
        [
            ("no_filters", [], _row(), True),
            ("type", ["type:Broadcast"], _row(kind=MessagingOverviewKind.BROADCAST), True),
            ("other_type", ["type:broadcast"], _row(), False),
            ("one_key_matches_any_value", ["type:broadcast", "type:workflow"], _row(), True),
            ("every_key_must_match", ["type:workflow", "channel:push"], _row(), False),
            ("channel", ["channel:push"], _row(channels=(MessageChannel.EMAIL, MessageChannel.PUSH)), True),
            ("negated_channel", ["-channel:email"], _row(), False),
            ("status", ["status:draft"], _row(status=HogFlow.State.DRAFT), True),
            ("broadcast_state", ["status:scheduled"], _row(broadcast_state="scheduled"), True),
            ("paused", ["status:paused"], _row(paused=True), True),
            ("not_paused", ["status:paused"], _row(), False),
            ("tag_ignores_case", ["tag:Growth"], _row(tags=("growth",)), True),
            ("tag_is_exact", ["tag:grow"], _row(tags=("growth",)), False),
            ("negated_tag", ["tag:growth", "-tag:test"], _row(tags=("growth", "test")), False),
            ("owner_by_email", ["owner:ADA@example.com"], _row(created_by=ADA), True),
            ("owner_by_name", ["owner: ada byron "], _row(created_by=ADA), True),
            ("owner_by_uuid", [f"owner:{ADA.uuid}"], _row(created_by=ADA), True),
            ("no_owner", ["owner:ada@example.com"], _row(), False),
            ("negated_owner_without_one", ["-owner:ada@example.com"], _row(), True),
        ]
    )
    def test_matches_rows(self, _name: str, items: list[str], row: MessageRow, expected: bool) -> None:
        assert matches_filters(row, parse_message_filters(items)) is expected

    @parameterized.expand([("no_separator", "growth"), ("unknown_key", "name:x"), ("empty_value", "-tag:")])
    def test_rejects_malformed_filters(self, _name: str, item: str) -> None:
        with self.assertRaises(MessageFilterError):
            parse_message_filters([item])
