import asyncio
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import uuid4

from posthog.test.base import BaseTest, ClickhouseTestMixin
from unittest.mock import patch

from django.core.exceptions import SynchronousOnlyOperation

from asgiref.sync import async_to_sync
from langchain_core.runnables import RunnableConfig
from parameterized import parameterized

from posthog.schema import AssistantMessage, HumanMessage

from posthog.models.ai_events.test_util import bulk_create_ai_events
from posthog.models.event.util import bulk_create_events

from products.posthog_ai.backend.models.assistant import Conversation

from ee.hogai.chat_agent.slash_commands.commands.usage.command import UsageCommand
from ee.hogai.chat_agent.slash_commands.commands.usage.queries import (
    CLOUD_REGION_TO_TEAM_ID,
    CLOUD_REGION_TO_URL,
    DEFAULT_FREE_TIER_CREDITS,
    DEFAULT_GA_LAUNCH_DATE,
    POSTHOG_AI_PRODUCTS,
    AiUsagePeriod,
    format_usage_message,
    get_ai_credits,
    get_ai_free_tier_credits,
    get_ai_usage_period,
    get_conversation_start_time,
    get_ga_launch_date,
    get_past_month_start,
)
from ee.hogai.utils.types import AssistantState


class TestUsage(BaseTest):
    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.posthoganalytics.get_feature_flag_payload")
    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.get_instance_region")
    def test_get_ai_free_tier_credits_default(self, mock_region, mock_payload):
        """Test that teams without custom limits get the default free tier."""
        mock_region.return_value = "EU"
        mock_payload.return_value = None
        credits = get_ai_free_tier_credits(self.team)
        self.assertEqual(credits, DEFAULT_FREE_TIER_CREDITS)

    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.posthoganalytics.get_feature_flag_payload")
    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.get_instance_region")
    def test_get_ai_free_tier_credits_custom_eu(self, mock_region, mock_payload):
        """Test that EU internal team gets custom free tier limit from feature flag."""
        mock_region.return_value = "EU"
        mock_payload.return_value = {"EU": {str(self.team.id): 9999999}, "US": {str(self.team.id + 1): 9999999}}
        credits = get_ai_free_tier_credits(self.team)
        self.assertEqual(credits, 9999999)

    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.posthoganalytics.get_feature_flag_payload")
    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.get_instance_region")
    def test_get_ai_free_tier_credits_custom_us(self, mock_region, mock_payload):
        """Test that US internal team gets custom free tier limit from feature flag."""
        mock_region.return_value = "US"
        mock_payload.return_value = {"EU": {str(self.team.id + 1): 9999999}, "US": {str(self.team.id): 9999999}}
        credits = get_ai_free_tier_credits(self.team)
        self.assertEqual(credits, 9999999)

    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.posthoganalytics.get_feature_flag_payload")
    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.get_instance_region")
    def test_get_ai_free_tier_credits_fallback_when_region_unknown(self, mock_region, mock_payload):
        """Test that unknown regions fall back to default."""
        mock_region.return_value = None
        mock_payload.return_value = {"EU": {str(self.team.id): 9999999}}
        credits = get_ai_free_tier_credits(self.team)
        self.assertEqual(credits, DEFAULT_FREE_TIER_CREDITS)

    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.posthoganalytics.get_feature_flag_payload")
    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.get_instance_region")
    def test_get_ai_free_tier_credits_team_not_in_payload(self, mock_region, mock_payload):
        """Test that teams not in the payload get default credits."""
        mock_region.return_value = "EU"
        mock_payload.return_value = {"EU": {str(self.team.id + 1): 9999999}}
        credits = get_ai_free_tier_credits(self.team)
        self.assertEqual(credits, DEFAULT_FREE_TIER_CREDITS)

    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.posthoganalytics.get_feature_flag_payload")
    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.get_instance_region")
    def test_get_ai_free_tier_credits_invalid_payload(self, mock_region, mock_payload):
        """Test that invalid payloads fall back to default."""
        mock_region.return_value = "EU"
        mock_payload.return_value = "invalid"
        credits = get_ai_free_tier_credits(self.team)
        self.assertEqual(credits, DEFAULT_FREE_TIER_CREDITS)

    @parameterized.expand(
        [
            ("free_plan_limit", False, {"ai_credits": {"usage": 400, "limit": 500}}, None, 500),
            (
                "subscription_spend_limit",
                True,
                {"ai_credits": {"usage": 400, "limit": 15500}},
                None,
                DEFAULT_FREE_TIER_CREDITS,
            ),
            (
                "subscription_billing_free_tier",
                True,
                {"ai_credits": {"usage": 400, "limit": 15500, "free_tier_units": 500}},
                None,
                500,
            ),
            (
                "billing_free_tier_zero",
                True,
                {"ai_credits": {"usage": 400, "limit": 15500, "free_tier_units": 0}},
                None,
                0,
            ),
            (
                "subscription_unknown",
                None,
                {"ai_credits": {"usage": 400, "limit": 500}},
                None,
                DEFAULT_FREE_TIER_CREDITS,
            ),
            ("no_ai_credits_entry", False, {"events": {"usage": 10, "limit": 100}}, None, DEFAULT_FREE_TIER_CREDITS),
            ("no_usage", False, None, None, DEFAULT_FREE_TIER_CREDITS),
            ("limit_none", False, {"ai_credits": {"usage": 400, "limit": None}}, None, DEFAULT_FREE_TIER_CREDITS),
            ("limit_zero", False, {"ai_credits": {"usage": 400, "limit": 0}}, None, DEFAULT_FREE_TIER_CREDITS),
            ("flag_override_wins", False, {"ai_credits": {"usage": 400, "limit": 500}}, 9999999, 9999999),
        ]
    )
    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.posthoganalytics.get_feature_flag_payload")
    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.get_instance_region")
    def test_get_ai_free_tier_credits_from_organization_plan(
        self,
        _name,
        has_active_subscription,
        usage,
        override,
        expected,
        mock_region,
        mock_payload,
    ):
        mock_region.return_value = "EU"
        mock_payload.return_value = {"EU": {str(self.team.id): override}} if override is not None else None
        self.organization.has_active_subscription = has_active_subscription
        self.organization.usage = usage

        credits = get_ai_free_tier_credits(self.team)

        self.assertEqual(credits, expected)

    @parameterized.expand(
        [
            ("eu_cloud", "EU", CLOUD_REGION_TO_TEAM_ID["EU"], CLOUD_REGION_TO_URL["EU"], 2),
            ("us_cloud", "US", CLOUD_REGION_TO_TEAM_ID["US"], CLOUD_REGION_TO_URL["US"], 1),
            ("local_dev", None, CLOUD_REGION_TO_TEAM_ID["EU"], None, None),
        ]
    )
    def test_get_ai_credits_scopes_ai_events_query(
        self,
        _name,
        region,
        expected_team_to_query,
        expected_region_url,
        instance_group_index,
    ):
        begin = datetime(2026, 5, 1, tzinfo=UTC)
        end = datetime(2026, 5, 2, tzinfo=UTC)
        conversation_id = uuid4()

        with (
            patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.get_instance_region") as mock_region,
            patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.sync_execute") as mock_sync_execute,
            patch(
                "ee.hogai.chat_agent.slash_commands.commands.usage.queries.build_ai_billing_region_filter"
            ) as mock_region_filter,
        ):
            mock_region.return_value = region
            mock_sync_execute.return_value = [(42,)]
            if expected_region_url is not None:
                mock_region_filter.return_value = {
                    "region_group_property": f"$group_{instance_group_index}",
                    "region_url": expected_region_url,
                }

            credits = get_ai_credits(team_id=133393, begin=begin, end=end, conversation_id=conversation_id)

            self.assertEqual(credits, 42)
            query, params = mock_sync_execute.call_args[0][:2]
            self.assertEqual(params["team_to_query"], expected_team_to_query)
            self.assertEqual(params["session_id"], str(conversation_id))
            # Only PostHog AI bucket products count — posthog_code bills separately.
            self.assertIn("AND JSONExtractString(properties, 'ai_product') IN %(ai_products)s", query)
            self.assertEqual(params["ai_products"], tuple(POSTHOG_AI_PRODUCTS))
            if expected_region_url is None:
                self.assertNotIn("region_url", params)
                self.assertNotIn("%(region_url)s", query)
                mock_region_filter.assert_not_called()
            else:
                self.assertEqual(params["region_url"], expected_region_url)
                self.assertEqual(params["region_group_property"], f"$group_{instance_group_index}")
                mock_region_filter.assert_called_once_with(expected_team_to_query, expected_region_url)
                self.assertIn(
                    "AND JSONExtractString(properties, %(region_group_property)s) = %(region_url)s",
                    query,
                )

    def test_get_ai_credits_returns_zero_when_instance_group_missing(self):
        begin = datetime(2026, 5, 1, tzinfo=UTC)
        end = datetime(2026, 5, 2, tzinfo=UTC)
        conversation_id = uuid4()

        with (
            patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.get_instance_region") as mock_region,
            patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.sync_execute") as mock_sync_execute,
            patch(
                "ee.hogai.chat_agent.slash_commands.commands.usage.queries.build_ai_billing_region_filter",
                return_value=None,
            ),
        ):
            mock_region.return_value = "EU"

            credits = get_ai_credits(team_id=133393, begin=begin, end=end, conversation_id=conversation_id)

            self.assertEqual(credits, 0)
            mock_sync_execute.assert_not_called()

    def test_get_conversation_start_time_exists(self):
        """Test retrieving conversation start time for existing conversation."""
        conversation = Conversation.objects.create(
            team=self.team,
            user=self.user,
        )
        start_time = get_conversation_start_time(conversation.id)
        self.assertIsNotNone(start_time)
        self.assertEqual(
            cast(datetime, start_time).replace(microsecond=0),
            cast(datetime, conversation.created_at).replace(microsecond=0),
        )

    def test_get_conversation_start_time_not_exists(self):
        """Test that non-existent conversation returns None."""
        start_time = get_conversation_start_time(uuid4())
        self.assertIsNone(start_time)

    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.posthoganalytics.get_feature_flag_payload")
    def test_get_ga_launch_date_from_payload(self, mock_payload):
        """Test that GA launch date is fetched from feature flag payload."""
        mock_payload.return_value = {"ga_launch_date": "2025-12-01", "EU": {"1": 10000}}
        ga_date = get_ga_launch_date()
        self.assertEqual(ga_date, datetime(2025, 12, 1, tzinfo=UTC))

    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.posthoganalytics.get_feature_flag_payload")
    def test_get_ga_launch_date_fallback(self, mock_payload):
        """Test that GA launch date falls back to default when not in payload."""
        mock_payload.return_value = None
        ga_date = get_ga_launch_date()
        self.assertEqual(ga_date, DEFAULT_GA_LAUNCH_DATE)

    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.posthoganalytics.get_feature_flag_payload")
    def test_get_ga_launch_date_invalid_format(self, mock_payload):
        """Test that invalid date format falls back to default."""
        mock_payload.return_value = {"ga_launch_date": "invalid-date"}
        ga_date = get_ga_launch_date()
        self.assertEqual(ga_date, DEFAULT_GA_LAUNCH_DATE)

    def test_get_past_month_start_normal(self):
        """Test past month start when 30 days ago is after GA launch."""
        now = datetime(2025, 12, 20, tzinfo=UTC)
        with patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.datetime") as mock_datetime:
            mock_datetime.side_effect = lambda *args, **kw: datetime(*args, **kw)
            mock_datetime.now.return_value = now
            past_month_start = get_past_month_start()
            expected = datetime(2025, 11, 20, tzinfo=UTC)
            self.assertEqual(past_month_start, expected)

    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.posthoganalytics.get_feature_flag_payload")
    def test_get_past_month_start_capped_at_ga_launch(self, mock_payload):
        """Test that past month start is capped at GA launch date."""
        mock_payload.return_value = None
        now = DEFAULT_GA_LAUNCH_DATE + timedelta(days=10)
        with patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.datetime") as mock_datetime:
            mock_datetime.side_effect = lambda *args, **kw: datetime(*args, **kw)
            mock_datetime.now.return_value = now
            past_month_start = get_past_month_start()
            self.assertEqual(past_month_start, DEFAULT_GA_LAUNCH_DATE)

    def test_get_ai_usage_period_from_billing_context(self):
        billing_context = {
            "billing_period": {
                "current_period_start": "2026-05-02T14:51:12Z",
                "current_period_end": "2026-06-02T14:51:12Z",
                "interval": "month",
            },
            "billing_plan": "paid",
            "has_active_subscription": True,
            "products": [],
            "settings": {"autocapture_on": True, "active_destinations": 0},
            "subscription_level": "paid",
        }

        usage_period = get_ai_usage_period(self.team, billing_context)

        self.assertEqual(usage_period.label, "Billing period")
        self.assertEqual(usage_period.start, datetime(2026, 5, 2, 14, 51, 12, tzinfo=UTC))
        self.assertEqual(usage_period.end, datetime(2026, 6, 2, 14, 51, 12, tzinfo=UTC))
        self.assertEqual(usage_period.query_start, datetime(2026, 5, 2, 14, 51, 12, tzinfo=UTC))

    def test_get_ai_usage_period_from_organization_usage(self):
        self.organization.usage = {
            "period": ["2026-05-02T14:51:12Z", "2026-06-02T14:51:12Z"],
        }

        usage_period = get_ai_usage_period(self.team, None)

        self.assertEqual(usage_period.label, "Billing period")
        self.assertEqual(usage_period.start, datetime(2026, 5, 2, 14, 51, 12, tzinfo=UTC))
        self.assertEqual(usage_period.end, datetime(2026, 6, 2, 14, 51, 12, tzinfo=UTC))
        self.assertEqual(usage_period.query_start, datetime(2026, 5, 2, 14, 51, 12, tzinfo=UTC))

    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.posthoganalytics.get_feature_flag_payload")
    def test_get_ai_usage_period_caps_query_start_at_ga_launch(self, mock_payload):
        mock_payload.return_value = None
        self.organization.usage = {
            "period": ["2025-11-01T00:00:00Z", "2025-12-01T00:00:00Z"],
        }

        usage_period = get_ai_usage_period(self.team, None)

        self.assertEqual(usage_period.label, "Billing period")
        self.assertEqual(usage_period.start, datetime(2025, 11, 1, tzinfo=UTC))
        self.assertEqual(usage_period.end, datetime(2025, 12, 1, tzinfo=UTC))
        self.assertEqual(usage_period.query_start, DEFAULT_GA_LAUNCH_DATE)

    def test_get_ai_usage_period_falls_back_to_past_month(self):
        now = datetime(2025, 12, 20, tzinfo=UTC)
        with patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.datetime") as mock_datetime:
            mock_datetime.side_effect = lambda *args, **kw: datetime(*args, **kw)
            mock_datetime.now.return_value = now

            usage_period = get_ai_usage_period(self.team, None)

        self.assertEqual(usage_period.label, "Past 30 days")
        self.assertEqual(usage_period.start, datetime(2025, 11, 20, tzinfo=UTC))
        self.assertEqual(usage_period.end, now)
        self.assertEqual(usage_period.query_start, datetime(2025, 11, 20, tzinfo=UTC))

    def test_execute_runs_usage_period_off_event_loop(self):
        # Without a billing context, get_ai_usage_period falls back to team.organization.usage, a sync
        # ORM access. It must run off the event loop or Django raises SynchronousOnlyOperation, which the
        # command would swallow into a generic failure. This guard mimics that check: it raises only when
        # get_ai_usage_period executes directly on the running loop.
        conversation = Conversation.objects.create(team=self.team, user=self.user)
        config = RunnableConfig(configurable={"thread_id": str(conversation.id)})
        state = AssistantState(messages=[HumanMessage(content="/usage")])

        def usage_period_guarded(*args, **kwargs):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return AiUsagePeriod(
                    label="Past 30 days",
                    start=datetime(2026, 5, 1, tzinfo=UTC),
                    end=datetime(2026, 6, 1, tzinfo=UTC),
                    query_start=datetime(2026, 5, 1, tzinfo=UTC),
                )
            raise SynchronousOnlyOperation(
                "You cannot call this from an async context - use a thread or sync_to_async."
            )

        def free_tier_credits_guarded(*args, **kwargs):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return 2000
            raise SynchronousOnlyOperation(
                "You cannot call this from an async context - use a thread or sync_to_async."
            )

        with (
            patch(
                "ee.hogai.chat_agent.slash_commands.commands.usage.command.get_ai_usage_period",
                side_effect=usage_period_guarded,
            ),
            patch(
                "ee.hogai.chat_agent.slash_commands.commands.usage.command.get_ai_credits_for_conversation",
                return_value=10,
            ),
            patch(
                "ee.hogai.chat_agent.slash_commands.commands.usage.command.get_ai_credits_for_team",
                return_value=100,
            ),
            patch(
                "ee.hogai.chat_agent.slash_commands.commands.usage.command.get_ai_free_tier_credits",
                side_effect=free_tier_credits_guarded,
            ),
        ):
            result = async_to_sync(UsageCommand(self.team, self.user).execute)(config, state)

        message = result.messages[0]
        assert isinstance(message, AssistantMessage)
        content = cast(str, message.content)
        self.assertIn("PostHog AI usage", content)
        self.assertNotIn("query failed", content)

    def test_format_usage_message_no_usage(self):
        """Test formatting when no credits have been used."""
        message = format_usage_message(
            conversation_credits=0,
            period_credits=0,
            free_tier_credits=2000,
            usage_period=AiUsagePeriod(
                label="Billing period",
                start=datetime(2026, 5, 2, 14, 51, 12, tzinfo=UTC),
                end=datetime(2026, 6, 2, 14, 51, 12, tzinfo=UTC),
                query_start=datetime(2026, 5, 2, 14, 51, 12, tzinfo=UTC),
            ),
        )
        self.assertIn("**Current conversation**: 0 credits", message)
        self.assertIn("**Billing period** (2026-05-02 to 2026-06-02): 0 credits", message)
        self.assertIn("**Free tier limit**: 2,000 credits", message)
        self.assertIn("**Remaining**: 2,000 credits", message)
        self.assertIn("0% of free tier", message)
        self.assertIn("_Billing period resets on_: 2026-06-02 14:51 UTC", message)

    def test_format_usage_message_partial_usage(self):
        """Test formatting with partial usage."""
        message = format_usage_message(
            conversation_credits=50,
            period_credits=500,
            free_tier_credits=2000,
            usage_period=AiUsagePeriod(
                label="Billing period",
                start=datetime(2026, 5, 2, tzinfo=UTC),
                end=datetime(2026, 6, 2, tzinfo=UTC),
                query_start=datetime(2026, 5, 2, tzinfo=UTC),
            ),
        )
        self.assertIn("**Current conversation**: 50 credits", message)
        self.assertIn("**Billing period** (2026-05-02 to 2026-06-02): 500 credits", message)
        self.assertIn("**Remaining**: 1,500 credits", message)
        self.assertIn("25% of free tier", message)

    def test_format_usage_message_over_limit(self):
        """Test formatting when over the free tier limit."""
        message = format_usage_message(
            conversation_credits=100,
            period_credits=2500,
            free_tier_credits=2000,
            usage_period=AiUsagePeriod(
                label="Billing period",
                start=datetime(2026, 5, 2, tzinfo=UTC),
                end=datetime(2026, 6, 2, tzinfo=UTC),
                query_start=datetime(2026, 5, 2, tzinfo=UTC),
            ),
        )
        self.assertIn("**Overage**: 500 credits over the free tier", message)
        self.assertIn("125% of free tier", message)

    @patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.posthoganalytics.get_feature_flag_payload")
    def test_format_usage_message_with_ga_cap(self, mock_payload):
        """Test formatting when GA cap is active."""
        mock_payload.return_value = None
        message = format_usage_message(
            conversation_credits=10,
            period_credits=100,
            free_tier_credits=2000,
            usage_period=AiUsagePeriod(
                label="Billing period",
                start=datetime(2025, 11, 1, tzinfo=UTC),
                end=datetime(2025, 12, 1, tzinfo=UTC),
                query_start=DEFAULT_GA_LAUNCH_DATE,
            ),
        )
        self.assertIn(f"since {DEFAULT_GA_LAUNCH_DATE.strftime('%Y-%m-%d')}", message)
        self.assertIn(
            f"from PostHog AI general availability date ({DEFAULT_GA_LAUNCH_DATE.strftime('%b %d, %Y')})", message
        )

    def test_format_usage_message_with_conversation_start(self):
        """Test formatting with conversation start time."""
        conv_start = datetime(2025, 11, 18, 10, 30, tzinfo=UTC)
        message = format_usage_message(
            conversation_credits=25,
            period_credits=200,
            free_tier_credits=2000,
            conversation_start=conv_start,
        )
        self.assertIn("_Conversation since_: 2025-11-18 10:30 UTC", message)

    def test_format_usage_message_progress_bar(self):
        """Test that progress bar is rendered correctly."""
        message = format_usage_message(
            conversation_credits=0,
            period_credits=1000,
            free_tier_credits=2000,
        )
        self.assertIn("█" * 10, message)
        self.assertIn("░" * 10, message)

    def test_format_usage_message_full_progress_bar(self):
        """Test progress bar when at 100% usage."""
        message = format_usage_message(
            conversation_credits=0,
            period_credits=2000,
            free_tier_credits=2000,
        )
        self.assertIn("█" * 20, message)
        self.assertNotIn("░", message)


