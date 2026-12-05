from datetime import UTC, datetime
from uuid import UUID

import pytest
from posthog.test.base import BaseTest
from unittest import mock

import pydantic
from asgiref.sync import sync_to_async
from langchain_core.runnables import RunnableConfig
from parameterized import parameterized

from posthog.schema import AlertCalculationInterval, AlertConditionType, AlertState, InsightThresholdType

from posthog.constants import AvailableFeature
from posthog.models import Organization, Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.scoping import team_scope

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.alerts.backend.models.alert import AlertConfiguration, AlertSubscription, Threshold
from products.alerts.backend.test.insight_alerts import move_to_platform
from products.alerts_platform.backend.facade.api import (
    get_configuration,
    owned_copies_by_legacy_id,
    subscriber_user_ids_by_public_id,
)
from products.alerts_platform.backend.facade.contracts import PlatformAlertConfigurationView, SourceKind
from products.alerts_platform.backend.facade.testing import set_source_config
from products.product_analytics.backend.facade.models import Insight

from .max_tools import CreateAlertAction, UpdateAlertAction, UpsertAlertTool


class TestUpsertAlertTool(BaseTest):
    def setUp(self):
        super().setUp()
        self._config: RunnableConfig = {
            "configurable": {
                "team": self.team,
                "user": self.user,
            },
        }

    def _setup_tool(self, context: dict | None = None):
        config = self._config
        if context:
            config = {
                **self._config,
                "configurable": {
                    **self._config.get("configurable", {}),
                    "contextual_tools": {"upsert_alert": context},
                },
            }
        return UpsertAlertTool(team=self.team, user=self.user, config=config)

    async def _create_insight(
        self,
        name: str = "Test Insight",
        team: Team | None = None,
        query_kind: str = "TrendsQuery",
        events: tuple[str, ...] = ("$pageview",),
        formula: str | None = None,
        excludes_incomplete_periods: bool = False,
    ) -> Insight:
        source: dict = {"kind": query_kind, "series": [{"kind": "EventsNode", "event": event} for event in events]}
        if formula is not None:
            source["trendsFilter"] = {"formula": formula}
        if excludes_incomplete_periods:
            source["dateRange"] = {"excludeIncompletePeriods": True}
        return await sync_to_async(Insight.objects.create)(
            team=team or self.team,
            name=name,
            created_by=self.user,
            query={"kind": "InsightVizNode", "source": source},
        )

    async def _create_alert(
        self,
        insight: Insight,
        name: str = "Test Alert",
        condition_type: AlertConditionType = AlertConditionType.ABSOLUTE_VALUE,
        lower_threshold: float | None = 100.0,
        upper_threshold: float | None = None,
        threshold_type: InsightThresholdType = InsightThresholdType.ABSOLUTE,
        calculation_interval: AlertCalculationInterval = AlertCalculationInterval.DAILY,
        enabled: bool = True,
    ) -> AlertConfiguration:
        threshold_config: dict = {"type": threshold_type, "bounds": {}}
        if lower_threshold is not None:
            threshold_config["bounds"]["lower"] = lower_threshold
        if upper_threshold is not None:
            threshold_config["bounds"]["upper"] = upper_threshold

        def _create():
            threshold = Threshold.objects.create(
                team=self.team,
                insight=insight,
                name=name,
                configuration=threshold_config,
                created_by=self.user,
            )
            alert = AlertConfiguration.objects.create(
                team=self.team,
                insight=insight,
                name=name,
                threshold=threshold,
                condition={"type": condition_type},
                config={"type": "TrendsAlertConfig", "series_index": 0},
                calculation_interval=calculation_interval,
                enabled=enabled,
                created_by=self.user,
            )
            AlertSubscription.objects.create(
                user=self.user,
                alert_configuration=alert,
                created_by=self.user,
            )
            return alert

        return await sync_to_async(_create)()

    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_create_alert_success(self):
        insight = await self._create_insight()
        tool = self._setup_tool()

        content, artifact = await tool._arun_impl(
            action=CreateAlertAction(
                name="Daily signups below 100",
                condition_type=AlertConditionType.ABSOLUTE_VALUE,
                insight_id=insight.id,
                lower_threshold=100.0,
            )
        )

        assert "created successfully" in content
        assert artifact["alert_name"] == "Daily signups below 100"
        assert artifact["insight_id"] == insight.id
        assert artifact["insight_auto_saved"] is False
        assert insight.short_id in artifact["alert_url"]
        assert artifact["alert_url"].startswith("/insights/")

        alert = await sync_to_async(AlertConfiguration.objects.get)(id=artifact["alert_id"])
        assert alert.name == "Daily signups below 100"
        assert alert.enabled is True
        assert alert.calculation_interval == AlertCalculationInterval.DAILY

        threshold = await sync_to_async(lambda: alert.threshold)()
        assert threshold is not None
        assert threshold.configuration["bounds"]["lower"] == 100.0
        assert threshold.configuration["type"] == InsightThresholdType.ABSOLUTE

        subscription = await sync_to_async(AlertSubscription.objects.get)(alert_configuration=alert)
        assert subscription.user_id == self.user.id

    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_an_alert_created_in_a_team_creating_native_alerts_is_only_on_the_platform_and_updates_there(
        self,
    ):
        insight = await self._create_insight()
        tool = self._setup_tool()

        with mock.patch(
            "products.alerts.backend.platform_ownership.posthoganalytics.feature_enabled", return_value=True
        ):
            content, artifact = await tool._arun_impl(
                action=CreateAlertAction(
                    name="Hourly signups below 100",
                    condition_type=AlertConditionType.ABSOLUTE_VALUE,
                    insight_id=insight.id,
                    lower_threshold=100.0,
                    calculation_interval=AlertCalculationInterval.HOURLY,
                )
            )

        assert "created successfully" in content, content
        alert_id = UUID(artifact["alert_id"])
        assert not await AlertConfiguration.objects.filter(team=self.team).aexists()

        def _stored() -> tuple[PlatformAlertConfigurationView | None, dict[UUID, tuple[int, ...]]]:
            with team_scope(self.team.id):
                return (
                    get_configuration(
                        team_id=self.team.id, source_kinds=[SourceKind.INSIGHT.value], configuration_id=alert_id
                    ),
                    subscriber_user_ids_by_public_id(team_id=self.team.id, public_ids=[alert_id]),
                )

        created, subscribers = await sync_to_async(_stored)()
        assert created is not None
        assert (created.name, created.check_interval_minutes, created.created_by_id) == (
            "Hourly signups below 100",
            60,
            self.user.id,
        )
        assert subscribers == {alert_id: (self.user.id,)}
        logged = [
            row
            async for row in ActivityLog.objects.filter(
                team_id=self.team.id,
                scope="AlertConfiguration",
                item_id=str(alert_id),
                detail__type="alert_subscription_change",
            ).values_list("activity", "user_id")
        ]
        assert logged == [("created", self.user.id)]

        with mock.patch("posthog.event_usage.report_user_action") as report:
            updated_content, _ = await tool._arun_impl(
                action=UpdateAlertAction(
                    alert_id=str(alert_id),
                    name="Daily signups below 50",
                    lower_threshold=50.0,
                    calculation_interval=AlertCalculationInterval.DAILY,
                    enabled=False,
                )
            )

        assert "updated successfully" in updated_content, updated_content
        reported = report.call_args.args[2]
        assert (reported["alert_name"], reported["calculation_interval"], reported["enabled"]) == (
            "Daily signups below 50",
            AlertCalculationInterval.DAILY,
            False,
        )
        updated, _ = await sync_to_async(_stored)()
        assert updated is not None
        assert (updated.name, updated.check_interval_minutes) == ("Daily signups below 50", 60 * 24)
        assert updated.source_config["condition"]["threshold"]["bounds"]["lower"] == 50.0
        assert not await AlertConfiguration.objects.filter(team=self.team).aexists()
        platform_logged = [
            user_id
            async for user_id in ActivityLog.objects.filter(
                team_id=self.team.id, scope="PlatformAlertConfiguration", activity="updated"
            ).values_list("user_id", flat=True)
        ]
        assert platform_logged and set(platform_logged) == {self.user.id}

        def can_view(_access_control: UserAccessControl, obj: object, *_args: object) -> bool:
            return not isinstance(obj, Insight)

        with mock.patch.object(UserAccessControl, "check_access_level_for_object", autospec=True, side_effect=can_view):
            hidden_content, hidden = await tool._arun_impl(
                action=UpdateAlertAction(alert_id=str(alert_id), name="Renamed without insight access")
            )
            preview = await tool.format_dangerous_operation_preview(
                UpdateAlertAction(alert_id=str(alert_id), enabled=True)
            )

        assert preview == f"**Update** alert (ID: {alert_id})"

        assert hidden.get("error"), hidden_content
        still_named, _ = await sync_to_async(_stored)()
        assert still_named is not None
        assert still_named.name == "Daily signups below 50"

        refused_content, refused = await tool._arun_impl(
            action=UpdateAlertAction(alert_id=str(alert_id), upper_threshold=10.0)
        )

        assert refused == {"error": "validation_failed"}, refused_content
        unchanged, _ = await sync_to_async(_stored)()
        assert unchanged is not None
        assert unchanged.source_config["condition"]["threshold"]["bounds"]["upper"] is None

    @parameterized.expand(
        [
            (
                "both_bounds",
                {"lower_threshold": 50.0, "upper_threshold": 200.0},
                lambda alert, threshold: (
                    threshold.configuration["bounds"]["lower"] == 50.0
                    and threshold.configuration["bounds"]["upper"] == 200.0
                ),
            ),
            (
                "percentage_threshold",
                {
                    "condition_type": AlertConditionType.RELATIVE_INCREASE,
                    "upper_threshold": 0.5,
                    "threshold_type": InsightThresholdType.PERCENTAGE,
                },
                lambda alert, threshold: (
                    threshold.configuration["type"] == InsightThresholdType.PERCENTAGE
                    and threshold.configuration["bounds"]["upper"] == 0.5
                    and alert.condition == {"type": AlertConditionType.RELATIVE_INCREASE}
                ),
            ),
            (
                "weekly_interval",
                {"lower_threshold": 100.0, "calculation_interval": AlertCalculationInterval.WEEKLY},
                lambda alert, threshold: alert.calculation_interval == AlertCalculationInterval.WEEKLY,
            ),
            (
                "series_index",
                {"lower_threshold": 10.0, "series_index": 1},
                lambda alert, threshold: alert.config is not None and alert.config["series_index"] == 1,
            ),
            (
                "disabled",
                {"lower_threshold": 100.0, "enabled": False},
                lambda alert, threshold: alert.enabled is False,
            ),
            (
                "skip_weekend",
                {"lower_threshold": 100.0, "skip_weekend": True},
                lambda alert, threshold: alert.skip_weekend is True,
            ),
            (
                "negative_threshold",
                {"lower_threshold": -50.0},
                lambda alert, threshold: threshold.configuration["bounds"]["lower"] == -50.0,
            ),
            (
                "zero_threshold",
                {"lower_threshold": 0.0},
                lambda alert, threshold: threshold.configuration["bounds"]["lower"] == 0.0,
            ),
            (
                "long_name_truncated",
                {"lower_threshold": 100.0, "name": "A" * 500},
                lambda alert, threshold: len(alert.name) == 255,
            ),
        ]
    )
    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_create_alert_with_option(self, _name, extra_kwargs, check):
        insight = await self._create_insight(events=("$pageview", "$pageleave"))
        tool = self._setup_tool()

        action_kwargs = {
            "name": f"Alert {_name}",
            "condition_type": AlertConditionType.ABSOLUTE_VALUE,
            "insight_id": insight.id,
            **extra_kwargs,
        }

        content, artifact = await tool._arun_impl(action=CreateAlertAction(**action_kwargs))

        assert "created successfully" in content
        alert = await sync_to_async(AlertConfiguration.objects.get)(id=artifact["alert_id"])
        threshold = await sync_to_async(lambda: alert.threshold)()
        assert threshold is not None
        assert check(alert, threshold), f"Check failed for {_name}"

    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_create_alert_requires_insight_id(self):
        with pytest.raises(pydantic.ValidationError, match="insight_id"):
            CreateAlertAction(  # type: ignore[call-arg]
                name="No insight",
                condition_type=AlertConditionType.ABSOLUTE_VALUE,
                lower_threshold=50.0,
            )

    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_create_multiple_alerts_for_same_insight(self):
        insight = await self._create_insight()
        tool = self._setup_tool()

        content1, artifact1 = await tool._arun_impl(
            action=CreateAlertAction(
                name="Alert one",
                condition_type=AlertConditionType.ABSOLUTE_VALUE,
                insight_id=insight.id,
                lower_threshold=100.0,
            )
        )
        content2, artifact2 = await tool._arun_impl(
            action=CreateAlertAction(
                name="Alert two",
                condition_type=AlertConditionType.ABSOLUTE_VALUE,
                insight_id=insight.id,
                upper_threshold=500.0,
            )
        )

        assert "created successfully" in content1
        assert "created successfully" in content2
        assert artifact1["alert_id"] != artifact2["alert_id"]

        count = await sync_to_async(AlertConfiguration.objects.filter(insight=insight).count)()
        assert count == 2

    @parameterized.expand(
        [
            ("numeric_id", lambda i: i.id),
            ("string_numeric_id", lambda i: str(i.id)),
            ("short_id", lambda i: i.short_id),
        ]
    )
    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_resolve_insight_by(self, _name, get_id):
        insight = await self._create_insight()
        tool = self._setup_tool()

        content, artifact = await tool._arun_impl(
            action=CreateAlertAction(
                name="Resolve test",
                condition_type=AlertConditionType.ABSOLUTE_VALUE,
                insight_id=get_id(insight),
                lower_threshold=100.0,
            )
        )

        assert "created successfully" in content
        assert artifact["insight_id"] == insight.id

    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_rejects_non_trends_insight(self):
        insight = await self._create_insight(query_kind="FunnelsQuery")
        tool = self._setup_tool()

        content, artifact = await tool._arun_impl(
            action=CreateAlertAction(
                name="Funnel alert",
                condition_type=AlertConditionType.ABSOLUTE_VALUE,
                insight_id=insight.id,
                lower_threshold=100.0,
            )
        )

        assert "not supported" in content.lower()
        assert artifact["error"] == "unsupported_insight"

    @parameterized.expand(
        [
            ("nonexistent_numeric_id", -999),
            ("nonexistent_short_id", "not-a-real-id"),
        ]
    )
    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_rejects_bad_insight_id(self, _name, insight_id):
        tool = self._setup_tool()

        content, artifact = await tool._arun_impl(
            action=CreateAlertAction(
                name="Bad insight",
                condition_type=AlertConditionType.ABSOLUTE_VALUE,
                insight_id=insight_id,
                lower_threshold=100.0,
            )
        )

        assert "not found" in content.lower()
        assert artifact["error"] == "insight_not_found"

    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_rejects_no_thresholds(self):
        insight = await self._create_insight()
        tool = self._setup_tool()

        content, artifact = await tool._arun_impl(
            action=CreateAlertAction(
                name="No threshold alert",
                condition_type=AlertConditionType.ABSOLUTE_VALUE,
                insight_id=insight.id,
            )
        )

        assert "threshold" in content.lower()
        assert artifact["error"] == "validation_failed"

    @parameterized.expand([("create",), ("edit",), ("native_edit",)])
    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_refuses_a_series_index_past_the_formula_results(self, path):
        insight = await self._create_insight(events=("$pageview", "$pageleave"), formula="A+B")
        tool = self._setup_tool()

        with mock.patch(
            "products.alerts.backend.platform_ownership.posthoganalytics.feature_enabled",
            return_value=path == "native_edit",
        ):
            if path == "create":
                alert_id = None
                content, artifact = await tool._arun_impl(
                    action=CreateAlertAction(
                        name="Second formula",
                        condition_type=AlertConditionType.ABSOLUTE_VALUE,
                        insight_id=insight.id,
                        lower_threshold=1.0,
                        series_index=1,
                    )
                )
            else:
                if path == "edit":
                    alert_id = str((await self._create_alert(insight)).id)
                else:
                    created_content, created = await tool._arun_impl(
                        action=CreateAlertAction(
                            name="First formula",
                            condition_type=AlertConditionType.ABSOLUTE_VALUE,
                            insight_id=insight.id,
                            lower_threshold=1.0,
                        )
                    )
                    assert "created successfully" in created_content, created_content
                    alert_id = created["alert_id"]
                content, artifact = await tool._arun_impl(action=UpdateAlertAction(alert_id=alert_id, series_index=1))

            assert artifact == {"error": "validation_failed"}, content
            assert "series_index 1 is out of range (query has 1 series)" in content
            if alert_id is None:
                assert not await AlertConfiguration.objects.filter(team=self.team).aexists()
            else:
                stored = await tool._resolve_alert(alert_id)
                assert stored is not None
                assert (stored.config or {})["series_index"] == 0

    @parameterized.expand([("edit",), ("native_edit",)])
    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_an_edit_clears_a_stored_ongoing_flag_the_insight_no_longer_allows(self, path):
        insight = await self._create_insight(excludes_incomplete_periods=True)
        tool = self._setup_tool()
        ongoing_config = {"type": "TrendsAlertConfig", "series_index": 0, "check_ongoing_interval": True}

        with mock.patch(
            "products.alerts.backend.platform_ownership.posthoganalytics.feature_enabled",
            return_value=path == "native_edit",
        ):
            if path == "edit":
                alert = await self._create_alert(insight, lower_threshold=None, upper_threshold=100.0)
                alert_id = str(alert.id)
                await AlertConfiguration.objects.filter(id=alert.id).aupdate(config=ongoing_config)
            else:
                created_content, created = await tool._arun_impl(
                    action=CreateAlertAction(
                        name="Complete days only",
                        condition_type=AlertConditionType.ABSOLUTE_VALUE,
                        insight_id=insight.id,
                        upper_threshold=100.0,
                    )
                )
                assert "created successfully" in created_content, created_content
                alert_id = created["alert_id"]

                def _store_the_flag() -> None:
                    with team_scope(self.team.id):
                        copy = get_configuration(
                            team_id=self.team.id,
                            source_kinds=[SourceKind.INSIGHT.value],
                            configuration_id=UUID(alert_id),
                        )
                        assert copy is not None
                        set_source_config(UUID(alert_id), {**copy.source_config, "config": ongoing_config})

                await sync_to_async(_store_the_flag)()

            content, _ = await tool._arun_impl(action=UpdateAlertAction(alert_id=alert_id, name="Renamed"))

            assert "updated successfully" in content, content
            stored = await tool._resolve_alert(alert_id)
            assert stored is not None
            assert (stored.name, (stored.config or {}).get("check_ongoing_interval")) == ("Renamed", False)

    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_rejects_when_alert_limit_reached(self):
        insight = await self._create_insight()
        await self._create_alert(insight)
        tool = self._setup_tool()

        with mock.patch.object(AlertConfiguration, "ALERTS_ALLOWED_ON_FREE_TIER", 1):
            content, artifact = await tool._arun_impl(
                action=CreateAlertAction(
                    name="Over limit",
                    condition_type=AlertConditionType.ABSOLUTE_VALUE,
                    insight_id=insight.id,
                    lower_threshold=100.0,
                )
            )

        assert "limited to 1 alerts" in content.lower()
        assert artifact["error"] == "plan_limit_reached"

    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_a_create_another_create_overtook_is_refused_under_the_lock(self):
        insight = await self._create_insight()
        await self._create_alert(insight)
        tool = self._setup_tool()

        # The early check passed before the other alert existed, so only the check under the lock sees it.
        with (
            mock.patch.object(AlertConfiguration, "ALERTS_ALLOWED_ON_FREE_TIER", 1),
            mock.patch.object(tool, "_check_alert_limit", return_value=None),
        ):
            content, artifact = await tool._arun_impl(
                action=CreateAlertAction(
                    name="Over limit",
                    condition_type=AlertConditionType.ABSOLUTE_VALUE,
                    insight_id=insight.id,
                    lower_threshold=100.0,
                )
            )

        assert "limited to 1 alerts" in content.lower()
        assert artifact["error"] == "plan_limit_reached"
        assert await AlertConfiguration.objects.filter(team=self.team).acount() == 1

    async def _enable_real_time_alerts(self, limit: int) -> None:
        def _set():
            self.organization.available_product_features = [
                *(self.organization.available_product_features or []),
                {"key": AvailableFeature.REAL_TIME_ALERTS, "name": "Real-time alerts", "limit": limit},
            ]
            self.organization.save()

        await sync_to_async(_set)()

    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_create_rejects_when_real_time_limit_reached(self):
        await self._enable_real_time_alerts(limit=1)
        insight = await self._create_insight()
        await self._create_alert(insight, calculation_interval=AlertCalculationInterval.REAL_TIME)
        tool = self._setup_tool()

        content, artifact = await tool._arun_impl(
            action=CreateAlertAction(
                name="Over real-time limit",
                condition_type=AlertConditionType.ABSOLUTE_VALUE,
                insight_id=insight.id,
                lower_threshold=100.0,
                calculation_interval=AlertCalculationInterval.REAL_TIME,
            )
        )

        assert "limit of 1 real-time alerts" in content.lower()
        assert artifact["error"] == "plan_limit_reached"

    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_update_rejects_enabling_real_time_over_limit(self):
        await self._enable_real_time_alerts(limit=1)
        insight = await self._create_insight()
        await self._create_alert(insight, name="Active", calculation_interval=AlertCalculationInterval.REAL_TIME)
        disabled = await self._create_alert(
            insight, name="Disabled", calculation_interval=AlertCalculationInterval.REAL_TIME, enabled=False
        )
        tool = self._setup_tool()

        content, artifact = await tool._arun_impl(action=UpdateAlertAction(alert_id=str(disabled.id), enabled=True))

        assert "limit of 1 real-time alerts" in content.lower()
        assert artifact["error"] == "plan_limit_reached"

    @parameterized.expand([("disabled", False), ("concurrently_disabled", True)])
    @pytest.mark.django_db
    @pytest.mark.asyncio
    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    async def test_update_rejects_enabling_an_ai_alert_over_the_team_cap(self, _name, stale_enabled, _flag):
        # Max is a second writer of alerts, so it must apply the same AI-alert cap as the API.
        insight = await self._create_insight()
        llm_config = {"type": "llm"}
        active = await self._create_alert(insight, name="Active")
        disabled = await self._create_alert(insight, name="Disabled", enabled=stale_enabled, lower_threshold=100.0)
        await sync_to_async(AlertConfiguration.objects.filter(team=self.team, id__in=[active.id, disabled.id]).update)(
            detector_config=llm_config
        )
        tool = self._setup_tool()
        check_access = tool.check_object_access

        async def disable_after_read(_tool, *args, **kwargs):
            await check_access(*args, **kwargs)
            await AlertConfiguration.objects.filter(team=self.team, id=disabled.id).aupdate(enabled=False)

        with (
            mock.patch.object(UpsertAlertTool, "check_object_access", new=disable_after_read),
            mock.patch("products.alerts.backend.llm_detector_limits.max_llm_alerts_per_team", return_value=1),
        ):
            content, artifact = await tool._arun_impl(
                action=UpdateAlertAction(alert_id=str(disabled.id), enabled=True, lower_threshold=5.0)
            )

        assert "alerts using the AI detector" in content
        assert artifact["error"] == "plan_limit_reached"
        await disabled.arefresh_from_db()
        assert disabled.enabled is False
        # The refused save must not leave the threshold change behind.
        threshold = await sync_to_async(lambda: disabled.threshold)()
        assert threshold is not None
        assert threshold.configuration["bounds"]["lower"] == 100.0

    @parameterized.expand([("reenable", False), ("enabled_edit", True)])
    @pytest.mark.django_db
    @pytest.mark.asyncio
    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    async def test_update_rejects_invalid_ai_configuration(self, _name, already_enabled, _flag):
        insight = await self._create_insight()
        alert = await self._create_alert(insight, enabled=already_enabled)
        await AlertConfiguration.objects.filter(team=self.team, id=alert.id).aupdate(detector_config={"type": "llm"})
        tool = self._setup_tool()
        check_access = tool.check_object_access

        async def edit_after_read(_tool, *args, **kwargs):
            await check_access(*args, **kwargs)
            if not already_enabled:
                assert insight.query is not None
                insight.query["source"]["breakdownFilter"] = {"breakdown": "$browser", "breakdown_type": "event"}
                await insight.asave(update_fields=["query"])

        with mock.patch.object(UpsertAlertTool, "check_object_access", new=edit_after_read):
            content, artifact = await tool._arun_impl(
                action=UpdateAlertAction(
                    alert_id=str(alert.id), enabled=True, series_index=99 if already_enabled else None
                )
            )
        assert artifact["error"] == "validation_failed"
        assert ("series" if already_enabled else "breakdown") in content
        await alert.arefresh_from_db()
        assert alert.enabled is already_enabled
        assert (alert.config or {}).get("series_index", 0) == 0

    @pytest.mark.django_db
    @pytest.mark.asyncio
    @mock.patch("posthoganalytics.feature_enabled", return_value=True)
    async def test_update_validates_the_threshold_the_edit_would_leave_behind(self, _flag):
        insight = await self._create_insight()
        alert = await self._create_alert(insight, enabled=True)
        await AlertConfiguration.objects.filter(team=self.team, id=alert.id).aupdate(detector_config={"type": "llm"})
        tool = self._setup_tool()

        content, artifact = await tool._arun_impl(
            action=UpdateAlertAction(alert_id=str(alert.id), threshold_type=InsightThresholdType.PERCENTAGE)
        )

        assert artifact["error"] == "validation_failed"
        assert "percentage threshold" in content
        threshold = await sync_to_async(lambda: AlertConfiguration.objects.get(id=alert.id).threshold)()
        assert threshold is not None
        assert threshold.configuration["type"] == InsightThresholdType.ABSOLUTE

    @pytest.mark.django_db
    @pytest.mark.asyncio
    @mock.patch("posthoganalytics.feature_enabled", return_value=False)
    async def test_update_rejects_enabling_an_ai_alert_outside_the_rollout(self, _flag):
        insight = await self._create_insight()
        disabled = await self._create_alert(insight, name="Disabled", enabled=False)
        await sync_to_async(AlertConfiguration.objects.filter(team=self.team, id=disabled.id).update)(
            detector_config={"type": "llm"}
        )
        tool = self._setup_tool()

        content, artifact = await tool._arun_impl(action=UpdateAlertAction(alert_id=str(disabled.id), enabled=True))

        assert "not enabled for your account" in content
        assert artifact["error"] == "validation_failed"
        await disabled.arefresh_from_db()
        assert disabled.enabled is False

    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_update_rejects_re_enabling_an_ai_alert_its_creator_cannot_use(self):
        # Scheduled checks attribute their model calls to the creator, so an editor inside the
        # rollout must not re-enable a teammate's alert into checks that can only error.
        self.organization.is_ai_data_processing_approved = True
        await sync_to_async(self.organization.save)()
        insight = await self._create_insight()
        disabled = await self._create_alert(insight, name="Disabled", enabled=False)
        creator = await sync_to_async(User.objects.create_and_join)(self.organization, "creator@posthog.com", None)
        await sync_to_async(AlertConfiguration.objects.filter(team=self.team, id=disabled.id).update)(
            detector_config={"type": "llm"}, created_by=creator
        )
        tool = self._setup_tool()

        def _rolled_out_for_the_editor_only(_key, distinct_id, **kwargs):
            return distinct_id == str(self.user.distinct_id)

        with mock.patch("posthoganalytics.feature_enabled", side_effect=_rolled_out_for_the_editor_only):
            content, artifact = await tool._arun_impl(action=UpdateAlertAction(alert_id=str(disabled.id), enabled=True))

        assert "not enabled for your account" in content
        assert artifact["error"] == "validation_failed"
        await disabled.arefresh_from_db()
        assert disabled.enabled is False

    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_update_rejects_moving_an_ai_alert_to_real_time(self):
        await self._enable_real_time_alerts(limit=5)
        insight = await self._create_insight()
        alert = await self._create_alert(insight, name="AI")
        await sync_to_async(AlertConfiguration.objects.filter(team=self.team, id=alert.id).update)(
            detector_config={"type": "llm"}
        )
        tool = self._setup_tool()

        content, artifact = await tool._arun_impl(
            action=UpdateAlertAction(alert_id=str(alert.id), calculation_interval=AlertCalculationInterval.REAL_TIME)
        )

        assert "cannot run on the real-time cadence" in content
        assert artifact["error"] == "validation_failed"

    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_rejects_insight_from_other_team(self):
        other_org = await sync_to_async(Organization.objects.create)(name="Other Org")
        other_team = await sync_to_async(Team.objects.create)(organization=other_org, name="Other Team")
        other_insight = await self._create_insight(name="Other Team Insight", team=other_team)

        tool = self._setup_tool()
        action = CreateAlertAction(
            name="Cross-team alert",
            condition_type=AlertConditionType.ABSOLUTE_VALUE,
            insight_id=other_insight.id,
            lower_threshold=100.0,
        )

        content, artifact = await tool._arun_impl(action=action)

        assert "not found" in content.lower()
        assert artifact["error"] == "insight_not_found"
        count = await sync_to_async(AlertConfiguration.objects.filter(team=self.team).count)()
        assert count == 0

    @parameterized.expand(
        [
            # Field updates
            (
                "name",
                {"name": "Old Name"},
                {"name": "New Name"},
                lambda a, t: a.name == "New Name",
                False,
            ),
            (
                "enabled",
                {"enabled": True},
                {"enabled": False},
                lambda a, t: a.enabled is False,
                False,
            ),
            (
                "unchanged_enabled_preserves_firing_state",
                {"enabled": True},
                {"enabled": True},
                lambda a, t: a.enabled is True and a.state == AlertState.FIRING,
                False,
            ),
            (
                "condition_type",
                {"condition_type": AlertConditionType.ABSOLUTE_VALUE},
                {"condition_type": AlertConditionType.RELATIVE_INCREASE},
                lambda a, t: a.condition == {"type": AlertConditionType.RELATIVE_INCREASE},
                True,
            ),
            (
                "calculation_interval",
                {"calculation_interval": AlertCalculationInterval.DAILY},
                {"calculation_interval": AlertCalculationInterval.WEEKLY},
                lambda a, t: a.calculation_interval == AlertCalculationInterval.WEEKLY,
                True,
            ),
            # Threshold updates
            (
                "add_upper_bound",
                {"lower_threshold": 100.0},
                {"upper_threshold": 200.0},
                lambda a, t: (
                    t.configuration["bounds"]["lower"] == 100.0 and t.configuration["bounds"]["upper"] == 200.0
                ),
                True,
            ),
            (
                "change_threshold_type",
                {
                    "condition_type": AlertConditionType.RELATIVE_DECREASE,
                    "lower_threshold": 100.0,
                    "threshold_type": InsightThresholdType.ABSOLUTE,
                },
                {"threshold_type": InsightThresholdType.PERCENTAGE, "lower_threshold": 0.5},
                lambda a, t: (
                    t.configuration["type"] == InsightThresholdType.PERCENTAGE
                    and t.configuration["bounds"]["lower"] == 0.5
                ),
                True,
            ),
            # Recheck side effects
            (
                "threshold_change_resets_state",
                {"lower_threshold": 100.0},
                {"upper_threshold": 200.0},
                lambda a, t: a.state == AlertState.NOT_FIRING and a.next_check_at is not None,
                True,
            ),
            (
                "condition_change_resets_state",
                {"condition_type": AlertConditionType.ABSOLUTE_VALUE},
                {"condition_type": AlertConditionType.RELATIVE_INCREASE},
                lambda a, t: a.state == AlertState.NOT_FIRING and a.next_check_at is not None,
                True,
            ),
            (
                "interval_change_marks_alert_due_now",
                {"calculation_interval": AlertCalculationInterval.DAILY},
                {"calculation_interval": AlertCalculationInterval.WEEKLY},
                lambda a, t: a.state == AlertState.FIRING and a.next_check_at is not None,
                True,
            ),
        ]
    )
    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_update_alert(self, _name, create_kwargs, update_kwargs, check, reschedules):
        insight = await self._create_insight()
        alert = await self._create_alert(insight, **create_kwargs)
        await sync_to_async(AlertConfiguration.objects.filter(team=self.team, id=alert.id).update)(
            state=AlertState.FIRING,
            next_check_at=datetime(2027, 1, 1, tzinfo=UTC),
        )

        tool = self._setup_tool()
        content, artifact = await tool._arun_impl(action=UpdateAlertAction(alert_id=str(alert.id), **update_kwargs))

        assert "updated successfully" in content
        await sync_to_async(alert.refresh_from_db)()
        threshold = await sync_to_async(lambda: alert.threshold)()
        assert check(alert, threshold), f"Check failed for {_name}"
        assert alert.next_check_at is not None
        assert (alert.next_check_at != datetime(2027, 1, 1, tzinfo=UTC)) is reschedules

    @parameterized.expand(
        [
            ("row_drifted", False, False),
            ("row_drifted_impersonated", False, True),
            ("row_deleted", True, False),
            ("row_deleted_impersonated", True, True),
        ]
    )
    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_an_edit_to_a_moved_alert_starts_from_its_copy_and_writes_only_the_copy(
        self, _name: str, row_deleted: bool, impersonated: bool
    ):
        insight = await self._create_insight()
        alert = await self._create_alert(insight, lower_threshold=100.0)
        await sync_to_async(move_to_platform)(alert)
        rows = AlertConfiguration.objects.filter(id=alert.id)
        if row_deleted:
            await rows.adelete()
        else:
            # A write that bypasses every API leaves the row apart from the copy.
            await rows.aupdate(skip_weekend=True)

        config: RunnableConfig = {
            "configurable": {**self._config.get("configurable", {}), "is_impersonated": impersonated}
        }
        content, _ = await UpsertAlertTool(team=self.team, user=self.user, config=config)._arun_impl(
            action=UpdateAlertAction(alert_id=str(alert.id), name="Signups out of range", upper_threshold=200.0)
        )

        assert "updated successfully" in content

        def _copy() -> PlatformAlertConfigurationView:
            with team_scope(self.team.id):
                return owned_copies_by_legacy_id(
                    team_id=self.team.id, source_kind=SourceKind.INSIGHT, legacy_configuration_ids=[alert.id]
                )[alert.id]

        copy = await sync_to_async(_copy)()
        assert (copy.source_config["condition"]["threshold"]["bounds"], copy.source_config["skip_weekend"]) == (
            {"lower": 100.0, "upper": 200.0},
            False,
        )
        if not row_deleted:
            row = await AlertConfiguration.objects.select_related("threshold").aget(id=alert.id)
            assert row.threshold is not None
            assert (row.skip_weekend, row.threshold.configuration["bounds"]) == (True, {"lower": 100.0})
        logged = {
            detail_type: (user_id, was_impersonated, [change["field"] for change in changes])
            async for detail_type, user_id, was_impersonated, changes in ActivityLog.objects.filter(
                team_id=self.team.id, scope="AlertConfiguration", item_id=str(alert.id), activity="updated"
            ).values_list("detail__type", "user_id", "was_impersonated", "detail__changes")
        }
        assert logged == {
            None: (self.user.id, impersonated, ["name"]),
            "threshold_change": (self.user.id, impersonated, ["configuration"]),
        }
        platform_logged = {
            (user_id, was_impersonated)
            async for user_id, was_impersonated in ActivityLog.objects.filter(
                team_id=self.team.id, scope="PlatformAlertConfiguration", activity="updated"
            ).values_list("user_id", "was_impersonated")
        }
        assert platform_logged == {(self.user.id, impersonated)}

    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_update_alert_no_changes(self):
        insight = await self._create_insight()
        alert = await self._create_alert(insight)
        tool = self._setup_tool()

        content, artifact = await tool._arun_impl(action=UpdateAlertAction(alert_id=str(alert.id)))

        assert "no changes" in content.lower()
        assert artifact["error"] == "no_changes"

    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_update_alert_not_found(self):
        tool = self._setup_tool()

        content, artifact = await tool._arun_impl(action=UpdateAlertAction(alert_id="99999", name="New Name"))

        assert "not found" in content.lower()
        assert artifact["error"] == "alert_not_found"

    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_update_alert_cross_team_isolation(self):
        other_org = await sync_to_async(Organization.objects.create)(name="Other Org")
        other_team = await sync_to_async(Team.objects.create)(organization=other_org, name="Other Team")
        other_insight = await self._create_insight(name="Other Insight", team=other_team)

        def _create_other_alert():
            threshold = Threshold.objects.create(
                team=other_team,
                insight=other_insight,
                name="Other Alert",
                configuration={"type": "absolute", "bounds": {"lower": 100}},
                created_by=self.user,
            )
            return AlertConfiguration.objects.create(
                team=other_team,
                insight=other_insight,
                name="Other Alert",
                threshold=threshold,
                condition={"type": AlertConditionType.ABSOLUTE_VALUE},
                config={"type": "TrendsAlertConfig", "series_index": 0},
                calculation_interval=AlertCalculationInterval.DAILY,
                enabled=True,
                created_by=self.user,
            )

        other_alert = await sync_to_async(_create_other_alert)()
        tool = self._setup_tool()

        content, artifact = await tool._arun_impl(
            action=UpdateAlertAction(alert_id=str(other_alert.id), name="Hijacked")
        )

        assert "not found" in content.lower()
        assert artifact["error"] == "alert_not_found"

    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_update_alert_partial_update_preserves_other_fields(self):
        insight = await self._create_insight()
        alert = await self._create_alert(
            insight,
            name="Original",
            condition_type=AlertConditionType.ABSOLUTE_VALUE,
            lower_threshold=100.0,
            calculation_interval=AlertCalculationInterval.DAILY,
            enabled=True,
        )
        tool = self._setup_tool()

        content, artifact = await tool._arun_impl(action=UpdateAlertAction(alert_id=str(alert.id), name="Updated Name"))

        assert "updated successfully" in content
        await sync_to_async(alert.refresh_from_db)()
        assert alert.name == "Updated Name"
        assert alert.condition == {"type": AlertConditionType.ABSOLUTE_VALUE}
        assert alert.calculation_interval == AlertCalculationInterval.DAILY
        assert alert.enabled is True

        threshold = await sync_to_async(lambda: alert.threshold)()
        assert threshold is not None
        assert threshold.configuration["bounds"]["lower"] == 100.0

    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_update_alert_rejects_lower_greater_than_upper(self):
        insight = await self._create_insight()
        alert = await self._create_alert(insight, lower_threshold=50.0, upper_threshold=200.0)
        tool = self._setup_tool()

        content, artifact = await tool._arun_impl(
            action=UpdateAlertAction(alert_id=str(alert.id), lower_threshold=300.0)
        )

        assert "lower threshold must be less than upper threshold" in content.lower()
        assert artifact["error"] == "validation_failed"

        # original threshold unchanged
        await sync_to_async(alert.refresh_from_db)()
        threshold = await sync_to_async(lambda: alert.threshold)()
        assert threshold is not None
        assert threshold.configuration["bounds"]["lower"] == 50.0

    @parameterized.expand(
        [
            (
                "create_is_not_dangerous",
                lambda insight_id, alert_id: CreateAlertAction(
                    name="Safe alert",
                    condition_type=AlertConditionType.ABSOLUTE_VALUE,
                    insight_id=insight_id,
                    lower_threshold=100.0,
                ),
                False,
                None,
            ),
            (
                "update_is_dangerous",
                lambda insight_id, alert_id: UpdateAlertAction(alert_id=alert_id, name="Renamed"),
                True,
                "**Update** alert 'My Alert'",
            ),
        ]
    )
    @pytest.mark.django_db
    @pytest.mark.asyncio
    async def test_dangerous_operation(self, _name, make_action, expected_dangerous, expected_preview):
        insight = await self._create_insight()
        alert = await self._create_alert(insight, name="My Alert")
        tool = self._setup_tool()
        action = make_action(insight.id, str(alert.id))

        is_dangerous = await tool.is_dangerous_operation(action=action)
        assert is_dangerous == expected_dangerous

        if expected_preview is not None:
            preview = await tool.format_dangerous_operation_preview(action=action)
            assert preview == expected_preview
