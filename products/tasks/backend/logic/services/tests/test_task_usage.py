from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

from posthog.test.base import APIBaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.clickhouse.query_tagging import Feature, Product, get_query_tags

from products.tasks.backend.facade.contracts import ComputeBillingMeter
from products.tasks.backend.logic.services import task_usage
from products.tasks.backend.logic.services.sandbox_pricing import ComputeRateCard
from products.tasks.backend.models import SandboxSession, Task, TaskClientProvenance, TaskRun


class TestTaskUsageQueryTagging(SimpleTestCase):
    def test_token_cost_query_is_attributed_to_posthog_code(self) -> None:
        captured_tags: dict[str, object] = {}

        def capture_query_tags(**kwargs: object) -> SimpleNamespace:
            tags = get_query_tags()
            captured_tags["product"] = tags.product
            captured_tags["feature"] = tags.feature
            return SimpleNamespace(results=[(0,)])

        with (
            self.settings(LLM_ANALYTICS_INTERNAL_TEAM_ID=1),
            patch.object(task_usage.Team.objects, "get", return_value=object()),
            patch.object(task_usage, "execute_hogql_query", side_effect=capture_query_tags),
        ):
            task_usage.get_local_task_token_cost(
                team_id=1,
                task_id=UUID("00000000-0000-0000-0000-000000000001"),
                task_created_at=datetime(2026, 8, 1, tzinfo=UTC),
            )

        assert captured_tags == {"product": Product.POSTHOG_CODE, "feature": Feature.QUERY}

    @parameterized.expand([("US", 2), ("EU", 1)])
    def test_costs_are_read_from_the_regions_own_internal_project(self, region: str, expected_team_id: int) -> None:
        # A region's generations are captured into the internal project in that same region, and
        # `LLM_ANALYTICS_INTERNAL_TEAM_ID` is 2 in both — reading it in the EU would price every EU
        # run at zero.
        cache.clear()
        with (
            self.settings(CLOUD_DEPLOYMENT=region, LLM_ANALYTICS_INTERNAL_TEAM_ID=2),
            patch.object(task_usage.Team.objects, "get", return_value=object()) as team_get,
            patch.object(task_usage, "execute_hogql_query", return_value=SimpleNamespace(results=[])),
        ):
            task_usage.get_local_task_run_token_costs(
                team_id=1,
                origin_product="signals_scout",
                task_run_ids=[UUID("00000000-0000-0000-0000-000000000001")],
                generated_after=datetime(2026, 8, 1, tzinfo=UTC),
                product=Product.SIGNALS,
            )
            task_usage.get_task_token_cost(
                team_id=1,
                task_id=UUID("00000000-0000-0000-0000-000000000002"),
                task_created_at=datetime(2026, 8, 1, tzinfo=UTC),
            )

        assert [call.kwargs["pk"] for call in team_get.call_args_list] == [expected_team_id, expected_team_id]

    def test_costs_are_unavailable_outside_a_billing_region(self) -> None:
        with (
            self.settings(CLOUD_DEPLOYMENT="DEV", TEST=False),
            patch.object(task_usage.Team.objects, "get") as team_get,
        ):
            with self.assertRaises(task_usage.TaskTokenUsageUnavailable):
                task_usage.get_local_task_run_token_costs(
                    team_id=1,
                    origin_product="signals_scout",
                    generated_after=datetime(2026, 8, 1, tzinfo=UTC),
                    product=Product.SIGNALS,
                )

        team_get.assert_not_called()

    def test_window_costs_fail_when_the_safe_row_limit_is_exceeded(self) -> None:
        # HogQL returns at most the configured limit. The window count still reports that a row was
        # omitted, so the caller does not mistake a truncated result for the complete cost.
        rows = [("run-1", 1, 3), ("run-2", 2, 3)]
        with (
            self.settings(CLOUD_DEPLOYMENT="US"),
            patch.object(task_usage, "MAX_TASK_RUN_COST_ROWS", 2),
            patch.object(task_usage.Team.objects, "get", return_value=object()),
            patch.object(task_usage, "execute_hogql_query", return_value=SimpleNamespace(results=rows)),
        ):
            with self.assertRaises(task_usage.TaskTokenUsageUnavailable):
                task_usage.get_local_task_run_token_costs(
                    team_id=1,
                    origin_product="signals_scout",
                    generated_after=datetime(2026, 8, 1, tzinfo=UTC),
                    product=Product.SIGNALS,
                )