class TestUsageCreditsQuery(ClickhouseTestMixin, BaseTest):
    @parameterized.expand(
        [
            ("docs_search_only", [{"name": "search", "args": {"kind": "docs"}}], 0),
            ("insight_search", [{"name": "search", "args": {"kind": "insights"}}], 240),
        ]
    )
    def test_get_ai_credits_reads_tool_calls_from_ai_events(self, _name, tool_calls, expected_credits):
        begin = datetime(2026, 5, 1, tzinfo=UTC)
        end = datetime(2026, 5, 2, tzinfo=UTC)
        base = {"team": self.team, "distinct_id": "user_1", "timestamp": begin + timedelta(hours=1)}
        trace_properties = {"$ai_trace_id": "trace_1"}
        # Ingestion keeps $ai_output_state on ai_events only, so the events copy is stored without it.
        bulk_create_events(
            [
                {**base, "event": "$ai_trace", "properties": trace_properties},
                {
                    **base,
                    "event": "$ai_generation",
                    "properties": {
                        **trace_properties,
                        "team_id": self.team.id,
                        "$ai_total_cost_usd": 2.0,
                        "$ai_billable": True,
                        "ai_product": POSTHOG_AI_PRODUCTS[0],
                    },
                },
            ]
        )
        bulk_create_ai_events(
            [
                {
                    **base,
                    "event": "$ai_trace",
                    "properties": {**trace_properties, "$ai_output_state": {"messages": [{"tool_calls": tool_calls}]}},
                }
            ]
        )

        with (
            patch("ee.hogai.chat_agent.slash_commands.commands.usage.queries.get_instance_region", return_value=None),
            patch.dict(CLOUD_REGION_TO_TEAM_ID, {"EU": self.team.id}),
        ):
            credits = get_ai_credits(team_id=self.team.id, begin=begin, end=end)

        self.assertEqual(credits, expected_credits)