class TestTaskUsage(ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.task = Task.objects.create(
            team=self.team,
            created_by=self.user,
            title="Usage task",
            description="",
            origin_product=Task.OriginProduct.USER_CREATED,
            client_provenance=TaskClientProvenance.POSTHOG_DESKTOP,
        )

    def test_token_cost_only_includes_generations_for_the_task_and_product(self) -> None:
        for team_id, task_id, product, cost, verified in (
            (self.team.id, str(self.task.id), "posthog_code", 2.5, True),
            (self.team.id, str(self.task.id), "slack_app", 1.25, True),
            (self.team.id, str(self.task.id), "background_agents", 10, True),
            (self.team.id, "00000000-0000-0000-0000-000000000001", "posthog_code", 20, True),
            (self.team.id + 1, str(self.task.id), "posthog_code", 40, True),
            # Sent with the project token, not by the gateway: capture strips the verified marker.
            (self.team.id, str(self.task.id), "posthog_code", 999, False),
        ):
            _create_event(
                event="$ai_generation",
                team=self.team,
                distinct_id=str(self.user.distinct_id),
                timestamp=self.task.created_at + timedelta(seconds=1),
                properties={
                    "team_id": team_id,
                    "task_id": task_id,
                    "ai_product": product,
                    "$ai_total_cost_usd": cost,
                    **({"$ai_gateway_verified": True} if verified else {}),
                },
            )
        flush_persons_and_events()

        with self.settings(LLM_ANALYTICS_INTERNAL_TEAM_ID=self.team.id):
            usage = task_usage.get_task_usage(
                team_id=self.team.id,
                task_id=self.task.id,
                task_created_at=self.task.created_at,
            )

        assert usage.token_cost_usd == Decimal("3.75")
        assert usage.compute_cost_usd == 0
        assert usage.total_cost_usd == Decimal("3.75")

    def test_run_token_costs_group_by_run_and_key_on_the_origin_product(self) -> None:
        # `ai_product` can't stand in for `task_origin_product`: a scout run reports
        # `ai_product = 'signals_scout'`, so the desktop read's `posthog_code` filter matched none
        # of them and priced every scout run at zero. Group by run, filter on the origin, and keep
        # another product's, another team's, and another run's generations out of the total.
        priced_run = "11111111-1111-1111-1111-111111111111"
        second_run = "22222222-2222-2222-2222-222222222222"
        unattributed_run = "33333333-3333-3333-3333-333333333333"
        for team_id, task_run_id, origin_product, cost, verified in (
            (self.team.id, priced_run, "signals_scout", 2.5, True),
            (self.team.id, priced_run, "signals_scout", 1, True),
            (self.team.id, second_run, "signals_scout", 4, True),
            (self.team.id, priced_run, "user_created", 10, True),
            (self.team.id + 1, priced_run, "signals_scout", 40, True),
            # Sent with the project token, not by the gateway: capture strips the verified marker.
            (self.team.id, priced_run, "signals_scout", 999, False),
        ):
            _create_event(
                event="$ai_generation",
                team=self.team,
                distinct_id=str(self.user.distinct_id),
                timestamp=self.task.created_at + timedelta(seconds=1),
                properties={
                    "team_id": team_id,
                    "task_run_id": task_run_id,
                    "task_origin_product": origin_product,
                    "$ai_total_cost_usd": cost,
                    **({"$ai_gateway_verified": True} if verified else {}),
                },
            )
        flush_persons_and_events()

        with self.settings(LLM_ANALYTICS_INTERNAL_TEAM_ID=self.team.id):
            costs = task_usage.get_local_task_run_token_costs(
                team_id=self.team.id,
                origin_product="signals_scout",
                task_run_ids=[UUID(priced_run), UUID(second_run), UUID(unattributed_run)],
                generated_after=self.task.created_at,
                product=Product.SIGNALS,
            )

        # The run with no generations of its own is absent rather than priced at zero, so a caller
        # can tell it from a run that really spent nothing.
        assert costs == {priced_run: Decimal("3.5"), second_run: Decimal("4")}

    def test_run_token_costs_without_run_ids_price_every_run_of_the_origin_product(self) -> None:
        # The per-scout read asks about a whole window rather than a known set of runs, because a
        # per-team id list would be tens of thousands of ids on the largest fleets. The team filter
        # and the window are what bound that read, so they still have to exclude another team's and
        # another product's generations.
        mine = "66666666-6666-6666-6666-666666666666"
        also_mine = "77777777-7777-7777-7777-777777777777"
        theirs = "88888888-8888-8888-8888-888888888888"
        other_product = "99999999-9999-9999-9999-999999999999"
        for team_id, task_run_id, origin_product, offset_seconds in (
            (self.team.id, mine, "signals_scout", 1),
            (self.team.id, also_mine, "signals_scout", 1),
            (self.team.id + 1, theirs, "signals_scout", 1),
            (self.team.id, other_product, "user_created", 1),
            # Before the window opens, so it must not count.
            (self.team.id, mine, "signals_scout", -60),
        ):
            _create_event(
                event="$ai_generation",
                team=self.team,
                distinct_id=str(self.user.distinct_id),
                timestamp=self.task.created_at + timedelta(seconds=offset_seconds),
                properties={
                    "team_id": team_id,
                    "task_run_id": task_run_id,
                    "task_origin_product": origin_product,
                    "$ai_total_cost_usd": 1,
                    "$ai_gateway_verified": True,
                },
            )
        flush_persons_and_events()

        with self.settings(LLM_ANALYTICS_INTERNAL_TEAM_ID=self.team.id):
            costs = task_usage.get_local_task_run_token_costs(
                team_id=self.team.id,
                origin_product="signals_scout",
                generated_after=self.task.created_at,
                product=Product.SIGNALS,
            )

        assert costs == {mine: Decimal("1"), also_mine: Decimal("1")}

    def test_run_token_costs_price_a_full_batch_rather_than_the_default_row_limit(self) -> None:
        # `execute_hogql_query` caps a limit-less select at 100 rows, but the endpoint takes 200 run
        # ids per call. Without an explicit limit the runs past the hundredth read as unattributed.
        run_ids = [UUID(int=index + 1) for index in range(101)]
        for run_id in run_ids:
            _create_event(
                event="$ai_generation",
                team=self.team,
                distinct_id=str(self.user.distinct_id),
                timestamp=self.task.created_at + timedelta(seconds=1),
                properties={
                    "team_id": self.team.id,
                    "task_run_id": str(run_id),
                    "task_origin_product": "signals_scout",
                    "$ai_total_cost_usd": 1,
                    "$ai_gateway_verified": True,
                },
            )
        flush_persons_and_events()

        with self.settings(LLM_ANALYTICS_INTERNAL_TEAM_ID=self.team.id):
            costs = task_usage.get_local_task_run_token_costs(
                team_id=self.team.id,
                origin_product="signals_scout",
                task_run_ids=run_ids,
                generated_after=self.task.created_at,
                product=Product.SIGNALS,
            )

        assert len(costs) == len(run_ids)

    def test_run_token_costs_omit_a_run_whose_generations_carry_no_cost(self) -> None:
        # `$ai_total_cost_usd` is only written where a cost could be calculated, so a run made
        # entirely of unpriced generations sums to null. Reporting that as 0 would tell staff the
        # run was free, which is the one thing the caller must be able to rule out.
        priced_run = "44444444-4444-4444-4444-444444444444"
        unpriced_run = "55555555-5555-5555-5555-555555555555"
        for task_run_id, cost in ((priced_run, 1.25), (unpriced_run, None), (unpriced_run, None)):
            properties: dict[str, object] = {
                "team_id": self.team.id,
                "task_run_id": task_run_id,
                "task_origin_product": "signals_scout",
                "$ai_gateway_verified": True,
            }
            if cost is not None:
                properties["$ai_total_cost_usd"] = cost
            _create_event(
                event="$ai_generation",
                team=self.team,
                distinct_id=str(self.user.distinct_id),
                timestamp=self.task.created_at + timedelta(seconds=1),
                properties=properties,
            )
        flush_persons_and_events()

        with self.settings(LLM_ANALYTICS_INTERNAL_TEAM_ID=self.team.id):
            costs = task_usage.get_local_task_run_token_costs(
                team_id=self.team.id,
                origin_product="signals_scout",
                task_run_ids=[UUID(priced_run), UUID(unpriced_run)],
                generated_after=self.task.created_at,
                product=Product.SIGNALS,
            )

        assert costs == {priced_run: Decimal("1.25")}

    def test_compute_cost_only_includes_billable_first_party_client_sessions(self) -> None:
        rate_start = datetime(2026, 8, 1, tzinfo=UTC)
        rate_card = ComputeRateCard(
            version="test",
            effective_at=rate_start,
            expires_at=None,
            cpu_core_second_usd=Decimal("0.01"),
            memory_gib_second_usd=Decimal("0.01"),
        )
        for provenance in (*TaskClientProvenance, None):
            run = TaskRun.objects.create(task=self.task, team=self.team)
            SandboxSession.objects.unscoped().create(
                team=self.team,
                task_run=run,
                sandbox_id=f"sandbox-{provenance or 'untrusted'}",
                origin_product=Task.OriginProduct.USER_CREATED,
                client_provenance=provenance,
                cpu_cores=1,
                memory_gb=1,
                ttl_seconds=3600,
                burstable=False,
                created_at=rate_start,
                ttl_expires_at=rate_start + timedelta(hours=1),
                user_attributed_at=rate_start,
                ended_at=rate_start + timedelta(seconds=10),
            )

        with (
            patch.object(task_usage, "COMPUTE_RATE_CARDS", (rate_card,)),
            patch.object(task_usage, "get_task_token_cost", return_value=Decimal(0)),
            patch.object(task_usage.timezone, "now", return_value=rate_start + timedelta(minutes=1)),
        ):
            usage = task_usage.get_task_usage(
                team_id=self.team.id,
                task_id=self.task.id,
                task_created_at=self.task.created_at,
            )
            compute = task_usage.get_task_compute_cost(team_id=self.team.id, task_id=self.task.id)

        assert usage.compute_cost_usd == Decimal("0.60")
        assert compute == task_usage.TaskComputeCost(
            cost_usd=Decimal("0.60"), billing_meter=ComputeBillingMeter.POSTHOG_CODE
        )

    @parameterized.expand(
        [
            ("posthog_ai_billed", Task.OriginProduct.POSTHOG_AI, ["posthog_ai", "slack"], Decimal("0.20")),
            ("slack_billed", Task.OriginProduct.SLACK, ["posthog_ai", "slack"], Decimal("0.20")),
            ("posthog_ai_unbilled", Task.OriginProduct.POSTHOG_AI, [], Decimal(0)),
            # PostHog Desktop credits bill only tasks that a first-party client created.
            ("user_created_without_a_first_party_client", Task.OriginProduct.USER_CREATED, [], Decimal(0)),
        ]
    )
    def test_compute_cost_includes_ai_credits_origins_only_while_they_are_billed(
        self, _name: str, origin: str, billed_origins: list[str], expected: Decimal
    ) -> None:
        rate_start = datetime(2026, 8, 1, tzinfo=UTC)
        rate_card = ComputeRateCard(
            version="test",
            effective_at=rate_start,
            expires_at=None,
            cpu_core_second_usd=Decimal("0.01"),
            memory_gib_second_usd=Decimal("0.01"),
        )
        task = Task.objects.create(
            team=self.team, created_by=self.user, title="AI task", description="", origin_product=origin
        )
        run = TaskRun.objects.create(task=task, team=self.team)
        SandboxSession.objects.unscoped().create(
            team=self.team,
            task_run=run,
            sandbox_id="sandbox-ai",
            origin_product=origin,
            client_provenance=None,
            cpu_cores=1,
            memory_gb=1,
            ttl_seconds=3600,
            burstable=False,
            created_at=rate_start,
            ttl_expires_at=rate_start + timedelta(hours=1),
            user_attributed_at=rate_start,
            ended_at=rate_start + timedelta(seconds=10),
        )

        with (
            self.settings(AI_CREDITS_COMPUTE_BILLED_ORIGINS=billed_origins),
            patch.object(task_usage, "COMPUTE_RATE_CARDS", (rate_card,)),
            patch.object(task_usage, "get_task_token_cost", return_value=Decimal(0)),
            patch.object(task_usage.timezone, "now", return_value=rate_start + timedelta(minutes=1)),
        ):
            usage = task_usage.get_task_usage(team_id=self.team.id, task_id=task.id, task_created_at=task.created_at)
            run_compute = task_usage.get_task_compute_cost(team_id=self.team.id, task_id=task.id, run_id=run.id)
            other_run_compute = task_usage.get_task_compute_cost(team_id=self.team.id, task_id=task.id, run_id=uuid4())

        assert run_compute == task_usage.TaskComputeCost(
            cost_usd=expected, billing_meter=ComputeBillingMeter.AI_CREDITS if billed_origins else None
        )
        assert other_run_compute.cost_usd == 0
        # PostHog Desktop reads the task usage, so it must not show compute that the AI credits meter bills.
        assert usage.compute_cost_usd == 0

    def test_usage_is_reported_before_the_first_rate_card_takes_effect(self) -> None:
        rate_start = datetime(2026, 8, 1, tzinfo=UTC)
        rate_card = ComputeRateCard(
            version="test",
            effective_at=rate_start,
            expires_at=None,
            cpu_core_second_usd=Decimal("0.01"),
            memory_gib_second_usd=Decimal("0.01"),
        )
        run = TaskRun.objects.create(task=self.task, team=self.team)
        SandboxSession.objects.unscoped().create(
            team=self.team,
            task_run=run,
            sandbox_id="sandbox-before-rates",
            origin_product=Task.OriginProduct.USER_CREATED,
            client_provenance=TaskClientProvenance.POSTHOG_DESKTOP,
            cpu_cores=1,
            memory_gb=1,
            ttl_seconds=3600,
            burstable=False,
            created_at=rate_start - timedelta(hours=2),
            ttl_expires_at=rate_start - timedelta(hours=1),
            user_attributed_at=rate_start - timedelta(hours=2),
            ended_at=rate_start - timedelta(hours=1, seconds=50),
        )

        with (
            patch.object(task_usage, "COMPUTE_RATE_CARDS", (rate_card,)),
            patch.object(task_usage, "get_task_token_cost", return_value=Decimal("2.5")),
            patch.object(task_usage.timezone, "now", return_value=rate_start - timedelta(days=1)),
        ):
            usage = task_usage.get_task_usage(
                team_id=self.team.id,
                task_id=self.task.id,
                task_created_at=self.task.created_at,
            )

        assert usage.compute_cost_usd == Decimal(0)
        assert usage.total_cost_usd == Decimal("2.5")

    def test_token_cost_is_cached(self) -> None:
        with patch.object(task_usage, "get_local_task_token_cost", return_value=Decimal("1.25")) as get_cost:
            first = task_usage.get_task_token_cost(
                team_id=self.team.id, task_id=self.task.id, task_created_at=self.task.created_at
            )
            second = task_usage.get_task_token_cost(
                team_id=self.team.id, task_id=self.task.id, task_created_at=self.task.created_at
            )

        assert first == second == Decimal("1.25")
        get_cost.assert_called_once()
